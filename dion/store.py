from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import time


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        with self.tx() as c:
            c.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS updates(id INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS tasks(
                  id TEXT PRIMARY KEY, state TEXT NOT NULL, body TEXT NOT NULL,
                  cancel INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS one_running ON tasks(state) WHERE state='running';
                CREATE TABLE IF NOT EXISTS events(
                  id INTEGER PRIMARY KEY, task TEXT, at REAL, kind TEXT, body TEXT);
                CREATE TABLE IF NOT EXISTS outbox(
                  id INTEGER PRIMARY KEY, task TEXT, body TEXT, sent INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, task TEXT);
                CREATE TABLE IF NOT EXISTS candidates(
                  id TEXT PRIMARY KEY, task TEXT, body TEXT, valid INTEGER DEFAULT 1);
                CREATE TABLE IF NOT EXISTS deployments(
                  id TEXT PRIMARY KEY, state TEXT, body TEXT);
            ''')

    @contextmanager
    def tx(self):
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def get(c, key, default=None):
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def put(c, key, value):
        c.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))

    @staticmethod
    def task(c, ident):
        row = c.execute("SELECT * FROM tasks WHERE id=?", (ident,)).fetchone()
        if not row:
            raise ValueError("Задача не найдена")
        return dict(row) | {"body": json.loads(row["body"])}

    @staticmethod
    def save(c, task, state=None):
        c.execute("UPDATE tasks SET state=?,body=? WHERE id=?",
                  (state or task["state"], json.dumps(task["body"]), task["id"]))

    @staticmethod
    def event(c, task, kind, body):
        c.execute("INSERT INTO events(task,at,kind,body) VALUES (?,?,?,?)",
                  (task, time.time(), kind, json.dumps(body)))

    @staticmethod
    def notify(c, task, text, **extra):
        c.execute("INSERT INTO outbox(task,body) VALUES (?,?)",
                  (task, json.dumps({"text": text, **extra})))

    def pairing_code(self, ttl=300):
        code = secrets.token_urlsafe(18)
        with self.tx() as c:
            if self.get(c, "owner"):
                raise ValueError("Владелец уже привязан")
            self.put(c, "pair", {"hash": hashlib.sha256(code.encode()).hexdigest(),
                                 "expires": time.time() + ttl, "attempts": 0})
        return code

    def claim(self):
        with self.tx() as c:
            if self.get(c, "queue_blocked"):
                return None
            if c.execute("SELECT 1 FROM tasks WHERE state='running'").fetchone():
                return None
            row = c.execute("SELECT id FROM tasks WHERE state='queued' AND cancel=0 ORDER BY created LIMIT 1").fetchone()
            if not row:
                return None
            t = self.task(c, row[0])
            t["body"]["attempt"] = t["body"].get("attempt", 0) + 1
            self.save(c, t, "running")
            self.event(c, t["id"], "attempt", t["body"]["attempt"])
            return self.task(c, t["id"])

    def recover(self):
        # Вызывается только после получения эксклюзивной блокировки worker.lock.
        with self.tx() as c:
            for row in c.execute("SELECT id FROM tasks WHERE state='running'").fetchall():
                t = self.task(c, row[0])
                state = "cancelled" if t["cancel"] else "error"
                self.save(c, t, state)
                self.notify(c, t["id"], f'{t["id"]}: исполнитель прерван. Копия сохранена; /retry {t["id"]}')
