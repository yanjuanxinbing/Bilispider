import os
import mmap
import time
import shutil
import asyncio
import hashlib
import html
import re
import urllib.parse
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)
REFERER = "https://www.bilibili.com/"
VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
PLAYURL_URL = "https://api.bilibili.com/x/player/wbi/playurl"
PLAYER_V2_URL = "https://api.bilibili.com/x/player/wbi/v2"
SEARCH_URL = "https://api.bilibili.com/x/web-interface/wbi/search/type"
SEARCH_TOTAL_CAP = 1000
REPLY_URL = "https://api.bilibili.com/x/v2/reply"
REPLY_REPLY_URL = "https://api.bilibili.com/x/v2/reply/reply"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class BiliApiError(Exception):
    def __init__(self, code, message, api="bilibili", hint=None, status=None):
        self.code = code
        self.message = message
        self.api = api
        self.hint = hint
        self.status = status
        super().__init__(f"{api} 请求失败({code}): {message}")


def build_headers():
    return {"User-Agent": USER_AGENT, "Referer": REFERER}


def create_session(cookies=None, limit=16):
    connector = aiohttp.TCPConnector(limit=limit)
    return aiohttp.ClientSession(
        connector=connector,
        headers=build_headers(),
        cookies=cookies or None,
        trust_env=True,  # 读取 HTTP(S)_PROXY / NO_PROXY 环境变量
    )


async def read_json(res, api="bilibili"):
    """解析响应并区分风控（412 / 非 JSON）与普通 HTTP 错误。"""
    status = res.status
    if status == 412:
        raise BiliApiError(412, "请求被 B 站风控拦截 (HTTP 412)", api,
                           hint="建议先登录（auth login）或更换网络/出口 IP 后重试", status=status)
    try:
        data = await res.json(content_type=None)
    except Exception:  # noqa: BLE001
        try:
            raw = await res.read()
            text = raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            text = ""
        snippet = " ".join(text.split())[:120]
        if status >= 400 or "<html" in text.lower() or "<!doctype" in text.lower():
            raise BiliApiError(
                status if status >= 400 else 412,
                f"非 JSON 响应 (HTTP {status}): {snippet or '空响应'}",
                api,
                hint="可能触发 B 站风控，建议先登录（auth login）或更换网络/出口 IP 后重试",
                status=status,
            )
        raise BiliApiError(status, f"响应 JSON 解析失败: {snippet or '空响应'}", api, status=status)
    if not isinstance(data, dict):
        raise BiliApiError(status, f"响应格式异常: {type(data).__name__}", api, status=status)
    if status >= 400 and data.get("code") is None:
        raise BiliApiError(status, f"HTTP {status} 响应", api, status=status)
    return data


async def get_json(session, url, params=None, api="bilibili"):
    async with session.get(url, params=params) as res:
        data = await read_json(res, api)
    code = data.get("code")
    if code not in (0, None):
        message = data.get("message") or "未知错误"
        if code in (-352, -412):
            raise BiliApiError(code, f"B 站风控校验失败: {message}", api,
                               hint="建议先登录（auth login）或更换网络/出口 IP 后重试")
        raise BiliApiError(code, message, api)
    return data


def _mixin_key(img_key, sub_key):
    raw = img_key + sub_key
    return "".join(raw[i] for i in MIXIN_KEY_ENC_TAB if i < len(raw))[:32]


def sign_wbi(params, img_key, sub_key):
    signed = {**params, "wts": int(time.time())}
    signed = {
        k: "".join(ch for ch in str(v) if ch not in "!'()*")
        for k, v in sorted(signed.items())
    }
    query = urllib.parse.urlencode(signed)
    signed["w_rid"] = hashlib.md5((query + _mixin_key(img_key, sub_key)).encode()).hexdigest()
    return signed


