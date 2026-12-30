import argparse
import asyncio
import json
import os
import shutil
import sys
import time
import traceback
import uuid
from pathlib import Path

import aiohttp

from downloader import (
    BiliApiError,
    create_session,
    download_file,
    fetch_comments,
    fetch_subtitle_body,
    fetch_subtitles,
    fetch_video_brief,
    fetch_video_info,
    get_wbi_keys,
    mux_video_audio,
    resolve_ffmpeg,
    sanitize_filename,
    search_videos,
)

from . import __version__
from .api import (
    DEFAULT_SUBTITLE_MAX_CHARS,
    format_subtitles,
    limit_subtitle_segments,
    load_video_info,
    map_bili_error,
    quality_list,
    quality_name,
    resolve_input,
    resolve_quality,
    select_subtitle,
)
from .auth import (
    clear_cookies,
    cookie_file_path,
    fetch_nav,
    is_network_error,
    load_cookies,
    qr_ascii,
    qr_generate,
    render_qr_file,
    require_login,
    save_cookies,
    wait_login,
)
from .config import DEFAULT_CONFIG, ensure_home, home, load_config, save_config, cookies_path
from .errors import (
    CliError,
    CommandExit,
    EXIT_AUTH,
    EXIT_DOWNLOAD,
    EXIT_GENERAL,
    EXIT_NETWORK,
    EXIT_NOT_FOUND,
    EXIT_USAGE,
)
from .music.commands import add_music_parser
from .output import Progress, emit, emit_line, log
from .pixiv.commands import add_pixiv_parser

QUALITY_DEFAULT_HELP = "best 或清晰度码/别名，如 80、1080p、4k"


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        payload = {
            "ok": False,
            "error": {"code": "USAGE_ERROR", "message": message, "hint": self.format_usage().strip()},
        }
        print(json.dumps(payload, ensure_ascii=False))
        self.exit(EXIT_USAGE)


def _wrap_network_error(func_name="请求"):
    def decorator(fn):
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except CliError:
                raise
            except BiliApiError as e:
                raise CliError("API_ERROR", str(e), EXIT_NETWORK)
            except Exception as e:  # noqa: BLE001
                if is_network_error(e):
                    raise CliError("NETWORK_ERROR", f"{func_name}失败: {e}", EXIT_NETWORK)
                raise
        return wrapper
    return decorator


# ---------- info ----------

async def cmd_info(args):
    cookies = load_cookies(args.cookie_file)
    try:
        async with create_session(cookies) as session:
            target = await resolve_input(session, args.input)
            info = await load_video_info(session, target, page=args.page)
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        if is_network_error(e):
            raise CliError("NETWORK_ERROR", f"获取视频信息失败: {e}", EXIT_NETWORK)
        raise

    qualities = quality_list(info["qualities"])
    best = qualities[0] if qualities else None
    result = {
        "ok": True,
        "bvid": info["bvid"],
        "aid": info["aid"],
        "title": info["title"],
        "page": info["page"],
        "pages_count": info["pages_count"],
        "part": info["part_title"],
        "pages": info["pages"],
        "duration": info["duration"],
        "owner": info["owner"],
        "cid": info["cid"],
        "qualities": qualities,
        "best_quality": best,
    }
    if not cookies:
        result["hint"] = "未登录，可下载清晰度有限；运行 `python -m cli auth login` 扫码登录"
    return result


# ---------- search ----------

SEARCH_ORDERS = ("totalrank", "click", "pubdate", "dm", "stow")


