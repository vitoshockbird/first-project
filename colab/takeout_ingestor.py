"""S0: Google Photos Takeout streaming ingestor, date-range filter, and JSON sidecar Stitcher (v3.1).

Why this architecture is safe, lossless, and zero-local-bandwidth:
1. Leaves the user's live Google Photos cloud library 100% UNTOUCHED (read-only export).
2. Reads Takeout `.zip` / `.tgz` / `.tar.gz` or extracted folders directly from Google Drive
   (e.g. `MyDrive/Takeout/` or `PhotoOrganizer/cloud_inbox/`), extracting one archive at a time
   onto Colab's fast `/content/tmp` SSD so 12GB RAM and `/content` disk never overflow.
3. Matches all Google Takeout sidecar variants (`*.json`, `*.supplemental-metadata.json`,
   truncated 46-char names, `(1)` numbered files, and `-已編輯` / `~2` edited variants) to
   restore exact `photoTakenTime`, `geoData` (filtering out 0.0,0.0 Null Island), `people`
   face labels, and `favorited` status.
4. Supports exact date-range triggering (e.g. `2026-01-01` .. `2026-09-30`) and immediate
   cross-batch `GlobalDedupeDB` SHA-256 skipping so previously archived months are never re-copied.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
from typing import Any
import zipfile

from colab.runtime_env import get_ephemeral_scratch_dir, release_memory
from colab.stages.scan_metadata import extract_mp4_metadata, extract_photo_exif, parse_datetime_from_text
from shared.constants import (
    DIR_CLOUD_INBOX,
    DIR_INCOMING,
    DIR_MODELS,
    FILE_GLOBAL_SEEN_DB,
    FILE_MANIFEST,
    FILE_READY_FLAG,
    SUPPORTED_MEDIA_EXTENSIONS,
    SUPPORTED_VIDEO_EXTENSIONS,
    is_android_trash_path,
)
from shared.global_dedupe_db import GlobalDedupeDB
from shared.schemas import BatchManifest, SourceFileEntry, read_json, utc_now_iso, write_json_atomic

FILE_TAKEOUT_SIDECARS = "takeout_sidecars.json"

_EDITED_SUFFIX_RE = re.compile(r"(?:[-_](?:已編輯|edited)|~\d+)$", re.IGNORECASE)
_NUMBERED_DUP_RE = re.compile(r"(\(\d+\))$")


@dataclass
class TakeoutSidecarMeta:
    """Normalized metadata recovered from a Google Photos Takeout JSON sidecar."""

    taken_at_local: str = ""
    lat: float | None = None
    lon: float | None = None
    people: list[str] = field(default_factory=list)
    favorited: bool = False
    trashed: bool = False
    description: str = ""
    title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TakeoutSidecarMeta:
        return cls(
            taken_at_local=str(data.get("taken_at_local", "")),
            lat=float(data["lat"]) if data.get("lat") is not None else None,
            lon=float(data["lon"]) if data.get("lon") is not None else None,
            people=[str(p) for p in data.get("people", []) if p],
            favorited=bool(data.get("favorited", False)),
            trashed=bool(data.get("trashed", False)),
            description=str(data.get("description", "")),
            title=str(data.get("title", "")),
        )


def parse_takeout_json_payload(raw_data: dict[str, Any], tz_offset_hours: float = 8.0) -> TakeoutSidecarMeta:
    """Parse raw Google Takeout JSON object into normalized local timestamp, GPS, and people tags."""
    meta = TakeoutSidecarMeta(
        favorited=bool(raw_data.get("favorited", False)),
        trashed=bool(raw_data.get("trashed", False)),
        description=str(raw_data.get("description", "") or "").strip(),
        title=str(raw_data.get("title", "") or "").strip(),
    )

    # 1. Capture timestamp (photoTakenTime.timestamp is Unix UTC epoch seconds)
    pt = raw_data.get("photoTakenTime") or {}
    ts_str = str(pt.get("timestamp", "") or "").strip()
    if ts_str.lstrip("-").isdigit():
        epoch = int(ts_str)
        if epoch > 0:
            target_tz = timezone(timedelta(hours=tz_offset_hours))
            dt_local = datetime.fromtimestamp(epoch, tz=target_tz).replace(tzinfo=None)
            meta.taken_at_local = dt_local.isoformat(timespec="seconds")

    # 2. GPS coordinates (prefer geoData which includes user manual fixes, fallback to geoDataExif)
    for geo_key in ("geoData", "geoDataExif"):
        geo = raw_data.get(geo_key)
        if not isinstance(geo, dict):
            continue
        try:
            lat = float(geo.get("latitude", 0.0) or 0.0)
            lon = float(geo.get("longitude", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        # Reject Google Takeout's (0.0, 0.0) placeholder for "no location"
        if abs(lat) < 1e-5 and abs(lon) < 1e-5:
            continue
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            meta.lat = round(lat, 6)
            meta.lon = round(lon, 6)
            break

    # 3. Face / People tags recognized in Google Photos
    people_raw = raw_data.get("people")
    if isinstance(people_raw, list):
        names: list[str] = []
        for entry in people_raw:
            if isinstance(entry, dict):
                nm = str(entry.get("name", "") or "").strip()
                if nm and nm not in names:
                    names.append(nm)
        meta.people = names

    return meta


def find_matching_sidecar_json(media_file: Path, dir_json_map: dict[str, Path]) -> Path | None:
    """Match a media file against all known Google Takeout JSON sidecar naming conventions.

    Handles:
    - `IMG_001.JPG.json`
    - `IMG_001.JPG.supplemental-metadata.json` (and truncated `.supplemen.json` / `.s.json`)
    - `IMG_001(1).JPG` -> `IMG_001.JPG(1).json` or `IMG_001(1).JPG.json`
    - `IMG_001-已編輯.JPG` / `IMG_001-edited.jpg` / `IMG_001~2.jpg` -> base `IMG_001.JPG.json`
    - Google Takeout 46-char filename truncation before `.json`
    """
    if not dir_json_map:
        return None

    fname = media_file.name
    fname_low = fname.lower()
    stem = media_file.stem
    ext = media_file.suffix

    # Exact & supplemental prefix matches
    candidates = [
        f"{fname_low}.json",
        f"{fname_low}.supplemental-metadata.json",
        f"{stem.lower()}.json",
    ]

    # Numbered duplicate e.g. IMG_1234(1).jpg -> IMG_1234.jpg(1).json
    num_match = _NUMBERED_DUP_RE.search(stem)
    if num_match:
        num_tag = num_match.group(1).lower()
        clean_stem = stem[: num_match.start()].lower()
        candidates.append(f"{clean_stem}{ext.lower()}{num_tag}.json")
        candidates.append(f"{clean_stem}{ext.lower()}.supplemental-metadata{num_tag}.json")

    # Edited variant e.g. IMG_1234-已編輯.jpg or PXL_...~2.jpg -> IMG_1234.jpg.json
    base_stem = _EDITED_SUFFIX_RE.sub("", stem)
    if base_stem != stem:
        base_fname = f"{base_stem}{ext}".lower()
        candidates.extend(
            [
                f"{base_fname}.json",
                f"{base_fname}.supplemental-metadata.json",
                f"{base_stem.lower()}.json",
            ]
        )

    for cand in candidates:
        if cand in dir_json_map:
            return dir_json_map[cand]

    # Truncated `.supplemental-metadata` or 46-char Google Takeout prefix fallback
    prefix_target = f"{fname_low}.suppl"
    trunc_target = fname_low[:44]
    for json_name_low, json_path in dir_json_map.items():
        if json_name_low.startswith(prefix_target):
            return json_path
        if len(fname_low) >= 44 and json_name_low.startswith(trunc_target):
            return json_path

    return None


def _parse_filter_date(val: str) -> date | None:
    s = val.strip()
    if not s:
        return None
    if len(s) == 7 and s[4] in "-/":
        # Support YYYY-MM shorthand -> first or last day handled by caller if needed
        s = s.replace("/", "-") + "-01"
    else:
        s = s.replace("/", "-")
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _parse_end_filter_date(val: str) -> date | None:
    s = val.strip().replace("/", "-")
    if not s:
        return None
    if re.match(r"^\d{4}-\d{2}$", s):
        year, month = int(s[:4]), int(s[5:7])
        if month == 12:
            return date(year, 12, 31)
        return date(year, month + 1, 1) - timedelta(days=1)
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _quick_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _infer_quick_taken_at(
    media_path: Path,
    sidecar: TakeoutSidecarMeta | None,
    tz_offset_hours: float = 8.0,
) -> str:
    if sidecar and sidecar.taken_at_local:
        return sidecar.taken_at_local
    ext = media_path.suffix.lower()
    if ext in SUPPORTED_VIDEO_EXTENSIONS:
        v_dt, *_ = extract_mp4_metadata(media_path, tz_offset_hours=tz_offset_hours)
        if v_dt:
            return v_dt
    else:
        e_dt, *_ = extract_photo_exif(media_path)
        if e_dt:
            return e_dt
    from_name = parse_datetime_from_text(media_path.stem, tz_offset_hours=tz_offset_hours)
    if from_name:
        return from_name
    for parent in media_path.parents:
        from_folder = parse_datetime_from_text(parent.name, tz_offset_hours=tz_offset_hours)
        if from_folder:
            return from_folder
    return ""


def discover_takeout_sources(drive_project_root: Path, extra_takeout_dir: Path | None = None) -> list[Path]:
    """Find Takeout `.zip`/`.tgz`/`.tar.gz` archives or folders under `cloud_inbox/` and optional `MyDrive/Takeout`."""
    candidates: list[Path] = []
    search_roots = [drive_project_root / DIR_CLOUD_INBOX]
    if extra_takeout_dir is not None:
        search_roots.append(extra_takeout_dir)
    else:
        # Auto-check standard Google Takeout "Add to Drive" destination (/content/drive/MyDrive/Takeout)
        drive_root_guess = drive_project_root.parent.parent / "Takeout"
        if drive_root_guess.exists():
            search_roots.append(drive_root_guess)

    for root in search_roots:
        if not root.exists():
            continue
        for p in sorted(root.iterdir()):
            low = p.name.lower()
            if p.is_file() and (low.endswith(".zip") or low.endswith(".tgz") or low.endswith(".tar.gz")):
                candidates.append(p)
            elif p.is_dir() and not p.name.startswith("."):
                candidates.append(p)
    return candidates


def ingest_google_takeout_to_batch(
    drive_project_root: Path,
    batch_id: str = "",
    date_start: str = "",
    date_end: str = "",
    source_paths: list[Path] | None = None,
    tz_offset_hours: float = 8.0,
    skip_global_duplicates: bool = True,
) -> dict[str, Any]:
    """Stream-extract Google Takeout archives/folders, filter by date range, stitch JSON sidecars,
    and create a clean ready-to-run batch under `incoming/<batch_id>/` without touching Google Photos.
    """
    start_dt = _parse_filter_date(date_start) if date_start else None
    end_dt = _parse_end_filter_date(date_end) if date_end else None

    sources = source_paths if source_paths is not None else discover_takeout_sources(drive_project_root)
    if not sources:
        raise FileNotFoundError(
            f"在 {drive_project_root / DIR_CLOUD_INBOX} 或 MyDrive/Takeout 找不到任何 Google 相簿匯出壓縮包或資料夾。"
        )

    if not batch_id.strip():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        range_tag = ""
        if start_dt or end_dt:
            s_lbl = start_dt.strftime("%Y%m") if start_dt else "start"
            e_lbl = end_dt.strftime("%Y%m") if end_dt else "end"
            range_tag = f"_{s_lbl}_to_{e_lbl}"
        batch_id = f"{stamp}_gphotos{range_tag}"

    incoming_batch_dir = drive_project_root / DIR_INCOMING / batch_id
    photos_dest_root = incoming_batch_dir / "photos"
    photos_dest_root.mkdir(parents=True, exist_ok=True)

    models_dir = drive_project_root / DIR_MODELS
    models_dir.mkdir(parents=True, exist_ok=True)
    global_db_path = models_dir / FILE_GLOBAL_SEEN_DB

    scratch_root = get_ephemeral_scratch_dir(f"takeout_{batch_id}")
    sidecars_index: dict[str, dict[str, Any]] = {}
    manifest_entries: list[SourceFileEntry] = []
    seen_in_batch_sha: set[str] = set()

    stats = {
        "batch_id": batch_id,
        "date_start": str(start_dt) if start_dt else "",
        "date_end": str(end_dt) if end_dt else "",
        "archives_scanned": len(sources),
        "kept_files": 0,
        "photo_count": 0,
        "video_count": 0,
        "skipped_out_of_range": 0,
        "skipped_trashed": 0,
        "skipped_global_dup": 0,
        "sidecars_matched": 0,
    }

    with GlobalDedupeDB(global_db_path) as global_db:
        for src_idx, src in enumerate(sources, start=1):
            extract_dir: Path | None = None
            try:
                if src.is_file():
                    extract_dir = scratch_root / f"arc_{src_idx:03d}"
                    extract_dir.mkdir(parents=True, exist_ok=True)
                    low_name = src.name.lower()
                    if low_name.endswith(".zip"):
                        with zipfile.ZipFile(src, "r") as zf:
                            zf.extractall(extract_dir)
                    elif low_name.endswith(".tgz") or low_name.endswith(".tar.gz"):
                        with tarfile.open(src, "r:gz") as tf:
                            tf.extractall(extract_dir)
                    scan_root = extract_dir
                else:
                    scan_root = src

                # Group files by parent directory so JSON sidecar lookup is O(1)
                dir_json_maps: dict[Path, dict[str, Path]] = {}
                media_files: list[Path] = []
                for p in sorted(scan_root.rglob("*")):
                    if not p.is_file():
                        continue
                    rel_check = p.relative_to(scan_root).as_posix()
                    if is_android_trash_path(rel_check):
                        stats["skipped_trashed"] += 1
                        continue
                    suf = p.suffix.lower()
                    if suf == ".json":
                        dir_json_maps.setdefault(p.parent, {})[p.name.lower()] = p
                    elif suf in SUPPORTED_MEDIA_EXTENSIONS:
                        media_files.append(p)

                for mfile in media_files:
                    jpath = find_matching_sidecar_json(mfile, dir_json_maps.get(mfile.parent, {}))
                    sidecar: TakeoutSidecarMeta | None = None
                    if jpath is not None:
                        try:
                            raw_j = read_json(jpath)
                            if isinstance(raw_j, dict):
                                sidecar = parse_takeout_json_payload(raw_j, tz_offset_hours=tz_offset_hours)
                        except Exception:
                            sidecar = None

                    if sidecar and sidecar.trashed:
                        stats["skipped_trashed"] += 1
                        continue

                    taken_iso = _infer_quick_taken_at(mfile, sidecar, tz_offset_hours=tz_offset_hours)
                    if start_dt or end_dt:
                        if not taken_iso or len(taken_iso) < 10:
                            stats["skipped_out_of_range"] += 1
                            continue
                        try:
                            item_date = date.fromisoformat(taken_iso[:10])
                        except ValueError:
                            stats["skipped_out_of_range"] += 1
                            continue
                        if start_dt and item_date < start_dt:
                            stats["skipped_out_of_range"] += 1
                            continue
                        if end_dt and item_date > end_dt:
                            stats["skipped_out_of_range"] += 1
                            continue

                    sha = _quick_sha256(mfile)
                    if sha in seen_in_batch_sha:
                        stats["skipped_global_dup"] += 1
                        continue
                    if skip_global_duplicates and global_db.check_exact_sha256(sha, exclude_batch_id=batch_id):
                        stats["skipped_global_dup"] += 1
                        continue
                    seen_in_batch_sha.add(sha)

                    # Clean relative path stripping Takeout/Google Photos wrapper prefix
                    raw_rel = mfile.relative_to(scan_root).as_posix()
                    parts = [
                        seg
                        for seg in raw_rel.split("/")
                        if seg.lower() not in {"takeout", "google 相簿", "google photos"}
                    ]
                    clean_rel = "/".join(parts) if parts else mfile.name
                    dest_file = photos_dest_root / clean_rel
                    if dest_file.exists():
                        stem = dest_file.stem
                        ext = dest_file.suffix
                        c = 2
                        while (dest_file.parent / f"{stem}_{c}{ext}").exists():
                            c += 1
                        dest_file = dest_file.parent / f"{stem}_{c}{ext}"
                        clean_rel = dest_file.relative_to(photos_dest_root).as_posix()

                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(mfile, dest_file)

                    # Restore file mtime from true taken_at so Windows Explorer date sorting stays accurate
                    mtime_iso = utc_now_iso()
                    if taken_iso:
                        try:
                            dt_local = datetime.fromisoformat(taken_iso)
                            tz = timezone(timedelta(hours=tz_offset_hours))
                            dt_utc = dt_local.replace(tzinfo=tz).astimezone(timezone.utc)
                            epoch_ts = dt_utc.timestamp()
                            os.utime(dest_file, (epoch_ts, epoch_ts))
                            mtime_iso = dt_utc.replace(microsecond=0).isoformat()
                        except Exception:
                            pass

                    if sidecar is not None:
                        if not sidecar.taken_at_local and taken_iso:
                            sidecar.taken_at_local = taken_iso
                        sidecars_index[clean_rel] = sidecar.to_dict()
                        stats["sidecars_matched"] += 1

                    ext_low = dest_file.suffix.lower()
                    mtype = "video" if ext_low in SUPPORTED_VIDEO_EXTENSIONS else "photo"
                    fsize = dest_file.stat().st_size
                    manifest_entries.append(
                        SourceFileEntry(
                            relative_path=clean_rel,
                            size_bytes=fsize,
                            mtime_iso=mtime_iso,
                            extension=ext_low,
                            media_type=mtype,
                            sha256_hint=sha,
                        )
                    )
                    stats["kept_files"] += 1
                    if mtype == "video":
                        stats["video_count"] += 1
                    else:
                        stats["photo_count"] += 1

            finally:
                if extract_dir is not None and extract_dir.exists():
                    shutil.rmtree(extract_dir, ignore_errors=True)
                release_memory()

    # Persist stitched sidecar dictionary + manifest.json + READY.flag
    if sidecars_index:
        write_json_atomic(incoming_batch_dir / FILE_TAKEOUT_SIDECARS, sidecars_index)

    manifest = BatchManifest(
        batch_id=batch_id,
        created_at=utc_now_iso(),
        source_label=f"GooglePhotos_Takeout({date_start or 'all'}..{date_end or 'all'})",
        total_files=len(manifest_entries),
        total_bytes=sum(e.size_bytes for e in manifest_entries),
        photo_count=stats["photo_count"],
        video_count=stats["video_count"],
        excluded_trash_count=stats["skipped_trashed"],
        source_branch="google_takeout",
        date_filter_start=stats["date_start"],
        date_filter_end=stats["date_end"],
        files=manifest_entries,
    )
    write_json_atomic(incoming_batch_dir / FILE_MANIFEST, manifest.to_dict())
    if manifest_entries:
        write_json_atomic(
            incoming_batch_dir / FILE_READY_FLAG,
            {"batch_id": batch_id, "source_branch": "google_takeout", "ready_at": utc_now_iso()},
        )
    shutil.rmtree(scratch_root, ignore_errors=True)
    return stats