async def get_wbi_keys(session):
    async with session.get(NAV_URL) as res:
        data = await read_json(res, "nav")
    wbi = ((data or {}).get("data") or {}).get("wbi_img") or {}
    img_url = wbi.get("img_url") or ""
    sub_url = wbi.get("sub_url") or ""
    img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
    if not img_key or not sub_key:
        raise BiliApiError(-1, "获取 WBI 签名密钥失败", "nav")
    return img_key, sub_key


def sanitize_filename(name, max_len=150):
    name = "".join("_" if ch in r'<>:"/\|?*' or ord(ch) < 32 else ch for ch in str(name))
    name = name.strip().rstrip(". ")
    if not name:
        name = "video"
    if name.upper().split(".")[0] in RESERVED_NAMES:
        name = "_" + name
    if len(name) > max_len:
        name = name[:max_len].rstrip(". ")
    return name


def resolve_ffmpeg(explicit=None):
    candidates = [explicit, os.environ.get("FFMPEG_PATH")]
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)
    base = Path(__file__).resolve().parent
    candidates.extend([str(base / "ffmpeg.exe"), str(base / "ffmpeg")])
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return "ffmpeg"


def _dedup_urls(urls):
    seen = []
    for url in urls:
        if url and url not in seen:
            seen.append(url)
    return seen


async def fetch_video_info(session, bvid=None, aid=None, page=1, wbi=None):
    """获取视频信息、可用清晰度与 DASH 地址（不依赖 FastAPI）。"""
    params = {"bvid": bvid} if bvid else {"aid": aid}
    data = await get_json(session, VIEW_URL, params=params, api="视频信息")
    info = data.get("data")
    if not info:
        raise BiliApiError(-404, "视频不存在或不可访问", "视频信息")

    pages = info.get("pages") or []
    if not pages:
        raise BiliApiError(-404, "视频没有可用分P", "视频信息")
    if page < 1 or page > len(pages):
        raise BiliApiError(-400, f"分P超出范围（共 {len(pages)} P）", "视频信息")
    current = pages[page - 1]
    cid = current["cid"]

    play_params = {
        "bvid": info["bvid"],
        "cid": cid,
        "qn": 127,
        "fnval": 4048,
        "fnver": 0,
        "fourk": 1,
    }
    if wbi:
        play_params = sign_wbi(play_params, *wbi)
    play = await get_json(session, PLAYURL_URL, params=play_params, api="播放地址")
    play_data = play.get("data") or {}
    dash = play_data.get("dash")

    video_urls = {}
    audio_urls = []
    muxed = False
    if dash:
        audios = list(dash.get("audio") or [])
        dolby = ((dash.get("dolby") or {}).get("audio") or [])
        if isinstance(dolby, dict):
            dolby = [dolby]
        audios.extend(dolby)
        if audios:
            best_audio = max(audios, key=lambda a: a.get("bandwidth", 0))
            audio_urls = _dedup_urls([best_audio.get("baseUrl"), *(best_audio.get("backupUrl") or [])])
        chosen = {}
        order = []
        for video in dash.get("video") or []:
            qid = video["id"]
            if qid not in chosen:
                order.append(qid)
                chosen[qid] = video
            elif video.get("bandwidth", 0) > chosen[qid].get("bandwidth", 0):
                chosen[qid] = video
        for qid in order:
            video = chosen[qid]
            video_urls[qid] = _dedup_urls([video.get("baseUrl"), *(video.get("backupUrl") or [])])
    else:
        durl = play_data.get("durl") or []
        if not durl:
            raise BiliApiError(-404, "没有可用的视频流", "播放地址")
        qid = play_data.get("quality") or 16
        video_urls[qid] = _dedup_urls([durl[0].get("url"), *(durl[0].get("backupUrl") or [])])
        muxed = True  # durl 为音视频合并流，无需再合并音频

    qualities = list(video_urls.keys())
    return {
        "bvid": info["bvid"],
        "aid": info.get("aid"),
        "cid": cid,
        "title": info.get("title") or info["bvid"],
        "part_title": current.get("part") or "",
        "page": page,
        "pages_count": len(pages),
        "pages": [
            {
                "page": idx + 1,
                "cid": p.get("cid"),
                "title": p.get("part") or "",
                "duration": p.get("duration"),
            }
            for idx, p in enumerate(pages)
        ],
        "duration": info.get("duration") or current.get("duration") or 0,
        "owner": {
            "name": (info.get("owner") or {}).get("name"),
            "mid": (info.get("owner") or {}).get("mid"),
        },
        "audio_url": audio_urls[0] if audio_urls else None,
        "audio_urls": audio_urls,
        "video_urls": video_urls,
        "qualities": qualities,
        "muxed": muxed,
    }