async def cmd_search(args):
    keyword = (args.keyword or "").strip()
    if not keyword:
        raise CliError("INVALID_INPUT", "搜索关键词不能为空", EXIT_USAGE)
    if args.page < 1:
        raise CliError("INVALID_INPUT", "page 必须 >= 1", EXIT_USAGE)
    if not 1 <= args.limit <= 50:
        raise CliError("INVALID_INPUT", "limit 必须在 1-50 之间", EXIT_USAGE)

    cookies = load_cookies(args.cookie_file)
    try:
        async with create_session(cookies) as session:
            try:
                wbi = await get_wbi_keys(session)
                data = await search_videos(
                    session, keyword,
                    page=args.page, page_size=args.limit,
                    order=args.order, duration=args.duration, wbi=wbi,
                )
            except BiliApiError as e:
                raise map_bili_error(e)
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        if is_network_error(e):
            raise CliError("NETWORK_ERROR", f"搜索失败: {e}", EXIT_NETWORK)
        raise

    results = data["results"]
    payload = {
        "ok": True,
        "keyword": keyword,
        "order": args.order,
        "duration": args.duration,
        "page": data["page"],
        "page_size": data["page_size"],
        "total": data["total"],
        "pages": data["pages"],
        "has_more": bool(data["pages"]) and data["page"] < data["pages"],
        "total_capped": bool(data.get("total_capped")),
        "results_count": len(results),
        "results": results,
    }
    hints = []
    if data.get("relevance") == "low":
        payload["relevance"] = "low"
        hints.append(
            "结果标题/简介与关键词无重合，疑似无相关结果（B 站返回了推荐/无关视频），建议更换关键词"
        )
    if not results:
        hints.append("未找到相关视频，可尝试更换关键词")
    if not cookies:
        hints.append("未登录时搜索可能受风控限制或结果不全，建议 `bili auth login`")
    if hints:
        payload["hint"] = "；".join(hints)
    return payload


# ---------- comment ----------

COMMENT_SORTS = ("hot", "time")


async def cmd_comment(args):
    if args.page < 1:
        raise CliError("INVALID_INPUT", "page 必须 >= 1", EXIT_USAGE)
    if not 1 <= args.limit <= 20:
        raise CliError("INVALID_INPUT", "limit 必须在 1-20 之间", EXIT_USAGE)
    if args.replies is not None:
        if not 1 <= args.replies <= 50:
            raise CliError("INVALID_INPUT", "replies 必须在 1-50 之间", EXIT_USAGE)
        if args.no_replies:
            raise CliError("INVALID_INPUT", "不能同时使用 --replies 和 --no-replies", EXIT_USAGE)

    cookies = load_cookies(args.cookie_file)
    try:
        async with create_session(cookies) as session:
            target = await resolve_input(session, args.input)
            brief = await fetch_video_brief(
                session, bvid=target.get("bvid"), aid=target.get("aid"),
            )
            data = await fetch_comments(
                session, brief["aid"],
                sort=args.sort, page=args.page, page_size=args.limit,
                replies_limit=args.replies or 0,
                include_replies=not args.no_replies,
                include_location=bool(args.with_location),
            )
    except CliError:
        raise
    except BiliApiError as e:
        raise map_bili_error(e)
    except Exception as e:  # noqa: BLE001
        if is_network_error(e):
            raise CliError("NETWORK_ERROR", f"获取评论失败: {e}", EXIT_NETWORK)
        raise

    comments = data["comments"]
    payload = {
        "ok": True,
        "bvid": brief["bvid"],
        "aid": brief["aid"],
        "title": brief["title"],
        "sort": data["sort"],
        "page": data["page"],
        "page_size": data["page_size"],
        "total": data["total"],
        "pages": data["pages"],
        "has_more": bool(data["pages"]) and data["page"] < data["pages"],
        "results_count": len(comments),
        "comments": comments,
    }
    if data.get("pinned"):
        payload["pinned"] = data["pinned"]
    if not cookies:
        payload["hint"] = "未登录时可能看不到部分评论或受风控限制，建议 `bili auth login`"
    return payload


# ---------- subtitle ----------

