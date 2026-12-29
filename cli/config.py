import json
import os
import sys
from pathlib import Path

DEFAULT_CONFIG = {
    "download_dir": str(Path.home() / "Downloads"),
    "quality": "best",
    "ffmpeg": None,
}


def home():
    env = os.environ.get("BILI_CLI_HOME")
    if env:
        base = Path(env).expanduser()
    elif os.name == "nt":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")) / "bili-cli"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "bili-cli"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "bili-cli"
    base.mkdir(parents=True, exist_ok=True)
    return base


def config_path():
    return home() / "config.json"


def cookies_path():
    return home() / "cookies.json"


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    path = config_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def save_config(cfg):
    path = config_path()
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path
