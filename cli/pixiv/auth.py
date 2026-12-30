import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse
from datetime import datetime, timezone

import aiohttp

from ..config import home
from ..errors import CliError, EXIT_AUTH, EXIT_NETWORK, EXIT_USAGE

CLIENT_ID = "MOBrBDS8blbauoSck0ZfDbtuzpyT"
CLIENT_SECRET = "lsACyCD94FhDUtGTXi3QzcFE2uU1hqtDaKeqrdwj"
HASH_SECRET = "28c1fdd170a5204386cb1313c7077b34f83e4aaf4aa829ce78c231e05b0bae2c"

AUTH_URL = (
    "https://app-api.pixiv.net/web/v1/login"
    "?code_challenge={challenge}&code_challenge_method=S256&client=pixiv-android"
)
TOKEN_URL = "https://oauth.secure.pixiv.net/auth/token"
REDIRECT_URI = "https://app-api.pixiv.net/web/v1/users/auth/pixiv/callback"
UA = "PixivIOSApp/7.13.3 (iOS 14.6; iPhone13,2)"

PENDING_TTL = 600
REFRESH_MARGIN = 120

LOGIN_HINT = "运行 `bili pixiv auth login` 获取登录链接，再用 `bili pixiv auth login --code <redirect_url_or_code>` 完成登录"


def pixiv_home():
    return home() / "pixiv"


def tokens_path():
    env_file = os.environ.get("PIXIV_TOKEN_FILE")
    if env_file:
        return os.path.abspath(os.path.expanduser(env_file))
    return str(pixiv_home() / "tokens.json")


def pending_path():
    return str(pixiv_home() / "pending_login.json")


def _write_private(path, payload):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _read_json_file(path):
    if not os.path.exists(path):
        return {}
    try:
        data = json.loads(open(path, encoding="utf-8").read())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_tokens():
    data = _read_json_file(tokens_path())
    if not isinstance(data.get("tokens"), dict):
        # 兼容直接保存 token 字段的旧格式
        if "access_token" in data:
            return data
        tokens = data.get("tokens")
        return tokens if isinstance(tokens, dict) else {}
    return data["tokens"]


def save_tokens(tokens):
    return _write_private(tokens_path(), {
        "tokens": tokens,
        "saved_at": datetime.now(timezone.utc).isoformat(),
    })


def clear_tokens():
    path = tokens_path()
    if os.path.exists(path):
        os.remove(path)
        return path, True
    return path, False


def save_pending(state):
    return _write_private(pending_path(), state)


def load_pending():
    return _read_json_file(pending_path())


def clear_pending():
    path = pending_path()
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def generate_pkce():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def start_login():
    verifier, challenge = generate_pkce()
    now = time.time()
    state = {
        "code_verifier": verifier,
        "created_at": now,
        "expires_at": now + PENDING_TTL,
        "login_url": AUTH_URL.format(challenge=challenge),
    }
    save_pending(state)
    return {
        "url": state["login_url"],
        "expires_in": PENDING_TTL,
        "pending_file": pending_path(),
    }


def parse_auth_code(raw):
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        raise CliError("INVALID_INPUT", "缺少登录 code 或回调 URL", EXIT_USAGE,
                       hint="示例: bili pixiv auth login --code 'pixiv://account/login?code=...'")
    if "://" in text or "?" in text or text.startswith("code="):
        parts = urllib.parse.urlsplit(text)
        params = urllib.parse.parse_qs(parts.query)
        if not params and "?" not in text:
            params = urllib.parse.parse_qs(text)
        values = params.get("code") or []
        if values and values[0].strip():
            return values[0].strip()
        if "://" in text:
            raise CliError("INVALID_INPUT", "回调 URL 中未找到 code 参数", EXIT_USAGE,
                           hint="请复制浏览器跳转后的完整 pixiv:// 链接，例如 pixiv://account/login?code=...")
    if any(ch.isspace() for ch in text):
        raise CliError("INVALID_INPUT", "登录 code 不能包含空白字符", EXIT_USAGE)
    return text


def token_request_headers():
    local_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    client_hash = hashlib.md5((local_time + HASH_SECRET).encode("utf-8")).hexdigest()
    return {
        "User-Agent": UA,
        "App-OS": "ios",
        "App-OS-Version": "14.6",
        "Referer": "https://app-api.pixiv.net/",
        "X-Client-Time": local_time,
        "X-Client-Hash": client_hash,
    }


def normalize_user(user):
    user = user if isinstance(user, dict) else {}
    raw_id = user.get("id")
    try:
        user_id = int(raw_id) if raw_id is not None and str(raw_id).isdigit() else raw_id
    except (TypeError, ValueError):
        user_id = raw_id
    return {
        "id": user_id,
        "name": user.get("name") or "",
        "account": user.get("account") or "",
        "is_premium": bool(user.get("is_premium")),
        "x_restrict": int(user.get("x_restrict") or 0) if str(user.get("x_restrict") or 0).isdigit() else 0,
    }


