import json
import os
import sys
from pathlib import Path

DEFAULT_CONFIG = {
    "download_dir": str(Path.home() / "Downloads"),
    "quality": "best",
    "ffmpeg": None,
    "music_source": "netease",
    "music_quality": "best",
    "pixiv_quality": "original",
    "pixiv_ugoira_format": "gif",
}


def home():
    """返回配置目录路径（不创建目录，只读操作不应产生副作用）。"""
    env = os.environ.get("BILI_CLI_HOME")
    if env:
        return Path(env).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")) / "bili-cli"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "bili-cli"
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "bili-cli"


def ensure_home():
    path = home()
    path.mkdir(parents=True, exist_ok=True)
    return path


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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path
