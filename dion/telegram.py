import json
import os
from pathlib import Path
import re
import secrets
import urllib.request

from .gitops import artifact, safe_bytes
from .store import Store


class Telegram:
    def __init__(self, token=None):
        self.token = token or os.environ.get("TELEGRAM_TOKEN", "")
        if not self.token:
            raise ValueError("TELEGRAM_TOKEN не настроен локально")

    def call(self, method, data, file=None):
        headers = {}
        if file:
            boundary = secrets.token_hex(16)
            chunks = []
            for key, value in data.items():
                chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
            name, content = file
            name = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:100] or "artifact.bin"
            chunks += [f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode(), content, f'\r\n--{boundary}--\r\n'.encode()]
            body = b"".join(chunks)
            headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
        else:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/{method}", body, headers)
        # Никогда не логировать URL/исключения urllib: URL содержит токен.
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                result = json.load(r)
            if not result["ok"]:
                raise RuntimeError("Telegram отказал в запросе")
            return result["result"]
        except Exception:
            raise RuntimeError("Telegram недоступен; проверьте сеть и токен локально") from None

    def updates(self, offset):
        return self.call("getUpdates", {"offset": offset, "timeout": 20, "allowed_updates": ["message", "callback_query"]})

    def send(self, chat, body):
        if body.get("callback"):
            self.call("answerCallbackQuery", {"callback_query_id": body["callback"], "text": body["text"][:180]})
            return None
        text = safe_bytes(body["text"].encode()).decode()
        if body.get("file"):
            if body.get("trusted"):
                content = safe_bytes(Path(body["file"]).read_bytes())
            else:
                content = artifact(body["workspace"], body["file"])
            return self.call("sendDocument", {"chat_id": chat, "caption": text[:1000]},
                             file=("changes.diff" if body.get("trusted") else Path(body["file"]).name, content))["message_id"]
        data = {"chat_id": chat, "text": text[:4000]}
        if body.get("candidate"):
            data["reply_markup"] = {"inline_keyboard": [[{"text": "Подтвердить версию", "callback_data": body["candidate"]}]]}
        return self.call("sendMessage", data)["message_id"]


def deliver(store, telegram):
    with store.tx() as c:
        owner = Store.get(c, "owner")
        row = c.execute("SELECT * FROM outbox WHERE sent=0 ORDER BY id LIMIT 1").fetchone()
    if not owner or not row:
        return False
    body = json.loads(row["body"])
    try:
        message_id = telegram.send(owner["chat"], body)
    except (ValueError, OSError):
        # Путь/секрет блокируется до отправки, уведомление не застревает навсегда.
        message_id = telegram.send(owner["chat"], {"text": "Отправка результата заблокирована: секретный или недопустимый файл/текст. Проверьте задачу локально."})
    except RuntimeError:
        if not body.get("callback"):
            raise
        # Telegram query ID истекает: нельзя блокировать им доставку результатов.
        message_id = None
    with store.tx() as c:
        c.execute("UPDATE outbox SET sent=1 WHERE id=?", (row["id"],))
        if message_id:
            c.execute("INSERT OR REPLACE INTO messages VALUES (?,?)", (message_id, row["task"]))
    return True
