import html
import json
import re
import urllib.parse

import aiohttp

from ..errors import CliError, EXIT_AUTH, EXIT_NETWORK, EXIT_NOT_FOUND, EXIT_USAGE
from . import auth

API_BASE = "https://app-api.pixiv.net"
DESCRIPTION_LIMIT = 1000

SEARCH_TYPES = ("illust", "manga", "ugoira", "all")
SEARCH_SORTS = ("date_desc", "date_asc", "popular_desc")
R18_MODES = ("hide", "show", "only")

_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)


def create_api_session():
    return aiohttp.ClientSession(
        headers={
            "User-Agent": auth.UA,
            "App-OS": "ios",
            "App-OS-Version": "14.6",
            "Accept-Language": "zh-CN",
        },
        connector=aiohttp.TCPConnector(limit=16),
        trust_env=True,
    )


def create_download_session():
    return aiohttp.ClientSession(
        headers={
            "User-Agent": auth.UA,
            "Referer": "https://www.pixiv.net/",
            "App-OS": "ios",
            "App-OS-Version": "14.6",
        },
        connector=aiohttp.TCPConnector(limit=8),
        trust_env=True,
    )


def parse_illust_input(raw):
    text = (raw or "").strip()
    if not text:
        raise CliError("INVALID_INPUT", "作品输入不能为空", EXIT_USAGE,
                       hint="支持作品 ID、pixiv:<id> 或 https://www.pixiv.net/artworks/<id>")
    if text.lower().startswith("pixiv:"):
        value = text.split(":", 1)[1].strip()
        if value.isdigit():
            return int(value)
        raise CliError("INVALID_INPUT", f"无效的作品 ID: {raw}", EXIT_USAGE,
                       hint="示例: pixiv:123456")
    if text.isdigit():
        return int(text)
    if text.startswith(("http://", "https://")):
        parts = urllib.parse.urlsplit(text)
        host = (parts.hostname or "").lower()
        if not (host == "pixiv.net" or host.endswith(".pixiv.net")):
            raise CliError(
                "INVALID_INPUT", f"不支持的 Pixiv 链接域名: {host or text}", EXIT_USAGE,
                hint="仅支持 pixiv.net 作品链接，或直接提供作品 ID",
            )
        match = re.search(r"/artworks/(\d+)", parts.path)
        if match:
            return int(match.group(1))
        query = urllib.parse.parse_qs(parts.query)
        for key in ("illust_id", "id"):
            values = query.get(key) or []
            if values and str(values[0]).isdigit():
                return int(values[0])
        raise CliError("INVALID_INPUT", f"无法从链接中解析作品 ID: {text}", EXIT_USAGE,
                       hint="示例: https://www.pixiv.net/artworks/123456")
    raise CliError("INVALID_INPUT", f"无法识别的作品输入: {raw}", EXIT_USAGE,
                   hint="支持作品 ID、pixiv:<id> 或 https://www.pixiv.net/artworks/<id>")


def _error_message(payload):
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("user_message") or err.get("message") or err.get("reason") or "")
    if isinstance(err, str):
        return str(payload.get("error_description") or payload.get("message") or err)
    return str(
        payload.get("error_description") or payload.get("message") or payload.get("user_message") or ""
    )


def _handle_response(status, payload, text, api):
    if not isinstance(payload, dict):
        snippet = " ".join(text.split())[:120]
        if status == 403:
            raise CliError(
                "RISK_CONTROL", f"Pixiv 返回非 JSON 响应（HTTP {status}, {api}）: {snippet or '空响应'}",
                EXIT_NETWORK, hint="可能触发 Pixiv 风控或网络/代理异常，建议更换网络或代理后重试",
            )
        raise CliError(
            "PIXIV_API_ERROR", f"Pixiv 返回非 JSON 响应（HTTP {status}, {api}）: {snippet or '空响应'}",
            EXIT_NETWORK, hint="检查网络/代理或稍后重试",
        )

    err_flag = payload.get("error")
    if status == 200 and not err_flag:
        return payload

    message = _error_message(payload) or f"HTTP {status}"
    low = message.lower()
    reason = ""
    if isinstance(err_flag, dict):
        reason = str(err_flag.get("reason") or "").lower()

    if status == 401:
        raise CliError(
            "AUTH_REQUIRED", f"Pixiv 登录已失效（{api}）: {message}", EXIT_AUTH,
            hint="运行 `bili pixiv auth login` 重新登录",
            details={"api": api, "status": status},
        )
    if status == 403:
        if any(k in low for k in ("login", "ログイン", "認証", "auth")) or any(
            k in reason for k in ("login", "auth")
        ):
            raise CliError(
                "AUTH_REQUIRED", f"Pixiv 需要登录或无权访问（{api}）: {message}", EXIT_AUTH,
                hint="运行 `bili pixiv auth login` 登录，并确认账号可查看该作品（R-18 需在 Pixiv 设置中开启）",
                details={"api": api, "status": status},
            )
        raise CliError(
            "ACCESS_DENIED", f"Pixiv 拒绝访问（{api}）: {message}", EXIT_NOT_FOUND,
            hint="该作品受限（可能需要登录、开启 R-18 显示或属于会员限定）",
            details={"api": api, "status": status},
        )
    if status == 404:
        raise CliError(
            "PIXIV_NOT_FOUND", f"Pixiv 资源不存在（{api}）: {message}", EXIT_NOT_FOUND,
            details={"api": api, "status": status},
        )
    if status == 429:
        raise CliError(
            "RATE_LIMITED", f"Pixiv 请求过于频繁（{api}）", EXIT_NETWORK,
            hint="稍后重试，降低请求频率", details={"api": api, "status": status},
        )
    if "premium" in low or "会员" in message or "premium_only" in reason:
        raise CliError(
            "PREMIUM_REQUIRED", f"该操作需要 Pixiv 会员（{api}）: {message}", EXIT_NOT_FOUND,
            hint="例如 popular_desc 排序需要会员，可改用 date_desc",
            details={"api": api, "status": status},
        )
    if status == 400:
        raise CliError(
            "INVALID_INPUT", f"Pixiv 请求参数被拒绝（{api}）: {message}", EXIT_NOT_FOUND,
            details={"api": api, "status": status},
        )
    raise CliError(
        "PIXIV_API_ERROR", f"Pixiv 接口错误（{api}, HTTP {status}）: {message}", EXIT_NETWORK,
        hint="检查网络/代理或稍后重试", details={"api": api, "status": status},
    )


