import argparse
import sys
import time
from pathlib import Path

from downloader import download_file, resolve_ffmpeg

from ..auth import is_network_error, render_qr_file
from ..config import home, load_config
from ..errors import (
    CliError,
    EXIT_AUTH,
    EXIT_DOWNLOAD,
    EXIT_GENERAL,
    EXIT_NETWORK,
    EXIT_USAGE,
)
from ..output import Progress, log
from . import api, auth, download


# ---------- search ----------

async def cmd_pixiv_search(args):
    keyword = (args.keyword or "").strip()
    if not keyword:
        raise CliError("INVALID_INPUT", "搜索关键词不能为空", EXIT_USAGE)
    if args.page < 1:
        raise CliError("INVALID_INPUT", "page 必须 >= 1", EXIT_USAGE)
    if not 1 <= args.limit <= 30:
        raise CliError("INVALID_INPUT", "limit 必须在 1-30 之间", EXIT_USAGE)
    if args.min_width is not None and args.min_width < 1:
        raise CliError("INVALID_INPUT", "min-width 必须 >= 1", EXIT_USAGE)
    if args.min_height is not None and args.min_height < 1:
        raise CliError("INVALID_INPUT", "min-height 必须 >= 1", EXIT_USAGE)

    async with api.create_api_session() as session:
        data = await api.search_illust(
            session, keyword,
            page=args.page, limit=args.limit, illust_type=args.type,
            sort=args.sort, r18=args.r18,
            min_width=args.min_width, min_height=args.min_height,
        )

    results = data["results"]
    payload = {
        "ok": True,
        "keyword": keyword,
        "type": args.type,
        "sort": args.sort,
        "r18": args.r18,
        "page": data["page"],
        "page_size": data["page_size"],
        "has_more": data["has_more"],
        "next_offset": data["next_offset"],
        "results_count": len(results),
        "results": results,
    }
    if not results:
        if args.sort == "popular_desc":
            payload["hint"] = (
                "popular_desc 排序需要 Pixiv 会员，可能无结果；可改用 date_desc，"
                "或放宽 --type/--r18/--min-width/--min-height 过滤条件"
            )
        else:
            payload["hint"] = "未找到作品，可尝试更换关键词或放宽过滤条件（--type/--r18/--min-width/--min-height）"
    return payload


# ---------- info ----------

async def cmd_pixiv_info(args):
    illust_id = api.parse_illust_input(args.input)
    async with api.create_api_session() as session:
        detail = await api.fetch_illust_detail(session, illust_id)
    return {"ok": True, **detail}


# ---------- download ----------

