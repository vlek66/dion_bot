import hashlib
import hmac
import json
import secrets
import time

from .config import profile
from .store import Store


class Orchestrator:
    def __init__(self, store, config):
        self.store, self.config = store, config

    def handle(self, update):
        """Вся бизнес-операция и outbox фиксируются вместе с update_id."""
        callback = update.get("callback_query")
        msg = callback.get("message", {}) if callback else update.get("message", {})
        user = (callback or msg).get("from", {}).get("id")
        chat = msg.get("chat", {})
        with self.store.tx() as c:
            if c.execute("SELECT 1 FROM updates WHERE id=?", (update["update_id"],)).fetchone():
                return
            c.execute("INSERT INTO updates VALUES (?)", (update["update_id"],))
            owner = Store.get(c, "owner")
            text = msg.get("text", "").strip()
            if chat.get("type") != "private":
                return
            if not owner:
                pair = Store.get(c, "pair")
                if not callback and text.startswith("/start ") and pair and pair["expires"] > time.time() and pair["attempts"] < 10:
                    pair["attempts"] += 1
                    Store.put(c, "pair", pair)
                    digest = hashlib.sha256(text.split(maxsplit=1)[1].encode()).hexdigest()
                    if hmac.compare_digest(digest, pair["hash"]):
                        Store.put(c, "owner", {"user": user, "chat": chat["id"]})
                        c.execute("DELETE FROM meta WHERE key='pair'")
                        Store.notify(c, None, f'Владелец привязан: user={user}, chat={chat["id"]}. /help')
                return
            if owner != {"user": user, "chat": chat.get("id")}:
                return
            try:
                if callback:
                    self.confirm(c, callback["data"])
                    Store.notify(c, None, "Запрос обработан", callback=callback["id"])
                else:
                    self.message(c, text, msg)
            except (ValueError, KeyError) as e:
                Store.notify(c, None, str(e))

    def message(self, c, text, msg):
        projects = self.config["projects"]
        selected = Store.get(c, "project", next(iter(projects)))
        if text in {"/start", "/help"}:
            Store.notify(c, None, "Дион. /projects, /project имя, /tasks, /status ID, /cancel ID, "
                         "/reply ID текст, /retry ID, /recover ID, /diff ID, /artifact ID путь, /rollback. "
                         f"Проект: {selected}. Обычное сообщение создаёт задачу.")
        elif text == "/projects":
            Store.notify(c, None, "Проекты: " + ", ".join(projects) + f". Выбран: {selected}")
        elif text.startswith("/project "):
            name = text.split(maxsplit=1)[1]
            if name not in projects:
                raise ValueError("Проект не зарегистрирован")
            Store.put(c, "project", name)
            Store.notify(c, None, f"Выбран проект: {name}")
        elif text == "/tasks":
            rows = c.execute("SELECT id,state FROM tasks ORDER BY created DESC LIMIT 30").fetchall()
            Store.notify(c, None, "\n".join(f'{r[0]}: {r[1]}' for r in rows) or "Очередь пуста")
            blocked = Store.get(c, "queue_blocked")
            if blocked:
                Store.notify(c, None, f'Очередь приостановлена задачей {blocked["task"]}: {blocked["reason"]}')
        elif text.startswith("/new "):
            self.create(c, selected, text.split(maxsplit=1)[1])
        elif text.startswith("/status "):
            t = Store.task(c, text.split()[1])
            b = t["body"]
            Store.notify(c, t["id"], f'{t["id"]}: {t["state"]}, проект {b["project"]}, '
                         f'сессия {b.get("session", "ещё не создана")}, профиль {b["profile"]["version"][:12]}\n'
                         + b.get("report", ""))
        elif text.startswith("/cancel "):
            t = Store.task(c, text.split()[1])
            if c.execute("SELECT 1 FROM deployments d JOIN candidates k ON d.id=k.id WHERE k.task=? AND d.state='applying'", (t["id"],)).fetchone():
                raise ValueError("Обновление уже выполняется; после его окончания доступен /rollback")
            c.execute("UPDATE deployments SET state='cancelled' WHERE state='pending' AND id IN (SELECT id FROM candidates WHERE task=?)", (t["id"],))
            c.execute("UPDATE tasks SET cancel=1,state=CASE WHEN state='running' THEN state ELSE 'cancelled' END WHERE id=?", (t["id"],))
            c.execute("UPDATE candidates SET valid=0 WHERE task=?", (t["id"],))
            Store.event(c, t["id"], "cancel_requested", {})
            if Store.get(c, "queue_blocked", {}).get("task") == t["id"]:
                c.execute("DELETE FROM meta WHERE key='queue_blocked'")
            Store.notify(c, t["id"], f'{t["id"]}: отмена запрошена')
        elif text.startswith("/retry "):
            self.resume(c, text.split()[1], "Продолжи после остановки. Проверь сохранённые изменения.", retry=True)
        elif text.startswith("/recover "):
            ident = text.split()[1]
            t = Store.task(c, ident)
            if t["state"] != "error" or t["cancel"]:
                raise ValueError("Восстановление в новой сессии доступно только после ошибки")
            previous = t["body"].pop("session", None)
            Store.event(c, ident, "explicit_session_recovery", {"previous_session": previous})
            Store.save(c, t)
            self.resume(c, ident, "Новая сессия по явному запросу владельца. Сохранена рабочая копия. Переписка:\n"
                        + "\n".join(t["body"]["history"]), retry=True)
        elif text.startswith("/reply "):
            _, ident, answer = text.split(maxsplit=2)
            self.resume(c, ident, answer)
        elif text.startswith("/diff ") or text.startswith("/artifact "):
            parts = text.split(maxsplit=2)
            t = Store.task(c, parts[1])
            if parts[0] == "/diff":
                if not t["body"].get("diff"):
                    raise ValueError("Diff пока отсутствует")
                Store.notify(c, t["id"], "Diff", file=t["body"]["diff"], trusted=True)
            else:
                if len(parts) != 3:
                    raise ValueError("Используйте /artifact ID относительный_путь")
                path = parts[2]
                if path not in t["body"].get("artifacts", []):
                    raise ValueError("Артефакт не зарегистрирован")
                Store.notify(c, t["id"], "Артефакт", file=path, workspace=t["body"]["workspace"])
        elif text == "/rollback":
            previous = Store.get(c, "previous")
            current = Store.get(c, "current")
            if not previous or not current:
                raise ValueError("Предыдущего рабочего релиза нет")
            ident = secrets.token_hex(12)
            body = {**previous, "expected": current["revision"], "expires": time.time() + 600, "rollback": True}
            c.execute("INSERT INTO candidates VALUES (?,?,?,1)", (ident, None, json.dumps(body)))
            Store.notify(c, None, f'Подтвердите откат {current["revision"]} → {previous["revision"]}', candidate=ident)
        elif text.startswith("/"):
            raise ValueError("Неизвестная команда. /help")
        elif text:
            reply = msg.get("reply_to_message", {}).get("message_id")
            mapping = c.execute("SELECT task FROM messages WHERE id=?", (reply,)).fetchone()
            if mapping and mapping[0]:
                self.resume(c, mapping[0], text)
                return
            waiting = c.execute("SELECT id FROM tasks WHERE state='question'").fetchall()
            if waiting:
                Store.notify(c, None, "Укажите /reply ID текст или ответьте на карточку. Ожидают: " + ", ".join(r[0] for r in waiting)
                             + ". Новая задача: /new текст")
                return
            self.create(c, selected, text)

    def create(self, c, selected, text):
        ident = secrets.token_hex(4)
        project = dict(self.config["projects"][selected])
        current = Store.get(c, "current")
        if selected == self.config["bot_project"] and current:
            project["repo"] = current.get("repo", project["repo"])
            project["ref"] = current["revision"]
        from .gitops import git
        project["ref"] = git(project["repo"], "rev-parse", project["ref"] + "^{commit}").decode().strip()
        body = {"project": selected, "project_config": project,
                "profile": profile(self.config["profile_root"]), "history": [text], "input": text}
        c.execute("INSERT INTO tasks VALUES (?, 'queued', ?, 0, ?)", (ident, json.dumps(body), time.time()))
        Store.event(c, ident, "created", body)
        Store.notify(c, ident, f"Задача {ident} в очереди. Проект: {selected}")

    def resume(self, c, ident, text, retry=False):
        t = Store.task(c, ident)
        if t["state"] not in ({"error", "admin"} if retry else {"question", "ready", "error"}):
            raise ValueError("Задача сейчас не допускает продолжение")
        if t["cancel"]:
            raise ValueError("Отменённую задачу продолжить нельзя")
        if c.execute("SELECT 1 FROM deployments d JOIN candidates k ON d.id=k.id WHERE k.task=? AND d.state IN ('pending','applying')", (ident,)).fetchone():
            raise ValueError("Дождитесь окончания обновления")
        c.execute("UPDATE candidates SET valid=0 WHERE task=?", (ident,))
        t["body"]["history"].append(text)
        t["body"]["input"] = text
        Store.save(c, t, "queued")
        if Store.get(c, "queue_blocked", {}).get("task") == ident:
            c.execute("DELETE FROM meta WHERE key='queue_blocked'")
        Store.event(c, ident, "answer", text)
        Store.notify(c, ident, f"{ident}: продолжение в очереди")

    def confirm(self, c, ident):
        existing = c.execute("SELECT state FROM deployments WHERE id=?", (ident,)).fetchone()
        if existing:
            Store.notify(c, None, f"Обновление {ident}: {existing[0]}")
            return
        if Store.get(c, "updates_blocked"):
            raise ValueError("Обновления заблокированы после неудачного отката. Требуется локальная диагностика NAS")
        row = c.execute("SELECT * FROM candidates WHERE id=?", (ident,)).fetchone()
        if not row:
            raise ValueError("Кандидат не найден")
        b = json.loads(row["body"])
        current = Store.get(c, "current", {}).get("revision")
        if not row["valid"] or b["expires"] < time.time() or b["expected"] != current:
            raise ValueError("Карточка устарела. Нужен новый кандидат")
        if row["task"]:
            t = Store.task(c, row["task"])
            if t["state"] != "ready" or t["cancel"] or t["body"]["project"] != self.config["bot_project"]:
                raise ValueError("Обновление этой задачи запрещено")
        if c.execute("SELECT 1 FROM deployments WHERE state IN ('pending','applying')").fetchone():
            raise ValueError("Другое обновление уже выполняется")
        c.execute("INSERT INTO deployments VALUES (?, 'pending', ?)", (ident, json.dumps(b)))
        c.execute("UPDATE candidates SET valid=0 WHERE id=?", (ident,))
        Store.event(c, row["task"], "confirmed", {"candidate": ident, "revision": b["revision"]})
        Store.notify(c, row["task"], f'Обновление {b["revision"]}: подтверждено')
