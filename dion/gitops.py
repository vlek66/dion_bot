import hashlib
import os
from pathlib import Path
import re
import subprocess


SECRET = re.compile(rb'(?:\b\d{7,12}:[A-Za-z0-9_-]{30,}\b|\bsk-[A-Za-z0-9_-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"(?:access_token|refresh_token|id_token)"\s*:)')


def safe_bytes(data):
    if len(data) > 20 * 1024 * 1024 or SECRET.search(data):
        raise ValueError("Файл слишком большой или содержит секрет; отправка запрещена")
    return data


def artifact(root, name):
    root = Path(root).resolve()
    p = (root / name).resolve()
    if Path(name).is_absolute() or not p.is_relative_to(root) or not p.is_file():
        raise ValueError("Артефакт вне рабочей копии")
    if any(part in {".git", ".codex", ".ssh", "secrets", "__pycache__"} or (part.startswith(".env") and part != ".env.example")
           or part in {"auth.json", "config.local.toml"} or part.endswith((".pem", ".key", ".db")) for part in p.relative_to(root).parts):
        raise ValueError("Секретные/служебные файлы запрещены")
    return safe_bytes(p.read_bytes())


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Дион", GIT_AUTHOR_EMAIL="dion@localhost",
               GIT_COMMITTER_NAME="Дион", GIT_COMMITTER_EMAIL="dion@localhost")
    r = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "protocol.file.allow=always", *args],
                       cwd=root, env=env, capture_output=True, timeout=60)
    if r.returncode:
        raise ValueError("Git операция не выполнена: " + args[0])
    return r.stdout


class Workspace:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def prepare(self, task):
        b = task["body"]
        if b.get("workspace"):
            if not Path(b["workspace"]).is_dir():
                raise ValueError("Сохранённая копия отсутствует; новая автоматически не создаётся")
            return
        project = b["project_config"]
        base = git(project["repo"], "rev-parse", project["ref"] + "^{commit}").decode().strip()
        path = self.root / task["id"]
        git(self.root, "clone", "--no-hardlinks", "--no-checkout", project["repo"], str(path.resolve()))
        git(path, "checkout", "-b", "task/" + task["id"], base)
        # Архив должен содержать проверенные bytes, без export-ignore/export-subst.
        (path / ".git/info/attributes").write_text("* -export-ignore -export-subst\n", encoding="utf-8")
        b.update(workspace=str(path.resolve()), base=base,
                 source_dirty=bool(git(project["repo"], "status", "--porcelain")))

    def snapshot(self, task, artifacts):
        b = task["body"]
        root = Path(b["workspace"])
        # Не включаем секретные пути, ссылки и токены даже если модель их создала.
        names = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z").decode().split("\0")
        for name in filter(None, names):
            p = root / name
            if p.is_symlink():
                raise ValueError("Ссылки в кандидате запрещены")
            if p.is_file():
                artifact(root, name)
        git(root, "add", "-A")
        git(root, "commit", "--allow-empty", "-m", "Dion task " + task["id"])
        revision = git(root, "rev-parse", "HEAD").decode().strip()
        diff = safe_bytes(git(root, "diff", "--binary", b["base"], revision))
        files = git(root, "diff", "--name-only", b["base"], revision).decode().strip()
        for name in artifacts:
            artifact(root, name)
        tar = git(root, "archive", "--format=tar", revision)
        digest = hashlib.sha256(tar).hexdigest()
        return revision, diff, files, tar, digest
