"""S1: File filtering, Metadata (EXIF / ffprobe / filename / mtime), GPS, MP4 frame sampling & grid thumbs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable

from PIL import ExifTags, Image, ImageOps

from colab.runtime_env import release_memory
from shared.constants import (
    DIR_THUMBS_COMPARE,
    DIR_THUMBS_GRID,
    SUPPORTED_VIDEO_EXTENSIONS,
    is_android_trash_path,
)
from shared.schemas import MediaItem

try:
    import pillow_heif  # type: ignore

    pillow_heif.register_heif_opener()
except Exception:
    pass

ProgressCallback = Callable[[int, int, str], None]

_TAG_MODEL = 272
_TAG_DATETIME = 306
_TAG_EXIF_IFD = 34665
_TAG_GPS_IFD = 34853
_TAG_DATETIME_ORIGINAL = 36867
_TAG_DATETIME_DIGITIZED = 36868

# Matches YYYYMMDD_HHMMSS, YYYY-MM-DD HH-MM-SS, YYYYMMDD, YYYY-MM-DD
_DT_PATTERNS = (
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)[-_ T]?([0-2]\d)[-_:]?([0-5]\d)[-_:]?([0-5]\d)(?!\d)"),
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)(?!\d)"),
)


def parse_datetime_from_text(text: str) -> str:
    """Extract an ISO-8601 timestamp from a filename or folder name if present."""
    for idx, pattern in enumerate(_DT_PATTERNS):
        match = pattern.search(text)
        if not match:
            continue
        parts = [int(g) for g in match.groups()]
        try:
            if idx == 0:
                dt = datetime(parts[0], parts[1], parts[2], parts[3], parts[4], parts[5])
            else:
                dt = datetime(parts[0], parts[1], parts[2], 12, 0, 0)
            return dt.isoformat()
        except ValueError:
            continue
    return ""


def _parse_exif_datetime(raw: str) -> str:
    cleaned = raw.strip().replace("\x00", "")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(cleaned, fmt).isoformat()
        except ValueError:
            continue
    return ""


def _ratio_to_float(val: Any) -> float:
    try:
        return float(val)
    except Exception:
        if isinstance(val, tuple) and len(val) == 2 and val[1]:
            return float(val[0]) / float(val[1])
        return 0.0


def _dms_to_decimal(dms: Any, ref: str) -> float | None:
    try:
        dec = _ratio_to_float(dms[0]) + _ratio_to_float(dms[1]) / 60.0 + _ratio_to_float(dms[2]) / 3600.0
        if ref.upper() in {"S", "W"}:
            dec = -dec
        return round(dec, 6)
    except Exception:
        return None


def _parse_iso6709(location: str) -> tuple[float | None, float | None]:
    """Parse QuickTime/MP4 ISO6709 string like '+25.1140+121.5282+010.0/'."""
    match = re.match(r"^([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)", location.strip())
    if not match:
        return None, None
    try:
        return round(float(match.group(1)), 6), round(float(match.group(2)), 6)
    except ValueError:
        return None, None


def extract_photo_exif(file_path: Path) -> tuple[str, str, float | None, float | None, int, int]:
    """Return (taken_at_iso, camera_model, lat, lon, width, height) for a photo."""
    try:
        with Image.open(file_path) as img:
            exif = img.getexif()
            transposed = ImageOps.exif_transpose(img)
            width, height = transposed.size
            if not exif:
                return "", "", None, None, width, height

            camera = str(exif.get(_TAG_MODEL, "")).strip().replace("\x00", "")
            raw_dt = ""
            try:
                exif_ifd = exif.get_ifd(_TAG_EXIF_IFD)
            except Exception:
                exif_ifd = {}
            for cand in (
                exif_ifd.get(_TAG_DATETIME_ORIGINAL),
                exif_ifd.get(_TAG_DATETIME_DIGITIZED),
                exif.get(_TAG_DATETIME),
            ):
                if cand:
                    raw_dt = str(cand)
                    break
            taken_at = _parse_exif_datetime(raw_dt) if raw_dt else ""

            lat: float | None = None
            lon: float | None = None
            try:
                gps_ifd = exif.get_ifd(_TAG_GPS_IFD)
                gps_named = {ExifTags.GPSTAGS.get(k, k): v for k, v in gps_ifd.items()}
                if "GPSLatitude" in gps_named and "GPSLatitudeRef" in gps_named:
                    lat = _dms_to_decimal(gps_named["GPSLatitude"], str(gps_named["GPSLatitudeRef"]))
                if "GPSLongitude" in gps_named and "GPSLongitudeRef" in gps_named:
                    lon = _dms_to_decimal(gps_named["GPSLongitude"], str(gps_named["GPSLongitudeRef"]))
            except Exception:
                pass
            return taken_at, camera, lat, lon, width, height
    except Exception:
        return "", "", None, None, 0, 0


def convert_utc_iso_to_local_naive(raw_ct: str, tz_offset_hours: float = 8.0) -> str:
    """Convert an ISO-8601 timestamp (typically UTC 'Z' from MP4 ffprobe) to local naive time."""
    cleaned = str(raw_ct).strip()
    if not cleaned:
        return ""
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            target_tz = timezone(timedelta(hours=tz_offset_hours))
            dt = dt.astimezone(target_tz).replace(tzinfo=None)
        return dt.isoformat(timespec="seconds")
    except ValueError:
        return parse_datetime_from_text(cleaned)


def extract_mp4_metadata(
    file_path: Path,
    tz_offset_hours: float = 8.0,
) -> tuple[str, float | None, float | None, int, int, float]:
    """Use ffprobe (when available) to extract (creation_time_local, lat, lon, width, height, duration)."""
    if not shutil.which("ffprobe"):
        return "", None, None, 0, 0, 0.0
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return "", None, None, 0, 0, 0.0
        data = json.loads(proc.stdout)
        fmt = data.get("format", {})
        tags = fmt.get("tags", {}) or {}
        duration = float(fmt.get("duration", 0.0) or 0.0)

        width, height = 0, 0
        for st in data.get("streams", []):
            if st.get("codec_type") == "video":
                width = int(st.get("width", 0) or 0)
                height = int(st.get("height", 0) or 0)
                break

        taken_at = ""
        raw_ct = tags.get("creation_time") or tags.get("com.apple.quicktime.creationdate") or ""
        if raw_ct:
            taken_at = convert_utc_iso_to_local_naive(str(raw_ct), tz_offset_hours=tz_offset_hours)

        lat, lon = None, None
        for key in ("com.apple.quicktime.location.ISO6709", "location", "location-eng"):
            if key in tags:
                lat, lon = _parse_iso6709(str(tags[key]))
                if lat is not None:
                    break
        return taken_at, lat, lon, width, height, round(duration, 2)
    except Exception:
        return "", None, None, 0, 0, 0.0


def _thumb_stem(relative_path: str) -> str:
    return hashlib.sha1(relative_path.encode("utf-8")).hexdigest()[:16]


def save_resized_thumb(img: Image.Image, dest_path: Path, max_side: int, quality: int = 80) -> None:
    """Encode thumbnail to JPEG in memory first, then write bytes cleanly (Drive FUSE safe)."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    copy_img = img.convert("RGB")
    copy_img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    copy_img.save(buf, format="JPEG", quality=quality, optimize=True)
    dest_path.write_bytes(buf.getvalue())