async def cmd_subtitle(args):
    if args.max_chars is not None and args.max_chars < 0:
        raise CliError("INVALID_INPUT", "max-chars 必须 >= 0（0 表示不限制）", EXIT_USAGE)
    cookies = load_cookies(args.cookie_file)
    try:
        async with create_session(cookies) as session:
            target = await resolve_input(session, args.input)
            info = await load_video_info(session, target, page=args.page)
            try:
                wbi = await get_wbi_keys(session)
                tracks = await fetch_subtitles(
                    session, bvid=info["bvid"], aid=info["aid"], cid=info["cid"], wbi=wbi,
                )
            except BiliApiError as e:
                raise map_bili_error(e)

            if args.list:
                return {
                    "ok": True,
                    "bvid": info["bvid"],
                    "page": info["page"],
                    "cid": info["cid"],
                    "title": info["title"],
                    "part": info["part_title"],
                    "subtitles": [
                        {
                            "lan": t["lan"],
                            "lan_doc": t["lan_doc"],
                            "is_ai": t["is_ai"],
                            "url": t["url"],
                        }
                        for t in tracks
                    ],
                }

            track = select_subtitle(tracks, args.lang, logged_in=bool(cookies))
            try:
                segments = await fetch_subtitle_body(session, track["url"])
            except BiliApiError as e:
                raise map_bili_error(e)
    except CliError:
        raise
    except Exception as e:  # noqa: BLE001
        if is_network_error(e):
            raise CliError("NETWORK_ERROR", f"获取字幕失败: {e}", EXIT_NETWORK)
        raise

    if not segments:
        raise CliError(
            "NO_SUBTITLE_CONTENT", "字幕内容为空", EXIT_NOT_FOUND,
            hint="该字幕轨没有内容，可尝试其他语言或下载音频后转写",
        )

    fmt = args.format
    full_formatted = format_subtitles(segments, fmt)
    if fmt == "json":
        full_content = json.dumps(full_formatted, ensure_ascii=False, indent=2)
    else:
        full_content = full_formatted

    result = {
        "ok": True,
        "bvid": info["bvid"],
        "page": info["page"],
        "cid": info["cid"],
        "title": info["title"],
        "part": info["part_title"],
        "lang": track["lan"],
        "lan_doc": track["lan_doc"],
        "ai": bool(track.get("is_ai")),
        "format": fmt,
        "segments_count": len(segments),
        "chars": len(full_content),
    }

    if args.out:
        ext = {"txt": "txt", "srt": "srt", "json": "json"}[fmt]
        out = Path(args.out).expanduser()
        if args.out.endswith(("/", "\\")) or out.is_dir():
            base = sanitize_filename(info["title"])
            if info["pages_count"] > 1:
                base += f" - P{info['page']}"
            out = out / f"{base}.{track['lan']}.{ext}"
        elif not out.suffix:
            out = out.with_name(out.name + "." + ext)
        out = out.resolve(strict=False)
        if out.exists() and not args.force:
            raise CliError(
                "FILE_EXISTS", f"目标文件已存在: {out}", EXIT_GENERAL,
                hint="使用 --force 覆盖，或用 -o 指定其他路径",
                details={"file": str(out)},
            )
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(full_content, encoding="utf-8")
        result["file"] = str(out)
        result["truncated"] = False
    else:
        max_chars = (
            args.max_chars if args.max_chars is not None else DEFAULT_SUBTITLE_MAX_CHARS
        )
        kept_segments, truncated = limit_subtitle_segments(segments, max_chars)
        if truncated:
            formatted = format_subtitles(kept_segments, fmt)
            if fmt == "json":
                content = json.dumps(formatted, ensure_ascii=False, indent=2)
            else:
                content = formatted
        else:
            formatted, content = full_formatted, full_content
        result["truncated"] = truncated
        if truncated:
            result["returned_chars"] = len(content)
            result["returned_segments_count"] = len(kept_segments)
            result["hint"] = (
                f"字幕较长已截断（{len(content)}/{len(full_content)} 字符）；"
                "用 -o FILE 保存完整字幕，或 --max-chars 0 取消限制"
            )
        if fmt == "json":
            result["segments"] = formatted
        elif fmt == "srt":
            result["content"] = content
        else:
            result["text"] = content
    return result


# ---------- download ----------

def _resolve_target(args, cfg, info, ext):
    base = info["title"]
    if info["pages_count"] > 1:
        part = info["part_title"] or f"P{info['page']}"
        base = f"{info['title']} - P{info['page']} {part}"
    filename = sanitize_filename(base) + ext
    if args.out:
        out = Path(args.out).expanduser()
        if str(args.out).endswith(("/", "\\")) or out.is_dir():
            target = out / filename
        else:
            target = out.with_name(out.name + ext) if not out.suffix else out
        target = target.resolve(strict=False)
    else:
        target = (Path(cfg["download_dir"]).expanduser() / filename).resolve(strict=False)
    return target


