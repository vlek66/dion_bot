import concurrent.futures
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest

from dion.execution import Cancelled, Codex, ExecutionError, FileLock, Runner, validate_result
from dion.gitops import artifact, git
from dion.orchestrator import Orchestrator
from dion.store import Store
from dion.telegram import deliver
from dion.updater import ReleaseDriver, Updater, extract_release
from dion.worker import Worker

ROOT = Path(__file__).resolve().parents[1]


def result(kind="done", message="Готово"):
    return {"kind": kind, "message": message, "checks": [], "artifacts": []}


class FakeCodex:
    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [result()])
        self.calls = []

    def run(self, task, cancel, save_session):
        self.calls.append(json.loads(json.dumps(task)))
        save_session(task["body"].get("session", "session-" + task["id"]))
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        if callable(out):
            return out(task, cancel)
        if out["kind"] == "done":
            (Path(task["body"]["workspace"]) / "feature.txt").write_text(out["message"], encoding="utf-8")
        return validate_result(out)


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.fail = False

    def send(self, chat, body):
        if self.fail:
            raise RuntimeError("network")
        # Реально проверяем содержимое отправляемых объектов.
        if body.get("file"):
            data = Path(body["file"]).read_bytes() if body.get("trusted") else artifact(body["workspace"], body["file"])
            body = body | {"content": data}
        self.sent.append((chat, body))
        return len(self.sent)


class FakeDriver:
    def __init__(self, bad=None, crash=False):
        self.current, self.bad, self.crash = None, bad, crash
        self.transitions = []

    def install(self, release):
        pass

    def switch(self, release):
        self.current = release["revision"]
        self.transitions.append(self.current)
        if self.crash:
            raise KeyboardInterrupt("simulated power loss")

    def healthy(self, release):
        return release["revision"] != self.bad


class SystemTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        (self.repo / "dion").mkdir()
        (self.repo / "dion/__main__.py").write_text("print('test')\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "initial")
        self.base = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.config = {"data": str(self.root / "state"), "work": str(self.root / "work"),
                       "releases": str(self.root / "releases"), "profile_root": str(ROOT),
                       "bot_project": "dion", "candidate_ttl": 3600,
                       "projects": {"dion": {"repo": str(self.repo), "ref": "main",
                           "checks": [[sys.executable, "-c", "assert 2+2 == 4"]]}}}
        self.store = Store(self.root / "state/dion.db")
        with self.store.tx() as c:
            Store.put(c, "current", {"revision": self.base, "repo": str(self.repo), "archive": "initial.tar", "sha256": "initial"})
        self.app = Orchestrator(self.store, self.config)
        self.seq = 0
        self.telegram = FakeTelegram()
        self.bind()

    def tearDown(self):
        self.tmp.cleanup()

    def update(self, text="", user=1, chat=1, kind="private", reply=None, callback=None, update_id=None):
        self.seq += 1
        msg = {"message_id": self.seq + 100, "from": {"id": user}, "chat": {"id": chat, "type": kind}, "text": text}
        if reply:
            msg["reply_to_message"] = {"message_id": reply}
        update = {"update_id": update_id or self.seq, "message": msg}
        if callback:
            update = {"update_id": update_id or self.seq, "callback_query": {"id": str(self.seq), "from": {"id": user}, "message": msg, "data": callback}}
        self.app.handle(update)
        return update

    def bind(self):
        code = self.store.pairing_code()
        self.update("/start " + code)

    def task(self, text="Измени бот"):
        self.update("/new " + text)
        with self.store.tx() as c:
            return c.execute("SELECT id FROM tasks ORDER BY created DESC LIMIT 1").fetchone()[0]

    def get(self, ident):
        with self.store.tx() as c:
            return Store.task(c, ident)

    def rows(self, table):
        with self.store.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM " + table)]

    def worker(self, outcomes=None):
        fake = FakeCodex(outcomes)
        return Worker(self.store, self.config, fake, Runner(isolated=False)), fake

    def drain(self):
        while deliver(self.store, self.telegram):
            pass

    def candidate(self):
        return self.rows("candidates")[-1]["id"]

    def test_T01_pairing_is_private_single_use_expiring_and_closed(self):
        with self.store.tx() as c:
            c.execute("DELETE FROM meta WHERE key='owner'")
        self.update("task")
        self.assertEqual(self.rows("tasks"), [])
        expired = self.store.pairing_code(ttl=-1)
        self.update("/start " + expired)
        with self.store.tx() as c:
            self.assertIsNone(Store.get(c, "owner"))
        code = self.store.pairing_code()
        self.update("/start " + code, kind="group")
        self.update("/start wrong")
        with self.store.tx() as c:
            self.assertIsNone(Store.get(c, "owner"))
        self.update("/start " + code)
        self.update("hijack", user=2)
        self.update("hijack", chat=2)
        self.update("hijack", kind="group")
        self.assertEqual(self.rows("tasks"), [])
        with self.store.tx() as c:
            self.assertEqual(Store.get(c, "owner"), {"user": 1, "chat": 1})
            self.assertIsNone(Store.get(c, "pair"))
        with self.assertRaises(ValueError):
            self.store.pairing_code()

    def test_T02_updates_and_confirmation_idempotent(self):
        ident = self.task()
        update = {"update_id": self.seq, "message": {"from": {"id": 1}, "chat": {"id": 1, "type": "private"}, "text": "duplicate"}}
        self.app.handle(update)
        self.assertEqual(len(self.rows("tasks")), 1)
        worker, _ = self.worker()
        worker.tick()
        candidate = self.candidate()
        self.update(callback=candidate)
        self.update(callback=candidate)
        self.assertEqual(len(self.rows("deployments")), 1)
        self.assertEqual(self.get(ident)["state"], "ready")

    def test_T03_racing_claim_question_releases_queue_separate_clones(self):
        first, second = self.task("first"), self.task("second")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.store.claim(), range(2)))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.store.recover()
        self.update("/retry " + first)
        worker, _ = self.worker([result("question", "Как назвать?"), result()])
        worker.tick()
        self.assertEqual(self.get(first)["state"], "question")
        worker.tick()
        self.assertEqual(self.get(second)["state"], "ready")
        a, b = self.get(first)["body"], self.get(second)["body"]
        self.assertNotEqual(a["workspace"], b["workspace"])
        self.assertNotEqual(Path(a["workspace"]).stat().st_ino, Path(b["workspace"]).stat().st_ino)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").decode().strip(), self.base)

    def test_T04_reply_resumes_exact_session_and_ambiguous_input(self):
        ident = self.task()
        worker, fake = self.worker([result("question", "Имя?"), result()])
        worker.tick()
        self.drain()
        card = len(self.telegram.sent)
        self.update("без привязки")
        self.assertEqual(self.get(ident)["state"], "question")
        self.update("Дионис", reply=card)
        worker.tick()
        self.assertEqual(fake.calls[1]["body"]["session"], "session-" + ident)
        self.assertEqual(fake.calls[0]["body"]["workspace"], fake.calls[1]["body"]["workspace"])
        self.assertEqual(self.get(ident)["body"]["history"][-1], "Дионис")

    def test_T05_restart_outbox_and_active_task_are_not_duplicated(self):
        ident = self.task()
        worker, _ = self.worker([result("question", "Вопрос")])
        worker.tick()
        reopened = Store(self.store.path)
        reopened.recover()
        self.assertEqual(self.get(ident)["state"], "question")
        self.telegram.fail = True
        with self.assertRaises(RuntimeError):
            deliver(reopened, self.telegram)
        self.telegram.fail = False
        self.drain()
        self.assertTrue(any("Вопрос" in b["text"] for _, b in self.telegram.sent))
        active = self.task()
        reopened.claim()
        reopened.recover()
        self.assertEqual(self.get(active)["state"], "error")
        self.assertIsNone(reopened.claim())
        self.assertEqual(len(self.rows("tasks")), 2)

    def test_T06_cancel_pending_and_running_stops_process_and_no_candidate(self):
        pending = self.task()
        self.update("/cancel " + pending)
        self.assertIsNone(self.store.claim())
        active = self.task()

        def cancel_during(task, cancel):
            self.update("/cancel " + active)
            Runner(isolated=False).run([sys.executable, "-c", "import time; time.sleep(30)"], task["body"]["workspace"], cancel=cancel)
            return result()

        worker, _ = self.worker([cancel_during])
        start = time.monotonic()
        worker.tick()
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(self.get(active)["state"], "cancelled")
        self.assertEqual(self.rows("candidates"), [])

    def test_T07_cli_failures_preserve_copy_and_session(self):
        for reason in ["CLI missing", "authorization", "quota", "session lost", "invalid result"]:
            ident = self.task(reason)
            worker, _ = self.worker([ExecutionError(reason)])
            worker.tick()
            task = self.get(ident)
            self.assertEqual(task["state"], "error")
            self.assertTrue(Path(task["body"]["workspace"]).exists())
            self.assertEqual(task["body"]["session"], "session-" + ident)
            self.assertIn(reason, task["body"]["report"])
            self.assertIsNone(self.store.claim())
            self.update("/cancel " + ident)
        self.assertEqual(self.rows("candidates"), [])

    def test_T08_artifacts_diff_and_external_secret_paths(self):
        ident = self.task()
        worker, _ = self.worker()
        worker.tick()
        t = self.get(ident)
        workspace = Path(t["body"]["workspace"])
        self.assertEqual(artifact(workspace, "feature.txt"), "Готово".encode())
        (workspace / ".env").write_text("secret")
        (workspace / "token.txt").write_text("sk-" + "x" * 32)
        external = self.root / "outside.txt"
        external.write_text("private")
        for name in ["../outside.txt", str(external), ".env", "token.txt", ".git/config"]:
            with self.assertRaises(ValueError, msg=name):
                artifact(workspace, name)
        self.drain()
        diffs = [b["content"] for _, b in self.telegram.sent if "content" in b]
        self.assertTrue(diffs and b"feature.txt" in diffs[0])

    def test_external_filesystem_symlink_is_rejected(self):
        root = self.root / "files"
        root.mkdir()
        outside = self.root / "outside"
        outside.write_text("private")
        try:
            (root / "link").symlink_to(outside)
        except OSError as e:
            self.skipTest(f"Создание filesystem symlink недоступно: {e.errno}")
        with self.assertRaises(ValueError):
            artifact(root, "link")

    def test_T09_profile_and_prompt_are_snapshots(self):
        profile_root = self.root / "profiles"
        import shutil
        shutil.copytree(ROOT / "agents", profile_root / "agents")
        self.config["profile_root"] = str(profile_root)
        first = self.task()
        old = self.get(first)["body"]["profile"]
        path = profile_root / "agents/developer/profile.yaml"
        p = json.loads(path.read_text(encoding="utf-8"))
        p["model"] = "test-model"
        path.write_text(json.dumps(p), encoding="utf-8")
        (profile_root / "agents/developer/prompt.md").write_text("Новый промпт", encoding="utf-8")
        second = self.task()
        new = self.get(second)["body"]["profile"]
        self.assertNotEqual(new["version"], old["version"])
        self.assertEqual(self.get(first)["body"]["profile"], old)
        self.assertEqual(new["model"], "test-model")

    def test_T10_revision_expiry_foreign_and_superseded_card(self):
        ident = self.task()
        worker, _ = self.worker([result(), result(message="Правка")])
        worker.tick()
        old = self.candidate()
        self.update(callback=old, user=2)
        self.assertEqual(self.rows("deployments"), [])
        self.update("/reply " + ident + " исправь")
        self.update(callback=old)
        self.assertEqual(self.rows("deployments"), [])
        worker.tick()
        latest = self.candidate()
        with self.store.tx() as c:
            body = json.loads(c.execute("SELECT body FROM candidates WHERE id=?", (latest,)).fetchone()[0])
            self.assertEqual(body["revision"], self.get_revision(c, ident))
            body["expires"] = 0
            c.execute("UPDATE candidates SET body=? WHERE id=?", (json.dumps(body), latest))
        self.update(callback=latest)
        self.assertEqual(self.rows("deployments"), [])

    @staticmethod
    def get_revision(c, ident):
        return Store.task(c, ident)["body"]["revision"]

    def test_T11_failed_or_missing_required_checks_block_candidate(self):
        for commands in [[], [[sys.executable, "-c", "raise SystemExit(1)"]]]:
            self.config["projects"]["dion"]["checks"] = commands
            ident = self.task()
            worker, _ = self.worker()
            worker.tick()
            self.assertEqual(self.get(ident)["state"], "ready")
            self.assertEqual(self.rows("candidates"), [])
            if commands:
                self.assertEqual(self.get(ident)["body"]["checks"][0]["status"], "failed")

    def prepare_deployment(self):
        ident = self.task()
        worker, _ = self.worker()
        worker.tick()
        candidate = self.candidate()
        self.update(callback=candidate)
        return ident, candidate

    def test_T12_success_then_failed_health_rolls_back_preserving_history(self):
        ident, candidate = self.prepare_deployment()
        driver = FakeDriver()
        Updater(self.store, driver).tick()
        revision = self.get(ident)["body"]["revision"]
        self.assertEqual(driver.current, revision)
        self.assertEqual(self.rows("deployments")[0]["state"], "installed")
        next_task, _ = self.prepare_deployment()
        self.assertEqual(self.get(next_task)["body"]["base"], revision)
        failed_revision = self.get(next_task)["body"]["revision"]
        driver.bad = failed_revision
        Updater(self.store, driver).tick()
        self.assertEqual(driver.current, revision)
        self.assertEqual(self.rows("deployments")[-1]["state"], "rolled_back")
        self.assertEqual(len(self.rows("tasks")), 2)
        self.assertTrue(self.rows("events"))

    def test_T13_crash_during_switch_recovers_journal(self):
        _, candidate = self.prepare_deployment()
        driver = FakeDriver(crash=True)
        with self.assertRaises(KeyboardInterrupt):
            Updater(self.store, driver).tick()
        self.assertEqual(self.rows("deployments")[0]["state"], "applying")
        driver.crash = False
        Updater(Store(self.store.path), driver).tick()
        self.assertEqual(driver.current, self.base)
        self.assertEqual(self.rows("deployments")[0]["state"], "rolled_back")
        self.assertFalse(Updater(self.store, driver).tick())

    def test_T14_admin_blocks_only_one_task(self):
        first, second = self.task(), self.task()
        worker, _ = self.worker([result("admin", "Нужно изменить маршрут. Причина: сеть. Откат: вернуть маршрут."), result()])
        worker.tick()
        self.assertEqual(self.get(first)["state"], "admin")
        worker.tick()
        self.assertEqual(self.get(second)["state"], "ready")

    def test_release_archive_install_hash_and_traversal(self):
        ident, _ = self.prepare_deployment()
        body = json.loads(self.rows("candidates")[0]["body"])
        driver = ReleaseDriver(self.root / "releases", self.store, timeout=.1)
        driver.install(body)
        self.assertTrue((self.root / "releases" / body["revision"] / "feature.txt").exists())
        with self.assertRaises(ValueError):
            driver.install(body | {"sha256": "bad"})
        for name, symlink in [("../escape", False), ("/escape", False), ("link", True)]:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                info = tarfile.TarInfo(name)
                if symlink:
                    info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tar.addfile(info, io.BytesIO(b""))
            raw = buf.getvalue()
            archive = self.root / "malicious.tar"
            archive.write_bytes(raw)
            with self.assertRaises(ValueError):
                extract_release(archive, self.root / "unsafe", hashlib.sha256(raw).hexdigest())

    def test_exclusive_worker_lock(self):
        path = self.root / "lock"
        first = FileLock(path)
        try:
            with self.assertRaises(OSError):
                FileLock(path)
        finally:
            first.close()

    def test_explicit_rollback_confirmation_and_stale_base(self):
        ident, _ = self.prepare_deployment()
        Updater(self.store, FakeDriver()).tick()
        self.update("/rollback")
        rollback = self.candidate()
        self.assertEqual(len(self.rows("deployments")), 1)
        self.update(callback=rollback)
        driver = FakeDriver()
        Updater(self.store, driver).tick()
        self.assertEqual(driver.current, self.base)

    def test_updater_real_process_install_failure_and_power_loss(self):
        # Реальный начальный архив нужен для восстановления другим процессом.
        raw = git(self.repo, "archive", "--format=tar", self.base)
        initial = self.root / "state/initial.tar"
        initial.write_bytes(raw)
        with self.store.tx() as c:
            Store.put(c, "current", {"revision": self.base, "repo": str(self.repo),
                                      "archive": str(initial), "sha256": hashlib.sha256(raw).hexdigest()})
        first, _ = self.prepare_deployment()

        def run(crash=False):
            env = dict(os.environ)
            if crash:
                env["DION_TEST_CRASH"] = "1"
            return subprocess.run([sys.executable, str(ROOT / "tests/updater_process.py"),
                self.config["data"], self.config["releases"]], env=env, capture_output=True, timeout=15)

        self.assertEqual(run().returncode, 0)
        working = self.get(first)["body"]["revision"]
        self.assertEqual(self.rows("deployments")[-1]["state"], "installed")
        second = self.task("Сломанный запуск")

        def broken(task, cancel):
            (Path(task["body"]["workspace"]) / "dion/__main__.py").write_text("raise SystemExit(1)\n")
            return result()

        worker, _ = self.worker([broken])
        worker.tick()
        self.update(callback=self.candidate())
        self.assertEqual(run().returncode, 0)
        self.assertEqual(self.rows("deployments")[-1]["state"], "rolled_back")
        desired = json.loads((Path(self.config["releases"]) / "desired.json").read_text())
        self.assertEqual(desired["revision"], working)
        self.prepare_deployment()
        self.assertEqual(run(crash=True).returncode, 73)
        self.assertEqual(self.rows("deployments")[-1]["state"], "applying")
        self.assertEqual(run().returncode, 0)
        self.assertEqual(self.rows("deployments")[-1]["state"], "rolled_back")
        self.assertEqual(len(self.rows("tasks")), 3)

    def test_stale_base_cannot_overwrite_new_release(self):
        old = self.task("old base")
        new = self.task("new base")
        # Первую задачу временно освобождаем, чтобы вторая стала установленной.
        with self.store.tx() as c:
            t = Store.task(c, old)
            Store.save(c, t, "question")
        worker, _ = self.worker([result(message="new release"), result(message="old result")])
        worker.tick()
        self.update(callback=self.candidate())
        Updater(self.store, FakeDriver()).tick()
        self.update("/reply " + old + " продолжай")
        worker.tick()
        self.assertEqual(len(self.rows("candidates")), 1)
        self.assertIn("Базовая версия устарела", self.get(old)["body"]["report"])

    def test_cancel_confirmed_pending_deployment(self):
        ident, _ = self.prepare_deployment()
        self.update("/cancel " + ident)
        driver = FakeDriver()
        self.assertFalse(Updater(self.store, driver).tick())
        self.assertEqual(self.rows("deployments")[0]["state"], "cancelled")
        self.assertIsNone(driver.current)

    def test_archive_export_attributes_cannot_change_checked_code(self):
        ident = self.task()

        def custom(task, cancel):
            workspace = Path(task["body"]["workspace"])
            (workspace / ".gitattributes").write_text("dion/__main__.py export-ignore\n")
            return result()

        worker, _ = self.worker([custom])
        worker.tick()
        body = json.loads(self.rows("candidates")[0]["body"])
        with tarfile.open(body["archive"]) as tar:
            self.assertIn("dion/__main__.py", tar.getnames())

    def test_expired_callback_ack_does_not_block_outbox(self):
        with self.store.tx() as c:
            c.execute("DELETE FROM outbox")
            Store.notify(c, None, "ack", callback="expired")
            Store.notify(c, None, "result")
        self.telegram.fail = True
        self.assertTrue(deliver(self.store, self.telegram))
        self.telegram.fail = False
        self.drain()
        self.assertEqual(self.telegram.sent[-1][1]["text"], "result")

    def test_readiness_requires_exact_generation_and_worker_version(self):
        driver = ReleaseDriver(self.root / "releases", self.store, timeout=.01)
        release = {"revision": self.base}
        driver.switch(release)
        with self.store.tx() as c:
            Store.put(c, "bot_heartbeat", {"revision": self.base, "generation": "old", "at": time.time()})
            Store.put(c, "worker_heartbeat", {"revision": self.base, "generation": driver.generation, "at": time.time()})
        self.assertFalse(driver.healthy(release))
        with self.store.tx() as c:
            Store.put(c, "bot_heartbeat", {"revision": self.base, "generation": driver.generation, "at": time.time()})
        self.assertTrue(driver.healthy(release))

    def test_explicit_session_recovery_retains_history_workspace(self):
        ident = self.task()
        worker, fake = self.worker([ExecutionError("session lost"), result()])
        worker.tick()
        workspace = self.get(ident)["body"]["workspace"]
        self.update("/recover " + ident)
        self.assertNotIn("session", self.get(ident)["body"])
        worker.tick()
        self.assertEqual(self.get(ident)["body"]["workspace"], workspace)
        self.assertIn("Переписка:", fake.calls[-1]["body"]["input"])


