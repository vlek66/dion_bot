import json
import os
from pathlib import Path
import secrets
import time

from .execution import Cancelled, ExecutionError
from .gitops import Workspace
from .store import Store


class Registry:
    def __init__(self):
        self.handlers = {}

    def register(self, action, handler, *, input_schema, resources, result_types):
        if action in self.handlers:
            raise ValueError("Обработчик уже зарегистрирован")
        self.handlers[action] = {"handler": handler, "input_schema": input_schema,
                                 "resources": resources, "result_types": result_types}

    def run(self, action, *args):
        return self.handlers[action]["handler"](*args)


class Worker:
    def __init__(self, store, config, codex, runner):
        self.store, self.config, self.codex, self.runner = store, config, codex, runner
        self.workspace = Workspace(config["work"])
        self.registry = Registry()
        self.registry.register("development", codex.run, input_schema={"type": "object"},
                               resources=["task_workspace"], result_types=["done", "question", "admin", "error"])

    def tick(self):
        with self.store.tx() as c:
            self.heartbeat(c)
        t = self.store.claim()
        if not t:
            return False
        ident, b = t["id"], t["body"]

        def cancelled():
            with self.store.tx() as c:
                self.heartbeat(c)
                return bool(Store.task(c, ident)["cancel"])

        def session(value):
            b["session"] = value
            with self.store.tx() as c:
                Store.save(c, t, "running")
                Store.event(c, ident, "session", value)

        try:
            self.workspace.prepare(t)
            with self.store.tx() as c:
                Store.save(c, t, "running")
                Store.notify(c, ident, f'{ident}: выполняется. База {b["base"]}. '
                             + ("Исходный репозиторий содержит незакоммиченные правки; они не включены." if b["source_dirty"] else ""))
            if cancelled():
                raise Cancelled("Отменена до запуска Codex")
            result = self.registry.run("development", t, cancelled, session)
            b["report"] = result["message"]
            b["model_checks"] = result["checks"]
            b["artifacts"] = []
            state = {"done": "ready", "question": "question", "admin": "admin", "error": "error"}[result["kind"]]
            candidate = None
            if state == "ready":
                revision, diff, files, tar, digest = self.workspace.snapshot(t, result["artifacts"])
                b["artifacts"] = result["artifacts"]
                b["revision"], b["files"] = revision, files
                directory = Path(self.config["data"]) / "artifacts"
                directory.mkdir(exist_ok=True)
                diffpath = directory / f'{ident}-{b["attempt"]}.diff'
                diffpath.write_bytes(diff)
                b["diff"] = str(diffpath.resolve())
                checks = []
                for command in b["project_config"]["checks"]:
                    code, _ = self.runner.run(command, b["workspace"], cancel=cancelled)
                    checks.append({"command": command, "status": "passed" if code == 0 else "failed", "exit_code": code})
                b["checks"] = checks
                # Тесты не должны менять код, который будет опубликован.
                from .gitops import git
                unchanged = not git(b["workspace"], "status", "--porcelain").strip()
                with self.store.tx() as c:
                    current = Store.get(c, "current", {}).get("revision")
                if (checks and all(x["exit_code"] == 0 for x in checks) and unchanged
                        and b["project"] == self.config["bot_project"] and current == b["base"]):
                    candidate = secrets.token_hex(12)
                    path = directory / (candidate + ".tar")
                    path.write_bytes(tar)
                    candidate_body = {"revision": revision, "archive": str(path.resolve()), "sha256": digest,
                                      "repo": b["workspace"], "expected": b["base"],
                                      "expires": time.time() + self.config.get("candidate_ttl", 3600)}
                if current != b["base"] and b["project"] == self.config["bot_project"]:
                    b["report"] += "\nБазовая версия устарела. Создайте задачу от текущего релиза; публикация запрещена."
                if not unchanged:
                    b["report"] += "\nПроверки изменили рабочую копию: публикация запрещена."
                if not checks:
                    b["report"] += "\nОбязательные проверки: not_run; публикация запрещена."
            with self.store.tx() as c:
                if Store.task(c, ident)["cancel"]:
                    state, candidate = "cancelled", None
                Store.save(c, t, state)
                if candidate:
                    c.execute("INSERT INTO candidates VALUES (?,?,?,1)", (candidate, ident, json.dumps(candidate_body)))
                Store.event(c, ident, "result", {"state": state, "body": b})
                text = f'{ident}: {state}\n{b["report"]}'
                if state == "ready":
                    checks_text = ", ".join(f'{i+1}: {check["status"]} (exit {check["exit_code"]})' for i, check in enumerate(b["checks"])) or "not_run"
                    text = f'{ident}: {state}\nВерсия: {b["revision"]}\nПроверки исполнителя: {checks_text}\n'
                    text += b["report"][:2000] + f'\nФайлы:\n{b["files"][:900]}'
                    text += "\nОтчёт Codex (информационно): " + json.dumps(b["model_checks"], ensure_ascii=False)[:500]
                Store.notify(c, ident, text, **({"candidate": candidate} if candidate else {}))
                if b.get("diff") and state == "ready":
                    Store.notify(c, ident, "Diff " + b["revision"], file=b["diff"], trusted=True)
        except (ExecutionError, ValueError, OSError) as e:
            with self.store.tx() as c:
                state = "cancelled" if isinstance(e, Cancelled) or Store.task(c, ident)["cancel"] else "error"
                b["report"] = str(e)
                Store.save(c, t, state)
                if isinstance(e, ExecutionError) and state != "cancelled":
                    Store.put(c, "queue_blocked", {"task": ident, "reason": str(e)})
                Store.event(c, ident, state, str(e))
                Store.notify(c, ident, f"{ident}: {state}. {e}" +
                             (f"\nОчередь приостановлена: /retry {ident}, /recover {ident} или /cancel {ident}, чтобы пропустить задачу." if isinstance(e, ExecutionError) and state != "cancelled" else ""))
        return True

    @staticmethod
    def heartbeat(c):
        Store.put(c, "worker_heartbeat", {"at": time.time(), "revision": os.environ.get("DION_REVISION", "development"),
                                        "generation": os.environ.get("DION_GENERATION")})
