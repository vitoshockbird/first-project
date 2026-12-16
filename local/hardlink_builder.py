"""Zero-Duplication Single-Home Local Library Sync (`local/hardlink_builder.py`, v3.2 Option A).

Replaces legacy dual-location `00_人物成長集錦` NTFS hardlinks with 100% single-home physical routing:
1. Deletes any legacy `00_人物成長集錦/` directory so zero duplicate files exist in `final_library/`.
2. Cross-references `.state/review_cache/<batch_id>/catalog.db` for batches present in `_archive_logs/`,
   retroactively applies the latest family member roster (`菲`, `騰`, `Vito`, etc.), refreshes stale
   minor/utility venue names when `refresh_geocoding=True`, and moves/renames local files in-place into:
   - `01_重要活動與旅遊/YYYY/YYYY-MM-DD_地點_主題/` (all outing photos kept intact together)
   - `02_家人日常集錦/<單一成員>/YYYY/` (solo daily photos of one family member)
   - `02_家人日常集錦/家人合照與生活/YYYY/` (multi-person or general daily life records)
3. Prunes empty legacy folders and updates `_archive_logs/*.csv` atomically.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
import re
import shutil
from typing import Callable

from colab.stages.face_clustering import resolve_item_person_names
from colab.stages.geocoder import CachedReverseGeocoder
from colab.stages.preview_planner import reapply_roster_and_rebuild_plan
from shared.catalog_db import CatalogDB
from shared.constants import (
    FILE_CATALOG_DB,
    FILE_VEHICLE_ROSTER,
    FOLDER_DAILY,
    FOLDER_DAILY_GROUP_SUBDIR,
    FOLDER_PEOPLE_HIGHLIGHTS,
    FOLDER_TRASH,
    PARTITION_LIFE_QUARTER,
)
from shared.rules_config import OrganizerRules
from shared.schemas import read_json


def _clean_member_dir(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip())
    return cleaned.strip("._ ") or FOLDER_DAILY_GROUP_SUBDIR


def _move_file_collision_free(src_abs: Path, dst_dir: Path, desired_name: str) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    target_abs = dst_dir / desired_name
    if target_abs == src_abs:
        return src_abs
    if target_abs.exists():
        stem, ext = Path(desired_name).stem, Path(desired_name).suffix
        c = 2
        while (dst_dir / f"{stem}_{c}{ext}").exists() and (dst_dir / f"{stem}_{c}{ext}") != src_abs:
            c += 1
        target_abs = dst_dir / f"{stem}_{c}{ext}"
    src_abs.replace(target_abs)
    return target_abs


def _prune_empty_dirs(root: Path) -> None:
    """Remove empty subdirectories bottom-up (preserving `_archive_logs`)."""
    if not root.exists():
        return
    all_dirs = sorted([p for p in root.rglob("*") if p.is_dir()], key=lambda p: len(p.parts), reverse=True)
    for d in all_dirs:
        if d.name == "_archive_logs":
            continue
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass


def _load_local_vehicle_overrides(state_dir: Path | None) -> dict[str, tuple[str, bool]]:
    if state_dir is None:
        return {}
    p = state_dir / FILE_VEHICLE_ROSTER
    if not p.exists():
        return {}
    try:
        raw = read_json(p)
        if isinstance(raw, dict):
            out: dict[str, tuple[str, bool]] = {}
            for cid, val in raw.items():
                if isinstance(val, dict):
                    out[str(cid)] = (str(val.get("name", "")), bool(val.get("confirmed_own_bike", True)))
                elif isinstance(val, str):
                    out[str(cid)] = (val, True)
            return out
    except Exception:
        pass
    return {}


def _sync_cached_catalogs_to_local_library(
    lib_root: Path,
    review_cache_root: Path | None,
    rules: OrganizerRules | None,
    refresh_geocoding: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> None:
    """Retroactively apply latest roster & Option A single-home paths to cached batches present in `lib_root`."""
    if rules is None or review_cache_root is None or not review_cache_root.exists():
        return

    logs_dir = lib_root / "_archive_logs"
    if not logs_dir.exists():
        return

    veh_overrides = _load_local_vehicle_overrides(review_cache_root.parent)

    geocoder: CachedReverseGeocoder | None = None
    if refresh_geocoding:
        geo_cache_path = review_cache_root.parent / "geo_cache_v5.json"
        geocoder = CachedReverseGeocoder(geo_cache_path, min_interval_sec=0.35)

    csv_files = sorted(logs_dir.glob("*_archive_log.csv"))
    for idx_b, csv_file in enumerate(csv_files, start=1):
        batch_id = csv_file.name[: -len("_archive_log.csv")]
        batch_cache_dir = review_cache_root / batch_id
        db_path = batch_cache_dir / FILE_CATALOG_DB
        if not db_path.exists():
            continue

        if progress_cb:
            progress_cb(f"正在同步本地批次分類與檔名（{idx_b}/{len(csv_files)}）：{batch_id}")

        rel_to_persons: dict[str, list[str]] = {}
        rel_to_target: dict[str, tuple[str, str, str, str]] = {}
        with CatalogDB(db_path) as db:
            items = db.list_all_items()
            if not items:
                continue
            reapply_roster_and_rebuild_plan(
                items,
                batch_cache_dir,
                rules,
                batch_id=batch_id,
                vehicle_cluster_overrides=veh_overrides,
                geocoder=geocoder,
            )
            db.upsert_items(items)
            for it in items:
                try:
                    cids = [str(x) for x in json.loads(it.face_cluster_ids_json or "[]") if x]
                except Exception:
                    cids = []
                try:
                    tp = [str(x) for x in json.loads(it.takeout_people_json or "[]") if x]
                except Exception:
                    tp = []
                pnames = resolve_item_person_names(cids, tp, rules.people_roster)
                rel_to_persons[it.relative_path] = pnames
                if it.suggested_folder and it.suggested_filename:
                    rel_to_target[it.relative_path] = (
                        it.suggested_folder,
                        it.suggested_filename,
                        it.place_name,
                        it.partition,
                    )

        try:
            with csv_file.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                fieldnames = list(reader.fieldnames or [])
                rows = list(reader)
        except Exception:
            continue

        if "persons" not in fieldnames:
            fieldnames.insert(9, "persons")

        changed = False
        for row in rows:
            src_rel = str(row.get("source_relative_path") or "").strip()
            if not src_rel:
                continue
            if src_rel in rel_to_persons:
                new_p_str = ";".join(rel_to_persons[src_rel])
                if row.get("persons", "") != new_p_str:
                    row["persons"] = new_p_str
                    changed = True

            cur_final_rel = str(row.get("final_library_path") or "").strip().replace("\\", "/")
            if not cur_final_rel or cur_final_rel.startswith(FOLDER_PEOPLE_HIGHLIGHTS):
                continue

            target_info = rel_to_target.get(src_rel)
            if not target_info:
                continue
            new_folder, new_fname, new_place, new_part = target_info
            if new_place and row.get("place", "") != new_place:
                row["place"] = new_place
                changed = True
            if new_part and row.get("partition", "") != new_part:
                row["partition"] = new_part
                changed = True

            cur_abs = lib_root / cur_final_rel
            desired_rel = f"{new_folder.strip('/')}/{new_fname}"
            if cur_abs.exists() and cur_final_rel != desired_rel:
                try:
                    landed_abs = _move_file_collision_free(cur_abs, lib_root / new_folder.strip("/"), new_fname)
                    row["final_library_path"] = landed_abs.relative_to(lib_root).as_posix()
                    changed = True
                except OSError:
                    pass

        if changed:
            tmp_csv = csv_file.with_suffix(".csv.tmp")
            with tmp_csv.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)
            tmp_csv.replace(csv_file)


def rebuild_people_highlight_hardlinks(
    local_final_library_root: Path,
    rules: OrganizerRules | None = None,
    review_cache_root: Path | None = None,
    refresh_geocoding: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """Enforce Option A Zero-Duplication Single-Home routing on `local_final_library_root` (no duplicate links!)."""
    lib_root = local_final_library_root.resolve()
    if not lib_root.exists():
        return {"_total_links": 0, "_total_routed": 0}

    # 1. Remove any legacy `00_人物成長集錦/` hardlink folder so every photo exists in strictly ONE place
    highlights_root = lib_root / FOLDER_PEOPLE_HIGHLIGHTS
    if highlights_root.exists():
        shutil.rmtree(highlights_root, ignore_errors=True)

    if review_cache_root is None:
        default_cache = Path(__file__).resolve().parent.parent / ".state" / "review_cache"
        if default_cache.exists():
            review_cache_root = default_cache

    _sync_cached_catalogs_to_local_library(
        lib_root,
        review_cache_root,
        rules,
        refresh_geocoding=refresh_geocoding,
        progress_cb=progress_cb,
    )

    allowed_members: set[str] | None = None
    if rules is not None and rules.people_roster:
        allowed_members = {
            p.name.strip()
            for p in rules.people_roster
            if p.name.strip() and p.include_in_highlights
        }

    logs_dir = lib_root / "_archive_logs"
    if not logs_dir.exists():
        _prune_empty_dirs(lib_root)
        return {"_total_links": 0, "_total_routed": 0}

    member_counts: dict[str, int] = {}
    solo_daily_routed = 0

    for csv_file in sorted(logs_dir.glob("*.csv")):
        try:
            with csv_file.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                fieldnames = list(reader.fieldnames or [])
                rows = list(reader)
        except Exception:
            continue

        csv_changed = False
        for row in rows:
            final_rel = str(row.get("final_library_path") or "").strip().replace("\\", "/")
            if not final_rel or final_rel.startswith(FOLDER_TRASH) or final_rel.startswith(FOLDER_PEOPLE_HIGHLIGHTS):
                continue

            persons_raw = str(row.get("persons") or "").strip()
            persons = [p.strip() for p in persons_raw.split(";") if p.strip()]
            hl_persons = (
                [p for p in persons if p in allowed_members]
                if allowed_members is not None
                else persons
            )

            src_abs = lib_root / final_rel
            part = str(row.get("partition") or "").strip()
            if src_abs.exists() and part == PARTITION_LIFE_QUARTER:
                taken_at = str(row.get("taken_at") or "").strip()
                yr = taken_at[:4] if (len(taken_at) >= 4 and taken_at[:4].isdigit()) else "未定年份"
                target_sub = (
                    _clean_member_dir(hl_persons[0])
                    if len(hl_persons) == 1
                    else FOLDER_DAILY_GROUP_SUBDIR
                )
                desired_dir = lib_root / FOLDER_DAILY / target_sub / yr
                if src_abs.parent.resolve() != desired_dir.resolve():
                    try:
                        landed = _move_file_collision_free(src_abs, desired_dir, src_abs.name)
                        row["final_library_path"] = landed.relative_to(lib_root).as_posix()
                        src_abs = landed
                        csv_changed = True
                    except OSError:
                        pass
                if len(hl_persons) == 1:
                    solo_daily_routed += 1

            if src_abs.exists():
                for p in hl_persons:
                    member_counts[p] = member_counts.get(p, 0) + 1

        if csv_changed and fieldnames:
            tmp_csv = csv_file.with_suffix(".csv.tmp")
            with tmp_csv.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)
            tmp_csv.replace(csv_file)

    _prune_empty_dirs(lib_root)
    member_counts["_total_routed"] = solo_daily_routed
    member_counts["_total_links"] = 0
    return member_counts


sync_local_library_single_home = rebuild_people_highlight_hardlinks
