"""No shell; Linux execution fails closed if bubblewrap/user namespaces are unavailable."""
import ctypes
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time


class ExecutionError(RuntimeError):
    pass


class Cancelled(ExecutionError):
    pass


class FileLock:
    def __init__(self, path):
        self.file = open(path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.file.write(b"0")
                self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.file.close()
            raise

    def close(self):
        self.file.close()


def child_setup():
    # При падении worker ядро убивает bwrap; PID namespace завершает его потомков.
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)


class Runner:
    def __init__(self, timeout=1800, isolated=True, codex_home="/codex"):
        self.timeout, self.isolated, self.codex_home = timeout, isolated, codex_home

    def command(self, args, workspace, auth=False):
        if not self.isolated:
            return args, str(workspace), None
        if os.name != "posix":
            raise ExecutionError("Изоляция поддерживается на Linux; локально используйте тестовый адаптер")
        cmd = ["bwrap", "--die-with-parent", "--unshare-all", "--new-session"]
        if auth:
            cmd += ["--share-net"]
        for path in ("/usr", "/bin", "/lib", "/lib64", "/etc"):
            if Path(path).exists():
                cmd += ["--ro-bind", path, path]
        cmd += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/home",
                "--bind", str(Path(workspace).resolve()), "/workspace", "--chdir", "/workspace",
                "--clearenv", "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
                "--setenv", "HOME", "/home/agent", "--setenv", "LANG", "C.UTF-8"]
        if (Path(workspace) / ".git").exists():
            cmd += ["--ro-bind", str((Path(workspace) / ".git").resolve()), "/workspace/.git"]
        if auth:
            cmd += ["--bind", self.codex_home, "/home/agent/.codex",
                    "--setenv", "CODEX_HOME", "/home/agent/.codex"]
        return cmd + ["--", *args], "/", {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}

    def run(self, args, workspace, cancel=lambda: False, event=lambda x: None, stdin="", auth=False):
        cmd, cwd, env = self.command(args, workspace, auth)
        with tempfile.TemporaryDirectory() as temporary:
            return self._run(cmd, cwd, env, temporary, cancel, event, stdin, auth)

    def _run(self, cmd, cwd, env, temporary, cancel, event, stdin, auth):
        with open(Path(temporary) / "stdout", "w+b") as output, open(Path(temporary) / "stderr", "w+b") as errors, open(Path(temporary) / "stdout", "rb") as reader:
            try:
                p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=output,
                                     stderr=errors, start_new_session=os.name == "posix",
                                     preexec_fn=child_setup if os.name == "posix" else None)
            except OSError as e:
                raise ExecutionError("Исполнитель/CLI недоступен") from e
            start = time.monotonic()
            offset, pending = 0, b""
            try:
                p.stdin.write(stdin.encode())
                p.stdin.close()
                finished = False
                while True:
                    reader.seek(offset)
                    chunk = reader.read()
                    offset += len(chunk)
                    pending += chunk
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        if auth:
                            try:
                                event(json.loads(line))
                            except (ValueError, UnicodeDecodeError):
                                pass
                    if cancel():
                        raise Cancelled("Отменена владельцем")
                    if time.monotonic() - start > self.timeout:
                        raise ExecutionError("Превышено время исполнения; копия и сессия сохранены")
                    if offset > 32 * 1024 * 1024 or os.fstat(errors.fileno()).st_size > 32 * 1024 * 1024:
                        raise ExecutionError("Превышен лимит вывода")
                    if finished:
                        break
                    if p.poll() is not None:
                        finished = True
                        continue  # Прочитать хвост JSONL после завершения процесса.
                    time.sleep(.1)
                reader.seek(0)
                return p.returncode, reader.read().decode("utf-8", errors="replace")
            finally:
                if os.name == "posix":
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                elif p.poll() is None:
                    p.kill()
                p.wait()