def _oauth_error_message(payload):
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("user_message") or err.get("message") or err.get("reason") or "")
    if isinstance(err, str):
        return str(payload.get("error_description") or payload.get("message") or err)
    return str(payload.get("error_description") or payload.get("message") or "")


async def _token_post(session, form, refreshing=False):
    try:
        async with session.post(TOKEN_URL, data=form, headers=token_request_headers()) as res:
            status = res.status
            raw = await res.read()
    except Exception as e:  # noqa: BLE001
        if isinstance(e, (aiohttp.ClientError, TimeoutError, OSError)):
            raise CliError(
                "NETWORK_ERROR", f"Pixiv 登录请求失败: {e}", EXIT_NETWORK,
                hint="检查网络或代理设置（HTTP(S)_PROXY）",
            ) from e
        raise

    text = raw.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
    except Exception:  # noqa: BLE001
        payload = None

    inner = None
    if isinstance(payload, dict):
        response = payload.get("response")
        inner = response if isinstance(response, dict) else payload
        if not (isinstance(inner, dict) and inner.get("access_token")):
            inner = None

    if status in (200, 201) and inner:
        return inner

    message = _oauth_error_message(payload) or f"HTTP {status}"
    if status >= 500 or payload is None:
        raise CliError(
            "PIXIV_API_ERROR", f"Pixiv 登录接口异常（HTTP {status}）: {message}", EXIT_NETWORK,
            hint="稍后重试，或检查网络/代理设置",
        )
    if refreshing:
        raise CliError(
            "AUTH_REQUIRED", f"Pixiv 登录状态已失效: {message}", EXIT_AUTH,
            hint=LOGIN_HINT,
        )
    raise CliError(
        "AUTH_ERROR", f"Pixiv 登录失败: {message}", EXIT_AUTH,
        hint="登录 code 可能已过期或已使用；重新运行 `bili pixiv auth login` 获取新链接",
    )


def _tokens_from_response(inner, previous=None):
    previous = previous or {}
    user_raw = inner.get("user") or previous.get("user") or {}
    try:
        expires_in = int(inner.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    return {
        "access_token": inner["access_token"],
        "refresh_token": inner.get("refresh_token") or previous.get("refresh_token") or "",
        "token_type": inner.get("token_type") or "bearer",
        "expires_in": expires_in,
        "expires_at": time.time() + expires_in,
        "user": normalize_user(user_raw),
        "saved_at": datetime.now(timezone.utc).isoformat(),
    }


async def exchange_code(session, raw_code):
    code = parse_auth_code(raw_code)
    pending = load_pending()
    verifier = pending.get("code_verifier")
    if not verifier:
        raise CliError(
            "AUTH_REQUIRED", "缺少待完成的 Pixiv 登录状态", EXIT_AUTH,
            hint=LOGIN_HINT,
        )
    expires_at = pending.get("expires_at")
    if expires_at and time.time() > float(expires_at):
        raise CliError(
            "QR_EXPIRED", f"登录链接已过期（{PENDING_TTL // 60} 分钟）", EXIT_AUTH,
            hint="重新运行 `bili pixiv auth login` 获取新的登录链接",
        )
    inner = await _token_post(session, {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": REDIRECT_URI,
        "include_policy": "true",
        "get_secure_url": 1,
    })
    tokens = _tokens_from_response(inner)
    save_tokens(tokens)
    clear_pending()
    return tokens


async def refresh_tokens(session, tokens=None):
    tokens = tokens or load_tokens()
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise CliError("AUTH_REQUIRED", "Pixiv 登录状态已失效", EXIT_AUTH, hint=LOGIN_HINT)
    inner = await _token_post(session, {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "include_policy": "true",
        "get_secure_url": 1,
    }, refreshing=True)
    new_tokens = _tokens_from_response(inner, previous=tokens)
    save_tokens(new_tokens)
    return new_tokens


async def get_valid_token(session, force=False):
    tokens = load_tokens()
    if not tokens or (not tokens.get("access_token") and not tokens.get("refresh_token")):
        raise CliError("AUTH_REQUIRED", "尚未登录 Pixiv", EXIT_AUTH, hint=LOGIN_HINT)
    now = time.time()
    try:
        expires_at = float(tokens.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if force or not tokens.get("access_token") or expires_at <= now + REFRESH_MARGIN:
        tokens = await refresh_tokens(session, tokens)
    return tokens["access_token"], tokens


def logout():
    tokens_file, removed_tokens = clear_tokens()
    pending_file = pending_path()
    removed_pending = clear_pending()
    return tokens_file, removed_tokens, pending_file, removed_pending