class CodexProtocolTests(unittest.TestCase):
    def test_command_exact_resume_id_no_shell_or_last(self):
        profile = {"model": "test", "reasoning": "medium"}
        args = Codex.argv(profile, "exact-id", "/workspace/schema.json")
        self.assertEqual(args[args.index("resume") + 1], "exact-id")
        self.assertNotIn("--last", args)
        self.assertEqual(args[-1], "-")
        self.assertIn("--output-schema", args)

    def test_actual_process_jsonl_start_and_resume(self):
        class FixtureRunner(Runner):
            def __init__(self, script):
                super().__init__(isolated=False)
                self.script = script
                self.commands = []

            def run(self, args, *rest, **kwargs):
                self.commands.append(args)
                return super().run([sys.executable, str(self.script), *args[1:]], *rest, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "fixture.py"
            script.write_text('''import json,sys
prompt=sys.stdin.read()
assert prompt
if "resume" in sys.argv:
    assert sys.argv[sys.argv.index("resume")+1] == "fixture-session"
print(json.dumps({"type":"thread.started","thread_id":"fixture-session"}),flush=True)
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":json.dumps({"kind":"question","message":"Как назвать?","checks":[],"artifacts":[]})}}),flush=True)
print(json.dumps({"type":"turn.completed"}),flush=True)
''', encoding="utf-8")
            runner = FixtureRunner(script)
            codex = Codex(runner)
            task = {"body": {"workspace": tmp, "input": "task", "profile": {"instructions": "role", "model": "test", "reasoning": "medium"}}}
            saved = []
            self.assertEqual(codex.run(task, lambda: False, saved.append)["kind"], "question")
            task["body"]["session"] = saved[0]
            codex.run(task, lambda: False, saved.append)
            self.assertEqual(saved, ["fixture-session", "fixture-session"])
            self.assertIn("resume", runner.commands[1])

    def test_invalid_result_rejected(self):
        for value in [None, {}, result() | {"kind": []}, result() | {"kind": "shell"}, result() | {"checks": [{"name": "x", "status": "invented"}]}]:
            with self.assertRaises(ExecutionError):
                validate_result(value)

    def test_real_process_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ExecutionError):
                Runner(isolated=False, timeout=.1).run([sys.executable, "-c", "import time; time.sleep(30)"], tmp)


if __name__ == "__main__":
    unittest.main()
