"""Main resumable 6-stage Colab pipeline controller (Analysis & Preview Plan v1).

- Works on local SSD (/content/tmp/<batch_id>/catalog.db) and syncs snapshots
  atomically to Google Drive working/<batch_id>/catalog.db + status.json (with ETA).
- Preserves any existing `review_overrides.json` / user overrides across re-runs.
- Never performs physical file moves/copies in v1.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import time

from colab.runtime_env import RollingETATracker, detect_runtime_info, get_ephemeral_scratch_dir, release_memory
from colab.stages.audio_issues import AudioTranscriberFn, run_audio_issues_stage
from colab.stages.dedupe_quality import run_dedupe_and_quality_stage
from colab.stages.geocoder import CachedReverseGeocoder, GeoLookupFn
from colab.stages.preview_planner import run_build_preview_plan_stage
from colab.stages.rules_grouping import run_rules_and_grouping_stage
from colab.stages.scan_metadata import run_scan_metadata_stage
from colab.stages.vlm_enrichment import VLMBackend, run_vlm_enrichment_stage
from colab.stages.yolo_vehicles import VehicleDetectorFn, run_yolo_vehicles_stage
from shared.catalog_db import CatalogDB
from shared.constants import (
    DIR_INCOMING,
    DIR_MODELS,
    DIR_WORKING,
    FILE_CATALOG_DB,
    FILE_DONE_FLAG,
    FILE_MANIFEST,
    FILE_READY_FLAG,
    FILE_REVIEW_OVERRIDES,
    FILE_RULES_CONFIG,
    FILE_STATUS,
    STAGE_BUILD_PREVIEW,
    STAGE_DEDUPE_QUALITY,
    STAGE_RULES_GROUPING,
    STAGE_SCAN_METADATA,
    STAGE_VLM_ENRICHMENT,
    STAGE_YOLO_VEHICLES,
    SUPPORTED_MEDIA_EXTENSIONS,
    is_android_trash_path,
)
from shared.rules_config import OrganizerRules, load_rules
from shared.schemas import (
    BatchManifest,
    BatchStatus,
    MediaItem,
    read_json,
    utc_now_iso,
    write_json_atomic,
)


def discover_ready_batches(drive_project_root: Path) -> list[str]:
    """Find batches with incoming/<id>/READY.flag that do not yet have working/<id>/DONE.flag."""
    incoming_root = drive_project_root / DIR_INCOMING
    working_root = drive_project_root / DIR_WORKING
    if not incoming_root.exists():
        return []
    ready: list[str] = []
    for batch_dir in sorted(incoming_root.iterdir()):
        if not batch_dir.is_dir():
            continue
        if (batch_dir / FILE_READY_FLAG).exists() and not (
            working_root / batch_dir.name / FILE_DONE_FLAG
        ).exists():
            ready.append(batch_dir.name)
    return ready


def _seed_items_if_empty(db: CatalogDB, incoming_dir: Path) -> list[MediaItem]:
    existing = db.list_all_items()
    if existing:
        return existing

    manifest_path = incoming_dir / FILE_MANIFEST
    seeded: list[MediaItem] = []
    if manifest_path.exists():
        manifest = BatchManifest.from_dict(read_json(manifest_path))
        for f in manifest.files:
            if is_android_trash_path(f.relative_path):
                continue
            seeded.append(
                MediaItem(
                    relative_path=f.relative_path,
                    orig_name=Path(f.relative_path).name,
                    media_type=f.media_type,
                    size_bytes=f.size_bytes,
                    mtime_iso=f.mtime_iso,
                )
            )
    else:
        photos_root = incoming_dir / "photos"
        for path in sorted(photos_root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(photos_root).as_posix()
            if is_android_trash_path(rel) or path.suffix.lower() not in SUPPORTED_MEDIA_EXTENSIONS:
                continue
            seeded.append(
                MediaItem(
                    relative_path=rel,
                    orig_name=path.name,
                    media_type="video" if path.suffix.lower() == ".mp4" else "photo",
                    size_bytes=path.stat().st_size,
                )
            )
    db.upsert_items(seeded)
    return seeded


def run_batch(
    drive_project_root: Path,
    batch_id: str,
    rules: OrganizerRules | None = None,
    vehicle_detector: VehicleDetectorFn | None = None,
    vlm_backend: VLMBackend | None = None,
    audio_transcriber: AudioTranscriberFn | None = None,
    geo_lookup_fn: GeoLookupFn | None = None,
    enable_reverse_geocode: bool = True,
    allow_cpu_yolo: bool = False,
    drive_sync_interval_sec: float = 60.0,
) -> dict:
    """Execute or resume the 6-stage analysis pipeline for one batch."""
    incoming_dir = drive_project_root / DIR_INCOMING / batch_id
    photos_root = incoming_dir / "photos"
    working_dir = drive_project_root / DIR_WORKING / batch_id
    models_dir = drive_project_root / DIR_MODELS

    if not photos_root.exists():
        raise FileNotFoundError(f"Batch media directory not found: {photos_root}")

    working_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    # Load batch-level rules_config.json if uploaded, else project default
    if rules is None:
        batch_rules_path = incoming_dir / FILE_RULES_CONFIG
        rules = load_rules(batch_rules_path) if batch_rules_path.exists() else OrganizerRules()

    runtime_info = detect_runtime_info()
    chunk_size = runtime_info.recommended_batch_size

    # Work on fast local SSD DB and sync snapshots back to Drive working/<batch_id>/catalog.db
    scratch_dir = get_ephemeral_scratch_dir(batch_id)
    local_db_path = scratch_dir / FILE_CATALOG_DB
    drive_db_path = working_dir / FILE_CATALOG_DB
    for stale in (
        local_db_path,
        Path(str(local_db_path) + "-wal"),
        Path(str(local_db_path) + "-shm"),
    ):
        if stale.exists():
            stale.unlink()
    if drive_db_path.exists():
        shutil.copy2(drive_db_path, local_db_path)

    status_path = working_dir / FILE_STATUS
    last_sync_at = time.monotonic()

    with CatalogDB(local_db_path) as db:
        db.set_meta("batch_id", batch_id)
        db.set_meta("runtime_info", runtime_info.to_dict() if hasattr(runtime_info, "to_dict") else runtime_info.__dict__)
        # Import any external review_overrides.json from Drive so user edits are always preserved
        overrides_path = working_dir / FILE_REVIEW_OVERRIDES
        if overrides_path.exists():
            db.import_overrides_json(overrides_path)

        items = _seed_items_if_empty(db, incoming_dir)
        status = BatchStatus(
            batch_id=batch_id,
            state="running",
            total_count=len(items),
            completed_stages=db.get_completed_stages(),
            runtime_info=runtime_info,
        )

        def flush_progress(
            stage: str,
            done: int,
            total: int,
            current_item: str,
            eta_tracker: RollingETATracker,
            state: str = "running",
            force_db_sync: bool = False,
            error: str = "",
            notes: str = "",
        ) -> None:
            nonlocal last_sync_at
            rate, eta_sec = eta_tracker.stats(done, total)
            status.state = state
            status.current_stage = stage
            status.processed_count = done
            status.total_count = total
            status.current_item = current_item
            status.items_per_sec = rate
            status.eta_seconds = eta_sec
            status.completed_stages = db.get_completed_stages()
            status.updated_at = utc_now_iso()
            status.error = error
            status.notes = notes
            write_json_atomic(status_path, status.to_dict())

            now = time.monotonic()
            if force_db_sync or (now - last_sync_at) >= drive_sync_interval_sec:
                db.upsert_items(items)
                db.snapshot_to(drive_db_path)
                last_sync_at = now

        try:
            # S1: Scan metadata, GPS, MP4 frames, grid thumbs
            if STAGE_SCAN_METADATA not in db.get_completed_stages():
                eta = RollingETATracker()
                flush_progress(STAGE_SCAN_METADATA, 0, len(items), "", eta)

                def on_s1(done: int, total: int, curr: str) -> None:
                    eta.tick()
                    flush_progress(STAGE_SCAN_METADATA, done, total, curr, eta)

                items = run_scan_metadata_stage(
                    items,
                    photos_root,
                    working_dir,
                    chunk_size=chunk_size,
                    tz_offset_hours=rules.local_timezone_offset_hours,
                    on_progress=on_s1,
                )
                db.upsert_items(items)
                db.mark_stage_completed(STAGE_SCAN_METADATA)
                flush_progress(STAGE_SCAN_METADATA, len(items), len(items), "done", eta, force_db_sync=True)

            # S2: Dedupe, dHash, cull_score, indoor_like, burst grouping, compare thumbs
            if STAGE_DEDUPE_QUALITY not in db.get_completed_stages():
                eta = RollingETATracker()
                flush_progress(STAGE_DEDUPE_QUALITY, 0, len(items), "", eta)

                def on_s2(done: int, total: int, curr: str) -> None:
                    eta.tick()
                    flush_progress(STAGE_DEDUPE_QUALITY, done, total, curr, eta)

                items = run_dedupe_and_quality_stage(
                    items, photos_root, working_dir, rules, chunk_size=chunk_size, on_progress=on_s2
                )
                db.upsert_items(items)
                db.mark_stage_completed(STAGE_DEDUPE_QUALITY)
                flush_progress(STAGE_DEDUPE_QUALITY, len(items), len(items), "done", eta, force_db_sync=True)

            # S3: YOLO vehicle detection
            yolo_ok = STAGE_YOLO_VEHICLES in db.get_completed_stages()
            if not yolo_ok:
                eta = RollingETATracker()
                flush_progress(STAGE_YOLO_VEHICLES, 0, len(items), "", eta)

                def on_s3(done: int, total: int, curr: str) -> None:
                    eta.tick()
                    flush_progress(STAGE_YOLO_VEHICLES, done, total, curr, eta)

                items, yolo_ok = run_yolo_vehicles_stage(
                    items=items,
                    photos_root=photos_root,
                    working_dir=working_dir,
                    models_dir=models_dir,
                    runtime_info=runtime_info,
                    detector_fn=vehicle_detector,
                    allow_cpu_yolo=allow_cpu_yolo,
                    chunk_size=chunk_size,
                    on_progress=on_s3,
                )
                db.upsert_items(items)
                if yolo_ok:
                    db.mark_stage_completed(STAGE_YOLO_VEHICLES)
                flush_progress(STAGE_YOLO_VEHICLES, len(items), len(items), "done", eta, force_db_sync=True)

            # S4: Rules, Home/Places, GPS Reverse Geocode, Vehicle Tier 1/2/3, Family Issues, Event clustering
            eta_s4 = RollingETATracker()
            flush_progress(STAGE_RULES_GROUPING, 0, len(items), "rules+geocode", eta_s4)
            geocoder = (
                CachedReverseGeocoder(models_dir / "geo_cache.json", lookup_fn=geo_lookup_fn)
                if enable_reverse_geocode
                else None
            )
            items = run_rules_and_grouping_stage(items, photos_root, working_dir, rules, geocoder=geocoder)
            db.upsert_items(items)
            db.mark_stage_completed(STAGE_RULES_GROUPING)
            flush_progress(STAGE_RULES_GROUPING, len(items), len(items), "done", eta_s4, force_db_sync=True)

            # S4b: Fast MP4 audio scolding/conflict detection (frees Whisper VRAM right before VLM)
            items = run_audio_issues_stage(
                items=items,
                photos_root=photos_root,
                rules=rules,
                runtime_info=runtime_info,
                transcriber_fn=audio_transcriber,
            )
            db.upsert_items(items)

            # S5: Multimodal VLM enrichment (flushes every 2 items for smooth progress bar!)
            vlm_ok = STAGE_VLM_ENRICHMENT in db.get_completed_stages()
            if not vlm_ok:
                eta_s5 = RollingETATracker()
                flush_progress(STAGE_VLM_ENRICHMENT, 0, len(items), "", eta_s5)

                def on_s5(done: int, total: int, curr: str) -> None:
                    eta_s5.tick()
                    flush_progress(STAGE_VLM_ENRICHMENT, done, total, curr, eta_s5)

                items, vlm_ok = run_vlm_enrichment_stage(
                    items=items,
                    photos_root=photos_root,
                    working_dir=working_dir,
                    models_dir=models_dir,
                    rules=rules,
                    runtime_info=runtime_info,
                    vlm_backend=vlm_backend,
                    chunk_size=2,
                    on_progress=on_s5,
                )
                db.upsert_items(items)
                if vlm_ok:
                    db.mark_stage_completed(STAGE_VLM_ENRICHMENT)
                flush_progress(STAGE_VLM_ENRICHMENT, len(items), len(items), "done", eta_s5, force_db_sync=True)

            # S6: Build virtual preview plan (NO physical moves/copies in v1)
            all_gpu_done = yolo_ok and vlm_ok
            eta_s6 = RollingETATracker()
            summary = run_build_preview_plan_stage(
                batch_id=batch_id,
                items=items,
                working_dir=working_dir,
                rules=rules,
                all_gpu_stages_complete=all_gpu_done,
            )
            db.upsert_items(items)
            if all_gpu_done:
                db.mark_stage_completed(STAGE_BUILD_PREVIEW)

            final_state = "completed" if all_gpu_done else "pending_gpu"
            notes = "" if all_gpu_done else "CPU 階段已完成，請切換 Colab GPU 執行階段以接力補齊 YOLO/VLM 辨識。"
            flush_progress(
                STAGE_BUILD_PREVIEW,
                len(items),
                len(items),
                "done",
                eta_s6,
                state=final_state,
                force_db_sync=True,
                notes=notes,
            )
            release_memory()
            return summary

        except Exception as exc:
            flush_progress(
                status.current_stage or STAGE_SCAN_METADATA,
                status.processed_count,
                status.total_count,
                status.current_item,
                RollingETATracker(),
                state="failed",
                force_db_sync=True,
                error=str(exc),
            )
            raise


def watch_and_run(
    drive_project_root: Path,
    poll_interval_sec: float = 30.0,
    idle_timeout_minutes: float = 10.0,
    allow_cpu_yolo: bool = False,
) -> list[dict]:
    """Continuously watch Drive incoming/ for READY batches and process them automatically.

    Exits cleanly once no new READY batch appears for `idle_timeout_minutes`,
    allowing the notebook to safely unassign the GPU runtime and save compute credits.
    """
    summaries: list[dict] = []
    idle_started_at: float | None = None
    idle_limit_sec = max(0.0, idle_timeout_minutes * 60.0)

    print(
        f"[Watch Mode] Watching {drive_project_root / DIR_INCOMING} "
        f"(poll every {poll_interval_sec:.0f}s, idle auto-stop after {idle_timeout_minutes:.1f} min)..."
    )
    while True:
        ready = discover_ready_batches(drive_project_root)
        if ready:
            idle_started_at = None
            for bid in ready:
                print(f"\n>>> [Watch Mode] Starting batch: {bid}")
                summary = run_batch(
                    drive_project_root=drive_project_root,
                    batch_id=bid,
                    allow_cpu_yolo=allow_cpu_yolo,
                )
                summaries.append(summary)
                print(f">>> [Watch Mode] Finished batch {bid}: {summary}")
            continue

        now = time.monotonic()
        if idle_started_at is None:
            idle_started_at = now
            print(f"[Watch Mode] No pending READY batches. Waiting up to {idle_timeout_minutes:.1f} min for new uploads...")
        elapsed = now - idle_started_at
        if elapsed >= idle_limit_sec:
            print(f"[Watch Mode] Idle for {elapsed / 60.0:.1f} min. Stopping watch loop cleanly.")
            break
        remaining_min = (idle_limit_sec - elapsed) / 60.0
        print(f"[Watch Mode] Still idle... ({remaining_min:.1f} min left before auto-stop)")
        time.sleep(max(1.0, poll_interval_sec))

    return summaries


def main() -> int:
    parser = argparse.ArgumentParser(description="Run resumable Colab family album & MP4 analysis pipeline.")
    parser.add_argument(
        "--drive-root",
        required=True,
        help="Path to mounted Drive project root, e.g. /content/drive/MyDrive/ColabProjects/PhotoOrganizer",
    )
    parser.add_argument("--batch-id", default="", help="Specific batch_id to run (omit to run all READY batches).")
    parser.add_argument("--allow-cpu-yolo", action="store_true", help="Allow running YOLO on CPU if no GPU is attached.")
    args = parser.parse_args()

    root = Path(args.drive_root)
    targets = [args.batch_id] if args.batch_id else discover_ready_batches(root)
    if not targets:
        print(f"No ready batches found under {root / DIR_INCOMING}")
        return 0

    for bid in targets:
        print(f"\n=== Analyzing batch: {bid} ===")
        summary = run_batch(root, batch_id=bid, allow_cpu_yolo=args.allow_cpu_yolo)
        print(f"Batch {bid} preview summary:", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
