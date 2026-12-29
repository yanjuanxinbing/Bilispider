import json
import os
from datetime import datetime, timezone

from downloader import sanitize_filename

from ..config import home
from ..errors import CliError, EXIT_USAGE

# 音质定义（按从低到高排列）
QUALITY_SPECS = {
    "standard": {"level": "standard", "code": 128000, "name": "标准 128k"},
    "higher": {"level": "higher", "code": 192000, "name": "较高 192k"},
    "exhigh": {"level": "exhigh", "code": 320000, "name": "极高 320k"},
    "lossless": {"level": "lossless", "code": 999000, "name": "无损 FLAC"},
}

BEST_QUALITY = {"key": "best", "level": "lossless", "code": None, "name": "最高可用"}

QUALITY_ALIASES = {
    "": "best",
    "best": "best",
    "max": "best",
    "128": "standard",
    "128k": "standard",
    "standard": "standard",
    "标准": "standard",
    "mp3": "standard",
    "192": "higher",
    "192k": "higher",
    "higher": "higher",
    "较高": "higher",
    "320": "exhigh",
    "320k": "exhigh",
    "exhigh": "exhigh",
    "极高": "exhigh",
    "hq": "exhigh",
    "flac": "lossless",
    "lossless": "lossless",
    "sq": "lossless",
    "无损": "lossless",
}

QUALITY_HELP = "best 或 128/192/320/flac（standard/higher/exhigh/lossless）"


def parse_quality(spec):
    text = "best" if spec is None else str(spec).strip().lower().replace(" ", "")
    key = QUALITY_ALIASES.get(text)
    if key is None:
        raise CliError(
            "INVALID_QUALITY", f"未知音质: {spec}", EXIT_USAGE,
            hint=f"可用: {QUALITY_HELP}",
        )
    if key == "best":
        return dict(BEST_QUALITY)
    quality = dict(QUALITY_SPECS[key])
    quality["key"] = key
    return quality


def quality_name_by_level(level):
    for spec in QUALITY_SPECS.values():
        if spec["level"] == level:
            return spec["name"]
    return str(level) if level else "未知"


def build_track_filename(info, ext):
    title = info.get("title") or "music"
    artists = info.get("artist_names") or ""
    base = f"{artists} - {title}" if artists else title
    return sanitize_filename(base) + ext


def quality_hint(quality):
    return f"可用: {QUALITY_HELP}"


# ---------- 按音源隔离的 Cookie 存储 ----------

def music_home():
    return home() / "music"


def cookie_store_path(source):
    env_file = os.environ.get(f"{source.upper()}_COOKIE_FILE")
    if env_file:
        return os.path.abspath(os.path.expanduser(env_file))
    return str(music_home() / f"{source}_cookies.json")


def parse_cookie_header(raw):
    cookies = {}
    for part in raw.split(";"):
        if "=" in part:
            name, value = part.split("=", 1)
            name = name.strip()
            if name:
                cookies[name] = value.strip()
    return cookies


def load_source_cookies(source):
    raw = os.environ.get(f"{source.upper()}_COOKIE")
    if raw:
        return parse_cookie_header(raw)
    path = cookie_store_path(source)
    if not os.path.exists(path):
        return {}
    try:
        data = json.loads(open(path, encoding="utf-8").read())
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(data, dict) and isinstance(data.get("cookies"), dict):
        return {str(k): str(v) for k, v in data["cookies"].items() if v}
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items() if isinstance(v, (str, int))}
    return {}


def save_source_cookies(source, cookies, user=None):
    path = cookie_store_path(source)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "cookies": cookies,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "user": user or {},
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def clear_source_cookies(source):
    path = cookie_store_path(source)
    if os.path.exists(path):
        os.remove(path)
        return path, True
    return path, False


class MusicProvider:
    """音乐源接口。CLI 命令只依赖这些方法，新增音源时实现同一接口即可。"""

    name = ""
    display_name = ""

    def make_session(self, cookies=None):
        raise NotImplementedError

    def make_download_session(self):
        raise NotImplementedError

    def parse_input(self, raw):
        raise NotImplementedError

    async def search(self, session, keyword, page=1, limit=20):
        raise NotImplementedError

    async def song_info(self, session, song_id):
        raise NotImplementedError

    async def resolve_download(self, session, song_id, quality, logged_in=False):
        raise NotImplementedError

    async def qr_generate(self, session):
        raise NotImplementedError

    async def qr_poll(self, session, key):
        raise NotImplementedError

    async def fetch_account(self, session):
        raise NotImplementedError
