"""Lightweight local media scanner (photos + MP4) excluding Android trash files."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re

from shared.constants import (
    SUPPORTED_MEDIA_EXTENSIONS,
    SUPPORTED_VIDEO_EXTENSIONS,
    is_android_trash_path,
)
from shared.schemas import BatchManifest, SourceFileEntry, utc_now_iso


def sanitize_batch_id(raw_name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name.strip())
    cleaned = cleaned.strip("._-")
    return cleaned or generate_batch_id()


def generate_batch_id(prefix: str = "album") -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", prefix.strip()).strip("_") or "album"
    return f"{stamp}_{safe_prefix}"


def scan_source_folder(
    source_dir: Path,
    batch_id: str | None = None,
    extensions: frozenset[str] = SUPPORTED_MEDIA_EXTENSIONS,
) -> BatchManifest:
    """Scan local folder for supported photos + MP4 while excluding Android .trashed* files."""
    root = source_dir.resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {root}")

    resolved_batch_id = sanitize_batch_id(batch_id) if batch_id else generate_batch_id(root.name)
    entries: list[SourceFileEntry] = []
    total_bytes = 0
    photo_count = 0
    video_count = 0
    excluded_trash_count = 0

    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if is_android_trash_path(rel):
            excluded_trash_count += 1
            continue
        ext = path.suffix.lower()
        if ext not in extensions:
            continue

        stat = path.stat()
        mtime_iso = (
            datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            .replace(microsecond=0)
            .isoformat()
        )
        media_type = "video" if ext in SUPPORTED_VIDEO_EXTENSIONS else "photo"
        if media_type == "video":
            video_count += 1
        else:
            photo_count += 1

        entries.append(
            SourceFileEntry(
                relative_path=rel,
                size_bytes=stat.st_size,
                mtime_iso=mtime_iso,
                extension=ext,
                media_type=media_type,
            )
        )
        total_bytes += stat.st_size

    entries.sort(key=lambda e: e.relative_path)

    return BatchManifest(
        batch_id=resolved_batch_id,
        created_at=utc_now_iso(),
        source_label=root.name,
        total_files=len(entries),
        total_bytes=total_bytes,
        photo_count=photo_count,
        video_count=video_count,
        excluded_trash_count=excluded_trash_count,
        files=entries,
    )
