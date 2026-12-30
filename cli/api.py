import re
import urllib.parse

import aiohttp

from downloader import BiliApiError, create_session, fetch_video_info, get_wbi_keys

from .errors import CliError, EXIT_AUTH, EXIT_NETWORK, EXIT_NOT_FOUND, EXIT_USAGE

BV_RE = re.compile(r"BV[1-9A-HJ-NP-Za-km-z]{10}")
AV_RE = re.compile(r"(?:^|[/?&])av(\d+)", re.IGNORECASE)
PAGE_RE = re.compile(r"[?&]p=(\d+)")

SHORT_LINK_HOSTS = ("b23.tv", "bili2233.cn")
ALLOWED_REDIRECT_SUFFIXES = (".bilibili.com",)
ALLOWED_REDIRECT_HOSTS = ("bilibili.com",)

QUALITY_NAMES = {
    127: "8K",
    126: "杜比视界",
    125: "HDR",
    120: "4K 超清",
    116: "1080P 60帧",
    112: "1080P+",
    80: "1080P",
    74: "720P 60帧",
    64: "720P",
    32: "480P",
    16: "360P",
    6: "240P",
}

QUALITY_ALIASES = {
    "8k": 127,
    "dolby": 126,
    "杜比": 126,
    "杜比视界": 126,
    "hdr": 125,
    "4k": 120,
    "4k超清": 120,
    "1080p60": 116,
    "1080p+": 112,
    "1080p": 80,
    "720p60": 74,
    "720p": 64,
    "480p": 32,
    "360p": 16,
    "240p": 6,
}


def quality_name(code):
    return QUALITY_NAMES.get(code, f"未知({code})")


def _extract_page(text):
    match = PAGE_RE.search(text)
    return int(match.group(1)) if match else None


def _match_input(raw):
    raw = (raw or "").strip()
    bv_match = BV_RE.search(raw)
    aid_match = AV_RE.search(raw)
    page = _extract_page(raw)
    if bv_match:
        return {"bvid": bv_match.group(0), "aid": None, "page": page, "url": None}
    if aid_match:
        return {"bvid": None, "aid": int(aid_match.group(1)), "page": page, "url": None}
    if raw.startswith(("http://", "https://")):
        return {"bvid": None, "aid": None, "page": page, "url": raw}
    return None


def parse_video_input(raw):
    parsed = _match_input(raw)
    if parsed is None:
        raise CliError(
            "INVALID_INPUT", f"无法识别的视频输入: {raw}",
            EXIT_USAGE, hint="支持 BV 号、av 号、视频链接或 b23.tv 短链",
        )
    return parsed


def _host_of(url):
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _is_short_host(host):
    return host in SHORT_LINK_HOSTS or any(host.endswith("." + h) for h in SHORT_LINK_HOSTS)


def _is_bili_host(host):
    return host in ALLOWED_REDIRECT_HOSTS or any(host.endswith(s) for s in ALLOWED_REDIRECT_SUFFIXES)


async def resolve_input(session, raw):
    """解析用户输入。短链只允许 b23.tv / bili2233.cn，并使用无 Cookie 的独立会话解析，
    同时校验每一跳跳转域名，避免把登录 Cookie 发给第三方站点。"""
    parsed = parse_video_input(raw)
    if parsed["bvid"] or parsed["aid"]:
        return parsed
    url = parsed["url"]
    host = _host_of(url)
    if not _is_short_host(host):
        raise CliError(
            "INVALID_INPUT", f"不支持的链接域名: {host or url}",
            EXIT_USAGE,
            hint="仅解析 b23.tv / bili2233.cn 短链；其他链接请直接提供 BV 号或 av 号",
        )

    current = url
    try:
        async with create_session(None) as anon:
            for _ in range(5):
                async with anon.get(current, allow_redirects=False) as res:
                    status = res.status
                    location = res.headers.get("Location")
                if status in (301, 302, 303, 307, 308) and location:
                    nxt = urllib.parse.urljoin(current, location)
                    nhost = _host_of(nxt)
                    if not (_is_short_host(nhost) or _is_bili_host(nhost)):
                        raise CliError(
                            "INVALID_INPUT",
                            f"短链跳转到非 B 站域名，已拒绝: {nhost or nxt}",
                            EXIT_USAGE,
                        )
                    current = nxt
                    matched = _match_input(current)
                    if matched and (matched["bvid"] or matched["aid"]) and matched.get("url") is None:
                        return matched
                    continue
                break
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        raise CliError("NETWORK_ERROR", f"解析短链失败: {e}", EXIT_NETWORK)

    matched = _match_input(current)
    if matched and (matched["bvid"] or matched["aid"]) and matched.get("url") is None:
        return matched
    raise CliError("INVALID_INPUT", f"短链未指向有效视频: {current}", EXIT_USAGE)


