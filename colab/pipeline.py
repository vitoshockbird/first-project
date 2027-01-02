"""Main resumable v3.1 Colab pipeline controller (Dual-Track Local + Google Photos Auto-Pilot).

- Supports S0 Google Photos Takeout date-range ingestion (`--takeout-start` / `--takeout-end`).
- Works on fast local SSD (`/content/tmp/<batch_id>/catalog.db`) and syncs atomic snapshots to Drive.
- Runs S1 Metadata -> S2 Global+Perceptual Dedupe & Live Photo -> S3 Two-Wheeler YOLO+VisualSig ->
  S3b Multi-Member Face Discovery -> S4 4-Layer Bike Funnel & Geocoder -> S4b Audio ->
  S5 Qwen2.5-VL-7B & Screenshot Sub-Classifier -> S6 v3.1 Folder Planner -> S7 Cloud Auto-Archive!
"""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import time

from colab.runtime_env import RollingETATracker, detect_runtime_info, get_ephemeral_scratch_dir, release_memory
from colab.stages.audio_issues import AudioTranscriberFn, run_audio_issues_stage
from colab.stages.cloud_archiver import run_cloud_auto_archive_stage
from colab.stages.dedupe_quality import run_dedupe_and_quality_stage
from colab.stages.face_clustering import FaceDetectorFn, run_face_clustering_stage
from colab.stages.geocoder import CachedReverseGeocoder, GeoLookupFn
from colab.stages.preview_planner import run_build_preview_plan_stage
from colab.stages.rules_grouping import run_rules_and_grouping_stage
from colab.stages.scan_metadata import run_scan_metadata_stage
from colab.stages.vlm_enrichment import VLMBackend, run_vlm_enrichment_stage
from colab.stages.yolo_vehicles import VehicleDetectorFn, run_yolo_vehicles_stage
from colab.takeout_ingestor import ingest_google_takeout_to_batch
from shared.catalog_db import CatalogDB
from shared.constants import (
    DIR_INCOMING,
    DIR_MODELS,
    DIR_WORKING,
    FILE_ARCHIVED_FLAG,
    FILE_CATALOG_DB,
    FILE_DONE_FLAG,
    FILE_GLOBAL_SEEN_DB,
    FILE_MANIFEST,
    FILE_READY_FLAG,
    FILE_REVIEW_OVERRIDES,
    FILE_RULES_CONFIG,
    FILE_STATUS,
    STAGE_BUILD_PREVIEW,
    STAGE_CLOUD_ARCHIVE,
    STAGE_DEDUPE_QUALITY,
    STAGE_FACE_CLUSTERING,
    STAGE_RULES_GROUPING,
    STAGE_SCAN_METADATA,
    STAGE_VLM_ENRICHMENT,
    STAGE_YOLO_VEHICLES,
    SUPPORTED_MEDIA_EXTENSIONS,
    SUPPORTED_VIDEO_EXTENSIONS,
    is_android_trash_path,
)
from shared.global_dedupe_db import GlobalDedupeDB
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
    """Find batches with incoming/<id>/READY.flag that still need analysis or cloud auto-archiving."""
    incoming_root = drive_project_root / DIR_INCOMING
    working_root = drive_project_root / DIR_WORKING
    if not incoming_root.exists():
        return []
    ready: list[str] = []
    for batch_dir in sorted(incoming_root.iterdir()):
        if not batch_dir.is_dir():
            continue
        if not (batch_dir / FILE_READY_FLAG).exists():
            continue
        wdir = working_root / batch_dir.name
        if (wdir / FILE_ARCHIVED_FLAG).exists():
            continue
        if not (wdir / FILE_DONE_FLAG).exists():
            ready.append(batch_dir.name)
            continue
        # DONE.flag exists (S6 finished) but ARCHIVED.flag does not: resume if S7 was interrupted mid-run!
        st_path = wdir / FILE_STATUS
        if st_path.exists():
            try:
                st = read_json(st_path)
                if isinstance(st, dict) and st.get("state") in ("running", "failed"):
                    ready.append(batch_dir.name)
            except Exception:
                pass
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
                    source_branch=manifest.source_branch,
                )
            )
    else:
        photos_root = incoming_dir / "photos"
        for path in sorted(photos_root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(photos_root).as_posix()
            ext_low = path.suffix.lower()
            if is_android_trash_path(rel) or ext_low not in SUPPORTED_MEDIA_EXTENSIONS:
                continue
            seeded.append(
                MediaItem(
                    relative_path=rel,
                    orig_name=path.name,
                    media_type="video" if ext_low in SUPPORTED_VIDEO_EXTENSIONS else "photo",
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
    face_detector: FaceDetectorFn | None = None,
    vlm_backend: VLMBackend | None = None,
    audio_transcriber: AudioTranscriberFn | None = None,
    geo_lookup_fn: GeoLookupFn | None = None,
    enable_reverse_geocode: bool = True,
    allow_cpu_yolo: bool = False,
    auto_archive: bool | None = None,
    drive_sync_interval_sec: float = 60.0,
) -> dict:
    """Execute or resume the 7-stage analysis + optional cloud auto-archive pipeline for one batch."""
    incoming_dir = drive_project_root / DIR_INCOMING / batch_id
    photos_root = incoming_dir / "photos"
    working_dir = drive_project_root / DIR_WORKING / batch_id
    models_dir = drive_project_root / DIR_MODELS

    if not photos_root.exists():
        raise FileNotFoundError(f"Batch media directory not found: {photos_root}")

    working_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    # Load batch-level rules_config.json if uploaded, else project root rules_config.json, else defaults
    if rules is None:
        batch_rules_path = incoming_dir / FILE_RULES_CONFIG
        project_rules_path = drive_project_root / FILE_RULES_CONFIG
        if batch_rules_path.exists():
            rules = load_rules(batch_rules_path)
        elif project_rules_path.exists():
            rules = load_rules(project_rules_path)
        else:
            rules = OrganizerRules()

    should_auto_archive = rules.auto_archive_on_cloud if auto_archive is None else auto_archive
    runtime_info = detect_runtime_info(prefer_7b_on_t4=rules.prefer_7b_vlm_on_t4)
    chunk_size = runtime_info.recommended_batch_size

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

    # Work on fast scratch copy of global_seen.db and snapshot back to Drive models/global_seen.db
    drive_global_seen_path = models_dir / FILE_GLOBAL_SEEN_DB
    local_global_seen_path = scratch_dir / FILE_GLOBAL_SEEN_DB
    if local_global_seen_path.exists():
        local_global_seen_path.unlink()
    if drive_global_seen_path.exists():
        shutil.copy2(drive_global_seen_path, local_global_seen_path)

    status_path = working_dir / FILE_STATUS
    last_sync_at = time.monotonic()

    with CatalogDB(local_db_path) as db, GlobalDedupeDB(local_global_seen_path) as global_dedupe_db:
        db.set_meta("batch_id", batch_id)
        db.set_meta("runtime_info", runtime_info.to_dict())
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
            auto_archived_flag: bool = False,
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
            status.auto_archived = auto_archived_flag
            status.error = error
            status.notes = notes
            write_json_atomic(status_path, status.to_dict())

            now = time.monotonic()
            if force_db_sync or (now - last_sync_at) >= drive_sync_interval_sec:
                db.upsert_items(items)
                db.snapshot_to(drive_db_path)
                last_sync_at = now

        try:
            # S1: Scan metadata, Takeout sidecars, GPS, video frames (.mp4/.mov/...), grid thumbs
            if STAGE_SCAN_METADATA not in db.get_completed_stages():
                eta = RollingETATracker()
                flush_progress(STAGE_SCAN_METADATA, 0, len(items), "", eta)

                def on_s1(done: int, total: int, curr: str) -> None:
                    eta.tick(done)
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

            # S2: SHA-256 + GlobalDedupeDB, 16x16 pHash, Live Photo pairs, Screenshot Pass-1, Cull & Burst
            if STAGE_DEDUPE_QUALITY not in db.get_completed_stages():
                eta = RollingETATracker()
                flush_progress(STAGE_DEDUPE_QUALITY, 0, len(items), "", eta)

                def on_s2(done: int, total: int, curr: str) -> None:
                    eta.tick()
                    flush_progress(STAGE_DEDUPE_QUALITY, done, total, curr, eta)

                items = run_dedupe_and_quality_stage(
                    items,
                    photos_root,
                    working_dir,
                    rules,
                    global_dedupe_db=global_dedupe_db,
                    batch_id=batch_id,
                    chunk_size=chunk_size,
                    on_progress=on_s2,
                )
                db.upsert_items(items)
                db.mark_stage_completed(STAGE_DEDUPE_QUALITY)
                flush_progress(STAGE_DEDUPE_QUALITY, len(items), len(items), "done", eta, force_db_sync=True)

            # S3: Two-Wheeler ONLY (`motorcycle`) detection + visual paint/shape signature
            yolo_ok = STAGE_YOLO_VEHICLES in db.get_completed_stages()
            if not yolo_ok:
                eta = RollingETATracker()
                flush_progress(STAGE_YOLO_VEHICLES, 0, len(items), "", eta)

                def on_s3(done: int, total: int, curr: str) -> None:
                    eta.tick(done)
                    flush_progress(STAGE_YOLO_VEHICLES, done, total, curr, eta)

                items, yolo_ok = run_yolo_vehicles_stage(
                    items=items,
                    photos_root=photos_root,
                    working_dir=working_dir,
                    models_dir=models_dir,
                    runtime_info=runtime_info,
                    detector_fn=vehicle_detector,
                    allow_cpu_yolo=allow_cpu_yolo,
                    two_wheeler_only=rules.two_wheeler_only,
                    chunk_size=chunk_size,
                    on_progress=on_s3,
                )
                db.upsert_items(items)
                if yolo_ok:
                    db.mark_stage_completed(STAGE_YOLO_VEHICLES)
                flush_progress(STAGE_YOLO_VEHICLES, len(items), len(items), "done", eta, force_db_sync=True)
                release_memory()

            # S3b: Multi-member Frequent Face Discovery, Incremental Clustering & Roster Mapping
            if STAGE_FACE_CLUSTERING not in db.get_completed_stages():
                eta_f = RollingETATracker()
                flush_progress(STAGE_FACE_CLUSTERING, 0, len(items), "", eta_f)

                def on_s3b(done: int, total: int, curr: str) -> None:
                    eta_f.tick(done)
                    flush_progress(STAGE_FACE_CLUSTERING, done, total, curr, eta_f)

                items, face_clusters = run_face_clustering_stage(
                    items=items,
                    photos_root=photos_root,
                    working_dir=working_dir,
                    models_dir=models_dir,
                    rules=rules,
                    runtime_info=runtime_info,
                    face_detector=face_detector,
                    chunk_size=chunk_size,
                    on_progress=on_s3b,
                )
                db.save_face_clusters(face_clusters)
                db.upsert_items(items)
                db.mark_stage_completed(STAGE_FACE_CLUSTERING)
                flush_progress(STAGE_FACE_CLUSTERING, len(items), len(items), "done", eta_f, force_db_sync=True)
                release_memory()

            # S4: Rules, Home/Places, Reverse Geocode, 4-Layer Two-Wheeler Funnel, Event clustering
            eta_s4 = RollingETATracker()
            flush_progress(STAGE_RULES_GROUPING, 0, len(items), "rules+geocode", eta_s4)
            geocoder = (
                CachedReverseGeocoder(models_dir / "geo_cache.json", lookup_fn=geo_lookup_fn)
                if enable_reverse_geocode
                else None
            )
            items = run_rules_and_grouping_stage(
                items, photos_root, working_dir, rules, geocoder=geocoder, models_dir=models_dir
            )
            db.upsert_items(items)
            db.mark_stage_completed(STAGE_RULES_GROUPING)
            flush_progress(STAGE_RULES_GROUPING, len(items), len(items), "done", eta_s4, force_db_sync=True)

            # S4b: Video audio transcript & scolding check (frees Whisper VRAM right before 7B VLM)
            items = run_audio_issues_stage(
                items=items,
                photos_root=photos_root,
                rules=rules,
                runtime_info=runtime_info,
                transcriber_fn=audio_transcriber,
            )
            db.upsert_items(items)
            release_memory()

            # S5: Multimodal 7B VLM enrichment + Screenshot 5-way Sub-Classifier + Two-Wheeler Model Naming
            vlm_ok = STAGE_VLM_ENRICHMENT in db.get_completed_stages()
            if not vlm_ok:
                eta_s5 = RollingETATracker()
                flush_progress(STAGE_VLM_ENRICHMENT, 0, len(items), "", eta_s5)

                def on_s5(done: int, total: int, curr: str) -> None:
                    eta_s5.tick(done)
                    flush_progress(STAGE_VLM_ENRICHMENT, done, total, curr, eta_s5)

                items, vlm_ok = run_vlm_enrichment_stage(
                    items=items,
                    photos_root=photos_root,
                    working_dir=working_dir,
                    models_dir=models_dir,
                    rules=rules,
                    runtime_info=runtime_info,
                    vlm_backend=vlm_backend,
                    chunk_size=12,
                    on_progress=on_s5,
                )
                db.upsert_items(items)
                if vlm_ok:
                    db.mark_stage_completed(STAGE_VLM_ENRICHMENT)
                flush_progress(STAGE_VLM_ENRICHMENT, len(items), len(items), "done", eta_s5, force_db_sync=True)
                release_memory()

            # S6: Build v3.1 intuitive folder & person-aware filename plan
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
            db.snapshot_to(drive_db_path)

            # S7: Cloud-Native Auto-Archive (Auto-Pilot mode: materialize final_library/ right on Drive!)
            archived_done = (working_dir / FILE_ARCHIVED_FLAG).exists()
            if all_gpu_done and should_auto_archive and not archived_done:
                eta_s7 = RollingETATracker()
                flush_progress(STAGE_CLOUD_ARCHIVE, 0, len(items), "auto-archive", eta_s7)

                def on_s7(done: int, total: int, curr: str) -> None:
                    eta_s7.tick(done)
                    flush_progress(STAGE_CLOUD_ARCHIVE, done, total, curr, eta_s7)

                arch_res = run_cloud_auto_archive_stage(
                    drive_project_root=drive_project_root,
                    batch_id=batch_id,
                    db=db,
                    photos_root=photos_root,
                    working_dir=working_dir,
                    rules=rules,
                    global_dedupe_db=global_dedupe_db,
                    on_progress=on_s7,
                )
                summary["cloud_archive"] = arch_res
                if arch_res["failed"] == 0:
                    db.mark_stage_completed(STAGE_CLOUD_ARCHIVE)
                    archived_done = True
                global_dedupe_db.snapshot_to(drive_global_seen_path)
            else:
                # Still persist any global_seen updates if needed
                if local_global_seen_path.exists() and global_dedupe_db.count_seen() > 0:
                    global_dedupe_db.snapshot_to(drive_global_seen_path)

            final_state = "archived" if archived_done else ("completed" if all_gpu_done else "pending_gpu")
            notes = (
                "雲端全自動分類與歸檔已完成，可一鍵載回本地！"
                if archived_done
                else ("" if all_gpu_done else "CPU 階段已完成，請切換 Colab GPU 執行階段以接力補齊 YOLO/VLM 辨識。")
            )
            flush_progress(
                STAGE_CLOUD_ARCHIVE if archived_done else STAGE_BUILD_PREVIEW,
                len(items),
                len(items),
                "done",
                eta_s6,
                state=final_state,
                force_db_sync=True,
                auto_archived_flag=archived_done,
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
    auto_archive: bool | None = None,
) -> list[dict]:
    """Continuously watch Drive incoming/ (and cloud_inbox/ trigger flags) for READY batches."""
    summaries: list[dict] = []
    idle_started_at: float | None = None
    idle_limit_sec = max(0.0, idle_timeout_minutes * 60.0)

    print(
        f"[Watch Mode] Watching {drive_project_root / DIR_INCOMING} "
        f"(poll every {poll_interval_sec:.0f}s, idle auto-stop after {idle_timeout_minutes:.1f} min)..."
    )
    while True:
        # Check if Local UI uploaded a cloud_inbox/TAKEOUT_TRIGGER.json request for a date range!
        trigger_path = drive_project_root / "cloud_inbox" / "TAKEOUT_TRIGGER.json"
        if trigger_path.exists():
            try:
                trig = read_json(trigger_path)
                trigger_path.unlink()
                print(f"\n>>> [Takeout Trigger] Ingesting Google Photos range: {trig}")
                t_stats = ingest_google_takeout_to_batch(
                    drive_project_root=drive_project_root,
                    batch_id=str(trig.get("batch_id", "")),
                    date_start=str(trig.get("date_start", "")),
                    date_end=str(trig.get("date_end", "")),
                )
                print(f">>> [Takeout Trigger] Created batch: {t_stats}")
            except Exception as exc:
                print(f"[WARN] Takeout trigger failed: {exc}")

        ready = discover_ready_batches(drive_project_root)
        if ready:
            idle_started_at = None
            for bid in ready:
                print(f"\n>>> [Watch Mode] Starting batch: {bid}")
                summary = run_batch(
                    drive_project_root=drive_project_root,
                    batch_id=bid,
                    allow_cpu_yolo=allow_cpu_yolo,
                    auto_archive=auto_archive,
                )
                summaries.append(summary)
                print(f">>> [Watch Mode] Finished batch {bid}: {summary}")
            continue

        now = time.monotonic()
        if idle_started_at is None:
            idle_started_at = now
            print(
                f"[Watch Mode] No pending READY batches. Waiting up to {idle_timeout_minutes:.1f} min for new uploads..."
            )
        elapsed = now - idle_started_at
        if elapsed >= idle_limit_sec:
            print(f"[Watch Mode] Idle for {elapsed / 60.0:.1f} min. Stopping watch loop cleanly.")
            break
        remaining_min = (idle_limit_sec - elapsed) / 60.0
        print(f"[Watch Mode] Still idle... ({remaining_min:.1f} min left before auto-stop)")
        time.sleep(max(1.0, poll_interval_sec))

    return summaries


def main() -> int:
    parser = argparse.ArgumentParser(description="Run resumable v3.1 Colab family & Google Photos pipeline.")
    parser.add_argument(
        "--drive-root",
        required=True,
        help="Path to mounted Drive project root, e.g. /content/drive/MyDrive/ColabProjects/PhotoOrganizer",
    )
    parser.add_argument("--batch-id", default="", help="Specific batch_id to run (omit to run all READY batches).")
    parser.add_argument("--takeout-start", default="", help="Ingest Google Photos Takeout start date (e.g. 2026-01 or 2026-01-01).")
    parser.add_argument("--takeout-end", default="", help="Ingest Google Photos Takeout end date (e.g. 2026-09 or 2026-09-30).")
    parser.add_argument("--ingest-takeout", action="store_true", help="Ingest Takeout archives before running batches.")
    parser.add_argument("--allow-cpu-yolo", action="store_true", help="Allow running YOLO on CPU if no GPU is attached.")
    parser.add_argument("--no-auto-archive", action="store_true", help="Disable automatic S7 archiving into final_library/.")
    args = parser.parse_args()

    root = Path(args.drive_root)
    if args.ingest_takeout or args.takeout_start or args.takeout_end:
        t_res = ingest_google_takeout_to_batch(
            drive_project_root=root,
            batch_id=args.batch_id,
            date_start=args.takeout_start,
            date_end=args.takeout_end,
        )
        print("Takeout Ingest Summary:", t_res)
        if not args.batch_id and t_res.get("kept_files", 0) > 0:
            args.batch_id = t_res["batch_id"]

    targets = [args.batch_id] if args.batch_id else discover_ready_batches(root)
    if not targets:
        print(f"No ready batches found under {root / DIR_INCOMING}")
        return 0

    auto_arch = False if args.no_auto_archive else None
    for bid in targets:
        print(f"\n=== Analyzing batch: {bid} ===")
        summary = run_batch(
            root,
            batch_id=bid,
            allow_cpu_yolo=args.allow_cpu_yolo,
            auto_archive=auto_arch,
        )
        print(f"Batch {bid} summary:", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
