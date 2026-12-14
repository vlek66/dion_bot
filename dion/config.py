import hashlib
import json
import os
from pathlib import Path
import tomllib


def load(path=None):
    path = path or os.environ.get("DION_CONFIG", "/config/config.toml")
    with open(path, "rb") as f:
        return tomllib.load(f)


def profile(root):
    root = Path(root)
    # JSON — подмножество YAML 1.2: профиль не требует небезопасного YAML loader.
    raw = (root / "agents/developer/profile.yaml").read_text(encoding="utf-8-sig")
    p = json.loads(raw)
    if not isinstance(p, dict) or not all(isinstance(p.get(k), str) and p[k] for k in
            ("role", "model", "reasoning", "mode", "prompt", "execution_policy")):
        raise ValueError("Невалидный профиль разработчика")
    if p["reasoning"] not in {"low", "medium", "high", "xhigh"} or p["mode"] != "standard":
        raise ValueError("Режим/параметры профиля не поддерживаются в P0")
    if p["role"] != "developer" or p["execution_policy"] != "isolated-workspace":
        raise ValueError("Неизвестная роль или политика исполнения")
    prompt = (root / p["prompt"]).resolve()
    if not prompt.is_relative_to(root.resolve()):
        raise ValueError("Промпт вне каталога профиля")
    p["instructions"] = prompt.read_text(encoding="utf-8")
    p["version"] = hashlib.sha256((raw + p["instructions"]).encode()).hexdigest()
    return p
