import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from downloader import NAV_URL, BiliApiError, create_session, read_json

from .config import cookies_path, home
from .errors import CliError, EXIT_AUTH

QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"

POLL_OK = 0
POLL_NOT_SCANNED = 86101
POLL_SCANNED = 86090
POLL_EXPIRED = 86038


def _parse_cookie_header(raw):
    cookies = {}
    for part in raw.split(";"):
        if "=" in part:
            name, value = part.split("=", 1)
            name = name.strip()
            if name:
                cookies[name] = value.strip()
    return cookies


def cookie_file_path(explicit=None):
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    env_file = os.environ.get("BILI_COOKIE_FILE")
    if env_file:
        return os.path.abspath(os.path.expanduser(env_file))
    return str(cookies_path())


def load_cookies(explicit=None):
    raw = os.environ.get("BILI_COOKIE")
    if raw:
        return _parse_cookie_header(raw)

    path = cookie_file_path(explicit)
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


def save_cookies(cookies, user=None, explicit=None):
    path = cookie_file_path(explicit)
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


def clear_cookies(explicit=None):
    path = cookie_file_path(explicit)
    if os.path.exists(path):
        os.remove(path)
        return path, True
    return path, False


async def qr_generate(session):
    async with session.get(QR_GENERATE_URL) as res:
        data = await read_json(res, "登录")
    if data.get("code") != 0:
        raise CliError("AUTH_ERROR", f"获取登录二维码失败: {data.get('message')}", EXIT_AUTH)
    payload = data.get("data") or {}
    return payload["url"], payload["qrcode_key"]


def _extract_cookies(res):
    cookies = {}
    for name, morsel in res.cookies.items():
        cookies[name] = morsel.value
    for header in res.headers.getall("Set-Cookie", []):
        first = header.split(";", 1)[0]
        if "=" in first:
            name, value = first.split("=", 1)
            if name.strip() and name.strip() not in cookies:
                cookies[name.strip()] = value.strip()
    return cookies


async def qr_poll(session, qrcode_key):
    """返回 (state, cookies, data)，state ∈ ok/scanned/waiting/expired。"""
    async with session.get(QR_POLL_URL, params={"qrcode_key": qrcode_key}) as res:
        data = await read_json(res, "登录")
        cookies = _extract_cookies(res)
    payload = data.get("data") or {}
    code = payload.get("code")
    if code == POLL_OK:
        return "ok", cookies, payload
    if code == POLL_SCANNED:
        return "scanned", {}, payload
    if code == POLL_EXPIRED:
        return "expired", {}, payload
    if code == POLL_NOT_SCANNED:
        return "waiting", {}, payload
    if data.get("code") not in (0, None):
        raise CliError("AUTH_ERROR", f"登录状态查询失败: {data.get('message')}", EXIT_AUTH)
    return "waiting", {}, payload


async def fetch_nav(session):
    async with session.get(NAV_URL) as res:
        data = await read_json(res, "nav")
    return (data or {}).get("data") or {}


async def get_nav_with_cookies(cookies):
    async with create_session(cookies) as session:
        return await fetch_nav(session)


async def require_login(cookies):
    if not cookies:
        raise CliError(
            "AUTH_REQUIRED", "尚未登录",
            EXIT_AUTH, hint="运行 `python -m cli auth login` 扫码登录",
        )
    nav = await get_nav_with_cookies(cookies)
    if not nav.get("isLogin"):
        raise CliError(
            "AUTH_REQUIRED", "登录状态已失效",
            EXIT_AUTH, hint="运行 `python -m cli auth login` 重新扫码登录",
        )
    return nav


def qr_ascii(text):
    import qrcode

    qr = qrcode.QRCode(border=1)
    qr.add_data(text)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    return "\n".join("".join("██" if cell else "  " for cell in row) for row in matrix)


def render_qr_file(text, qr_file=None, png_file=None):
    """保存 ASCII 二维码和 PNG 二维码，返回 (ascii_path, ascii_art, png_path 或 None)。"""
    ascii_art = qr_ascii(text)
    ascii_path = Path(qr_file) if qr_file else (home() / "login_qr.txt")
    ascii_path.parent.mkdir(parents=True, exist_ok=True)
    text_ascii = ascii_art.replace("██", "##").replace("  ", "  ")
    ascii_path.write_text(text_ascii, encoding="utf-8")

    png_out = None
    try:
        import qrcode
        png_path = Path(png_file) if png_file else (ascii_path.parent / "login_qr.png")
        png_path.parent.mkdir(parents=True, exist_ok=True)
        qrcode.make(text).save(str(png_path))
        png_out = str(png_path)
    except Exception:  # noqa: BLE001
        png_out = None
    return ascii_path, ascii_art, png_out


async def wait_login(session, qrcode_key, timeout=180, on_event=None, interval=2):
    deadline = time.monotonic() + timeout
    last_state = None
    while time.monotonic() < deadline:
        state, cookies, payload = await qr_poll(session, qrcode_key)
        if state == "expired":
            raise CliError(
                "QR_EXPIRED", "二维码已过期", EXIT_AUTH,
                hint="重新运行 `python -m cli auth login`",
            )
        if state == "scanned" and last_state != "scanned":
            last_state = "scanned"
            if on_event:
                on_event("scanned", {})
        elif state == "ok":
            if not cookies:
                raise CliError("AUTH_ERROR", "登录成功但未获取到 Cookie", EXIT_AUTH)
            return cookies
        await _sleep(interval)
    raise CliError(
        "QR_TIMEOUT", f"等待扫码超时（{timeout}s）", EXIT_AUTH,
        hint="重新运行 `python -m cli auth login`",
    )


async def _sleep(seconds):
    import asyncio
    await asyncio.sleep(seconds)


def format_http_error(exc):
    return f"{exc.__class__.__name__}: {exc}"


def is_network_error(exc):
    return isinstance(exc, (aiohttp.ClientError, TimeoutError, OSError))
