import argparse
import asyncio
import sys
import time
from pathlib import Path

from downloader import download_file

from ..auth import is_network_error, render_qr_file
from ..config import home, load_config
from ..errors import (
    CliError,
    EXIT_AUTH,
    EXIT_DOWNLOAD,
    EXIT_NETWORK,
    EXIT_USAGE,
)
from ..output import Progress, emit_line, log
from . import get_provider
from .base import (
    build_track_filename,
    clear_source_cookies,
    cookie_store_path,
    load_source_cookies,
    parse_quality,
    save_source_cookies,
)


def _provider_for(args, cfg):
    name = args.source or cfg.get("music_source") or "netease"
    return get_provider(name)


def _network_error(label, exc):
    if is_network_error(exc):
        return CliError("NETWORK_ERROR", f"{label}失败: {exc}", EXIT_NETWORK)
    return None


# ---------- search ----------

async def cmd_music_search(args):
    keyword = (args.keyword or "").strip()
    if not keyword:
        raise CliError("INVALID_INPUT", "搜索关键词不能为空", EXIT_USAGE)
    if args.page < 1:
        raise CliError("INVALID_INPUT", "page 必须 >= 1", EXIT_USAGE)
    if not 1 <= args.limit <= 50:
        raise CliError("INVALID_INPUT", "limit 必须在 1-50 之间", EXIT_USAGE)

    cfg = load_config()
    provider = _provider_for(args, cfg)
    cookies = load_source_cookies(provider.name)
    try:
        async with provider.make_session(cookies) as session:
            data = await provider.search(session, keyword, page=args.page, limit=args.limit)
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        wrapped = _network_error("搜索", e)
        if wrapped is not None:
            raise wrapped from e
        raise

    results = data["results"]
    return {
        "ok": True,
        "source": provider.name,
        "keyword": keyword,
        "page": data["page"],
        "page_size": data["page_size"],
        "total": data["total"],
        "pages": data["pages"],
        "has_more": bool(data["pages"]) and data["page"] < data["pages"],
        "results_count": len(results),
        "results": results,
    }


# ---------- info ----------

async def cmd_music_info(args):
    cfg = load_config()
    provider = _provider_for(args, cfg)
    cookies = load_source_cookies(provider.name)
    try:
        async with provider.make_session(cookies) as session:
            song_id = provider.parse_input(args.input)
            info = await provider.song_info(session, song_id)
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        wrapped = _network_error("获取歌曲信息", e)
        if wrapped is not None:
            raise wrapped from e
        raise

    result = {"ok": True, **info}
    if not cookies:
        result["hint"] = "未登录时部分歌曲无法播放，运行 `bili music auth login` 扫码登录网易云"
    return result


# ---------- download ----------

def _resolve_target(args, cfg, filename, ext):
    if args.out:
        out = Path(args.out).expanduser()
        if str(args.out).endswith(("/", "\\")) or out.is_dir():
            target = out / filename
        elif out.suffix.lower() != ext.lower():
            # 扩展名以实际下载格式为准，避免 FLAC/MP3 字节写进错误后缀
            target = out.with_suffix(ext)
        else:
            target = out
        return target.resolve(strict=False)
    return (Path(cfg["download_dir"]).expanduser() / filename).resolve(strict=False)