RESULT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": ["done", "question", "admin", "error"]},
        "message": {"type": "string"},
        "checks": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "properties": {"name": {"type": "string"}, "status": {"type": "string", "enum": ["passed", "failed", "not_run"]}},
            "required": ["name", "status"]}},
        "artifacts": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["kind", "message", "checks", "artifacts"],
}


def validate_result(value):
    if not isinstance(value, dict) or set(value) != set(RESULT_SCHEMA["required"]):
        raise ExecutionError("Невалидный структурированный результат CLI")
    if not isinstance(value["kind"], str) or value["kind"] not in {"done", "question", "admin", "error"} or not isinstance(value["message"], str):
        raise ExecutionError("Невалидный тип результата CLI")
    if not isinstance(value["artifacts"], list) or not all(isinstance(p, str) for p in value["artifacts"]):
        raise ExecutionError("Невалидные артефакты")
    if not isinstance(value["checks"], list) or not all(isinstance(c, dict) and set(c) == {"name", "status"}
            and isinstance(c["name"], str) and isinstance(c["status"], str) and c["status"] in {"passed", "failed", "not_run"} for c in value["checks"]):
        raise ExecutionError("Невалидный отчёт проверок")
    return value


class Codex:
    def __init__(self, runner):
        self.runner = runner

    @staticmethod
    def argv(profile, session, schema):
        args = ["codex", "exec", "--sandbox", "workspace-write", "--ignore-user-config", "--ignore-rules"]
        if session:
            args += ["resume", session]
        return args + ["--json", "--model", profile["model"], "-c",
                       "model_reasoning_effort=" + json.dumps(profile["reasoning"]),
                       "--output-schema", schema, "-"]

    def run(self, task, cancel, save_session):
        b = task["body"]
        workspace = Path(b["workspace"])
        schema = workspace / ".dion-result-schema.json"
        if schema.is_symlink():
            raise ExecutionError("Недопустимая ссылка на файл схемы")
        schema.write_text(json.dumps(RESULT_SCHEMA), encoding="utf-8")
        session, final, completed = b.get("session"), None, False

        def event(e):
            nonlocal session, final, completed
            if not isinstance(e, dict):
                raise ExecutionError("Невалидное событие JSONL CLI")
            if e.get("type") == "thread.started":
                ident = e.get("thread_id")
                if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", ident) or (session and ident != session):
                    raise ExecutionError("CLI вернул другую сессию; продолжение остановлено")
                session = ident
                save_session(ident)
            if e.get("type") in {"turn.failed", "error"}:
                error = e.get("error", {})
                message = str(error.get("message", "") if isinstance(error, dict) else error) + str(e.get("message", ""))
                lower = message.lower()
                reason = "ошибка выполнения"
                if any(x in lower for x in ("auth", "login", "unauthorized", "401")):
                    reason = "авторизация недоступна; выполните вход локально на NAS"
                elif any(x in lower for x in ("quota", "limit", "429")):
                    reason = "исчерпан лимит; повторите позже"
                elif any(x in lower for x in ("session", "thread", "not found")):
                    reason = "сессия недоступна; /retry сохраняет ID, /recover ID явно создаёт новую с историей"
                raise ExecutionError("Codex: " + reason)
            if e.get("type") == "item.completed" and e.get("item", {}).get("type") == "agent_message":
                final = e["item"]["text"]
            if e.get("type") == "turn.completed":
                completed = True

        prompt = b["profile"]["instructions"] + "\nЗадача/ответ владельца:\n" + b["input"]
        try:
            code, _ = self.runner.run(self.argv(b["profile"], b.get("session"),
                "/workspace/.dion-result-schema.json" if self.runner.isolated else str(schema.resolve())),
                workspace, cancel, event, prompt, auth=True)
            if code or not session or not final or not completed:
                raise ExecutionError("CLI не завершил структурированный ответ; сессия сохранена, автоматической замены нет")
            try:
                return validate_result(json.loads(final))
            except (ValueError, TypeError) as e:
                raise ExecutionError("Невалидный JSON результата CLI") from e
        finally:
            schema.unlink(missing_ok=True)
