"""Local operator only. Updater must be stopped; bot/worker launchers stay running."""
import json
from pathlib import Path
import sys

sys.path.insert(0, "/app")
from dion.config import load
from dion.execution import FileLock
from dion.store import Store
from dion.updater import ReleaseDriver


def main():
    config = load()
    store = Store(Path(config["data"]) / "dion.db")
    lock = FileLock(Path(config["data"]) / "updater.lock")
    try:
        with store.tx() as c:
            row = c.execute("SELECT body FROM deployments WHERE state IN ('applying','rollback_failed') ORDER BY rowid DESC LIMIT 1").fetchone()
            previous = json.loads(row[0]).get("previous") if row else Store.get(c, "previous")
            if not previous:
                raise ValueError("В журнале нет предыдущего рабочего релиза")
        driver = ReleaseDriver(config["releases"], store)
        driver.install(previous)
        driver.switch(previous)
        if not driver.healthy(previous):
            raise RuntimeError("Готовность не подтверждена; журнал и блокировка сохранены")
        with store.tx() as c:
            Store.put(c, "current", previous)
            Store.put(c, "updates_blocked", False)
            c.execute("UPDATE deployments SET state='recovered_locally' WHERE state IN ('pending','applying','rollback_failed')")
            Store.event(c, None, "local_recovery", {"revision": previous["revision"]})
            Store.notify(c, None, "Локально восстановлен и проверен релиз " + previous["revision"])
        print("Восстановлен " + previous["revision"])
    finally:
        lock.close()


if __name__ == "__main__":
    main()