_TAG_RE = re.compile(r"<[^>]+>")


def _clean_text(value):
    text = html.unescape(_TAG_RE.sub("", str(value or "")))
    return " ".join(text.split())


def format_duration(seconds):
    """把秒数格式化为 'M:SS' 或 'H:MM:SS'（秒补零）。"""
    total = max(int(seconds), 0)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_duration_text(text):
    """把 '3:45' / '01:02:03' 转成秒；非法值返回 0。"""
    raw = str(text or "").strip()
    if not raw:
        return 0
    try:
        parts = [int(p) for p in raw.split(":")]
    except ValueError:
        return 0
    if not 1 <= len(parts) <= 3:
        return 0
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def _keyword_tokens(keyword):
    text = str(keyword or "").lower()
    tokens = re.findall(r"[0-9a-z]+|[\u4e00-\u9fff]+", text)
    return tokens or ([text] if text.strip() else [])


async def search_videos(session, keyword, page=1, page_size=20, order="totalrank",
                        duration=0, wbi=None):
    """按关键词搜索视频（使用 wbi 搜索接口），返回标准化结果。"""
    if wbi is None:
        wbi = await get_wbi_keys(session)
    params = {
        "search_type": "video",
        "keyword": keyword,
        "page": page,
        "page_size": page_size,
        "order": order,
        "duration": duration,
    }
    data = await get_json(session, SEARCH_URL, params=sign_wbi(params, *wbi), api="搜索")
    payload = data.get("data") or {}
    raw_results = payload.get("result")
    if not isinstance(raw_results, list):
        raw_results = []

    results = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        if item.get("type") not in (None, "video"):
            continue
        bvid = item.get("bvid") or ""
        pubdate = item.get("pubdate")
        published_at = None
        if isinstance(pubdate, (int, float)) and pubdate > 0:
            published_at = datetime.fromtimestamp(pubdate, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        description = _clean_text(item.get("description") or item.get("desc"))
        if len(description) > 200:
            description = description[:200] + "..."
        title = _clean_text(item.get("title"))
        raw_duration_text = str(item.get("duration") or "")
        duration_seconds = parse_duration_text(raw_duration_text)
        results.append({
            "bvid": bvid,
            "aid": item.get("aid"),
            "title": title,
            "author": _clean_text(item.get("author")),
            "mid": item.get("mid"),
            "duration": duration_seconds,
            "duration_text": format_duration(duration_seconds) if duration_seconds or not raw_duration_text else raw_duration_text,
            "play": item.get("play"),
            "danmaku": item.get("danmaku"),
            "favorites": item.get("favorites"),
            "like": item.get("like"),
            "pubdate": pubdate,
            "published_at": published_at,
            "description": description,
            "url": f"https://www.bilibili.com/video/{bvid}" if bvid else (item.get("arcurl") or ""),
        })
    try:
        total = int(payload.get("numResults") or 0)
    except (TypeError, ValueError):
        total = 0
    tokens = _keyword_tokens(keyword)
    relevant = 0
    if tokens:
        for item in results:
            haystack = " ".join((
                item.get("title") or "",
                item.get("description") or "",
                item.get("author") or "",
            )).lower()
            if any(token in haystack for token in tokens):
                relevant += 1
    relevance = "low" if results and tokens and relevant == 0 else None
    return {
        "results": results,
        "total": total,
        "pages": payload.get("numPages") or 0,
        "page": page,
        "page_size": page_size,
        "order": order,
        "total_capped": total >= SEARCH_TOTAL_CAP,
        "relevance": relevance,
    }


async def fetch_video_brief(session, bvid=None, aid=None):
    """只获取视频标题等基础信息（评论等场景不必拉播放地址）。"""
    params = {"bvid": bvid} if bvid else {"aid": aid}
    data = await get_json(session, VIEW_URL, params=params, api="视频信息")
    info = data.get("data")
    if not info:
        raise BiliApiError(-404, "视频不存在或不可访问", "视频信息")
    return {
        "bvid": info.get("bvid") or "",
        "aid": info.get("aid"),
        "title": _clean_text(info.get("title")),
    }


def _normalize_reply(reply, include_preview=True, include_location=False):
    member = reply.get("member") or {}
    content = reply.get("content") or {}
    level_info = member.get("level_info") or {}
    ctime = reply.get("ctime")
    published_at = None
    if isinstance(ctime, (int, float)) and ctime > 0:
        published_at = datetime.fromtimestamp(ctime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    location = None
    if include_location:
        raw_location = (reply.get("reply_control") or {}).get("location")
        if isinstance(raw_location, str):
            location = raw_location.strip()
            for prefix in ("IP属地：", "IP属地:"):
                if location.startswith(prefix):
                    location = location[len(prefix):].strip()
                    break
            location = location or None

    message = str(content.get("message") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    pictures = [
        picture.get("img_src")
        for picture in (content.get("pictures") or [])
        if isinstance(picture, dict) and picture.get("img_src")
    ]
    item = {
        "rpid": reply.get("rpid"),
        "root": reply.get("root") or 0,
        "parent": reply.get("parent") or 0,
        "author": {
            "mid": member.get("mid") or reply.get("mid"),
            "name": member.get("uname") or "",
            "level": level_info.get("current_level"),
        },
        "message": message,
        "like": reply.get("like") or 0,
        "reply_count": reply.get("rcount") or 0,
        "ctime": ctime,
        "published_at": published_at,
    }
    if location:
        item["location"] = location
    if pictures:
        item["pictures"] = pictures
    if include_preview:
        nested = reply.get("replies")
        if isinstance(nested, list):
            item["replies"] = [
                _normalize_reply(child, include_preview=False, include_location=include_location)
                for child in nested
                if isinstance(child, dict)
            ]
    return item


def _extract_pinned_reply(payload):
    top = payload.get("top")
    if isinstance(top, dict) and top.get("content") and top.get("member"):
        return top
    upper = payload.get("upper")
    if isinstance(upper, dict):
        top = upper.get("top")
        if isinstance(top, dict) and top.get("content") and top.get("member"):
            return top
    return None


async def fetch_sub_replies(session, aid, root, limit=20, include_location=False):
    """拉取某条评论下的回复（最多 limit 条，每页上限 20）。"""
    results = []
    page = 1
    while len(results) < limit:
        page_size = min(20, limit - len(results))
        data = await get_json(
            session, REPLY_REPLY_URL,
            params={"type": 1, "oid": aid, "root": root, "pn": page, "ps": page_size},
            api="评论回复",
        )
        payload = data.get("data") or {}
        raw_replies = payload.get("replies") or []
        if not raw_replies:
            break
        for reply in raw_replies:
            if isinstance(reply, dict):
                results.append(_normalize_reply(
                    reply, include_preview=False, include_location=include_location,
                ))
        if len(raw_replies) < page_size:
            break
        page += 1
    return results[:limit]


async def fetch_comments(session, aid, sort="hot", page=1, page_size=20,
                         replies_limit=0, include_replies=True, include_location=False):
    """获取视频评论（主楼 + 楼中楼预览或指定数量的回复）。"""
    if not aid:
        raise BiliApiError(-400, "缺少 aid", "评论")
    sort_code = 0 if sort == "time" else 2
    data = await get_json(
        session, REPLY_URL,
        params={"type": 1, "oid": aid, "sort": sort_code, "pn": page, "ps": page_size},
        api="评论",
    )
    payload = data.get("data") or {}
    raw_replies = payload.get("replies") or []
    page_info = payload.get("page") or {}
    try:
        total = int(page_info.get("count") or 0)
    except (TypeError, ValueError):
        total = 0
    pages = (total + page_size - 1) // page_size if total and page_size else 0

    comments = [
        _normalize_reply(reply, include_preview=include_replies, include_location=include_location)
        for reply in raw_replies
        if isinstance(reply, dict)
    ]
    if replies_limit > 0 or include_replies:
        for comment in comments:
            comment.setdefault("replies", [])
    if replies_limit > 0:
        for comment in comments:
            if (comment.get("reply_count") or 0) > 0 and comment.get("rpid") is not None:
                comment["replies"] = await fetch_sub_replies(
                    session, aid, comment["rpid"], limit=replies_limit,
                    include_location=include_location,
                )

    pinned = _extract_pinned_reply(payload)
    pinned_comment = (
        _normalize_reply(pinned, include_preview=include_replies, include_location=include_location)
        if pinned else None
    )
    if pinned_comment is not None and (replies_limit > 0 or include_replies):
        pinned_comment.setdefault("replies", [])

    return {
        "comments": comments,
        "pinned": pinned_comment,
        "total": total,
        "pages": pages,
        "page": page,
        "page_size": page_size,
        "sort": sort,
    }


async def fetch_subtitles(session, bvid=None, aid=None, cid=None, wbi=None):
    """获取视频的字幕轨道列表（含字幕文件 URL）。"""
    if not cid:
        raise BiliApiError(-400, "缺少 cid", "字幕")
    if wbi is None:
        wbi = await get_wbi_keys(session)
    params = {"cid": cid}
    if bvid:
        params["bvid"] = bvid
    if aid is not None:
        params["aid"] = aid
    data = await get_json(session, PLAYER_V2_URL, params=sign_wbi(params, *wbi), api="字幕")
    sub = ((data.get("data") or {}).get("subtitle") or {})
    tracks = []
    for item in sub.get("subtitles") or []:
        url = item.get("subtitle_url") or ""
        if url.startswith("//"):
            url = "https:" + url
        elif url and not url.startswith(("http://", "https://")):
            url = "https://" + url.lstrip("/")
        lan = item.get("lan") or ""
        tracks.append({
            "lan": lan,
            "lan_doc": item.get("lan_doc") or "",
            "url": url,
            "ai_type": item.get("ai_type", 0),
            "is_ai": bool(item.get("ai_type")) or lan.startswith("ai-"),
        })
    return tracks


async def fetch_subtitle_body(session, url):
    """下载字幕 JSON 并标准化为 [{from, to, content}]。"""
    async with session.get(url) as res:
        data = await read_json(res, "字幕内容")
    body = data.get("body") if isinstance(data, dict) else data
    if not isinstance(body, list):
        raise BiliApiError(-1, "字幕内容格式异常: 缺少 body 列表", "字幕内容")
    segments = []
    for item in body:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if content is None:
            continue
        try:
            start = float(item.get("from") or 0)
            end = float(item.get("to") or 0)
        except (TypeError, ValueError):
            continue
        segments.append({"from": start, "to": end, "content": str(content)})
    return segments


async def _probe_total(session, url):
    """返回 (总字节数或 None, 是否支持 Range)。"""
    async with session.get(url, headers={"Range": "bytes=0-0"}) as res:
        content_range = res.headers.get("Content-Range")
        if res.status == 206 and content_range and "/" in content_range:
            total = content_range.rsplit("/", 1)[1]
            if total.isdigit():
                return int(total), True
        length = res.headers.get("Content-Length")
        if res.status == 200 and length and length.isdigit():
            return int(length), False
    return None, False


async def _download_stream(session, urls, part_path, on_progress):
    last_error = None
    for url in urls:
        try:
            async with session.get(url) as res:
                if res.status >= 400:
                    raise RuntimeError(f"HTTP {res.status}")
                length = res.headers.get("Content-Length")
                total = int(length) if length and length.isdigit() else 0
                downloaded = 0
                with open(part_path, "wb") as f:
                    async for chunk in res.content.iter_chunked(256 * 1024):
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total:
                            on_progress(min(int(downloaded / total * 100), 100))
            if total and downloaded != total:
                raise RuntimeError(f"下载不完整: {downloaded}/{total}")
            return
        except Exception as e:  # noqa: BLE001
            last_error = e
    raise RuntimeError(f"流式下载失败: {last_error}")


def ensure_media_file_mode(path):
    """下载的媒体文件不应带可执行位，统一设为 0644。"""
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


async def download_file(session, urls, file_path, callback=None, chunk_size=2 * 1024 * 1024,
                        retries=3, max_parallel=8):
    if isinstance(urls, str):
        urls = [urls]
    urls = _dedup_urls(urls)
    if not urls:
        raise RuntimeError("没有可用的下载地址")
    callback = callback or (lambda p: None)

    parent = os.path.dirname(os.path.abspath(file_path))
    os.makedirs(parent, exist_ok=True)
    part_path = file_path + ".part"

    total, supports_range = await _probe_total(session, urls[0])
    if not supports_range or not total:
        await _download_stream(session, urls, part_path, callback)
        os.replace(part_path, file_path)
        ensure_media_file_mode(file_path)
        callback(100)
        return file_path

    last_percent = [-1]

    def report(downloaded):
        percent = min(int(downloaded / total * 100), 99)
        if percent != last_percent[0]:
            last_percent[0] = percent
            callback(percent)

    downloaded = 0
    fd = None
    mm = None
    semaphore = asyncio.Semaphore(max_parallel)
    try:
        fd = os.open(part_path, os.O_CREAT | os.O_RDWR | os.O_TRUNC)
        os.close(fd)
        fd = None
        with open(part_path, "r+b") as f:
            f.truncate(total)
        fd = os.open(part_path, os.O_RDWR)
        mm = mmap.mmap(fd, total, access=mmap.ACCESS_WRITE)

        async def download_chunk(start, end):
            nonlocal downloaded
            expected = end - start + 1
            error = None
            for attempt in range(retries + 1):
                url = urls[attempt % len(urls)]
                try:
                    async with semaphore:
                        headers = {"Range": f"bytes={start}-{end}"}
                        async with session.get(url, headers=headers) as res:
                            if res.status not in (200, 206):
                                raise RuntimeError(f"HTTP {res.status}")
                            if res.status == 200 and total > expected:
                                raise RuntimeError("服务端忽略 Range")
                            pos = start
                            async for piece in res.content.iter_any():
                                if pos + len(piece) > end + 1:
                                    raise RuntimeError("chunk 长度超出预期")
                                mm[pos:pos + len(piece)] = piece
                                pos += len(piece)
                                downloaded += len(piece)
                                report(downloaded)
                            if pos != end + 1:
                                raise RuntimeError(f"chunk 不完整: {pos - start}/{expected}")
                    return
                except Exception as e:  # noqa: BLE001
                    error = e
                    if attempt < retries:
                        await asyncio.sleep(min(2 ** attempt, 5))
            raise RuntimeError(f"分片下载失败({start}-{end}): {error}")

        tasks = []
        for start in range(0, total, chunk_size):
            end = min(start + chunk_size - 1, total - 1)
            tasks.append(download_chunk(start, end))
        await asyncio.gather(*tasks)
        mm.flush()
        mm.close()
        mm = None
        os.close(fd)
        fd = None
        os.replace(part_path, file_path)
        ensure_media_file_mode(file_path)
        callback(100)
        return file_path
    except Exception as e:
        raise RuntimeError(f"下载文件失败: {e}") from e
    finally:
        if mm is not None:
            mm.close()
        if fd is not None:
            os.close(fd)
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except OSError:
                pass


def mux_video_audio(video_path, audio_path, output_path, ffmpeg="ffmpeg"):
    tmp_output = f"{output_path}.tmp.mp4"
    cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-i", video_path, "-i", audio_path,
        "-c", "copy", tmp_output,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 合并失败: {(proc.stderr or '').strip()[:500]}")
        os.replace(tmp_output, output_path)
        ensure_media_file_mode(output_path)
    finally:
        if os.path.exists(tmp_output):
            try:
                os.remove(tmp_output)
            except OSError:
                pass


class Downloader:
    """保持与 main.py 兼容的旧接口，内部复用新的公共函数。"""

    def __init__(self, callback, ffmpeg=None):
        self.callback = callback
        self.session = None
        self.table = str.maketrans(r'\/:"*?<>|', '_________')
        self.ffmpeg = resolve_ffmpeg(ffmpeg)
        self._wbi = None
        self.info = None
        self.title = ""
        self.audio_url = None
        self.video_urls = {}

    async def load(self, bv, p):
        try:
            if self.session is None:
                raise RuntimeError("session 尚未初始化")
            if self._wbi is None:
                self._wbi = await get_wbi_keys(self.session)
            info = await fetch_video_info(self.session, bvid=bv, page=p, wbi=self._wbi)
        except Exception as e:
            raise Exception(f"获取视频信息失败: {e}")
        self.info = info
        self.audio_url = info["audio_url"]
        self.video_urls = {q: urls[0] for q, urls in info["video_urls"].items()}
        title = info["part_title"] if info["pages_count"] > 1 else info["title"]
        self.title = title.translate(self.table)
        return list(info["qualities"])

    def _dedup(self, sink):
        state = {'last': None}

        def report(percentage):
            if percentage == state['last']:
                return
            state['last'] = percentage
            sink(percentage)

        return report

    async def audio_download(self, dir):
        try:
            os.makedirs(dir, exist_ok=True)
            path = os.path.join(dir, f"{self.title}.m4a")
            report = self._dedup(lambda p: self.callback(p, self.title))
            await download_file(self.session, self.info["audio_urls"], path, report)
            return path
        except Exception as e:
            self.callback(0, f"下载失败: {e}")

    async def video_download(self, dir, quality):
        audio_tmp = None
        video_tmp = None
        try:
            os.makedirs(dir, exist_ok=True)
            video = os.path.join(dir, f"{self.title}.mp4")
            report = self._dedup(lambda p: self.callback(p, self.title))
            quality_urls = self.info["video_urls"][quality]
            if self.info.get("muxed"):
                await download_file(self.session, quality_urls, video, report)
                self.callback(100, self.title)
                return video

            audio_tmp = os.path.join(dir, f"{self.title}_temp.m4a")
            video_tmp = os.path.join(dir, f"{self.title}_temp.mp4")
            ap = 0
            vp = 0

            def progress_wrapper(p, file_type):
                nonlocal ap, vp
                if file_type == 'audio':
                    ap = p
                else:
                    vp = p
                report(min((ap + vp) // 2, 99))

            tasks = [
                download_file(self.session, self.info["audio_urls"], audio_tmp,
                              lambda p: progress_wrapper(p, 'audio')),
                download_file(self.session, quality_urls, video_tmp,
                              lambda p: progress_wrapper(p, 'video')),
            ]
            await asyncio.gather(*tasks)
            mux_video_audio(video_tmp, audio_tmp, video, self.ffmpeg)
            self.callback(100, self.title)
            return video
        except Exception as e:
            self.callback(0, f"下载失败: {e}")
        finally:
            for tmp in (audio_tmp, video_tmp):
                if tmp and os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
