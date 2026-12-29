import re
import urllib.parse

import aiohttp

from downloader import BiliApiError, fetch_video_info, get_wbi_keys

from .errors import CliError, EXIT_NOT_FOUND, EXIT_NETWORK, EXIT_USAGE

BV_RE = re.compile(r"BV[1-9A-HJ-NP-Za-km-z]{10}")
AV_RE = re.compile(r"(?:^|[/?&])av(\d+)", re.IGNORECASE)
PAGE_RE = re.compile(r"[?&]p=(\d+)")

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


def parse_video_input(raw):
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
    raise CliError(
        "INVALID_INPUT", f"无法识别的视频输入: {raw}",
        EXIT_USAGE, hint="支持 BV 号、av 号、视频链接或 b23.tv 短链",
    )


async def resolve_input(session, raw):
    parsed = parse_video_input(raw)
    if parsed["bvid"] or parsed["aid"]:
        return parsed
    url = parsed["url"]
    try:
        async with session.get(url, allow_redirects=True) as res:
            final_url = str(res.url)
    except Exception as e:  # noqa: BLE001
        raise CliError("NETWORK_ERROR", f"解析短链失败: {e}", EXIT_NETWORK)
    parsed = parse_video_input(final_url)
    if parsed["bvid"] or parsed["aid"]:
        return parsed
    raise CliError("INVALID_INPUT", f"短链未指向有效视频: {final_url}", EXIT_USAGE)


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
        if e.code in (-404, 62002, 62004, -400) or "不存在" in (e.message or "") or "不可访问" in (e.message or ""):
            raise CliError("VIDEO_NOT_FOUND", str(e), EXIT_NOT_FOUND)
        if e.code in (-101, -403):
            raise CliError("AUTH_REQUIRED", str(e), 3, hint="运行 `python -m cli auth login` 扫码登录")
        raise CliError("API_ERROR", str(e), EXIT_NETWORK)
    except (aiohttp.ClientError, TimeoutError, OSError) as e:
        raise CliError("NETWORK_ERROR", f"网络请求失败: {e}", EXIT_NETWORK)


def quality_list(codes):
    return [{"code": c, "name": quality_name(c)} for c in codes]


def resolve_download_dir(config):
    return os_expand(config.get("download_dir") or "")


def os_expand(path):
    import os
    return os.path.abspath(os.path.expanduser(path))


def parse_url_query(url):
    return urllib.parse.urlsplit(url).query