async def _do_get(session, path, params, token, api):
    try:
        async with session.get(
            API_BASE + path, params=params,
            headers={"Authorization": f"Bearer {token}"},
        ) as res:
            status = res.status
            raw = await res.read()
    except Exception as e:  # noqa: BLE001
        if isinstance(e, (aiohttp.ClientError, TimeoutError, OSError)):
            raise CliError(
                "NETWORK_ERROR", f"Pixiv {api}请求失败: {e}", EXIT_NETWORK,
                hint="检查网络或代理设置（HTTP(S)_PROXY）",
            ) from e
        raise
    text = raw.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
    except Exception:  # noqa: BLE001
        payload = None
    return status, payload, text


async def api_get(session, path, params=None, api="Pixiv"):
    token, _tokens = await auth.get_valid_token(session)
    for attempt in range(2):
        status, payload, text = await _do_get(session, path, params, token, api)
        if status == 401 and attempt == 0:
            token, _tokens = await auth.get_valid_token(session, force=True)
            continue
        return _handle_response(status, payload, text, api)
    return _handle_response(401, None, "", api)


def clean_caption(caption):
    if not caption:
        return ""
    text = _BR_RE.sub("\n", str(caption))
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _tag_names(tags):
    names = []
    for tag in tags or []:
        if isinstance(tag, dict):
            name = tag.get("name")
        else:
            name = str(tag)
        if name and name not in names:
            names.append(str(name))
    return names


def _normalize_user(raw):
    raw = raw if isinstance(raw, dict) else {}
    return auth.normalize_user(raw)


def normalize_illust_item(item):
    user = _normalize_user(item.get("user") or {})
    image_urls = item.get("image_urls") or {}
    item_id = item.get("id")
    try:
        item_id_int = int(item_id)
    except (TypeError, ValueError):
        item_id_int = item_id
    return {
        "id": item_id_int,
        "title": item.get("title") or "",
        "type": item.get("type") or "illust",
        "user": user,
        "tags": _tag_names(item.get("tags")),
        "page_count": item.get("page_count") or 1,
        "width": item.get("width"),
        "height": item.get("height"),
        "bookmark_count": item.get("total_bookmarks") or 0,
        "view_count": item.get("total_view") or 0,
        "create_date": item.get("create_date"),
        "x_restrict": item.get("x_restrict") or 0,
        "ai_type": item.get("illust_ai_type"),
        "thumbnail": image_urls.get("medium") or image_urls.get("large") or image_urls.get("square_medium") or "",
        "url": f"https://www.pixiv.net/artworks/{item_id}",
    }


def _matches_filters(item, illust_type, r18, min_width, min_height):
    if illust_type and illust_type != "all":
        if (item.get("type") or "illust") != illust_type:
            return False
    x_restrict = item.get("x_restrict") or 0
    if r18 == "hide" and x_restrict != 0:
        return False
    if r18 == "only" and x_restrict == 0:
        return False
    if min_width and (item.get("width") or 0) < min_width:
        return False
    if min_height and (item.get("height") or 0) < min_height:
        return False
    return True


def _next_offset(next_url):
    if not next_url:
        return None
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(next_url).query)
        values = query.get("offset") or []
        if values and str(values[0]).isdigit():
            return int(values[0])
    except Exception:  # noqa: BLE001
        pass
    return None