def resolve_quality(spec, available):
    if not available:
        raise CliError("NO_QUALITY", "没有可用的清晰度", EXIT_NOT_FOUND)
    if spec is None or str(spec).strip().lower() in ("", "best", "max"):
        return available[0]
    text = str(spec).strip().lower().replace(" ", "")
    code = None
    if text.isdigit():
        code = int(text)
    elif text in QUALITY_ALIASES:
        code = QUALITY_ALIASES[text]
    else:
        for qcode, name in QUALITY_NAMES.items():
            if text == name.lower().replace(" ", ""):
                code = qcode
                break
    if code is None:
        raise CliError(
            "INVALID_QUALITY", f"未知清晰度: {spec}", EXIT_USAGE,
            hint="可用: best、数字清晰度码（如 80）或名称（如 1080p）",
        )
    if code not in available:
        options = [{"code": q, "name": quality_name(q)} for q in available]
        raise CliError(
            "QUALITY_UNAVAILABLE", f"所选清晰度不可用: {quality_name(code)}",
            EXIT_NOT_FOUND,
            hint="当前账号可能未登录或无权限，可先 `python -m cli auth login`，或选择其他清晰度",
            details={"requested": {"code": code, "name": quality_name(code)}, "available": options},
        )
    return code


def map_bili_error(e):
    api = getattr(e, "api", "bilibili")
    code = getattr(e, "code", None)
    message = getattr(e, "message", str(e))
    hint = getattr(e, "hint", None)
    if code in (412, -352, -412):
        return CliError(
            "RISK_CONTROL", f"{message}（{api}, code={code}）", EXIT_NETWORK,
            hint=hint or "触发 B 站风控，建议先登录（auth login）或更换网络/出口 IP 后重试",
            details={"api": api, "code": code},
        )
    if code in (-404, 62002, 62004, -400) or "不存在" in (message or "") or "不可访问" in (message or ""):
        return CliError("VIDEO_NOT_FOUND", f"{message}（{api}）", EXIT_NOT_FOUND,
                        details={"api": api, "code": code})
    if code in (12002, 12061):
        return CliError("COMMENTS_DISABLED", f"评论区不可用: {message}（{api}）", EXIT_NOT_FOUND,
                        hint="该视频已关闭评论区或评论不可访问",
                        details={"api": api, "code": code})
    if code in (-101, -403):
        return CliError("AUTH_REQUIRED", f"{message}（{api}）", EXIT_AUTH,
                        hint="运行 `python -m cli auth login` 扫码登录",
                        details={"api": api, "code": code})
    return CliError("API_ERROR", f"{message}（{api}, code={code}）", EXIT_NETWORK,
                    hint=hint, details={"api": api, "code": code})


async def load_video_info(session, target, page=None, wbi=None):
    try:
        if wbi is None:
            wbi = await get_wbi_keys(session)
        return await fetch_video_info(
            session,
            bvid=target.get("bvid"),
            aid=target.get("aid"),
            page=page or target.get("page") or 1,
            wbi=wbi,
        )
    except BiliApiError as e:
        raise map_bili_error(e)
    except (aiohttp.ClientError, TimeoutError, OSError) as e:
        raise CliError("NETWORK_ERROR", f"网络请求失败: {e}", EXIT_NETWORK)