def _score_frame_representativeness(frame: Image.Image) -> float:
    """Quickly score a video frame for sharpness + balanced exposure to pick the best cover frame."""
    from PIL import ImageFilter, ImageStat

    small = frame.convert("L")
    small.thumbnail((512, 512), Image.Resampling.BILINEAR)
    lap = ImageFilter.Kernel((3, 3), (-1, -1, -1, -1, 8, -1, -1, -1, -1), scale=1, offset=128)
    edges = small.filter(lap)
    if edges.width > 4 and edges.height > 4:
        edges = edges.crop((2, 2, edges.width - 2, edges.height - 2))
    sharp = ImageStat.Stat(edges).stddev[0]
    mean_luma = ImageStat.Stat(small).mean[0]
    # Penalize nearly black or blown-out fade-in/fade-out frames
    exposure_pen = 0.0
    if mean_luma < 25.0:
        exposure_pen = (25.0 - mean_luma) * 1.5
    elif mean_luma > 235.0:
        exposure_pen = (mean_luma - 235.0) * 1.5
    return sharp - exposure_pen


def extract_mp4_contact_sheet(
    video_path: Path,
    duration_sec: float,
    grid_thumb_path: Path,
    contact_sheet_path: Path,
) -> tuple[bool, bool]:
    """Sample 5 frames across the MP4 (12%, 32%, 52%, 72%, 90%), pick the sharpest
    representative frame as grid_thumb, and stitch 4 key frames into a 2x2 contact sheet.
    """
    if not shutil.which("ffmpeg"):
        return False, False
    ratios = (0.12, 0.32, 0.52, 0.72, 0.90)
    dur = duration_sec if duration_sec > 0.5 else 4.0
    frames: list[Image.Image] = []
    tmp_dir = contact_sheet_path.parent / f".frames_{contact_sheet_path.stem}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        for i, ratio in enumerate(ratios):
            ts = max(0.0, dur * ratio)
            out_jpg = tmp_dir / f"f{i}.jpg"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-ss",
                    f"{ts:.2f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "4",
                    str(out_jpg),
                ],
                capture_output=True,
                check=False,
                timeout=15,
            )
            if out_jpg.exists():
                with Image.open(out_jpg) as im:
                    frames.append(im.convert("RGB").copy())
        if not frames:
            return False, False

        # Pick the sharpest, best-exposed representative frame as the grid cover thumbnail
        best_frame = max(frames, key=_score_frame_representativeness)
        save_resized_thumb(best_frame, grid_thumb_path, max_side=256, quality=80)

        # Pick 4 evenly distributed frames (ensuring best_frame is included) for the 2x2 contact sheet
        if len(frames) >= 5:
            sheet_frames = [frames[0], best_frame, frames[3], frames[4]]
        else:
            sheet_frames = frames[:4]

        # Build 2x2 contact sheet (each tile 448x336 -> 896x672 total) for VLM + UI preview
        tile_w, tile_h = 448, 336
        sheet = Image.new("RGB", (tile_w * 2, tile_h * 2), (24, 24, 24))
        positions = ((0, 0), (tile_w, 0), (0, tile_h), (tile_w, tile_h))
        for idx, frame in enumerate(sheet_frames[:4]):
            tile = ImageOps.contain(frame, (tile_w, tile_h), Image.Resampling.LANCZOS)
            ox = positions[idx][0] + (tile_w - tile.width) // 2
            oy = positions[idx][1] + (tile_h - tile.height) // 2
            sheet.paste(tile, (ox, oy))
        contact_sheet_path.parent.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        sheet.save(buf, format="JPEG", quality=82, optimize=True)
        contact_sheet_path.write_bytes(buf.getvalue())
        return True, True
    except Exception:
        return False, False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def resolve_taken_at(
    relative_path: str,
    meta_dt: str,
    meta_source: str,
    mtime_iso: str,
) -> tuple[str, str]:
    """Apply strict taken_at priority: EXIF/mp4_meta -> filename -> parent folder -> mtime."""
    if meta_dt:
        return meta_dt, meta_source

    p = Path(relative_path)
    from_name = parse_datetime_from_text(p.stem)
    if from_name:
        return from_name, "filename"

    for parent in p.parents:
        if str(parent) in ("", "."):
            continue
        from_folder = parse_datetime_from_text(parent.name)
        if from_folder:
            return from_folder, "folder"

    if mtime_iso:
        try:
            dt = datetime.fromisoformat(mtime_iso)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt.isoformat(timespec="seconds"), "mtime"
        except ValueError:
            return mtime_iso, "mtime"
    return "", "mtime"


