import asyncio
import os
import shutil
import subprocess
import tempfile
import urllib.parse
import zipfile
from pathlib import Path

from downloader import download_file, ensure_media_file_mode, sanitize_filename

from ..errors import (
    CliError,
    EXIT_DOWNLOAD,
    EXIT_NOT_FOUND,
    EXIT_USAGE,
)

QUALITIES = ("original", "regular", "small", "thumb")
UGOIRA_FORMATS = ("gif", "webp", "mp4", "zip")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
_QUALITY_ALIASES = {
    "best": "original",
    "orig": "original",
    "large": "regular",
    "medium": "small",
    "square_medium": "thumb",
    "thumbnail": "thumb",
}


def parse_quality(spec):
    text = "original" if spec is None else str(spec).strip().lower()
    text = _QUALITY_ALIASES.get(text, text)
    if text not in QUALITIES:
        raise CliError(
            "INVALID_QUALITY", f"未知画质: {spec}", EXIT_USAGE,
            hint="可用: original、regular、small、thumb",
        )
    return text


def parse_ugoira_format(spec):
    text = "gif" if spec is None else str(spec).strip().lower()
    if text not in UGOIRA_FORMATS:
        raise CliError(
            "INVALID_INPUT", f"未知动图格式: {spec}", EXIT_USAGE,
            hint="可用: gif、webp、mp4、zip",
        )
    return text


def parse_pages(spec, page_count):
    try:
        count = int(page_count or 0)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        raise CliError("PAGE_OUT_OF_RANGE", "作品没有可用页面", EXIT_NOT_FOUND)
    text = (spec or "all").strip().lower()
    if text in ("", "all", "*"):
        return list(range(1, count + 1))
    pages = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            left, right = part.split("-", 1)
            left, right = left.strip(), right.strip()
            if not (left.isdigit() and right.isdigit()):
                raise CliError("INVALID_INPUT", f"无效的页码范围: {part}", EXIT_USAGE,
                               hint="示例: --pages all 或 --pages 1,3-5")
            start, end = int(left), int(right)
            if start < 1 or end < start:
                raise CliError("INVALID_INPUT", f"无效的页码范围: {part}", EXIT_USAGE,
                               hint="页码从 1 开始，示例: --pages 1,3-5")
            pages.update(range(start, end + 1))
        else:
            if not part.isdigit() or int(part) < 1:
                raise CliError("INVALID_INPUT", f"无效的页码: {part}", EXIT_USAGE,
                               hint="页码从 1 开始，示例: --pages 1,3-5")
            pages.add(int(part))
    if not pages:
        raise CliError("INVALID_INPUT", "--pages 不能为空", EXIT_USAGE,
                       hint="示例: --pages all 或 --pages 1,3-5")
    selected = sorted(pages)
    if any(page > count for page in selected):
        raise CliError(
            "PAGE_OUT_OF_RANGE",
            f"页码范围超出作品页数（共 {count} 页）: {','.join(str(p) for p in selected)}",
            EXIT_NOT_FOUND,
            details={"page_count": count, "requested": selected},
        )
    return selected


def extension_from_url(url, default="jpg"):
    path = urllib.parse.urlsplit(str(url or "")).path
    suffix = Path(path).suffix.lower()
    if suffix in _IMAGE_EXTS:
        return suffix[1:]
    return default


def build_base_name(detail):
    user = detail.get("user") or {}
    artist = (user.get("name") or "unknown").strip()
    title = (detail.get("title") or "").strip()
    base = f"{artist} - {title} [{detail.get('id')}]"
    return sanitize_filename(base, max_len=120)


def _default_pixiv_dir(cfg):
    download_dir = (cfg or {}).get("download_dir") or str(Path.home() / "Downloads")
    return Path(download_dir).expanduser() / "pixiv"