async def _download_video(session, info, quality, target, ffmpeg, progress, quiet):
    if info.get("muxed"):
        await download_file(
            session, info["video_urls"][quality], str(target),
            lambda p: progress.update("download", p),
        )
        return
    if not info.get("audio_urls"):
        raise CliError("NO_AUDIO", "未获取到音频流", EXIT_DOWNLOAD)
    if not _ffmpeg_available(ffmpeg):
        raise CliError(
            "FFMPEG_NOT_FOUND", f"找不到 ffmpeg: {ffmpeg}", EXIT_GENERAL,
            hint="安装 ffmpeg 并加入 PATH，或 `python -m cli config set ffmpeg <路径>`",
        )
    uid = uuid.uuid4().hex[:8]
    video_tmp = target.parent / f".{uid}.video.m4s"
    audio_tmp = target.parent / f".{uid}.audio.m4s"
    try:
        await asyncio.gather(
            download_file(session, info["video_urls"][quality], str(video_tmp),
                          lambda p: progress.update("video", p)),
            download_file(session, info["audio_urls"], str(audio_tmp),
                          lambda p: progress.update("audio", p)),
        )
        progress.finish()
        log("正在合并音视频...", quiet)
        await asyncio.to_thread(mux_video_audio, str(video_tmp), str(audio_tmp), str(target), ffmpeg)
    finally:
        for tmp in (video_tmp, audio_tmp):
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def _ffmpeg_available(ffmpeg):
    if os.path.isfile(ffmpeg):
        return True
    return shutil.which(ffmpeg) is not None


async def cmd_download(args):
    cfg = load_config()
    cookies = load_cookies(args.cookie_file)
    started = time.monotonic()

    async with create_session(cookies) as session:
        target_input = await resolve_input(session, args.input)
        info = await load_video_info(session, target_input, page=args.page)

        ext = ".m4a" if args.audio_only else ".mp4"
        target = _resolve_target(args, cfg, info, ext)
        exists = target.exists()

        quality_code = None
        if not args.audio_only:
            spec = args.quality if args.quality is not None else cfg.get("quality", "best")
            quality_code = resolve_quality(spec, info["qualities"])

        if args.audio_only and not info.get("audio_urls"):
            raise CliError(
                "AUDIO_UNAVAILABLE", "该视频没有独立的音频流",
                EXIT_NOT_FOUND, hint="改用视频下载模式",
            )

        if args.dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "file": str(target),
                "exists": exists,
                "bvid": info["bvid"],
                "page": info["page"],
                "title": info["title"],
                "part": info["part_title"],
                "audio_only": bool(args.audio_only),
                "quality": (
                    {"code": quality_code, "name": quality_name(quality_code)}
                    if quality_code is not None else None
                ),
                "duration": info["duration"],
            }

        if exists and not args.force:
            raise CliError(
                "FILE_EXISTS", f"目标文件已存在: {target}", EXIT_GENERAL,
                hint="使用 --force 覆盖，或用 -o 指定其他路径",
                details={"file": str(target)},
            )
        target.parent.mkdir(parents=True, exist_ok=True)

        progress = Progress(args.quiet)
        ffmpeg = resolve_ffmpeg(args.ffmpeg or cfg.get("ffmpeg"))
        try:
            if args.audio_only:
                await download_file(
                    session, info["audio_urls"], str(target),
                    lambda p: progress.update("download", p),
                )
            else:
                await _download_video(session, info, quality_code, target, ffmpeg, progress, args.quiet)
        except CliError:
            raise
        except Exception as e:  # noqa: BLE001
            if is_network_error(e):
                raise CliError("NETWORK_ERROR", f"下载失败: {e}", EXIT_NETWORK)
            raise CliError("DOWNLOAD_FAILED", f"下载失败: {e}", EXIT_DOWNLOAD,
                           details={"file": str(target)})
        finally:
            progress.finish()

    size = target.stat().st_size if target.exists() else 0
    return {
        "ok": True,
        "file": str(target),
        "bvid": info["bvid"],
        "page": info["page"],
        "title": info["title"],
        "part": info["part_title"],
        "audio_only": bool(args.audio_only),
        "quality": (
            {"code": quality_code, "name": quality_name(quality_code)}
            if quality_code is not None else None
        ),
        "size": size,
        "duration": info["duration"],
        "elapsed": round(time.monotonic() - started, 2),
    }


# ---------- auth ----------

