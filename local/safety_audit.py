"""Pre-Delete Safety Auditor (`local/safety_audit.py`).

Verifies 100% SHA-256 content coverage before the user deletes old messy local folders:
- Every unique photo/video in `old_source_dir` must physically exist in `new_library_root`
  (either under `01_~05_` kept folders or `99_待清理回收桶/`, or logged as intentionally emptied trash).
- 100% duplicate copies inside `old_source_dir` are recognized via SHA-256 as covered by their
  surviving canonical file in `new_library_root`, and reported as reclaimed duplicate space!
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
from typing import Callable

from shared.constants import (
    FOLDER_PEOPLE_HIGHLIGHTS,
    SUPPORTED_MEDIA_EXTENSIONS,
    is_android_trash_path,
)

AuditProgressCallback = Callable[[int, int, str], None]


@dataclass
class SafetyAuditReport:
    """Result of comparing an old messy local folder against the downloaded clean library."""

    old_source_dir: str
    new_library_root: str
    is_safe_to_delete: bool
    total_source_files: int
    unique_source_hashes: int
    verified_hashes_in_library: int
    duplicate_files_in_source: int
    reclaimed_duplicate_bytes: int
    missing_relative_paths: list[str] = field(default_factory=list)


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def index_library_sha256(
    new_library_root: Path,
    progress_cb: AuditProgressCallback | None = None,
) -> set[str]:
    """Collect SHA-256 of all physical media files in `new_library_root` (skipping `00_人物成長集錦` hardlinks)."""
    root = new_library_root.resolve()
    if not root.exists():
        return set()
    lib_files: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if rel.startswith(FOLDER_PEOPLE_HIGHLIGHTS + "/") or rel.startswith("_archive_logs/"):
            continue
        if p.suffix.lower() not in SUPPORTED_MEDIA_EXTENSIONS:
            continue
        lib_files.append(p)

    hashes: set[str] = set()
    total = len(lib_files)
    for idx, p in enumerate(lib_files, start=1):
        hashes.add(_sha256_file(p))
        if progress_cb and (idx % 20 == 0 or idx == total):
            progress_cb(idx, total, f"索引新相簿庫指紋 ({idx}/{total})")
    return hashes


def audit_old_source_safe_to_delete(
    old_source_dir: Path,
    new_library_root: Path,
    known_emptied_trash_hashes: set[str] | None = None,
    progress_cb: AuditProgressCallback | None = None,
) -> SafetyAuditReport:
    """Verify every unique media file in `old_source_dir` has landed safely in `new_library_root`."""
    src_root = old_source_dir.resolve()
    lib_root = new_library_root.resolve()
    if not src_root.exists():
        raise FileNotFoundError(f"找不到舊來源資料夾：{src_root}")
    if src_root == lib_root or lib_root in src_root.parents or src_root in lib_root.parents:
        raise ValueError("舊來源資料夾與新總相簿庫路徑不可互相重疊！")

    library_hashes = index_library_sha256(lib_root, progress_cb=progress_cb)
    if known_emptied_trash_hashes:
        library_hashes |= known_emptied_trash_hashes

    src_candidates: list[tuple[Path, str]] = []
    for p in sorted(src_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src_root).as_posix()
        if is_android_trash_path(rel):
            continue
        if p.suffix.lower() not in SUPPORTED_MEDIA_EXTENSIONS:
            continue
        src_candidates.append((p, rel))

    seen_src_hashes: set[str] = set()
    total_files = len(src_candidates)
    dup_files = 0
    dup_bytes = 0
    missing_paths: list[str] = []

    for idx, (p, rel) in enumerate(src_candidates, start=1):
        fsize = p.stat().st_size
        sha = _sha256_file(p)

        if sha in seen_src_hashes:
            dup_files += 1
            dup_bytes += fsize
        else:
            seen_src_hashes.add(sha)

        if sha not in library_hashes:
            missing_paths.append(rel)

        if progress_cb and (idx % 15 == 0 or idx == total_files):
            progress_cb(idx, total_files, f"核對舊檔 SHA-256 ({idx}/{total_files})：{p.name}")

    verified_unique = sum(1 for h in seen_src_hashes if h in library_hashes)
    is_safe = len(missing_paths) == 0 and total_files > 0

    return SafetyAuditReport(
        old_source_dir=str(src_root),
        new_library_root=str(lib_root),
        is_safe_to_delete=is_safe,
        total_source_files=total_files,
        unique_source_hashes=len(seen_src_hashes),
        verified_hashes_in_library=verified_unique,
        duplicate_files_in_source=dup_files,
        reclaimed_duplicate_bytes=dup_bytes,
        missing_relative_paths=missing_paths,
    )