def resolve_output_path(out_arg, default_dir, filename, ext, single_file):
    if out_arg:
        raw = str(out_arg)
        out = Path(out_arg).expanduser()
        if raw.endswith(("/", "\\")) or out.is_dir():
            return out / filename
        if single_file:
            if out.suffix.lower() != "." + ext.lower():
                return out.with_suffix("." + ext)
            return out
        if out.suffix:
            raise CliError(
                "INVALID_INPUT", f"多页作品 -o 需指定目录: {out_arg}", EXIT_USAGE,
                hint="示例: -o D:\\pixiv\\out 或 -o dir/",
            )
        return out / filename
    return default_dir / filename


def plan_illust_files(detail, quality, pages, out_arg, cfg):
    pages_info = {
        entry.get("page"): entry
        for entry in (detail.get("pages") or [])
        if isinstance(entry, dict) and entry.get("page") is not None
    }
    base = build_base_name(detail)
    default_dir = _default_pixiv_dir(cfg)
    single_file = len(pages) == 1
    plans = []
    for page in pages:
        entry = pages_info.get(page)
        if entry is None:
            raise CliError(
                "PAGE_OUT_OF_RANGE", f"作品没有第 {page} 页", EXIT_NOT_FOUND,
                details={"page": page, "page_count": len(pages_info)},
            )
        urls = entry.get("urls") or {}
        url = urls.get(quality)
        if not url:
            available = [q for q in QUALITIES if urls.get(q)]
            raise CliError(
                "QUALITY_UNAVAILABLE",
                f"第 {page} 页没有 {quality} 画质",
                EXIT_NOT_FOUND,
                hint="可用画质: " + (", ".join(available) or "无"),
                details={"page": page, "requested": quality, "available": available},
            )
        ext = extension_from_url(url, "jpg")
        filename = f"{base}_p{page}.{ext}"
        target = resolve_output_path(out_arg, default_dir, filename, ext, single_file)
        plans.append({
            "page": page,
            "url": url,
            "file": str(target),
            "ext": ext,
            "width": entry.get("width") or detail.get("width"),
            "height": entry.get("height") or detail.get("height"),
        })
    return plans


def plan_ugoira_file(detail, ugoira_format, out_arg, cfg):
    ugoira = detail.get("ugoira") or {}
    zip_url = ugoira.get("zip_url")
    if not zip_url:
        raise CliError("NO_UGOIRA_DATA", "未获取到动图压缩包地址", EXIT_NOT_FOUND,
                       hint="该作品可能已下架，或账号无权访问")
    frames = ugoira.get("frames") or []
    base = build_base_name(detail)
    default_dir = _default_pixiv_dir(cfg)
    filename = f"{base}.{ugoira_format}"
    target = resolve_output_path(out_arg, default_dir, filename, ugoira_format, single_file=True)
    return {
        "page": 1,
        "url": zip_url,
        "file": str(target),
        "ext": ugoira_format,
        "frames": frames,
    }


def ffmpeg_available(ffmpeg):
    if ffmpeg and os.path.isfile(ffmpeg):
        return True
    return bool(ffmpeg and shutil.which(ffmpeg))