async def cmd_auth_login(args):
    quiet = args.quiet
    qr_url = None
    key = None
    try:
        async with create_session(None) as session:
            qr_url, key = await qr_generate(session)
            qr_file, ascii_art, qr_png = render_qr_file(qr_url, png_file=args.qr_png)
            if args.json:
                emit_line({
                    "event": "qr",
                    "url": qr_url,
                    "qrcode_key": key,
                    "qr_file": str(qr_file),
                    "qr_png": qr_png,
                    "expires_in": args.timeout,
                })
            if not quiet and (sys.stderr.isatty() or not args.json):
                print(ascii_art, file=sys.stderr)
            if not args.json:
                png_hint = f"，PNG 二维码: {qr_png}" if qr_png else ""
                log(f"请使用 B 站手机客户端扫码登录（{args.timeout}s 内有效），二维码已保存到 {qr_file}{png_hint}", quiet)

            def on_event(name, payload):
                if args.json:
                    emit_line({"event": name})
                else:
                    log("已扫码，请在手机上确认登录...", quiet)

            cookies = await wait_login(session, key, timeout=args.timeout, on_event=on_event)
    except CliError:
        raise
    except BiliApiError as e:
        raise map_bili_error(e)
    except Exception as e:  # noqa: BLE001
        if is_network_error(e):
            raise CliError("NETWORK_ERROR", f"登录请求失败: {e}", EXIT_NETWORK)
        raise

    user = {}
    try:
        async with create_session(cookies) as session:
            nav = await fetch_nav(session)
            if nav.get("isLogin"):
                user = {
                    "mid": nav.get("mid"),
                    "uname": nav.get("uname"),
                    "vip_status": nav.get("vipStatus"),
                }
    except Exception:  # noqa: BLE001
        pass

    path = save_cookies(cookies, user, args.cookie_file)
    result = {
        "ok": True,
        "logged_in": True,
        "user": user,
        "cookies_file": path,
        "cookie_names": sorted(cookies.keys()),
    }
    if args.json:
        emit_line({"event": "success", **result})
        return None
    return result


async def cmd_auth_status(args):
    cookies = load_cookies(args.cookie_file)
    if not cookies:
        raise CliError("AUTH_REQUIRED", "尚未登录", EXIT_AUTH,
                       hint="运行 `python -m cli auth login` 扫码登录")
    async with create_session(cookies) as session:
        try:
            nav = await fetch_nav(session)
        except BiliApiError as e:
            raise map_bili_error(e)
        except Exception as e:  # noqa: BLE001
            if is_network_error(e):
                raise CliError("NETWORK_ERROR", f"验证登录状态失败: {e}", EXIT_NETWORK)
            raise
    path = cookie_file_path(args.cookie_file)
    if not nav.get("isLogin"):
        raise CliError("AUTH_REQUIRED", "登录状态已失效", EXIT_AUTH,
                       hint="运行 `python -m cli auth login` 重新扫码登录",
                       details={"cookies_file": path})
    return {
        "ok": True,
        "logged_in": True,
        "user": {
            "mid": nav.get("mid"),
            "uname": nav.get("uname"),
            "vip_status": nav.get("vipStatus"),
        },
        "cookies_file": path,
    }


async def cmd_auth_logout(args):
    path, removed = clear_cookies(args.cookie_file)
    return {"ok": True, "logged_out": True, "removed": removed, "cookies_file": path}


# ---------- config ----------

CONFIG_KEYS = (
    "download_dir", "quality", "ffmpeg", "music_source", "music_quality",
    "pixiv_quality", "pixiv_ugoira_format",
)


async def cmd_config_get(args):
    cfg = load_config()
    if args.key:
        if args.key not in CONFIG_KEYS:
            raise CliError("INVALID_CONFIG_KEY", f"未知配置项: {args.key}", EXIT_USAGE,
                           hint=f"可用配置项: {', '.join(CONFIG_KEYS)}")
        value = cfg.get(args.key)
        if args.key == "download_dir":
            value = os.path.abspath(os.path.expanduser(value))
        return {"ok": True, "key": args.key, "value": value}
    return {
        "ok": True,
        "config": cfg,
        "config_file": str(home() / "config.json"),
        "cookies_file": str(cookies_path()),
    }


