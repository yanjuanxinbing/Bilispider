import hashlib
import json
import random
import re
import time
import urllib.parse
import uuid

import aiohttp
from yarl import URL

from downloader import format_duration

from ..errors import CliError, EXIT_AUTH, EXIT_NETWORK, EXIT_NOT_FOUND, EXIT_USAGE
from .base import (
    QUALITY_SPECS,
    MusicProvider,
    quality_name_by_level,
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
EAPI_UA = "NeteaseMusic 9.0.90/5038 (iPhone; iOS 16.2; zh_CN)"
REFERER = "https://music.163.com/"
BASE = "https://music.163.com"
EAPI_BASE = "https://interfacepc.music.163.com"
EAPI_KEY = b"e82ckenh8dichen8"

SEARCH_URL = BASE + "/api/cloudsearch/pc"
DETAIL_URL = BASE + "/api/v3/song/detail"
PRIVILEGE_URL = BASE + "/api/song/enhance/privilege"
PLAY_URL = BASE + "/api/song/enhance/player/url/v1"
ACCOUNT_URL = BASE + "/api/nuser/account/get"

ALLOWED_HOSTS = ("music.163.com", "y.music.163.com", "m.music.163.com")

_LOGIN_HINT = "运行 `bili music auth login` 扫码登录网易云"
_RISK_HINT = "可能触发网易云风控或限流，建议稍后重试、扫码登录或更换网络/出口 IP"

QUALITY_ALIASES_FOR_LEVEL = {
    "standard": "128",
    "higher": "192",
    "exhigh": "320",
    "lossless": "flac",
}


def parse_song_input(raw):
    text = (raw or "").strip()
    if not text:
        raise CliError("INVALID_INPUT", "歌曲输入不能为空", EXIT_USAGE,
                       hint="支持歌曲 id 或 music.163.com 歌曲链接")
    if text.lower().startswith("netease:"):
        text = text.split(":", 1)[1].strip()
        if text.isdigit():
            return int(text)
        raise CliError("INVALID_INPUT", f"无效的歌曲 id: {raw}", EXIT_USAGE,
                       hint="示例: netease:3442771759")

    if text.isdigit():
        return int(text)

    if text.startswith(("http://", "https://")):
        parts = urllib.parse.urlsplit(text)
        host = (parts.hostname or "").lower()
        if host not in ALLOWED_HOSTS:
            raise CliError(
                "INVALID_INPUT", f"不支持的音乐链接域名: {host or text}", EXIT_USAGE,
                hint="仅支持 music.163.com / y.music.163.com 的歌曲链接，或直接提供歌曲 id",
            )
        candidates = []
        query = urllib.parse.parse_qs(parts.query)
        candidates.extend(query.get("id", []))
        if parts.fragment:
            fragment = parts.fragment
            if "?" in fragment:
                frag_query = urllib.parse.parse_qs(fragment.split("?", 1)[1])
                candidates.extend(frag_query.get("id", []))
            match = re.search(r"(?:^|[?&])id=(\d+)", fragment)
            if match:
                candidates.append(match.group(1))
        match = re.search(r"/song/(\d+)", parts.path)
        if match:
            candidates.append(match.group(1))
        for candidate in candidates:
            if str(candidate).isdigit():
                return int(candidate)
        raise CliError("INVALID_INPUT", f"无法从链接中解析歌曲 id: {text}", EXIT_USAGE,
                       hint="示例: https://music.163.com/song?id=3442771759")

    raise CliError("INVALID_INPUT", f"无法识别的歌曲输入: {raw}", EXIT_USAGE,
                   hint="支持歌曲 id、netease:<id> 或 music.163.com 歌曲链接")


def _base_headers():
    return {
        "User-Agent": UA,
        "Referer": REFERER,
        "Accept": "application/json, text/plain, */*",
    }


def _code_error(payload, api):
    code = payload.get("code")
    message = payload.get("message") or payload.get("msg") or "未知错误"
    if code == 301:
        return CliError(
            "AUTH_REQUIRED", f"网易云需要登录（{api}）: {message}", EXIT_AUTH,
            hint=_LOGIN_HINT, details={"api": api, "code": code},
        )
    if code == 8821:
        return CliError(
            "RISK_CONTROL", f"网易云要求行为验证（{api}, code=8821）: {message}", EXIT_NETWORK,
            hint="当前网络/出口 IP 触发风控：请换网络后重试；或在浏览器登录 music.163.com 后"
                 "把 Cookie 写入 NETEASE_COOKIE（如 MUSIC_U=...; __csrf=...）",
            details={"api": api, "code": code},
        )
    if code in (-447, -460, -462, 403, 405, 412, 509):
        return CliError(
            "RISK_CONTROL", f"网易云风控或限流（{api}, code={code}）: {message}", EXIT_NETWORK,
            hint=_RISK_HINT, details={"api": api, "code": code},
        )
    return CliError(
        "MUSIC_API_ERROR", f"网易云接口错误（{api}, code={code}）: {message}", EXIT_NETWORK,
        hint=_RISK_HINT, details={"api": api, "code": code},
    )


def _check_code(payload, api, allow=()):
    code = payload.get("code")
    if code is None or code == 200 or code in allow:
        return payload
    raise _code_error(payload, api)


async def _read_json(res, api):
    status = res.status
    raw = await res.read()
    text = raw.decode("utf-8", errors="replace")
    if status in (403, 412, 429):
        raise CliError(
            "RISK_CONTROL", f"网易云请求被限制（HTTP {status}, {api}）", EXIT_NETWORK,
            hint=_RISK_HINT, details={"api": api, "status": status},
        )
    try:
        payload = json.loads(text)
    except Exception:  # noqa: BLE001
        snippet = " ".join(text.split())[:120]
        raise CliError(
            "RISK_CONTROL",
            f"网易云返回非 JSON 响应（HTTP {status}, {api}）: {snippet or '空响应'}",
            EXIT_NETWORK, hint=_RISK_HINT, details={"api": api, "status": status},
        )
    if not isinstance(payload, dict):
        raise CliError(
            "MUSIC_API_ERROR", f"网易云返回异常数据结构（{api}）", EXIT_NETWORK,
            details={"api": api},
        )
    return payload


async def _request_json(session, method, url, api, params=None, form=None, allow=()):
    async with session.request(method, url, params=params, data=form) as res:
        payload = await _read_json(res, api)
    return _check_code(payload, api, allow=allow)


def _normalize_song(song):
    artists_raw = song.get("ar") or song.get("artists") or []
    artists = []
    for item in artists_raw:
        name = item.get("name") if isinstance(item, dict) else str(item)
        if name and name not in artists:
            artists.append(name)

    album_raw = song.get("al") or song.get("album") or {}
    if isinstance(album_raw, dict):
        album = album_raw.get("name") or ""
        album_id = album_raw.get("id")
        cover = album_raw.get("picUrl") or album_raw.get("cover") or ""
    else:
        album = str(album_raw or "")
        album_id = None
        cover = ""

    try:
        ms = float(song.get("dt") or song.get("duration") or 0)
    except (TypeError, ValueError):
        ms = 0
    seconds = int(round(ms / 1000)) if ms > 0 else 0

    fee_raw = song.get("fee")
    try:
        fee = int(fee_raw) if fee_raw is not None else None
    except (TypeError, ValueError):
        fee = None

    song_id = song.get("id")
    return {
        "source": "netease",
        "id": song_id,
        "title": song.get("name") or "",
        "artists": artists,
        "artist_names": " / ".join(artists),
        "album": album,
        "album_id": album_id,
        "cover": cover,
        "duration": seconds,
        "duration_text": format_duration(seconds),
        "fee": fee,
        "vip": fee in (1, 4),
        "url": f"https://music.163.com/song?id={song_id}",
    }


def _detail_max_br(song):
    best = 0
    for key in ("h", "m", "l", "sq", "hr"):
        node = song.get(key)
        if isinstance(node, dict):
            try:
                best = max(best, int(node.get("br") or 0))
            except (TypeError, ValueError):
                continue
    return best


def _extract_cookies(res):
    cookies = {}
    res_cookies = getattr(res, "cookies", None) or {}
    for name, morsel in res_cookies.items():
        value = getattr(morsel, "value", morsel)
        if name and value is not None:
            cookies[str(name)] = str(value)
    headers = getattr(res, "headers", None) or {}
    getall = getattr(headers, "getall", None)
    raw_headers = getall("Set-Cookie", []) if getall else []
    for header in raw_headers:
        first = header.split(";", 1)[0]
        if "=" in first:
            name, value = first.split("=", 1)
            name = name.strip()
            if name and name not in cookies:
                cookies[name] = value.strip()
    return cookies


def _eapi_encrypt(path, payload):
    """按网易云 eapi 规则加密请求参数（AES-128-ECB + MD5 摘要）。"""
    try:
        from Crypto.Cipher import AES
    except ImportError as exc:
        raise CliError(
            "MISSING_DEPENDENCY", "网易云扫码登录需要 pycryptodome", 1,
            hint="执行 `pip install pycryptodome` 后重试",
        ) from exc
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.md5(f"nobody{path}use{text}md5forencrypt".encode("utf-8")).hexdigest()
    raw = f"{path}-36cd479b6b5-{text}-36cd479b6b5-{digest}".encode("utf-8")
    pad_len = 16 - len(raw) % 16
    padded = raw + bytes([pad_len]) * pad_len
    return AES.new(EAPI_KEY, AES.MODE_ECB).encrypt(padded).hex().upper()


def _cookie_header(values):
    return "; ".join(
        f"{name}={urllib.parse.quote(str(value), safe='')}"
        for name, value in values.items()
        if name
    )


class NetEaseProvider(MusicProvider):
    name = "netease"
    display_name = "网易云音乐"

    def __init__(self):
        self._qr_state = None

    def _new_qr_state(self):
        return {"device_id": uuid.uuid4().hex, "nmtid": "", "cookies": {}}

    def _qr_header(self, state):
        header = {
            "os": "pc",
            "appver": "3.1.17.204416",
            "osver": "Microsoft-Windows-10-Professional-build-19045-64bit",
            "channel": "netease",
            "deviceId": state["device_id"],
            "versioncode": "140",
            "mobilename": "",
            "buildver": str(int(time.time()))[:10],
            "resolution": "1920x1080",
            "__csrf": state["cookies"].get("__csrf", ""),
            "requestId": f"{int(time.time() * 1000)}_{random.randint(0, 9999):04d}",
        }
        nmtid = state.get("nmtid") or state["cookies"].get("NMTID")
        if nmtid:
            header["NMTID"] = nmtid
        return header

    async def _eapi_post(self, session, path, data, api):
        state = self._qr_state or self._new_qr_state()
        self._qr_state = state
        header = self._qr_header(state)
        payload = {"header": header, **data, "e_r": False}
        params = _eapi_encrypt(path, payload)
        headers = {"User-Agent": EAPI_UA, "Cookie": _cookie_header(header)}
        url = EAPI_BASE + "/eapi" + path[4:]
        async with session.post(url, data={"params": params}, headers=headers) as res:
            response_cookies = _extract_cookies(res)
            body = await _read_json(res, api)
        for name, value in response_cookies.items():
            state["cookies"][name] = value
        if state["cookies"].get("NMTID"):
            state["nmtid"] = state["cookies"]["NMTID"]
        return body

    def make_session(self, cookies=None):
        jar = aiohttp.CookieJar(unsafe=True)
        if cookies:
            jar.update_cookies(cookies, response_url=URL(BASE))
        return aiohttp.ClientSession(
            headers=_base_headers(),
            cookie_jar=jar,
            connector=aiohttp.TCPConnector(limit=16),
            trust_env=True,
        )

    def make_download_session(self):
        return aiohttp.ClientSession(
            headers={"User-Agent": UA},
            connector=aiohttp.TCPConnector(limit=8),
            trust_env=True,
        )

    def parse_input(self, raw):
        return parse_song_input(raw)

    async def search(self, session, keyword, page=1, limit=20):
        payload = await _request_json(
            session, "POST", SEARCH_URL, "搜索",
            form={
                "s": keyword,
                "type": 1,
                "offset": (page - 1) * limit,
                "limit": limit,
                "total": "true",
            },
        )
        result = payload.get("result") or {}
        songs = result.get("songs") or []
        try:
            total = int(result.get("songCount") or 0)
        except (TypeError, ValueError):
            total = 0
        if not total:
            total = len(songs)
        results = [
            _normalize_song(song)
            for song in songs
            if isinstance(song, dict) and song.get("id") is not None
        ]
        pages = (total + limit - 1) // limit if total else 0
        return {
            "total": total,
            "pages": pages,
            "page": page,
            "page_size": limit,
            "results": results,
        }

    async def song_info(self, session, song_id):
        payload = await _request_json(
            session, "POST", DETAIL_URL, "歌曲详情",
            form={"c": json.dumps([{"id": int(song_id)}], separators=(",", ":"))},
        )
        songs = payload.get("songs") or []
        if not songs or not isinstance(songs[0], dict):
            raise CliError(
                "MUSIC_NOT_FOUND", f"歌曲不存在: {song_id}", EXIT_NOT_FOUND,
                hint="用 `bili music search` 确认歌曲 id",
                details={"id": int(song_id)},
            )
        song = songs[0]
        info = _normalize_song(song)
        maxbr = _detail_max_br(song)
        priv_payload = await _request_json(
            session, "GET", PRIVILEGE_URL, "歌曲权限",
            params={"ids": f"[{int(song_id)}]"},
        )
        data = priv_payload.get("data")
        priv = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
        try:
            p_maxbr = int(priv.get("maxbr") or 0)
        except (TypeError, ValueError):
            p_maxbr = 0
        if p_maxbr:
            maxbr = p_maxbr
        if info["fee"] is None and priv.get("fee") is not None:
            try:
                info["fee"] = int(priv["fee"])
                info["vip"] = info["fee"] in (1, 4)
            except (TypeError, ValueError):
                pass
        qualities = [
            {"code": spec["code"], "level": spec["level"], "name": spec["name"]}
            for spec in QUALITY_SPECS.values()
            if maxbr and spec["code"] <= maxbr
        ]
        info["qualities"] = qualities
        info["max_quality"] = qualities[-1] if qualities else None
        info["max_br"] = maxbr or None
        return info

    async def _song_fee(self, session, song_id):
        try:
            payload = await _request_json(
                session, "GET", PRIVILEGE_URL, "歌曲权限",
                params={"ids": f"[{int(song_id)}]"},
            )
        except CliError:
            return None
        data = payload.get("data")
        priv = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
        try:
            return int(priv["fee"]) if priv.get("fee") is not None else None
        except (TypeError, ValueError):
            return None

    async def resolve_download(self, session, song_id, quality, logged_in=False):
        level = quality.get("level") or "lossless"
        encode = "flac" if level == "lossless" else "mp3"
        payload = await _request_json(
            session, "GET", PLAY_URL, "播放地址",
            params={
                "id": int(song_id),
                "ids": f"[{int(song_id)}]",
                "level": level,
                "encodeType": encode,
            },
        )
        items = payload.get("data")
        item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        url = item.get("url")
        trial = item.get("freeTrialInfo")
        actual_level = item.get("level")
        br = item.get("br")
        typ = item.get("type") or ("flac" if actual_level == "lossless" else "mp3")

        if url and trial:
            raise CliError(
                "VIP_REQUIRED", f"歌曲需要 VIP 权限，仅返回试听片段: {song_id}", EXIT_AUTH,
                hint="使用已开通会员的网易云账号运行 `bili music auth login` 扫码登录",
                details={"id": int(song_id), "quality": quality.get("name")},
            )

        if not url:
            code = item.get("code")
            fee = await self._song_fee(session, song_id)
            if fee in (1, 4) or not logged_in:
                hint = _LOGIN_HINT
                if logged_in:
                    hint = "当前账号无播放权限，可能需要网易云 VIP 会员"
                raise CliError(
                    "VIP_REQUIRED",
                    f"无法获取播放地址（id={song_id}, code={code}），可能需要登录或 VIP",
                    EXIT_AUTH, hint=hint,
                    details={"id": int(song_id), "code": code, "fee": fee},
                )
            raise CliError(
                "NO_STREAM_URL", f"无可用播放地址（id={song_id}, code={code}）", EXIT_NOT_FOUND,
                hint="歌曲可能已下架、无版权或受地区限制",
                details={"id": int(song_id), "code": code, "fee": fee},
            )

        if quality.get("key") != "best" and actual_level and actual_level != quality["level"]:
            actual_name = quality_name_by_level(actual_level)
            alias = QUALITY_ALIASES_FOR_LEVEL.get(actual_level)
            available = [
                {"code": spec["code"], "level": spec["level"], "name": spec["name"]}
                for spec in QUALITY_SPECS.values()
                if br and spec["code"] <= br
            ]
            raise CliError(
                "QUALITY_UNAVAILABLE",
                f"所选音质不可用: {quality['name']}（实际最高: {actual_name}）",
                EXIT_NOT_FOUND,
                hint=f"改用 `--quality best`" + (f" 或 `--quality {alias}`" if alias else ""),
                details={
                    "requested": quality,
                    "available": {"level": actual_level, "name": actual_name, "code": br},
                    "available_qualities": available,
                },
            )

        actual_name = quality_name_by_level(actual_level)
        resolved_quality = {
            "code": br,
            "bitrate": int(br) // 1000 if br else None,
            "level": actual_level,
            "name": actual_name,
            "ext": typ,
        }
        return {
            "url": url,
            "quality": resolved_quality,
            "ext": typ,
            "size": item.get("size"),
        }

    async def qr_generate(self, session):
        self._qr_state = self._new_qr_state()
        payload = await self._eapi_post(
            session, "/api/login/qrcode/unikey", {"type": 3}, "获取登录二维码",
        )
        _check_code(payload, "获取登录二维码")
        key = payload.get("unikey") or (payload.get("data") or {}).get("unikey")
        if not key:
            raise CliError("AUTH_ERROR", "获取网易云登录二维码失败", EXIT_AUTH)
        return {"url": f"https://music.163.com/login?codekey={key}", "key": key}

    async def qr_poll(self, session, key):
        payload = await self._eapi_post(
            session, "/api/login/qrcode/client/login", {"key": key, "type": 3}, "扫码登录",
        )
        code = payload.get("code")
        if code == 803:
            cookies = dict((self._qr_state or {}).get("cookies") or {})
            if not cookies.get("MUSIC_U"):
                raise CliError(
                    "AUTH_ERROR", "登录成功但未获取到网易云登录 Cookie（MUSIC_U）", EXIT_AUTH,
                    hint="重试 `bili music auth login`",
                )
            return "ok", cookies, payload
        if code == 802:
            return "scanned", {}, payload
        if code == 800:
            return "expired", {}, payload
        if code == 801:
            return "waiting", {}, payload
        raise _code_error(payload, "扫码登录")

    async def fetch_account(self, session):
        payload = await _request_json(
            session, "POST", ACCOUNT_URL, "账号信息", form={},
        )
        profile = payload.get("profile") or {}
        account = payload.get("account") or {}
        if not profile and not account:
            return None
        return {
            "user_id": profile.get("userId") or account.get("id"),
            "nickname": profile.get("nickname"),
            "vip_type": profile.get("vipType"),
        }
