"""S7: Cloud-Native Auto-Archiver on mounted Google Drive (Zero-Manual Auto-Pilot v3.1).

Why running S7 directly on mounted Drive in Colab is 10x faster and cleaner than local `rclone copyto`:
1. Pre-creates all destination directories sequentially FIRST (`mkdir(parents=True, exist_ok=True)`),
   completely eliminating the Google Drive concurrent duplicate-folder race condition!
2. Never copies 100% exact duplicates (`exact_duplicate`), guaranteeing they are never downloaded to local.
3. Places reviewable culls/temp-junk neatly into `99_待清理回收桶/` when `include_trash_bin_in_library=True`.
4. Registers all archived items into `models/global_seen.db` so future batches (Local or Google Photos)
   automatically skip already-archived photos and videos!
5. Also writes a per-batch manifest of `final_library` paths so Local UI can download either one specific
   batch's classified copy OR incrementally sync the entire `final_library/`.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
from typing import Callable

from local.archiver import build_archive_plan, write_archive_log_csv
from shared.catalog_db import CatalogDB
from shared.constants import (
    DIR_ARCHIVE_LOGS,
    DIR_FINAL_LIBRARY,
    FILE_ARCHIVED_FLAG,
    FILE_ARCHIVE_LOG_CSV,
    PRIMARY_KEEP_PARTITIONS,
)
from shared.global_dedupe_db import GlobalDedupeDB
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem, utc_now_iso, write_json_atomic

ProgressCallback = Callable[[int, int, str], None]
FILE_BATCH_FINAL_FILES = "batch_final_files.txt"


def _fmt_keywords(kw_json: str) -> str:
    try:
        parsed = json.loads(kw_json)
        if isinstance(parsed, list):
            return ";".join(str(x) for x in parsed if x)
    except Exception:
        pass
    return ""


def run_cloud_auto_archive_stage(
    drive_project_root: Path,
    batch_id: str,
    db: CatalogDB,
    photos_root: Path,
    working_dir: Path,
    rules: OrganizerRules,
    global_dedupe_db: GlobalDedupeDB | None = None,
    on_progress: ProgressCallback | None = None,
) -> dict[str, int]:
    """Materialize organized batch output into `final_library/` directly on mounted Drive."""
    final_lib_root = drive_project_root / DIR_FINAL_LIBRARY
    archive_logs_root = drive_project_root / DIR_ARCHIVE_LOGS
    final_lib_root.mkdir(parents=True, exist_ok=True)
    archive_logs_root.mkdir(parents=True, exist_ok=True)

    effective_records = db.get_effective_records()
    items_by_rel: dict[str, MediaItem] = {it.relative_path: it for it in db.list_all_items()}
    plan = build_archive_plan(effective_records, include_trash_bin=rules.include_trash_bin_in_library)

    to_copy = [p for p in plan if p.should_archive]
    skipped = [p for p in plan if not p.should_archive]

    # 1. Pre-create every unique destination directory sequentially (eliminates Drive duplicate-folder bug!)
    unique_dirs = sorted({(final_lib_root / p.final_relative_path).parent for p in to_copy})
    for d in unique_dirs:
        d.mkdir(parents=True, exist_ok=True)

    log_rows: list[dict] = []
    for item in skipped:
        action = "skipped_exact_duplicate_no_download" if item.effective_partition == "exact_duplicate" else "kept_in_incoming_only"
        log_rows.append(
            {
                "batch_id": batch_id,
                "action": action,
                "source_relative_path": item.relative_path,
                "final_library_path": "",
                "partition": item.effective_partition,
                "media_type": item.media_type,
                "taken_at": item.taken_at,
                "cull_score": item.cull_score,
                "persons": ";".join(item.person_names),
                "vehicle": item.effective_vehicle,
                "place": item.place_name,
                "place_hint": item.place_hint,
                "subject_tag": item.subject_tag,
                "keywords": _fmt_keywords(item.keywords_json),
                "family_issue_reason": item.family_issue_reason,
                "sha256": item.sha256,
                "dup_of_path": item.dup_of_path,
                "override_note": item.override_note,
                "error": "",
            }
        )

    copied_count = 0
    failed_count = 0
    total_copy = len(to_copy)
    registered_for_global: list[tuple[MediaItem, str]] = []
    batch_final_rel_list: list[str] = []

    for idx, p in enumerate(to_copy, start=1):
        src_file = photos_root / p.relative_path
        dst_file = final_lib_root / p.final_relative_path
        err = ""
        action = "copied_to_final_library"
        try:
            if not src_file.exists():
                raise FileNotFoundError(f"Source file missing: {src_file}")
            # Avoid redundant copy if identical size file already exists from an interrupted run
            if not (dst_file.exists() and dst_file.stat().st_size == src_file.stat().st_size):
                shutil.copy2(src_file, dst_file)
            copied_count += 1
            batch_final_rel_list.append(p.final_relative_path)
            if p.effective_partition in PRIMARY_KEEP_PARTITIONS and p.relative_path in items_by_rel:
                registered_for_global.append((items_by_rel[p.relative_path], p.final_relative_path))
        except Exception as exc:
            action = "failed"
            err = str(exc)
            failed_count += 1

        log_rows.append(
            {
                "batch_id": batch_id,
                "action": action,
                "source_relative_path": p.relative_path,
                "final_library_path": p.final_relative_path if action == "copied_to_final_library" else "",
                "partition": p.effective_partition,
                "media_type": p.media_type,
                "taken_at": p.taken_at,
                "cull_score": p.cull_score,
                "persons": ";".join(p.person_names),
                "vehicle": p.effective_vehicle,
                "place": p.place_name,
                "place_hint": p.place_hint,
                "subject_tag": p.subject_tag,
                "keywords": _fmt_keywords(p.keywords_json),
                "family_issue_reason": p.family_issue_reason,
                "sha256": p.sha256,
                "dup_of_path": p.dup_of_path,
                "override_note": p.override_note,
                "error": err,
            }
        )
        if on_progress and (idx % 10 == 0 or idx == total_copy):
            on_progress(idx, total_copy, p.effective_filename)

    if global_dedupe_db is not None and registered_for_global:
        global_dedupe_db.register_items(batch_id, registered_for_global)

    log_rows.sort(key=lambda r: (r["taken_at"] or "9999", r["source_relative_path"]))
    write_archive_log_csv(working_dir / FILE_ARCHIVE_LOG_CSV, log_rows)
    write_archive_log_csv(archive_logs_root / f"{batch_id}_{FILE_ARCHIVE_LOG_CSV}", log_rows)

    # Save exact list of relative paths written for this batch (enables per-batch download & cloud cleanup!)
    (working_dir / FILE_BATCH_FINAL_FILES).write_text("\n".join(batch_final_rel_list) + "\n", encoding="utf-8")

    if failed_count == 0:
        write_json_atomic(
            working_dir / FILE_ARCHIVED_FLAG,
            {
                "batch_id": batch_id,
                "archived_at": utc_now_iso(),
                "copied_count": copied_count,
                "skipped_count": len(skipped),
                "include_trash_bin": rules.include_trash_bin_in_library,
            },
        )

    return {"copied": copied_count, "excluded": len(skipped), "failed": failed_count}