async def cmd_config_set(args):
    if args.key not in CONFIG_KEYS:
        raise CliError("INVALID_CONFIG_KEY", f"未知配置项: {args.key}", EXIT_USAGE,
                       hint=f"可用配置项: {', '.join(CONFIG_KEYS)}")
    value = args.value
    if args.key == "download_dir":
        value = os.path.abspath(os.path.expanduser(value))
    elif args.key == "quality":
        text = str(value).strip()
        from .api import QUALITY_ALIASES, QUALITY_NAMES
        normalized = text.lower().replace(" ", "")
        if normalized != "best" and not normalized.isdigit() and normalized not in QUALITY_ALIASES and \
                not any(normalized == name.lower().replace(" ", "") for name in QUALITY_NAMES.values()):
            raise CliError("INVALID_QUALITY", f"无效的清晰度: {value}", EXIT_USAGE,
                           hint="可用 best、数字码（如 80）或别名（如 1080p）")
        value = text
    elif args.key == "ffmpeg":
        value = value.strip() or None
    elif args.key == "music_source":
        from .music import available_providers, get_provider
        get_provider(value)
        value = value.strip().lower()
        if value not in available_providers():
            raise CliError("INVALID_INPUT", f"不支持的音源: {value}", EXIT_USAGE,
                           hint=f"可用音源: {', '.join(available_providers())}")
    elif args.key == "music_quality":
        from .music.base import parse_quality
        parse_quality(value)
        value = str(value).strip()
    elif args.key == "pixiv_quality":
        from .pixiv.download import parse_quality
        value = parse_quality(value)
    elif args.key == "pixiv_ugoira_format":
        from .pixiv.download import parse_ugoira_format
        value = parse_ugoira_format(value)
    cfg = load_config()
    cfg[args.key] = value
    path = save_config(cfg)
    return {"ok": True, "key": args.key, "value": value, "config_file": str(path)}


# ---------- doctor ----------

async def cmd_doctor(args):
    checks = []

    checks.append({
        "name": "python",
        "ok": sys.version_info >= (3, 10),
        "required": True,
        "detail": sys.version.split()[0],
    })

    for module, package, required in (
        ("aiohttp", "aiohttp", True),
        ("qrcode", "qrcode", True),
        ("Crypto", "pycryptodome", True),
    ):
        try:
            m = __import__(module)
            try:
                from importlib.metadata import version as _pkg_version
                version = _pkg_version(package)
            except Exception:  # noqa: BLE001
                version = getattr(m, "__version__", "unknown")
            checks.append({"name": package, "ok": True, "required": required, "detail": version})
        except ImportError:
            checks.append({
                "name": package, "ok": False, "required": required,
                "detail": f"未安装，执行 `pip install {package}`",
            })

    cfg = load_config()
    ffmpeg = resolve_ffmpeg(args.ffmpeg or cfg.get("ffmpeg"))
    if _ffmpeg_available(ffmpeg):
        detail = ffmpeg
        try:
            import subprocess
            proc = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True, timeout=10)
            if proc.returncode == 0:
                detail = f"{ffmpeg} ({proc.stdout.splitlines()[0] if proc.stdout else 'ok'})"
        except Exception:  # noqa: BLE001
            pass
        checks.append({"name": "ffmpeg", "ok": True, "required": True, "detail": detail})
    else:
        checks.append({
            "name": "ffmpeg", "ok": False, "required": True,
            "detail": "未找到 ffmpeg，安装并加入 PATH 或 config set ffmpeg <路径>",
        })

    cookies = load_cookies(args.cookie_file)
    auth_ok = False
    auth_detail = "未登录"
    try:
        async with create_session(cookies) as session:
            try:
                nav = await fetch_nav(session)
                network_ok = True
                network_detail = "api.bilibili.com 可访问"
            except BiliApiError as e:
                network_ok = False
                network_detail = f"api.bilibili.com 请求失败: {e}" + (f"；{e.hint}" if e.hint else "")
                nav = {}
            except Exception as e:  # noqa: BLE001
                network_ok = False
                network_detail = f"无法访问 api.bilibili.com: {e}"
                nav = {}
        checks.append({"name": "network", "ok": network_ok, "required": True, "detail": network_detail})
        if network_ok and cookies:
            if nav.get("isLogin"):
                auth_ok = True
                auth_detail = f"已登录: {nav.get('uname')} (mid={nav.get('mid')})"
            else:
                auth_detail = "Cookie 已失效，需要重新扫码登录"
        elif not cookies:
            auth_detail = "未登录（仍可下载低清晰度），可运行 auth login"
    except Exception as e:  # noqa: BLE001
        checks.append({"name": "network", "ok": False, "required": True, "detail": str(e)})
    checks.append({"name": "auth", "ok": auth_ok, "required": False, "detail": auth_detail})

    overall = all(c["ok"] for c in checks if c["required"])
    payload = {"ok": overall, "checks": checks}
    if not overall:
        raise CommandExit(payload, EXIT_GENERAL)
    return payload