def quality_list(codes):
    return [{"code": c, "name": quality_name(c)} for c in codes]


def select_subtitle(tracks, lang=None, logged_in=False):
    usable = [t for t in tracks if t.get("url")]
    if not usable:
        if logged_in:
            hint = "当前已登录，该视频确实没有可用字幕；可下载音频后转写：bili download <input> --audio-only"
        else:
            hint = "可能未登录导致 AI 字幕不可见，请先 `bili auth login`；也可用 `bili download <input> --audio-only` 下载音频后转写"
        raise CliError(
            "NO_SUBTITLES", "该视频没有可用字幕", EXIT_NOT_FOUND,
            hint=hint,
        )
    if lang:
        needle = str(lang).strip().lower()
        exact = [t for t in usable if t["lan"].lower() == needle]
        if not exact:
            exact = [t for t in usable if t.get("lan_doc", "").lower() == needle]
        if not exact:
            exact = [t for t in usable if t["lan"].lower().startswith(needle)]
        if not exact:
            exact = [t for t in usable if needle in t.get("lan_doc", "").lower()]
        if not exact:
            options = [{"lan": t["lan"], "lan_doc": t.get("lan_doc", ""), "is_ai": t.get("is_ai", False)} for t in usable]
            raise CliError(
                "SUBTITLE_LANG_NOT_FOUND", f"未找到字幕语言: {lang}", EXIT_NOT_FOUND,
                hint="用 `bili subtitle <input> --list` 查看可用字幕轨道",
                details={"available": options},
            )
        exact.sort(key=lambda t: 1 if t.get("is_ai") else 0)
        return exact[0]

    for preferred in ("zh-CN", "zh-Hans", "zh-Hant", "ai-zh", "zh-TW"):
        for track in usable:
            if track["lan"].lower() == preferred.lower():
                return track
    zh = [t for t in usable if t["lan"].lower().startswith("zh")]
    if zh:
        zh.sort(key=lambda t: 1 if t.get("is_ai") else 0)
        return zh[0]
    for preferred in ("en-US", "en"):
        for track in usable:
            if track["lan"].lower() == preferred.lower():
                return track
    return usable[0]


def _srt_timestamp(seconds):
    total_ms = max(int(round(float(seconds) * 1000)), 0)
    hours, rem = divmod(total_ms, 3600000)
    minutes, rem = divmod(rem, 60000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


DEFAULT_SUBTITLE_MAX_CHARS = 8000


def limit_subtitle_segments(segments, max_chars):
    """按字幕正文总字符数截断（保留完整段落）。返回 (segments, truncated)。"""
    if not max_chars or max_chars <= 0:
        return list(segments), False
    kept = []
    used = 0
    for seg in segments:
        text = str(seg.get("content", ""))
        remaining = max_chars - used
        if len(text) <= remaining:
            kept.append(seg)
            used += len(text)
            continue
        if remaining > 0:
            trimmed = dict(seg)
            trimmed["content"] = text[:remaining]
            kept.append(trimmed)
        return kept, True
    return kept, False


def format_subtitles(segments, fmt="txt"):
    fmt = fmt.lower()
    if fmt == "json":
        return list(segments)
    if fmt == "srt":
        lines = []
        for idx, seg in enumerate(segments, 1):
            content = str(seg.get("content", "")).replace("\r\n", "\n").replace("\r", "\n").strip()
            lines.append(str(idx))
            lines.append(f"{_srt_timestamp(seg.get('from', 0))} --> {_srt_timestamp(seg.get('to', 0))}")
            lines.append(content)
            lines.append("")
        return "\n".join(lines)
    text_lines = []
    for seg in segments:
        content = str(seg.get("content", "")).replace("\r\n", "\n").replace("\r", "\n").strip()
        if content:
            text_lines.append(content)
    return "\n".join(text_lines)


def resolve_download_dir(config):
    return os_expand(config.get("download_dir") or "")


def os_expand(path):
    import os
    return os.path.abspath(os.path.expanduser(path))


def parse_url_query(url):
    return urllib.parse.urlsplit(url).query