async def cmd_pixiv_download(args):
    cfg = load_config()
    quality = download.parse_quality(
        args.quality if args.quality is not None else cfg.get("pixiv_quality", "original")
    )
    ugoira_format = download.parse_ugoira_format(
        args.ugoira_format if args.ugoira_format is not None else cfg.get("pixiv_ugoira_format", "gif")
    )
    started = time.monotonic()

    illust_id = api.parse_illust_input(args.input)
    async with api.create_api_session() as session:
        detail = await api.fetch_illust_detail(session, illust_id)

    is_ugoira = detail.get("type") == "ugoira"
    if is_ugoira:
        plans = [download.plan_ugoira_file(detail, ugoira_format, args.out, cfg)]
        quality_used = "original"
    else:
        page_count = len(detail.get("pages") or []) or detail.get("page_count") or 0
        selected_pages = download.parse_pages(args.pages, page_count)
        plans = download.plan_illust_files(detail, quality, selected_pages, args.out, cfg)
        quality_used = quality

    artist = (detail.get("user") or {}).get("name") or ""

    if args.dry_run:
        files = [
            {
                "page": plan["page"],
                "file": plan["file"],
                "exists": Path(plan["file"]).exists(),
                "ext": plan["ext"],
                "width": plan.get("width"),
                "height": plan.get("height"),
            }
            for plan in plans
        ]
        result = {
            "ok": True,
            "dry_run": True,
            "id": detail["id"],
            "title": detail["title"],
            "artist": artist,
            "type": detail["type"],
            "quality": quality_used,
            "files": files,
            "url": detail["url"],
        }
        if is_ugoira:
            result["ugoira_format"] = ugoira_format
        return result

    existing = [plan["file"] for plan in plans if Path(plan["file"]).exists()]
    if existing and not args.force:
        raise CliError(
            "FILE_EXISTS", f"目标文件已存在: {existing[0]}", EXIT_GENERAL,
            hint="使用 --force 覆盖，或用 -o 指定其他路径",
            details={"file": existing[0], "files": existing},
        )

    for plan in plans:
        Path(plan["file"]).parent.mkdir(parents=True, exist_ok=True)

    ffmpeg = resolve_ffmpeg(args.ffmpeg or cfg.get("ffmpeg"))
    if is_ugoira and ugoira_format != "zip" and not download.ffmpeg_available(ffmpeg):
        raise CliError(
            "FFMPEG_NOT_FOUND", f"找不到 ffmpeg: {ffmpeg}", EXIT_GENERAL,
            hint="安装 ffmpeg 并加入 PATH，或 `bili config set ffmpeg <路径>`",
        )

    progress = Progress(args.quiet)
    files = []
    try:
        async with api.create_download_session() as dl_session:
            if is_ugoira:
                plan = plans[0]
                await download.download_ugoira_file(
                    dl_session, plan, ugoira_format, ffmpeg, progress,
                )
                target = Path(plan["file"])
                files.append({
                    "page": 1,
                    "file": plan["file"],
                    "size": target.stat().st_size if target.exists() else 0,
                    "ext": ugoira_format,
                })
            else:
                multi = len(plans) > 1
                for plan in plans:
                    key = f"p{plan['page']}" if multi else "download"
                    await download_file(
                        dl_session, plan["url"], plan["file"],
                        lambda percent, k=key: progress.update(k, percent),
                    )
                    target = Path(plan["file"])
                    files.append({
                        "page": plan["page"],
                        "file": plan["file"],
                        "size": target.stat().st_size if target.exists() else 0,
                        "width": plan.get("width"),
                        "height": plan.get("height"),
                        "ext": plan["ext"],
                    })
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        if is_network_error(e):
            raise CliError("NETWORK_ERROR", f"下载失败: {e}", EXIT_NETWORK)
        raise CliError("DOWNLOAD_FAILED", f"下载失败: {e}", EXIT_DOWNLOAD)
    finally:
        progress.finish()

    result = {
        "ok": True,
        "id": detail["id"],
        "title": detail["title"],
        "artist": artist,
        "type": detail["type"],
        "quality": quality_used,
        "pages_downloaded": len(files),
        "files": files,
        "elapsed": round(time.monotonic() - started, 2),
    }
    if is_ugoira:
        result["ugoira_format"] = ugoira_format
    return result


# ---------- auth ----------

async def cmd_pixiv_auth_login(args):
    if args.code:
        async with api.create_api_session() as session:
            tokens = await auth.exchange_code(session, args.code)
        return {
            "ok": True,
            "step": "done",
            "logged_in": True,
            "user": tokens.get("user") or {},
            "tokens_file": auth.tokens_path(),
            "expires_at": tokens.get("expires_at"),
        }

    state = auth.start_login()
    qr_txt = home() / "pixiv" / "pixiv_login_qr.txt"
    qr_png_default = home() / "pixiv" / "pixiv_login_qr.png"
    qr_file, ascii_art, qr_png = render_qr_file(
        state["url"],
        qr_file=str(qr_txt),
        png_file=args.qr_png or str(qr_png_default),
    )
    quiet = args.quiet
    if not quiet and (sys.stderr.isatty() or not args.json):
        print(ascii_art, file=sys.stderr)
    if not quiet:
        png_hint = f"，PNG 二维码: {qr_png}" if qr_png else ""
        log(
            f"请在浏览器/手机打开登录链接（{state['expires_in']}s 内有效），"
            f"二维码已保存到 {qr_file}{png_hint}",
            quiet,
        )
        log(
            "登录完成后，把浏览器跳转到的 pixiv:// 链接（或其中的 code）传给 "
            "`bili pixiv auth login --code <...>`",
            quiet,
        )
    return {
        "ok": True,
        "step": "awaiting_code",
        "url": state["url"],
        "qr_png": qr_png,
        "qr_file": str(qr_file),
        "pending_file": state["pending_file"],
        "expires_in": state["expires_in"],
        "next": "bili pixiv auth login --code '<redirect_url_or_code>'",
    }


async def cmd_pixiv_auth_status(args):
    async with api.create_api_session() as session:
        _token, tokens = await auth.get_valid_token(session)
        user = tokens.get("user") or {}
        user_id = user.get("id")
        if user_id is None:
            raise CliError(
                "AUTH_REQUIRED", "登录信息缺少用户 ID", EXIT_AUTH,
                hint="运行 `bili pixiv auth login` 重新登录",
            )
        user = await api.fetch_user_detail(session, user_id)
    return {
        "ok": True,
        "logged_in": True,
        "user": user,
        "tokens_file": auth.tokens_path(),
        "expires_at": tokens.get("expires_at"),
    }


