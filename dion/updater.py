"""Independent release service. No shell, sudo, Docker socket or Telegram token."""
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import time

from .store import Store


def extract_release(archive, target, digest):
    raw = Path(archive).read_bytes()
    if len(raw) > 128 * 1024 * 1024:
        raise ValueError("Архив релиза слишком большой")
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Контрольная сумма кандидата не совпадает")
    target = Path(target)
    temporary = target.with_name(target.name + ".partial")
    if temporary.exists():
        shutil.rmtree(temporary)
    temporary.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            for item in tar.getmembers():
                path = (temporary / item.name).resolve()
                if not path.is_relative_to(temporary.resolve()) or not (item.isfile() or item.isdir()):
                    raise ValueError("Недопустимый путь/ссылка в релизе")
                if item.size > 20 * 1024 * 1024:
                    raise ValueError("Слишком большой файл релиза")
            for item in tar.getmembers():
                path = temporary / item.name
                if item.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(item) as source:
                        path.write_bytes(source.read())
                    path.chmod(0o755 if item.mode & 0o111 else 0o644)
        if not (temporary / "dion/__main__.py").is_file():
            raise ValueError("В кандидате нет приложения")
        # Повтор после сбоя не заменяет уже готовую неизменяемую директорию.
        if target.exists():
            shutil.rmtree(temporary)
        else:
            temporary.rename(target)
    except BaseException:
        if temporary.exists():
            shutil.rmtree(temporary)
        raise


class ReleaseDriver:
    def __init__(self, root, store, timeout=90):
        self.root, self.store, self.timeout = Path(root), store, timeout
        self.root.mkdir(parents=True, exist_ok=True)

    def install(self, release):
        revision = release["revision"]
        if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
            raise ValueError("Недопустимая Git ревизия")
        target = self.root / revision
        extract_release(release["archive"], target, release["sha256"])

    def switch(self, release):
        temporary = self.root / "desired.tmp"
        self.generation = str(time.time_ns())
        temporary.write_text(json.dumps({"revision": release["revision"], "generation": self.generation}), encoding="utf-8")
        temporary.replace(self.root / "desired.json")

    def healthy(self, release):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            with self.store.tx() as c:
                health = Store.get(c, "bot_heartbeat", {})
                worker = Store.get(c, "worker_heartbeat", {})
            if (health.get("revision") == release["revision"] and health.get("generation") == self.generation
                    and time.time() - health.get("at", 0) < 30 and time.time() - worker.get("at", 0) < 30
                    and worker.get("revision") == release["revision"] and worker.get("generation") == self.generation):
                return True
            time.sleep(1)
        return False


class Updater:
    def __init__(self, store, driver):
        self.store, self.driver = store, driver

    def tick(self):
        with self.store.tx() as c:
            row = c.execute("SELECT * FROM deployments WHERE state IN ('applying','pending') ORDER BY CASE state WHEN 'applying' THEN 0 ELSE 1 END LIMIT 1").fetchone()
            if not row:
                return False
            body = json.loads(row["body"])
            recovery = row["state"] == "applying"
            current = Store.get(c, "current")
            if not recovery:
                if body["expected"] != (current or {}).get("revision"):
                    c.execute("UPDATE deployments SET state='stale' WHERE id=?", (row["id"],))
                    Store.notify(c, None, "Обновление устарело: текущая версия изменилась")
                    return True
                body["previous"] = current
                c.execute("UPDATE deployments SET state='applying',body=? WHERE id=?", (json.dumps(body), row["id"]))
                Store.event(c, None, "deploy_start", {"id": row["id"], "revision": body["revision"]})
        # Journal is durable BEFORE switch. Crash recovery always restores previous known-good.
        status = "failed"
        try:
            if not recovery:
                self.driver.install(body)
                self.driver.switch(body)
                if self.driver.healthy(body):
                    status = "installed"
            if status != "installed":
                previous = body.get("previous")
                if previous:
                    self.driver.install(previous)
                    self.driver.switch(previous)
                    status = "rolled_back" if self.driver.healthy(previous) else "rollback_failed"
                else:
                    status = "rollback_failed"
        except Exception:
            # Installation failure must also attempt rollback; never expose raw logs/secrets.
            previous = body.get("previous")
            try:
                if previous:
                    self.driver.install(previous)
                    self.driver.switch(previous)
                    status = "rolled_back" if self.driver.healthy(previous) else "rollback_failed"
                else:
                    status = "rollback_failed"
            except Exception:
                status = "rollback_failed"
        with self.store.tx() as c:
            if status == "installed":
                Store.put(c, "previous", body.get("previous"))
                Store.put(c, "current", {k: body[k] for k in ("revision", "archive", "sha256", "repo") if k in body})
            c.execute("UPDATE deployments SET state=? WHERE id=?", (status, row["id"]))
            Store.event(c, None, "deploy_end", {"id": row["id"], "status": status})
            Store.notify(c, None, f'Обновление {body["revision"]}: {status}. '
                         + (f'Рабочая версия: {(body.get("previous") or {}).get("revision")}' if status != "installed" else "Готовность подтверждена"))
            if status == "rollback_failed":
                Store.put(c, "updates_blocked", True)
        return True