async def search_illust(session, keyword, page=1, limit=20, illust_type="illust",
                        sort="date_desc", r18="hide", min_width=None, min_height=None):
    offset = (page - 1) * limit
    params = {
        "word": keyword,
        "search_target": "partial_match_for_tags",
        "sort": sort,
    }
    if r18 == "hide":
        params["filter"] = "for_ios"
    if offset:
        params["offset"] = offset
    payload = await api_get(session, "/v1/search/illust", params, "搜索")
    raw_illusts = payload.get("illusts") or []
    raw_illusts = [item for item in raw_illusts if isinstance(item, dict)]
    filtered = [
        normalize_illust_item(item)
        for item in raw_illusts
        if _matches_filters(item, illust_type, r18, min_width, min_height)
    ]
    results = filtered[:limit]
    next_url = payload.get("next_url")
    has_more = bool(next_url) or len(raw_illusts) > limit
    next_offset = offset + limit if has_more else None
    return {
        "results": results,
        "page": page,
        "page_size": limit,
        "has_more": has_more,
        "next_offset": next_offset,
        "raw_count": len(raw_illusts),
    }


def _page_urls(image_urls, single_page=None):
    image_urls = image_urls if isinstance(image_urls, dict) else {}
    single_page = single_page if isinstance(single_page, dict) else {}
    original = single_page.get("original_image_url") or image_urls.get("original") or ""
    return {
        "original": original,
        "regular": image_urls.get("large") or original,
        "small": image_urls.get("medium") or "",
        "thumb": image_urls.get("square_medium") or "",
    }


def normalize_detail(illust):
    user = _normalize_user(illust.get("user") or {})
    illust_type = illust.get("type") or "illust"
    caption = clean_caption(illust.get("caption"))
    caption_length = len(caption)
    description_truncated = caption_length > DESCRIPTION_LIMIT
    description = caption[:DESCRIPTION_LIMIT] if description_truncated else caption

    pages = []
    if illust_type != "ugoira":
        meta_pages = illust.get("meta_pages") or []
        if isinstance(meta_pages, list) and meta_pages:
            for index, page in enumerate(meta_pages, 1):
                page = page if isinstance(page, dict) else {}
                pages.append({
                    "page": index,
                    "width": page.get("width"),
                    "height": page.get("height"),
                    "urls": _page_urls(page.get("image_urls") or {}),
                })
        else:
            pages.append({
                "page": 1,
                "width": illust.get("width"),
                "height": illust.get("height"),
                "urls": _page_urls(
                    illust.get("image_urls") or {},
                    illust.get("meta_single_page") or {},
                ),
            })

    illust_id = illust.get("id")
    try:
        illust_id_int = int(illust_id)
    except (TypeError, ValueError):
        illust_id_int = illust_id
    return {
        "id": illust_id_int,
        "title": illust.get("title") or "",
        "type": illust_type,
        "user": user,
        "tags": _tag_names(illust.get("tags")),
        "description": description,
        "description_truncated": description_truncated,
        "description_length": caption_length,
        "width": illust.get("width"),
        "height": illust.get("height"),
        "page_count": illust.get("page_count") or len(pages) or 1,
        "create_date": illust.get("create_date"),
        "x_restrict": illust.get("x_restrict") or 0,
        "sanity_level": illust.get("sanity_level"),
        "ai_type": illust.get("illust_ai_type"),
        "bookmark_count": illust.get("total_bookmarks") or 0,
        "view_count": illust.get("total_view") or 0,
        "comment_count": illust.get("total_comments") or 0,
        "is_bookmarked": bool(illust.get("is_bookmarked")),
        "pages": pages,
        "url": f"https://www.pixiv.net/artworks/{illust_id}",
    }


def _normalize_ugoira(meta_payload):
    meta = (meta_payload or {}).get("ugoira_metadata") or {}
    zip_urls = meta.get("zip_urls") or {}
    if isinstance(zip_urls, str):
        zip_url = zip_urls
    else:
        zip_url = zip_urls.get("medium") or next(
            (value for value in zip_urls.values() if value), None,
        )
    frames = []
    for frame in meta.get("frames") or []:
        if isinstance(frame, dict) and frame.get("file"):
            try:
                delay = int(frame.get("delay") or 0)
            except (TypeError, ValueError):
                delay = 0
            frames.append({"file": str(frame["file"]), "delay": delay})
    return {"zip_url": zip_url, "frames": frames}


async def fetch_illust_detail(session, illust_id):
    payload = await api_get(session, "/v1/illust/detail", {"illust_id": int(illust_id)}, "作品详情")
    illust = payload.get("illust") or {}
    if not illust:
        raise CliError("PIXIV_NOT_FOUND", f"作品不存在: {illust_id}", EXIT_NOT_FOUND,
                       details={"id": int(illust_id)})
    detail = normalize_detail(illust)
    if detail["type"] == "ugoira":
        meta_payload = await api_get(
            session, "/v1/ugoira/metadata", {"illust_id": int(illust_id)}, "动图信息",
        )
        detail["ugoira"] = _normalize_ugoira(meta_payload)
    return detail


async def fetch_user_detail(session, user_id):
    payload = await api_get(session, "/v1/user/detail", {"user_id": user_id}, "用户信息")
    return _normalize_user(payload.get("user") or {})