def _extract_frames(zip_path, frames, workdir):
    items = [frame for frame in (frames or []) if isinstance(frame, dict) and frame.get("file")]
    if not items:
        raise CliError("NO_UGOIRA_FRAMES", "动图缺少帧信息", EXIT_NOT_FOUND)
    concat_lines = ["ffconcat version 1.0"]
    written = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            lookup = {}
            for name in names:
                lookup.setdefault(os.path.basename(name.replace("\\", "/")), name)
            for index, frame in enumerate(items):
                raw = str(frame.get("file") or "").replace("\\", "/")
                base = os.path.basename(raw)
                if not base or base in (".", ".."):
                    raise CliError("UGOIRA_CORRUPT", f"非法帧文件名: {frame.get('file')}", EXIT_DOWNLOAD)
                member = raw if raw in names else lookup.get(base)
                if member is None:
                    raise CliError(
                        "UGOIRA_CORRUPT", f"动图压缩包缺少帧文件: {frame.get('file')}", EXIT_DOWNLOAD,
                    )
                suffix = Path(base).suffix.lower()
                if suffix not in _IMAGE_EXTS:
                    suffix = ".jpg"
                frame_name = f"frame_{index:04d}{suffix}"
                with zf.open(member) as src, open(os.path.join(workdir, frame_name), "wb") as dst:
                    shutil.copyfileobj(src, dst)
                try:
                    delay_ms = int(frame.get("delay") or 0)
                except (TypeError, ValueError):
                    delay_ms = 0
                delay = max(delay_ms, 10) / 1000.0
                concat_lines.append(f"file '{frame_name}'")
                concat_lines.append(f"duration {delay:.3f}")
                written.append(frame_name)
    except zipfile.BadZipFile as exc:
        raise CliError("UGOIRA_CORRUPT", f"动图压缩包损坏: {exc}", EXIT_DOWNLOAD) from exc
    concat_lines.append(f"file '{written[-1]}'")
    with open(os.path.join(workdir, "frames.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(concat_lines) + "\n")


def convert_ugoira(ffmpeg, zip_path, frames, fmt, out_path, workdir):
    _extract_frames(zip_path, frames, workdir)
    out_name = f"out.{fmt}"
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", "frames.txt"]
    if fmt == "gif":
        cmd += [
            "-vf", "split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
            "-loop", "0", "-fps_mode", "vfr", out_name,
        ]
    elif fmt == "webp":
        cmd += [
            "-c:v", "libwebp_anim", "-lossless", "0", "-q:v", "80",
            "-loop", "0", "-fps_mode", "vfr", out_name,
        ]
    elif fmt == "mp4":
        cmd += [
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-fps_mode", "vfr", out_name,
        ]
    else:
        raise CliError("INVALID_INPUT", f"不支持的动图格式: {fmt}", EXIT_USAGE)

    try:
        proc = subprocess.run(
            cmd, cwd=workdir, capture_output=True, text=True, timeout=300,
        )
    except FileNotFoundError as exc:
        raise CliError("FFMPEG_NOT_FOUND", f"找不到 ffmpeg: {ffmpeg}", 1,
                       hint="安装 ffmpeg 并加入 PATH，或 `bili config set ffmpeg <路径>`") from exc
    except subprocess.TimeoutExpired as exc:
        raise CliError("UGOIRA_CONVERT_FAILED", "ffmpeg 转换动图超时", EXIT_DOWNLOAD) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:500]
        raise CliError("UGOIRA_CONVERT_FAILED", f"ffmpeg 转换动图失败: {detail}", EXIT_DOWNLOAD,
                       details={"format": fmt})

    converted = os.path.join(workdir, out_name)
    if not os.path.exists(converted) or os.path.getsize(converted) == 0:
        raise CliError("UGOIRA_CONVERT_FAILED", "ffmpeg 未生成有效的动图文件", EXIT_DOWNLOAD,
                       details={"format": fmt})

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    part_path = Path(str(target) + ".part")
    try:
        shutil.copyfile(converted, part_path)
        os.replace(part_path, target)
        ensure_media_file_mode(str(target))
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass
    return str(target)


async def download_ugoira_file(session, plan, fmt, ffmpeg, progress):
    callback = lambda percent: progress.update("download", percent)  # noqa: E731
    if fmt == "zip":
        await download_file(session, plan["url"], plan["file"], callback)
        return plan["file"]
    with tempfile.TemporaryDirectory(prefix="pixiv-ugoira-") as workdir:
        zip_path = os.path.join(workdir, "ugoira.zip")
        await download_file(session, plan["url"], zip_path, callback)
        return await asyncio.to_thread(
            convert_ugoira, ffmpeg, zip_path, plan.get("frames") or [],
            fmt, plan["file"], workdir,
        )
