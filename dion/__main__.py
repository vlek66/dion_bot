import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

from .config import load
from .execution import Codex, FileLock, Runner
from .gitops import git
from .orchestrator import Orchestrator
from .store import Store
from .telegram import Telegram, deliver
from .updater import ReleaseDriver, Updater
from .worker import Worker


def launch(config):
    """Immutable container entrypoint; only bot child is replaced by releases."""
    child, generation = None, None
    try:
        while True:
            desired = Path(config["releases"]) / "desired.json"
            if desired.exists():
                state = json.loads(desired.read_text(encoding="utf-8"))
                if generation != state["generation"] or child is None or child.poll() is not None:
                    if child and child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait()
                    root = Path(config["releases"]) / state["revision"]
                    env = os.environ | {"PYTHONPATH": str(root), "DION_REVISION": state["revision"],
                                        "DION_GENERATION": str(state["generation"]), "DION_PROFILE_ROOT": str(root)}
                    child = subprocess.Popen([sys.executable, "-m", "dion", os.environ.get("DION_SERVICE", "bot")], cwd=root, env=env)
                    generation = state["generation"]
            time.sleep(1)
    finally:
        if child and child.poll() is None:
            child.terminate()
            child.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["bot", "worker", "updater", "launcher", "pair", "bootstrap", "backup", "probe"])
    parser.add_argument("--config")
    parser.add_argument("--output")
    args = parser.parse_args()
    config = load(args.config)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if os.environ.get("DION_PROFILE_ROOT"):
        config["profile_root"] = os.environ["DION_PROFILE_ROOT"]
    Path(config["data"]).mkdir(parents=True, exist_ok=True)
    store = Store(Path(config["data"]) / "dion.db")
    if args.command == "pair":
        print("Локальный код на 5 минут (не публикуйте): /start " + store.pairing_code())
        return
    if args.command == "backup":
        if not args.output:
            parser.error("--output обязателен")
        with sqlite3.connect(store.path) as source, sqlite3.connect(args.output) as dest:
            source.backup(dest)
        print("Резервная копия SQLite создана")
        return
    if args.command == "bootstrap":
        lock = FileLock(Path(config["data"]) / "updater.lock")
        repo = config["projects"][config["bot_project"]]["repo"]
        revision = git(repo, "rev-parse", "HEAD").decode().strip()
        raw = git(repo, "archive", "--format=tar", revision)
        directory = Path(config["data"]) / "artifacts"
        directory.mkdir(exist_ok=True)
        path = directory / (revision + ".tar")
        path.write_bytes(raw)
        release = {"revision": revision, "archive": str(path), "sha256": hashlib.sha256(raw).hexdigest(), "repo": repo}
        with store.tx() as c:
            if Store.get(c, "current"):
                raise ValueError("Начальный релиз уже установлен")
        driver = ReleaseDriver(config["releases"], store)
        driver.install(release)
        driver.switch(release)
        with store.tx() as c:
            Store.put(c, "current", release)
        lock.close()
        print("Начальный релиз установлен: " + revision)
        return
    if args.command == "launcher":
        launch(config)
        return
    if args.command == "probe":
        runner = Runner()
        probe = Path(config["work"]) / ".probe"
        probe.mkdir(parents=True, exist_ok=True)
        # Проверяет настоящую изоляцию и CLI без обращения к аккаунту.
        code, output = runner.run(["codex", "--version"], probe, auth=True)
        if code:
            raise RuntimeError("Sandbox/CLI не готов; не отключайте изоляцию, проверьте user namespaces NAS")
        print(output.strip())
        return
    lock = FileLock(Path(config["data"]) / (args.command + ".lock"))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        if args.command == "bot":
            telegram = Telegram()
            app = Orchestrator(store, config)
            while True:
                try:
                    with store.tx() as c:
                        offset = Store.get(c, "offset", 0)
                    for update in telegram.updates(offset):
                        # /new явно создаёт задачу даже при наличии ожидающего вопроса.
                        app.handle(update)
                        with store.tx() as c:
                            Store.put(c, "offset", update["update_id"] + 1)
                    with store.tx() as c:
                        Store.put(c, "bot_heartbeat", {"at": time.time(), "revision": os.environ.get("DION_REVISION", "development"),
                                                       "generation": os.environ.get("DION_GENERATION")})
                    while deliver(store, telegram):
                        pass
                except RuntimeError:
                    print("Telegram временно недоступен; outbox сохранён", flush=True)
                    time.sleep(3)
        elif args.command == "worker":
            store.recover()
            runner = Runner(timeout=config.get("task_timeout", 1800))
            probe = Path(config["work"]) / ".probe"
            probe.mkdir(parents=True, exist_ok=True)
            code, _ = runner.run(["python3", "-c", "from pathlib import Path; assert not Path('/state').exists(); assert not Path('/releases').exists()"], probe)
            if code:
                raise RuntimeError("Изоляция worker недоступна; автоматический обход запрещён")
            code, _ = runner.run(["codex", "--version"], probe, auth=True)
            if code:
                raise RuntimeError("Codex CLI недоступен в sandbox")
            worker = Worker(store, config, Codex(runner), runner)
            while True:
                if not worker.tick():
                    time.sleep(.5)
        else:
            updater = Updater(store, ReleaseDriver(config["releases"], store))
            while True:
                if not updater.tick():
                    time.sleep(.5)
    finally:
        lock.close()


if __name__ == "__main__":
    main()