async def cmd_music_download(args):
    cfg = load_config()
    provider = _provider_for(args, cfg)
    spec = args.quality if args.quality is not None else cfg.get("music_quality", "best")
    quality = parse_quality(spec)
    cookies = load_source_cookies(provider.name)
    started = time.monotonic()

    try:
        async with provider.make_session(cookies) as session:
            song_id = provider.parse_input(args.input)
            info = await provider.song_info(session, song_id)
            stream = await provider.resolve_download(
                session, song_id, quality, logged_in=bool(cookies),
            )
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        wrapped = _network_error("获取播放地址", e)
        if wrapped is not None:
            raise wrapped from e
        raise

    ext = "." + str(stream.get("ext") or "mp3").lstrip(".")
    filename = build_track_filename(info, ext)
    target = _resolve_target(args, cfg, filename, ext)
    exists = target.exists()

    if args.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "source": provider.name,
            "id": info["id"],
            "title": info["title"],
            "artists": info["artists"],
            "artist_names": info["artist_names"],
            "album": info["album"],
            "duration": info["duration"],
            "duration_text": info["duration_text"],
            "quality": stream["quality"],
            "file": str(target),
            "exists": exists,
            "expected_size": stream.get("size"),
            "url": info["url"],
        }

    if exists and not args.force:
        raise CliError(
            "FILE_EXISTS", f"目标文件已存在: {target}", 1,
            hint="使用 --force 覆盖，或用 -o 指定其他路径",
            details={"file": str(target)},
        )
    target.parent.mkdir(parents=True, exist_ok=True)

    progress = Progress(args.quiet)
    try:
        async with provider.make_download_session() as dl_session:
            await download_file(
                dl_session, stream["url"], str(target),
                lambda p: progress.update("download", p),
            )
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        if is_network_error(e):
            raise CliError("NETWORK_ERROR", f"下载失败: {e}", EXIT_NETWORK)
        raise CliError(
            "DOWNLOAD_FAILED", f"下载失败: {e}", EXIT_DOWNLOAD,
            details={"file": str(target)},
        )
    finally:
        progress.finish()

    size = target.stat().st_size if target.exists() else 0
    return {
        "ok": True,
        "source": provider.name,
        "id": info["id"],
        "title": info["title"],
        "artists": info["artists"],
        "artist_names": info["artist_names"],
        "album": info["album"],
        "duration": info["duration"],
        "duration_text": info["duration_text"],
        "quality": stream["quality"],
        "file": str(target),
        "size": size,
        "elapsed": round(time.monotonic() - started, 2),
    }


# ---------- auth ----------

async def _wait_login(session, provider, key, timeout=180, on_event=None, interval=4):
    deadline = time.monotonic() + timeout
    last_state = None
    while time.monotonic() < deadline:
        state, cookies, _payload = await provider.qr_poll(session, key)
        if state == "expired":
            raise CliError(
                "QR_EXPIRED", "二维码已过期", EXIT_AUTH,
                hint=f"重新运行 `bili music auth login --source {provider.name}`",
            )
        if state == "scanned" and last_state != "scanned":
            last_state = "scanned"
            if on_event:
                on_event("scanned", {})
        elif state == "ok":
            return cookies
        await asyncio.sleep(interval)
    raise CliError(
        "QR_TIMEOUT", f"等待扫码超时（{timeout}s）", EXIT_AUTH,
        hint=f"重新运行 `bili music auth login --source {provider.name}`",
    )


async def cmd_music_auth_login(args):
    cfg = load_config()
    provider = _provider_for(args, cfg)
    quiet = args.quiet
    try:
        async with provider.make_session(None) as session:
            qr = await provider.qr_generate(session)
            qr_txt = home() / "music" / f"{provider.name}_login_qr.txt"
            qr_png_default = home() / "music" / f"{provider.name}_login_qr.png"
            qr_file, ascii_art, qr_png = render_qr_file(
                qr["url"],
                qr_file=str(qr_txt),
                png_file=args.qr_png or str(qr_png_default),
            )
            if args.json:
                emit_line({
                    "event": "qr",
                    "source": provider.name,
                    "url": qr["url"],
                    "qrcode_key": qr["key"],
                    "qr_file": str(qr_file),
                    "qr_png": qr_png,
                    "expires_in": args.timeout,
                })
            if not quiet and (sys.stderr.isatty() or not args.json):
                print(ascii_art, file=sys.stderr)
            if not args.json:
                png_hint = f"，PNG 二维码: {qr_png}" if qr_png else ""
                log(
                    f"请使用网易云音乐 App 扫码登录（{args.timeout}s 内有效），"
                    f"二维码已保存到 {qr_file}{png_hint}",
                    quiet,
                )

            def on_event(name, payload):
                if args.json:
                    emit_line({"event": name})
                else:
                    log("已扫码，请在手机上确认登录...", quiet)

            cookies = await _wait_login(
                session, provider, qr["key"], timeout=args.timeout, on_event=on_event,
            )
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        wrapped = _network_error("登录请求", e)
        if wrapped is not None:
            raise wrapped from e
        raise

    user = {}
    try:
        async with provider.make_session(cookies) as session:
            user = await provider.fetch_account(session) or {}
    except Exception:  # noqa: BLE001
        pass

    path = save_source_cookies(provider.name, cookies, user)
    result = {
        "ok": True,
        "source": provider.name,
        "logged_in": True,
        "user": user,
        "cookies_file": path,
        "cookie_names": sorted(cookies.keys()),
    }
    if args.json:
        emit_line({"event": "success", **result})
        return None
    return result


