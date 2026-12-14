"""Real process fixture: immutable extraction, release execution, durable crash recovery."""
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dion.execution import FileLock
from dion.store import Store
from dion.updater import ReleaseDriver, Updater


class ProcessDriver(ReleaseDriver):
    def switch(self, release):
        super().switch(release)
        if os.environ.get("DION_TEST_CRASH") == "1":
            os._exit(73)

    def healthy(self, release):
        script = self.root / release["revision"] / "dion/__main__.py"
        return subprocess.run([sys.executable, str(script)], capture_output=True, timeout=5).returncode == 0


if __name__ == "__main__":
    state, releases = sys.argv[1:]
    store = Store(Path(state) / "dion.db")
    lock = FileLock(Path(state) / "updater.lock")
    try:
        Updater(store, ProcessDriver(releases, store)).tick()
    finally:
        lock.close()