# ---------- parser ----------

def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="输出 JSON（始终为 JSON，此参数为兼容保留）")
    common.add_argument("--cookie-file", default=None, help="指定 cookies.json 路径（也可用 BILI_COOKIE_FILE）")

    parser = JsonArgumentParser(prog="bili", description="视频/音频/字幕/评论/音乐/Pixiv 下载 CLI（面向 AI agent）")
    parser.add_argument("--version", action="version", version=f"bili {__version__}")
    parser.add_argument("--debug", action="store_true", help="出错时输出堆栈到 stderr")
    parser.add_argument("--cookie-file", dest="cookie_file_global", default=None, help=argparse.SUPPRESS)

    sub = parser.add_subparsers(dest="command", required=True, parser_class=JsonArgumentParser)

    p_info = sub.add_parser("info", parents=[common], help="获取视频信息与可用清晰度")
    p_info.add_argument("input", help="BV 号、av 号、视频 URL 或 b23.tv 短链")
    p_info.add_argument("--page", type=int, default=None, help="分P 序号（默认取 URL 中的 p 或 1）")
    p_info.set_defaults(func=cmd_info)

    p_search = sub.add_parser("search", parents=[common], help="搜索视频")
    p_search.add_argument("keyword", help="搜索关键词")
    p_search.add_argument("--page", type=int, default=1, help="页码（默认 1，从 1 开始）")
    p_search.add_argument("--limit", type=int, default=20, help="每页条数（1-50，默认 20）")
    p_search.add_argument("--order", choices=SEARCH_ORDERS, default="totalrank",
                          help="排序：totalrank 综合 / click 播放 / pubdate 最新 / dm 弹幕 / stow 收藏")
    p_search.add_argument("--duration", type=int, choices=[0, 1, 2, 3, 4], default=0,
                          help="时长筛选：0 全部 / 1 <10分钟 / 2 10-30分钟 / 3 30-60分钟 / 4 >60分钟")
    p_search.set_defaults(func=cmd_search)

    p_comment = sub.add_parser("comment", parents=[common], help="获取视频评论")
    p_comment.add_argument("input", help="BV 号、av 号、视频 URL 或 b23.tv 短链")
    p_comment.add_argument("--page", type=int, default=1, help="评论页码（默认 1，从 1 开始）")
    p_comment.add_argument("--limit", type=int, default=20, help="每页评论数（1-20，默认 20）")
    p_comment.add_argument("--sort", choices=COMMENT_SORTS, default="hot",
                           help="排序：hot 热门 / time 最新")
    p_comment.add_argument("--replies", type=int, default=None,
                           help="为每条评论额外拉取前 N 条楼中楼回复（1-50；默认只带接口返回的预览回复）")
    p_comment.add_argument("--no-replies", action="store_true", help="不输出楼中楼回复")
    p_comment.add_argument("--with-location", action="store_true",
                           help="在评论中包含 IP 属地（默认不输出）")
    p_comment.set_defaults(func=cmd_comment)

    p_sub = sub.add_parser("subtitle", aliases=["subtitles"], parents=[common],
                           help="获取视频字幕（txt/srt/json）")
    p_sub.add_argument("input", help="BV 号、av 号、视频 URL 或 b23.tv 短链")
    p_sub.add_argument("--page", type=int, default=None, help="分P 序号（默认取 URL 中的 p 或 1）")
    p_sub.add_argument("--lang", default=None, help="字幕语言，如 zh-CN、ai-zh、en-US；默认优先中文")
    p_sub.add_argument("--format", choices=["txt", "srt", "json"], default="txt",
                       help="输出格式（默认 txt）")
    p_sub.add_argument("-o", "--out", default=None, help="写入文件路径或目录")
    p_sub.add_argument("--list", action="store_true", help="只列出可用字幕轨道")
    p_sub.add_argument("--force", action="store_true", help="覆盖已存在的输出文件")
    p_sub.add_argument("--max-chars", type=int, default=None,
                       help=f"内联输出时字幕正文最大字符数（默认 {DEFAULT_SUBTITLE_MAX_CHARS}，0 表示不限制；-o 写文件始终完整）")
    p_sub.set_defaults(func=cmd_subtitle)

    p_dl = sub.add_parser("download", parents=[common], help="下载视频或音频")
    p_dl.add_argument("input", help="BV 号、av 号、视频 URL 或 b23.tv 短链")
    p_dl.add_argument("--page", type=int, default=None, help="分P 序号（默认取 URL 中的 p 或 1）")
    p_dl.add_argument("--quality", default=None, help=QUALITY_DEFAULT_HELP)
    p_dl.add_argument("--audio-only", action="store_true", help="仅下载音频（m4a）")
    p_dl.add_argument("-o", "--out", default=None, help="输出目录或文件路径")
    p_dl.add_argument("--force", action="store_true", help="覆盖已存在的目标文件")
    p_dl.add_argument("--dry-run", action="store_true", help="只解析，不实际下载")
    p_dl.add_argument("--quiet", action="store_true", help="不输出进度日志")
    p_dl.add_argument("--ffmpeg", default=None, help="指定 ffmpeg 可执行文件路径")
    p_dl.set_defaults(func=cmd_download)

    add_music_parser(sub)

    add_pixiv_parser(sub)

    p_auth = sub.add_parser("auth", help="登录态管理")
    auth_sub = p_auth.add_subparsers(dest="auth_command", required=True, parser_class=JsonArgumentParser)

    p_login = auth_sub.add_parser("login", parents=[common], help="扫码登录并保存 Cookie")
    p_login.add_argument("--timeout", type=int, default=180, help="等待扫码超时秒数（默认 180）")
    p_login.add_argument("--qr-png", default=None, help="PNG 二维码输出路径（默认配置目录/login_qr.png）")
    p_login.add_argument("--quiet", action="store_true", help="不打印二维码和提示")
    p_login.set_defaults(func=cmd_auth_login)

    p_status = auth_sub.add_parser("status", parents=[common], help="查看登录状态")
    p_status.set_defaults(func=cmd_auth_status)

    p_logout = auth_sub.add_parser("logout", parents=[common], help="删除本地 Cookie")
    p_logout.set_defaults(func=cmd_auth_logout)

    p_cfg = sub.add_parser("config", help="配置管理")
    cfg_sub = p_cfg.add_subparsers(dest="config_command", required=True, parser_class=JsonArgumentParser)

    p_cfg_get = cfg_sub.add_parser("get", parents=[common], help="查看配置")
    p_cfg_get.add_argument("key", nargs="?", default=None)
    p_cfg_get.set_defaults(func=cmd_config_get)

    p_cfg_set = cfg_sub.add_parser("set", parents=[common], help="修改配置")
    p_cfg_set.add_argument("key")
    p_cfg_set.add_argument("value")
    p_cfg_set.set_defaults(func=cmd_config_set)

    p_doctor = sub.add_parser("doctor", parents=[common], help="环境自检")
    p_doctor.add_argument("--ffmpeg", default=None, help="指定 ffmpeg 可执行文件路径")
    p_doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cookie_file", None) and getattr(args, "cookie_file_global", None):
        args.cookie_file = args.cookie_file_global
    try:
        result = asyncio.run(args.func(args))
        if result is not None:
            emit(result)
        return 0
    except CommandExit as e:
        emit(e.payload)
        return e.exit_code
    except CliError as e:
        (emit_line if getattr(args, "json", False) else emit)(e.to_dict())
        return e.exit_code
    except KeyboardInterrupt:
        emit({"ok": False, "error": {"code": "INTERRUPTED", "message": "操作已中断"}})
        return 130
    except Exception as e:  # noqa: BLE001
        if getattr(args, "debug", False):
            traceback.print_exc()
        emit({"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(e)}})
        return EXIT_GENERAL