def run_scan_metadata_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    chunk_size: int = 16,
    tz_offset_hours: float = 8.0,
    on_progress: ProgressCallback | None = None,
) -> list[MediaItem]:
    """Filter out Android trash, extract EXIF/MP4 metadata, GPS, and generate grid thumbs."""
    # Filter out any Android trash paths defensively
    clean_items = [it for it in items if not is_android_trash_path(it.relative_path)]
    total = len(clean_items)

    for idx, item in enumerate(clean_items, start=1):
        if item.s1_done:
            continue
        file_path = photos_root / item.relative_path
        if not file_path.exists():
            item.s1_done = True
            continue

        ext = file_path.suffix.lower()
        item.media_type = "video" if ext in SUPPORTED_VIDEO_EXTENSIONS else "photo"
        if not item.size_bytes:
            item.size_bytes = file_path.stat().st_size
        if not item.mtime_iso:
            item.mtime_iso = (
                datetime.fromtimestamp(file_path.stat().st_mtime, tz=timezone.utc)
                .replace(microsecond=0)
                .isoformat()
            )

        stem = _thumb_stem(item.relative_path)
        grid_rel = f"{DIR_THUMBS_GRID}/{stem}.jpg"
        grid_abs = working_dir / grid_rel

        if item.media_type == "photo":
            exif_dt, camera, lat, lon, w, h = extract_photo_exif(file_path)
            item.camera_model = camera
            item.lat = lat
            item.lon = lon
            item.width = w
            item.height = h
            item.taken_at, item.time_source = resolve_taken_at(
                item.relative_path, exif_dt, "exif", item.mtime_iso
            )
            if not grid_abs.exists():
                try:
                    with Image.open(file_path) as im:
                        im = ImageOps.exif_transpose(im)
                        save_resized_thumb(im, grid_abs, max_side=256, quality=78)
                    item.grid_thumb_rel = grid_rel
                except Exception as exc:
                    print(f"[WARN] Failed to create grid thumb for {item.relative_path}: {exc}")
            else:
                item.grid_thumb_rel = grid_rel
        else:
            mp4_dt, lat, lon, w, h, dur = extract_mp4_metadata(file_path, tz_offset_hours=tz_offset_hours)
            item.lat = lat
            item.lon = lon
            item.width = w
            item.height = h
            item.duration_sec = dur
            item.taken_at, item.time_source = resolve_taken_at(
                item.relative_path, mp4_dt, "mp4_meta", item.mtime_iso
            )
            sheet_rel = f"{DIR_THUMBS_COMPARE}/{stem}_sheet.jpg"
            sheet_abs = working_dir / sheet_rel
            ok_grid, ok_sheet = extract_mp4_contact_sheet(file_path, dur, grid_abs, sheet_abs)
            if ok_grid:
                item.grid_thumb_rel = grid_rel
            if ok_sheet:
                item.contact_sheet_rel = sheet_rel
                item.compare_thumb_rel = sheet_rel

        item.s1_done = True
        if idx % chunk_size == 0 or idx == total:
            release_memory()
            if on_progress:
                on_progress(idx, total, item.relative_path)

    return clean_items