async def cmd_pixiv_auth_logout(args):
    tokens_file, removed_tokens, pending_file, removed_pending = auth.logout()
    return {
        "ok": True,
        "logged_out": True,
        "removed": removed_tokens,
        "tokens_file": tokens_file,
        "pending_removed": removed_pending,
    }


# ---------- parser ----------

def add_pixiv_parser(sub):
    p_pixiv = sub.add_parser("pixiv", help="Pixiv 插画搜索、详情与下载")
    pixiv_sub = p_pixiv.add_subparsers(dest="pixiv_command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="单行 JSON 输出（错误/登录提示等）")

    p_search = pixiv_sub.add_parser("search", parents=[common], help="搜索插画/漫画/动图")
    p_search.add_argument("keyword", help="搜索关键词")
    p_search.add_argument("--page", type=int, default=1, help="页码（默认 1，从 1 开始）")
    p_search.add_argument("--limit", type=int, default=20, help="每页条数（1-30，默认 20）")
    p_search.add_argument("--type", choices=api.SEARCH_TYPES, default="illust",
                          help="作品类型过滤：illust 插画（默认）/ manga 漫画 / ugoira 动图 / all 全部")
    p_search.add_argument("--sort", choices=api.SEARCH_SORTS, default="date_desc",
                          help="排序：date_desc 最新 / date_asc 最早 / popular_desc 热门（需会员）")
    p_search.add_argument("--r18", choices=api.R18_MODES, default="hide",
                          help="R-18 过滤：hide 隐藏（默认）/ show 包含 / only 仅 R-18")
    p_search.add_argument("--min-width", type=int, default=None, help="最小宽度（像素）")
    p_search.add_argument("--min-height", type=int, default=None, help="最小高度（像素）")
    p_search.set_defaults(func=cmd_pixiv_search)

    p_info = pixiv_sub.add_parser("info", parents=[common], help="查看作品详情、分页与标签")
    p_info.add_argument("input", help="作品 ID、pixiv:<id> 或 pixiv.net 作品链接")
    p_info.set_defaults(func=cmd_pixiv_info)

    p_dl = pixiv_sub.add_parser("download", parents=[common], help="下载插画/漫画/动图")
    p_dl.add_argument("input", help="作品 ID、pixiv:<id> 或 pixiv.net 作品链接")
    p_dl.add_argument("--pages", default="all",
                      help="要下载的页码（默认 all；示例 1,3-5，页码从 1 开始）")
    p_dl.add_argument("--quality", default=None,
                      help="画质：original（默认）/regular/small/thumb")
    p_dl.add_argument("--ugoira-format", choices=download.UGOIRA_FORMATS, default=None,
                      help="动图输出格式：gif（默认）/webp/mp4/zip")
    p_dl.add_argument("-o", "--out", default=None, help="输出目录或文件路径")
    p_dl.add_argument("--force", action="store_true", help="覆盖已存在的文件")
    p_dl.add_argument("--dry-run", action="store_true", help="只解析，不实际下载")
    p_dl.add_argument("--quiet", action="store_true", help="不输出进度日志")
    p_dl.add_argument("--ffmpeg", default=None, help="指定 ffmpeg 可执行文件路径")
    p_dl.set_defaults(func=cmd_pixiv_download)

    p_auth = pixiv_sub.add_parser("auth", help="Pixiv 登录态管理（OAuth PKCE）")
    auth_sub = p_auth.add_subparsers(dest="pixiv_auth_command", required=True)

    p_login = auth_sub.add_parser("login", parents=[common], help="生成登录链接或提交回调 code")
    p_login.add_argument("--code", default=None,
                         help="浏览器跳转后的 pixiv:// 回调 URL 或其中的 code")
    p_login.add_argument("--qr-png", default=None, help="PNG 二维码输出路径")
    p_login.add_argument("--quiet", action="store_true", help="不打印二维码和提示")
    p_login.set_defaults(func=cmd_pixiv_auth_login)

    p_status = auth_sub.add_parser("status", parents=[common], help="查看登录状态")
    p_status.set_defaults(func=cmd_pixiv_auth_status)

    p_logout = auth_sub.add_parser("logout", parents=[common], help="删除本地 Pixiv token")
    p_logout.set_defaults(func=cmd_pixiv_auth_logout)

    return p_pixiv