async def cmd_music_auth_status(args):
    cfg = load_config()
    provider = _provider_for(args, cfg)
    cookies = load_source_cookies(provider.name)
    if not cookies:
        raise CliError(
            "AUTH_REQUIRED", f"尚未登录{provider.display_name}", EXIT_AUTH,
            hint="运行 `bili music auth login` 扫码登录",
        )
    try:
        async with provider.make_session(cookies) as session:
            user = await provider.fetch_account(session)
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        wrapped = _network_error("验证登录状态", e)
        if wrapped is not None:
            raise wrapped from e
        raise

    if not user:
        raise CliError(
            "AUTH_REQUIRED", f"{provider.display_name}登录状态已失效", EXIT_AUTH,
            hint="运行 `bili music auth login` 重新扫码登录",
            details={"cookies_file": cookie_store_path(provider.name)},
        )
    return {
        "ok": True,
        "source": provider.name,
        "logged_in": True,
        "user": user,
        "cookies_file": cookie_store_path(provider.name),
    }


async def cmd_music_auth_logout(args):
    cfg = load_config()
    provider = _provider_for(args, cfg)
    path, removed = clear_source_cookies(provider.name)
    return {
        "ok": True,
        "source": provider.name,
        "logged_out": True,
        "removed": removed,
        "cookies_file": path,
    }


# ---------- parser ----------

def add_music_parser(sub):
    p_music = sub.add_parser("music", help="网易云音乐搜索、详情与下载")
    music_sub = p_music.add_subparsers(dest="music_command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="单行 JSON 输出（登录事件为 NDJSON）")
    common.add_argument("--source", default=None, help="音乐源（默认读取配置 music_source，当前支持 netease）")

    p_search = music_sub.add_parser("search", parents=[common], help="搜索歌曲")
    p_search.add_argument("keyword", help="搜索关键词")
    p_search.add_argument("--page", type=int, default=1, help="页码（默认 1，从 1 开始）")
    p_search.add_argument("--limit", type=int, default=20, help="每页条数（1-50，默认 20）")
    p_search.set_defaults(func=cmd_music_search)

    p_info = music_sub.add_parser("info", parents=[common], help="查看歌曲信息与可用音质")
    p_info.add_argument("input", help="歌曲 id 或 music.163.com 歌曲链接")
    p_info.set_defaults(func=cmd_music_info)

    p_dl = music_sub.add_parser("download", parents=[common], help="下载歌曲")
    p_dl.add_argument("input", help="歌曲 id 或 music.163.com 歌曲链接")
    p_dl.add_argument("--quality", default=None, help="音质: best 或 128/192/320/flac")
    p_dl.add_argument("-o", "--out", default=None, help="输出目录或文件路径")
    p_dl.add_argument("--force", action="store_true", help="覆盖已存在的目标文件")
    p_dl.add_argument("--dry-run", action="store_true", help="只解析，不实际下载")
    p_dl.add_argument("--quiet", action="store_true", help="不输出进度日志")
    p_dl.set_defaults(func=cmd_music_download)

    p_auth = music_sub.add_parser("auth", help="网易云登录态管理")
    auth_sub = p_auth.add_subparsers(dest="music_auth_command", required=True)

    p_login = auth_sub.add_parser("login", parents=[common], help="扫码登录并保存 Cookie")
    p_login.add_argument("--timeout", type=int, default=180, help="等待扫码超时秒数（默认 180）")
    p_login.add_argument("--qr-png", default=None, help="PNG 二维码输出路径")
    p_login.add_argument("--quiet", action="store_true", help="不打印二维码和提示")
    p_login.set_defaults(func=cmd_music_auth_login)

    p_status = auth_sub.add_parser("status", parents=[common], help="查看登录状态")
    p_status.set_defaults(func=cmd_music_auth_status)

    p_logout = auth_sub.add_parser("logout", parents=[common], help="删除本地 Cookie")
    p_logout.set_defaults(func=cmd_music_auth_logout)

    return p_music
