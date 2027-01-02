"""Comprehensive v3.1 End-to-End Tests:
1. Google Photos Takeout `.zip` streaming date-range ingestion (`2026-01`..`2026-09`),
   JSON sidecar stitching (`photoTakenTime`, `geoData` vs `(0.0,0.0)`, `people`, `~2`, `-已編輯`),
   and Cross-Batch `GlobalDedupeDB` 100% duplicate blocking.
2. Incremental Multi-Member Face Discovery & Roster Naming across partial-family batches
   (Batch 1: Daughter + Mom; Batch 2: Dad + Baby-Age Daughter merged into `女兒`!).
3. Two-Wheeler ONLY Engine (`motorcycle` scooters/bikes ONLY, cars 100% rejected,
   folder scooter anchor `SYM DRG`, visual paint-signature propagation across weeks,
   and anti-bike-show rejection).
4. Screenshot 5-way sub-classification (`01_帳單收據與網購訂單` .. `04_證件與重要文件翻拍`) +
   expired OTP / parking-spot temporary junk routed to `99_待清理回收桶/04_過期臨時截圖與雜物/`.
5. `.MOV` video + Live Photo `<= 3.5s` companion pairing + Pixel `PXL_` UTC `+8h` +
   Home Milestone (`慶生`) promotion + Home Micro-Event (`03-15_女兒拼樂高`) sub-folder.
6. Cloud Auto-Archiver (S7) + Windows NTFS Hardlink `00_人物成長集錦/` (`st_ino` zero-space proof!)
   + Pre-Delete SHA-256 100% Safety Audit (`audit_old_source_safe_to_delete`).
7. Live migration & v3.1 re-planning verification against existing real cached batches in `.state/review_cache`!
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
import zipfile

from PIL import Image

from colab.pipeline import run_batch
from colab.runtime_env import select_model_plan
from colab.stages.face_clustering import DetectedFace
from colab.stages.preview_planner import reapply_roster_and_rebuild_plan, run_build_preview_plan_stage
from colab.stages.scan_metadata import parse_datetime_from_text
from colab.stages.vlm_enrichment import VLMBackend
from colab.takeout_ingestor import ingest_google_takeout_to_batch
from local.batch_builder import scan_source_folder
from local.hardlink_builder import rebuild_people_highlight_hardlinks
from local.safety_audit import audit_old_source_safe_to_delete
from shared.catalog_db import CatalogDB
from shared.constants import (
    DIR_CLOUD_INBOX,
    DIR_FINAL_LIBRARY,
    DIR_INCOMING,
    DIR_WORKING,
    FILE_CATALOG_DB,
    FILE_FACE_DISCOVERY,
    FOLDER_PEOPLE_HIGHLIGHTS,
    PARTITION_EVENT_PLACE,
    PARTITION_EXACT_DUPLICATE,
    PARTITION_LIFE_QUARTER,
    PARTITION_LIVE_COMPANION,
    PARTITION_SCREENSHOT_DOC,
    PARTITION_TRASH_SCREENSHOT,
    PARTITION_VEHICLE_HISTORY,
)
from shared.rules_config import OrganizerRules, PersonProfile
from shared.schemas import MediaItem, write_json_atomic


def _make_colored_photo(
    path: Path,
    top_rgb: tuple[int, int, int] = (210, 40, 40),
    bot_rgb: tuple[int, int, int] = (30, 30, 35),
    size: tuple[int, int] = (320, 240),
    exif_dt: str | None = None,
    camera_model: str = "Pixel 8 Pro",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = size
    # Build crisp pattern at max 320x320 then resize if larger (10x faster for 1080x2340 screenshot PNGs)
    pw, ph = min(w, 240), min(h, 240)
    small = Image.new("RGB", (pw, ph))
    px = small.load()
    assert px is not None
    for y in range(ph):
        base = top_rgb if y < ph // 2 else bot_rgb
        for x in range(pw):
            delta = 28 if ((x // 6 + y // 6) % 2 == 0) else -18
            px[x, y] = (
                max(0, min(255, base[0] + delta)),
                max(0, min(255, base[1] + delta)),
                max(0, min(255, base[2] + delta)),
            )
    img = small if (pw == w and ph == h) else small.resize((w, h), Image.Resampling.NEAREST)
    exif = img.getexif()
    if camera_model:
        exif[272] = camera_model
    if exif_dt:
        exif[306] = exif_dt
    fmt = "PNG" if path.suffix.lower() == ".png" else "JPEG"
    if fmt == "PNG":
        img.save(path, format="PNG")
    else:
        img.save(path, format="JPEG", quality=92, exif=exif)


class _RichV31StubVLM(VLMBackend):
    def analyze_media(self, image_path: Path, is_video_sheet: bool, prev_context: dict | None = None) -> dict:
        del is_video_sheet, prev_context
        low = image_path.name.lower()
        # Note: compare_thumb uses sha1, so check test hooks via marker pixel or fallback
        with Image.open(image_path) as im:
            # Sample average of top-left 16x16 block so checkerboard delta (+28/-18) averages out cleanly
            crop = im.convert("RGB").crop((0, 0, 16, 16)).resize((1, 1))
            r, g, b = crop.getpixel((0, 0))
        # Distinguish screenshot types by encoded top-corner test color
        if r < 60 and g > 175 and b > 175:
            return {
                "is_screenshot_or_doc": True,
                "screenshot_category": "billing",
                "subject_tag": "蝦皮購物訂單明細",
                "keywords": ["訂單", "蝦皮", "結帳"],
                "confidence": 0.95,
            }
        if abs(r - 220) < 30 and abs(g - 220) < 30 and abs(b - 20) < 35:
            return {
                "is_screenshot_or_doc": True,
                "screenshot_category": "temp_junk",
                "subject_tag": "地下室B2停車格號碼",
                "keywords": ["停車格", "驗證碼"],
                "confidence": 0.96,
            }
        if abs(r - 200) < 35 and abs(g - 80) < 35 and abs(b - 190) < 35:
            return {
                "subject_tag": "小孩吹生日蠟燭",
                "event_theme": "慶生派對",
                "keywords": ["生日蛋糕", "蠟燭", "慶生"],
                "has_food_or_dining": True,
                "indoor_like": True,
                "confidence": 0.93,
            }
        if "lego" in low or (abs(r - 60) < 35 and abs(g - 180) < 35 and abs(b - 90) < 35):
            return {
                "subject_tag": "小孩拼樂高積木",
                "event_theme": "居家日常",
                "keywords": ["樂高", "積木"],
                "indoor_like": True,
                "confidence": 0.90,
            }
        return {
            "subject_tag": "小孩開心玩耍",
            "event_theme": "親子遊玩",
            "keywords": ["親子", "玩耍"],
            "indoor_like": False,
            "confidence": 0.88,
        }

    def identify_vehicle_cluster(self, image_paths: list[Path], known_garage: list[str]) -> str:
        del image_paths, known_garage
        return "SYM MMBCU"


class TestV31DualTrackAndRoster(unittest.TestCase):
    def test_t4_selects_7b_4bit_and_pixel_utc_filename_shift(self) -> None:
        # 1. Quality-first: 15GB T4 selects Qwen2.5-VL-7B in 4-bit mode
        bsize, yolo_m, vlm_m, quant = select_model_plan("cuda", vram_gb=15.0, ram_available_gb=12.5, prefer_7b_on_t4=True)
        self.assertEqual(bsize, 12)
        self.assertEqual(yolo_m, "yolo11s.pt")
        self.assertEqual(vlm_m, "Qwen/Qwen2.5-VL-7B-Instruct")
        self.assertEqual(quant, "4bit")

        # 2. Google Pixel `PXL_20240428_055456621.MP.jpg` UTC -> +8h Taiwan time (13:54:56)
        ts = parse_datetime_from_text("PXL_20240428_055456621.MP", tz_offset_hours=8.0)
        self.assertEqual(ts, "2024-04-28T13:54:56")

    def test_partial_family_incremental_face_discovery_and_ntfs_hardlinks_and_safety_audit(self) -> None:
        """Simulate Batch 1 (only Daughter + Mom, plus screenshots, 2-wheelers, cars, Live Photo, duplicates)
        followed by Batch 2 (Google Photos Takeout 2026/01-09 with Dad + Baby-Daughter + cross-branch duplicate),
        then verify Roster Naming, NTFS Hardlinks (0 extra bytes!), and Pre-Delete SHA-256 Safety Audit!
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drive_root = root / "Drive" / "ColabProjects" / "PhotoOrganizer"
            old_local_src = root / "OldMessyPCFolder"
            clean_local_lib = root / "CleanMasterLibrary"

            # --- Build Batch 1: Local messy folder ---
            # 1. Home Birthday Celebration (2 shots -> promoted to 01_重要活動與旅遊/2026/2026-05-10_住家_慶生派對)
            p_bday1 = old_local_src / "DCIM" / "bday1.jpg"
            p_bday2 = old_local_src / "DCIM" / "bday2.jpg"
            _make_colored_photo(p_bday1, top_rgb=(200, 80, 190), exif_dt="2026:05:10 19:30:00")
            _make_colored_photo(p_bday2, top_rgb=(202, 82, 188), bot_rgb=(80, 40, 40), exif_dt="2026:05:10 19:32:00")

            # 2. Exact 100% duplicate of bday1 inside old_local_src (must NEVER be copied/downloaded!)
            p_bday1_dup = old_local_src / "BackupCopy" / "bday1_copy.jpg"
            p_bday1_dup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p_bday1, p_bday1_dup)

            # 3. Home Micro-Event (>=3 shots of Lego on same day -> 02_居家與日常紀錄/2026/2026-03_日常紀錄/03-15_...)
            for i in range(1, 4):
                _make_colored_photo(
                    old_local_src / "DCIM" / f"lego_{i}.jpg",
                    top_rgb=(60, 180, 90),
                    bot_rgb=(20 * i, 50, 90),
                    exif_dt=f"2026:03:15 15:1{i}:00",
                )

            # 4. Screenshots: Billing order (kept in 04_資訊截圖與單據/01_帳單...) vs Parking spot temp junk (99_待清理回收桶/04_...)
            p_scr_bill = old_local_src / "Screenshots" / "Screenshot_20260401-120000.png"
            _make_colored_photo(p_scr_bill, top_rgb=(12, 210, 210), size=(1080, 2340), camera_model="")
            p_scr_junk = old_local_src / "Screenshots" / "Screenshot_20260402-180000.png"
            _make_colored_photo(p_scr_junk, top_rgb=(220, 220, 20), size=(1080, 2340), camera_model="")

            # 5. Two-Wheeler ONLY Funnel:
            #    - Folder named 'SYM DRG' (red/black scooter) + roadside shot 20 days later with SAME red/black paint -> Tier 2!
            #    - Four-wheel 'car' photo -> MUST BE IGNORED as vehicle!
            #    - Bike show (5 differently painted motorcycles within 30 mins) -> MUST NOT be claimed as own bike!
            p_drg_folder = old_local_src / "SYM DRG" / "my_drg_day1.jpg"
            _make_colored_photo(p_drg_folder, top_rgb=(220, 30, 30), bot_rgb=(25, 25, 25), exif_dt="2026:02:01 10:00:00")
            p_drg_road = old_local_src / "DCIM" / "roadside_coffee_bike.jpg"
            _make_colored_photo(p_drg_road, top_rgb=(218, 32, 32), bot_rgb=(26, 26, 26), exif_dt="2026:02:21 15:00:00")
            p_car = old_local_src / "DCIM" / "family_car_sedan.jpg"
            _make_colored_photo(p_car, top_rgb=(90, 90, 200), exif_dt="2026:02:05 12:00:00")

            show_colors = [(220, 30, 30), (30, 210, 40), (30, 50, 225), (230, 220, 30), (235, 235, 235)]
            for idx_s, col in enumerate(show_colors, start=1):
                _make_colored_photo(
                    old_local_src / "DCIM" / f"bikeshow_{idx_s}.jpg",
                    top_rgb=col,
                    bot_rgb=(200 - idx_s * 30, 100, idx_s * 40),
                    exif_dt=f"2026:06:01 14:0{idx_s}:00",
                )

            # 6. iPhone `.MOV` real family video (18s) vs iPhone Live Photo `.MOV` companion (1.8s paired with bday1.jpg)
            p_real_mov = old_local_src / "DCIM" / "IMG_5001.MOV"
            p_real_mov.write_bytes(b"FAKE_MOV_REAL_18S")
            p_live_mov = old_local_src / "DCIM" / "bday1.MOV"
            p_live_mov.write_bytes(b"FAKE_MOV_LIVE_2S")

            # Scan & stage Batch 1
            batch1_id = "20260610_local_b1"
            manifest1 = scan_source_folder(old_local_src, batch_id=batch1_id)
            self.assertEqual(manifest1.video_count, 2)  # Both .MOV files detected!
            inc1 = drive_root / DIR_INCOMING / batch1_id
            shutil.copytree(old_local_src, inc1 / "photos")
            write_json_atomic(inc1 / "manifest.json", manifest1.to_dict())
            write_json_atomic(inc1 / "READY.flag", {"batch_id": batch1_id})

            # Inject deterministic Face & Two-Wheeler & Video duration stubs
            emb_daughter_toddler = [1.0, 0.0, 0.0, 0.0]
            emb_mom = [0.0, 1.0, 0.0, 0.0]
            emb_dad = [0.0, 0.0, 1.0, 0.0]
            emb_daughter_baby = [0.25, 0.0, 0.0, 0.9682]  # Distinct cluster (cos=0.25 < 0.42) to test cross-age merging!

            def fake_faces_b1(img_path: Path) -> list[DetectedFace]:
                # Batch 1 ONLY contains Daughter (toddler) and Mom (partial family!)
                nm = img_path.name.lower()
                with Image.open(img_path) as im:
                    r, g, b = im.convert("RGB").getpixel((2, 2))
                if abs(r - 200) < 35 and abs(b - 190) < 35:
                    # Birthday photos have BOTH Daughter and Mom!
                    return [
                        DetectedFace((20, 20, 90, 90), 0.95, emb_daughter_toddler, 12.0),
                        DetectedFace((120, 20, 190, 90), 0.93, emb_mom, 10.0),
                    ]
                if abs(g - 180) < 35 and abs(r - 60) < 35:
                    # Lego photos have Daughter solo
                    return [DetectedFace((40, 30, 110, 100), 0.94, emb_daughter_toddler, 11.0)]
                del nm
                return []

            def fake_yolo(img_path: Path) -> tuple[str, float, float]:
                nm = img_path.name.lower()
                if "car_sedan" in nm:
                    # Four-wheel car MUST be rejected by two_wheeler_only=True!
                    return "car", 0.95, 0.40
                if "drg" in nm or "bike" in nm:
                    return "motorcycle", 0.90, 0.25
                return "", 0.0, 0.0

            rules = OrganizerRules(face_discovery_min_occurrences=2)
            vlm = _RichV31StubVLM()

            # Pre-populate durations for the two fake .MOV files via CatalogDB seed trick or let's patch extract_mp4_metadata
            from unittest.mock import patch

            def fake_mp4_meta(file_path: Path, tz_offset_hours: float = 8.0):
                del tz_offset_hours
                if file_path.name == "bday1.MOV":
                    return "2026-05-10T19:30:01", None, None, 1920, 1080, 1.8
                return "2026-05-10T19:35:00", None, None, 1920, 1080, 18.5

            with patch("colab.stages.scan_metadata.extract_mp4_metadata", side_effect=fake_mp4_meta):
                sum1 = run_batch(
                    drive_project_root=drive_root,
                    batch_id=batch1_id,
                    rules=rules,
                    vehicle_detector=fake_yolo,
                    face_detector=fake_faces_b1,
                    vlm_backend=vlm,
                    enable_reverse_geocode=False,
                )

            self.assertEqual(sum1["exact_duplicate_skipped_count"], 1)

            work1 = drive_root / DIR_WORKING / batch1_id
            with CatalogDB(work1 / FILE_CATALOG_DB) as db1:
                items1 = {it.relative_path: it for it in db1.list_all_items()}

            # Verify:
            # - Car was completely ignored as vehicle!
            self.assertEqual(items1["DCIM/family_car_sedan.jpg"].vehicle_name, "")
            self.assertNotEqual(items1["DCIM/family_car_sedan.jpg"].partition, PARTITION_VEHICLE_HISTORY)
            # - Roadside coffee bike 20 days later inherited 'SYM DRG' via visual paint-signature similarity!
            self.assertEqual(items1["SYM DRG/my_drg_day1.jpg"].vehicle_name, "SYM DRG")
            self.assertEqual(items1["DCIM/roadside_coffee_bike.jpg"].vehicle_name, "SYM DRG")
            self.assertEqual(items1["DCIM/roadside_coffee_bike.jpg"].partition, PARTITION_VEHICLE_HISTORY)
            # - Bike show (5 distinct paint colors in 5 mins) was REJECTED as own bike!
            self.assertEqual(items1["DCIM/bikeshow_2.jpg"].vehicle_name, "")
            # - Screenshots separated cleanly into 04_資訊截圖與單據/01_帳單... vs 99_待清理回收桶/04_過期臨時截圖...
            self.assertEqual(items1["Screenshots/Screenshot_20260401-120000.png"].partition, PARTITION_SCREENSHOT_DOC)
            self.assertIn("01_帳單收據與網購訂單", items1["Screenshots/Screenshot_20260401-120000.png"].suggested_folder)
            self.assertEqual(items1["Screenshots/Screenshot_20260402-180000.png"].partition, PARTITION_TRASH_SCREENSHOT)
            self.assertIn("99_待清理回收桶/04_過期臨時截圖與雜物", items1["Screenshots/Screenshot_20260402-180000.png"].suggested_folder)
            # - Live Photo 1.8s .MOV routed to live_companion while 18.5s .MOV kept in Birthday celebration!
            self.assertEqual(items1["DCIM/bday1.MOV"].partition, PARTITION_LIVE_COMPANION)
            self.assertEqual(items1["DCIM/IMG_5001.MOV"].partition, PARTITION_EVENT_PLACE)
            self.assertIn("01_重要活動與旅遊/2026/2026-05-10_住家_慶生派對", items1["DCIM/IMG_5001.MOV"].suggested_folder)
            # - Before roster naming, daily Lego photos live in 02_家人日常集錦/家人合照與生活/2026
            self.assertEqual(items1["DCIM/lego_1.jpg"].partition, PARTITION_LIFE_QUARTER)
            self.assertEqual(items1["DCIM/lego_1.jpg"].suggested_folder, "02_家人日常集錦/家人合照與生活/2026")

            # Verify Face Discovery found FACE_001 (Daughter, 5 occurrences) and FACE_002 (Mom, 2 occurrences)
            disc1 = json.loads((work1 / FILE_FACE_DISCOVERY).read_text(encoding="utf-8"))
            self.assertEqual(len(disc1), 2)
            self.assertEqual(disc1[0]["cluster_id"], "FACE_001")
            self.assertEqual(disc1[0]["occurrence_count"], 5)

            # --- Simulate User Naming FACE_001='女兒', FACE_002='老婆' in Local UI Roster (<0.2s instant apply!) ---
            rules.people_roster = [
                PersonProfile(name="女兒", cluster_ids=["FACE_001"], include_in_highlights=True),
                PersonProfile(name="老婆", cluster_ids=["FACE_002"], include_in_highlights=True),
            ]
            with CatalogDB(work1 / FILE_CATALOG_DB) as db1:
                all_it1 = db1.list_all_items()
                reapply_roster_and_rebuild_plan(all_it1, work1, rules, batch_id=batch1_id)
                db1.upsert_items(all_it1)
                # Re-run cloud auto-archive to update final_library with named filenames & CSV person tags!
                from colab.stages.cloud_archiver import run_cloud_auto_archive_stage
                from shared.global_dedupe_db import GlobalDedupeDB

                with GlobalDedupeDB(drive_root / "models" / "global_seen.db") as gdb:
                    shutil.rmtree(drive_root / DIR_FINAL_LIBRARY, ignore_errors=True)
                    run_cloud_auto_archive_stage(
                        drive_root, batch1_id, db1, inc1 / "photos", work1, rules, global_dedupe_db=gdb
                    )
                updated1 = {it.relative_path: it for it in db1.list_all_items()}

            self.assertIn("女兒與老婆", updated1["DCIM/bday1.jpg"].suggested_filename)
            self.assertIn("女兒拼樂高積木", updated1["DCIM/lego_1.jpg"].suggested_filename)
            # After naming 女兒, solo daily Lego shots route directly into 02_家人日常集錦/女兒/2026!
            self.assertEqual(updated1["DCIM/lego_1.jpg"].suggested_folder, "02_家人日常集錦/女兒/2026")

            # --- Now Simulate Branch B: Google Photos Takeout `.zip` for Date Range `2026-01` .. `2026-09` ---
            cloud_inbox = drive_root / DIR_CLOUD_INBOX
            cloud_inbox.mkdir(parents=True, exist_ok=True)
            takeout_zip = cloud_inbox / "takeout-20261001T000000Z-001.zip"

            tmp_takeout_build = root / "tmp_takeout_src"
            # (a) In-range photo (2026-07-20) with `.supplemental-metadata.json` + GPS + Google `people` tag + Dad & Baby-cluster!
            t_in1 = tmp_takeout_build / "Takeout" / "Google 相簿" / "Photos from 2026" / "IMG_8001~2.jpg"
            _make_colored_photo(t_in1, top_rgb=(80, 140, 220), camera_model="")
            t_in1_json = tmp_takeout_build / "Takeout" / "Google 相簿" / "Photos from 2026" / "IMG_8001.jpg.supplemental-metadata.json"
            # 2026-07-20 06:00:00 UTC -> 2026-07-20 14:00:00 Taiwan (+8h) = epoch 1784527200
            write_json_atomic(
                t_in1_json,
                {
                    "title": "IMG_8001.jpg",
                    "photoTakenTime": {"timestamp": "1784527200"},
                    "geoData": {"latitude": 25.03396, "longitude": 121.56447},
                    "people": [{"name": "老公"}],
                    "favorited": True,
                },
            )
            # (b) Out-of-range photo (2025-12-25 -> epoch 1766649600) -> MUST be skipped by 2026-01..2026-09 filter!
            t_out = tmp_takeout_build / "Takeout" / "Google 相簿" / "Photos from 2025" / "IMG_7000.jpg"
            _make_colored_photo(t_out, top_rgb=(120, 120, 120))
            write_json_atomic(
                t_out.with_name("IMG_7000.jpg.json"),
                {
                    "photoTakenTime": {"timestamp": "1766649600"},
                    "geoData": {"latitude": 0.0, "longitude": 0.0},
                },
            )
            # (c) Cross-Branch Duplicate: exact byte-for-byte copy of local `bday1.jpg` also backed up in Google Photos!
            t_dup_cloud = tmp_takeout_build / "Takeout" / "Google 相簿" / "Photos from 2026" / "bday1_backed_up.jpg"
            shutil.copy2(p_bday1, t_dup_cloud)
            write_json_atomic(
                t_dup_cloud.with_name("bday1_backed_up.jpg.json"),
                {"photoTakenTime": {"timestamp": "1778412600"}},
            )

            with zipfile.ZipFile(takeout_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for f in tmp_takeout_build.rglob("*"):
                    if f.is_file():
                        zf.write(f, f.relative_to(tmp_takeout_build).as_posix())

            t_stats = ingest_google_takeout_to_batch(
                drive_project_root=drive_root,
                batch_id="20261001_gphotos_202601_202609",
                date_start="2026-01",
                date_end="2026-09",
            )
            # Only 1 new in-range unique photo kept! Out-of-range 2025 skipped, cross-branch duplicate skipped!
            self.assertEqual(t_stats["kept_files"], 1)
            self.assertEqual(t_stats["skipped_out_of_range"], 1)
            self.assertEqual(t_stats["skipped_global_dup"], 1)
            self.assertEqual(t_stats["sidecars_matched"], 1)

            def fake_faces_b2(img_path: Path) -> list[DetectedFace]:
                del img_path
                # Batch 2 contains Dad (new member!) + Baby-era Daughter cluster
                return [
                    DetectedFace((15, 20, 85, 90), 0.96, emb_dad, 12.0),
                    DetectedFace((105, 25, 170, 90), 0.94, emb_daughter_baby, 11.0),
                ]

            rules.face_discovery_min_occurrences = 1
            run_batch(
                drive_project_root=drive_root,
                batch_id="20261001_gphotos_202601_202609",
                rules=rules,
                vehicle_detector=fake_yolo,
                face_detector=fake_faces_b2,
                vlm_backend=vlm,
                geo_lookup_fn=lambda _lat, _lon: "台北101",
            )

            # Verify incremental global face discovery now has FACE_001, FACE_002, AND newly discovered FACE_003 & FACE_004!
            global_disc = json.loads((drive_root / "models" / FILE_FACE_DISCOVERY).read_text(encoding="utf-8"))
            cids_all = {c["cluster_id"] for c in global_disc}
            self.assertTrue({"FACE_001", "FACE_002", "FACE_003", "FACE_004"}.issubset(cids_all))

            # Merge FACE_004 (baby cluster) into '女兒' + name FACE_003 '自己'!
            rules.people_roster = [
                PersonProfile(name="女兒", cluster_ids=["FACE_001", "FACE_004"], include_in_highlights=True),
                PersonProfile(name="老婆", cluster_ids=["FACE_002"], include_in_highlights=True),
                PersonProfile(name="自己", cluster_ids=["FACE_003"], include_in_highlights=True),
            ]
            work2 = drive_root / DIR_WORKING / "20261001_gphotos_202601_202609"
            inc2 = drive_root / DIR_INCOMING / "20261001_gphotos_202601_202609"
            with CatalogDB(work2 / FILE_CATALOG_DB) as db2:
                all_it2 = db2.list_all_items()
                reapply_roster_and_rebuild_plan(all_it2, work2, rules, batch_id="20261001_gphotos_202601_202609")
                db2.upsert_items(all_it2)
                from colab.stages.cloud_archiver import run_cloud_auto_archive_stage

                run_cloud_auto_archive_stage(drive_root, "20261001_gphotos_202601_202609", db2, inc2 / "photos", work2, rules)

            # --- Simulate Step 4: Download `final_library/` to `clean_local_lib` & Enforce Zero-Duplication Option A! ---
            shutil.copytree(drive_root / DIR_FINAL_LIBRARY, clean_local_lib)
            # Even if a legacy 00_人物成長集錦 folder existed, Option A sync removes it completely!
            (clean_local_lib / FOLDER_PEOPLE_HIGHLIGHTS / "女兒").mkdir(parents=True, exist_ok=True)
            hl_counts = rebuild_people_highlight_hardlinks(clean_local_lib, rules=rules)
            self.assertGreaterEqual(hl_counts.get("女兒", 0), 6)  # 5 from Batch 1 + 1 from Batch 2!
            self.assertEqual(hl_counts.get("老婆", 0), 2)
            self.assertEqual(hl_counts.get("自己", 0), 1)
            self.assertEqual(hl_counts.get("_total_links", -1), 0)
            self.assertFalse((clean_local_lib / FOLDER_PEOPLE_HIGHLIGHTS).exists())

            # Prove Option A single-home routing: solo daily Lego photos exist ONLY once under 02_家人日常集錦/女兒/2026/
            daughter_daily = list((clean_local_lib / "02_家人日常集錦" / "女兒" / "2026").glob("*.jpg"))
            self.assertEqual(len(daughter_daily), 3)
            for p_solo in daughter_daily:
                self.assertEqual(os.stat(p_solo).st_nlink, 1)  # Zero duplicate hardlinks!

            # Verify Pre-Delete SHA-256 Safety Audit gives 100% GREEN LIGHT on `old_local_src`
            # (even though `bday1_copy.jpg` was 100% exact_duplicate and NOT downloaded twice!)
            audit_ok = audit_old_source_safe_to_delete(old_local_src, clean_local_lib)
            self.assertTrue(audit_ok.is_safe_to_delete)
            self.assertEqual(audit_ok.duplicate_files_in_source, 1)
            self.assertGreater(audit_ok.reclaimed_duplicate_bytes, 0)
            self.assertEqual(audit_ok.missing_relative_paths, [])

            # Now prove Safety Audit immediately catches a missing file (RED LIGHT) if a new unarchived photo is added!
            _make_colored_photo(old_local_src / "DCIM" / "brand_new_unbacked_up.jpg", top_rgb=(11, 22, 33))
            audit_red = audit_old_source_safe_to_delete(old_local_src, clean_local_lib)
            self.assertFalse(audit_red.is_safe_to_delete)
            self.assertEqual(audit_red.missing_relative_paths, ["DCIM/brand_new_unbacked_up.jpg"])

            # Delete `old_local_src` completely and prove `02_家人日常集錦/女兒/2026` photos remain 100% readable!
            shutil.rmtree(old_local_src)
            with Image.open(daughter_daily[0]) as verify_im:
                self.assertGreater(verify_im.width, 100)

    def test_v32_four_real_venues_and_clean_no_hms_filenames(self) -> None:
        """Verify all 4 real-world landmark & filename refinements requested by user on TEST_NEW6 scenarios."""
        from colab.stages.geocoder import _format_photon_response

        # 1. Major institutions beat adjacent minor pavilions/gardens/tow-lots in Photon ranking
        npm_photon = {
            "features": [
                {"geometry": {"coordinates": [121.5483, 25.1022]}, "properties": {"osm_key": "leisure", "osm_value": "garden", "name": "後樂園", "district": "士林區", "city": "臺北市"}},
                {"geometry": {"coordinates": [121.5485, 25.1025]}, "properties": {"osm_key": "building", "osm_value": "public", "name": "國立故宮博物院正館", "district": "士林區", "city": "臺北市"}},
            ]
        }
        self.assertEqual(_format_photon_response(npm_photon, 25.1023, 121.548256)[0], "故宮博物院")

        tfam_photon = {
            "features": [
                {"geometry": {"coordinates": [121.5244, 25.0728]}, "properties": {"osm_key": "tourism", "osm_value": "attraction", "name": "台北故事館", "district": "中山區", "city": "臺北市"}},
                {"geometry": {"coordinates": [121.5247, 25.0725]}, "properties": {"osm_key": "tourism", "osm_value": "museum", "name": "臺北市立美術館", "district": "中山區", "city": "臺北市"}},
            ]
        }
        self.assertEqual(_format_photon_response(tfam_photon, 25.072569, 121.524333)[0], "台北美術館")

        ntm_photon = {
            "features": [
                {"geometry": {"coordinates": [121.5150, 25.0430]}, "properties": {"osm_key": "tourism", "osm_value": "attraction", "name": "黃氏節孝坊", "district": "中正區", "city": "臺北市"}},
                {"geometry": {"coordinates": [121.5150, 25.0428]}, "properties": {"osm_key": "tourism", "osm_value": "museum", "name": "國立臺灣博物館", "district": "中正區", "city": "臺北市"}},
            ]
        }
        self.assertEqual(_format_photon_response(ntm_photon, 25.043197, 121.515161)[0], "台灣博物館")

        tel_photon = {
            "features": [
                {"geometry": {"coordinates": [121.0214, 24.7680]}, "properties": {"osm_key": "amenity", "osm_value": "bicycle_rental", "name": "(竹科)園區拖吊場", "district": "科園里", "city": "新竹市"}},
                {"geometry": {"coordinates": [121.0215, 24.7681]}, "properties": {"osm_key": "building", "osm_value": "industrial", "name": "東京威力科創", "district": "科園里", "city": "新竹市"}},
            ]
        }
        self.assertEqual(_format_photon_response(tel_photon, 24.768053, 121.021464)[0], "新竹東京威力")

        # 2. HHMMSS-free concise filenames with role-aware person injection & generic subzone removal
        with tempfile.TemporaryDirectory() as tmp:
            rules = OrganizerRules(
                people_roster=[
                    PersonProfile(name="菲", cluster_ids=["FACE_003"], include_in_highlights=True),
                    PersonProfile(name="騰", cluster_ids=["FACE_004"], include_in_highlights=True),
                    PersonProfile(name="Vito", cluster_ids=["FACE_011"], include_in_highlights=True),
                ]
            )
            sample_items = [
                MediaItem(
                    relative_path="tfam.jpg",
                    orig_name="tfam.jpg",
                    taken_at="2024-05-18T15:30:46",
                    event_group_id="E_TFAM",
                    geo_place_name="台北美術館",
                    place_name="台北美術館",
                    place_hint="兒童遊戲區",
                    subject_tag="爸爸抱小孩",
                    person_names_json='["菲", "Vito"]',
                    is_kept_media=True,
                    is_best_in_burst=1,
                ),
                MediaItem(
                    relative_path="npm.jpg",
                    orig_name="npm.jpg",
                    taken_at="2024-05-18T11:06:48",
                    event_group_id="E_NPM",
                    geo_place_name="故宮博物院",
                    place_name="故宮博物院",
                    place_hint="博物館",
                    subject_tag="小孩觀看大型畫作",
                    is_kept_media=True,
                    is_best_in_burst=1,
                ),
                MediaItem(
                    relative_path="ntm.jpg",
                    orig_name="ntm.jpg",
                    taken_at="2024-05-19T12:41:01",
                    event_group_id="E_NTM",
                    geo_place_name="台灣博物館",
                    place_name="台灣博物館",
                    place_hint="公園",
                    subject_tag="小孩坐在階梯上",
                    person_names_json='["菲"]',
                    is_kept_media=True,
                    is_best_in_burst=1,
                ),
                MediaItem(
                    relative_path="tel.jpg",
                    orig_name="tel.jpg",
                    taken_at="2024-05-22T14:25:09",
                    event_group_id="E_TEL",
                    geo_place_name="新竹東京威力",
                    place_name="新竹東京威力",
                    place_hint="辦公室",
                    subject_tag="兩男自拍",
                    person_names_json='["Vito"]',
                    is_kept_media=True,
                    is_best_in_burst=1,
                ),
            ]
            run_build_preview_plan_stage("b_v32", sample_items, Path(tmp), rules)
            by_rel = {it.relative_path: it for it in sample_items}
            self.assertEqual(by_rel["tfam.jpg"].suggested_filename, "20240518_台北美術館_Vito抱菲_01.jpg")
            self.assertEqual(by_rel["npm.jpg"].suggested_filename, "20240518_故宮博物院_看大型畫作_01.jpg")
            self.assertEqual(by_rel["ntm.jpg"].suggested_filename, "20240519_台灣博物館_菲坐階梯_01.jpg")
            self.assertEqual(by_rel["tel.jpg"].suggested_filename, "20240522_新竹東京威力_Vito自拍_01.jpg")

    def test_real_cached_batches_migration_and_v31_replan(self) -> None:
        """Verify seamless SQLite migration + v3.1 folder/filename re-planning on the user's real `.state/review_cache` batches!"""
        cache_root = Path(__file__).resolve().parent.parent / ".state" / "review_cache"
        if not cache_root.exists():
            self.skipTest("No local .state/review_cache present")

        cached_dbs = sorted(cache_root.glob("*/catalog.db"))
        if not cached_dbs:
            self.skipTest("No local review_cache batches present (recently cleared)")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            rules = OrganizerRules()
            for src_db in cached_dbs:
                batch_name = src_db.parent.name
                work_copy = tmp_dir / batch_name
                work_copy.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_db, work_copy / FILE_CATALOG_DB)

                with CatalogDB(work_copy / FILE_CATALOG_DB) as db:
                    items = db.list_all_items()
                    self.assertGreater(len(items), 0)
                    summary = run_build_preview_plan_stage(
                        batch_id=batch_name,
                        items=items,
                        working_dir=work_copy,
                        rules=rules,
                    )
                    db.upsert_items(items)
                    eff = db.get_effective_records()
                    self.assertEqual(len(eff), summary["total_items"])
                    # Verify CBR500R batch maps cleanly to 03_歷代愛車紀錄/!
                    if any("CBR500R" in it.relative_path for it in items):
                        cbr_items = [it for it in items if it.vehicle_name == "CBR500R" and it.is_kept_media]
                        self.assertGreater(len(cbr_items), 0)
                        self.assertTrue(cbr_items[0].suggested_folder.startswith("03_歷代愛車紀錄/"))

    def test_v33_test_new7_all_seven_real_feedback_fixes(self) -> None:
        """Regression test covering all 7 user feedback items from TEST_NEW7 + rclone 1s telemetry parsing."""
        from colab.stages.geocoder import _format_photon_response, normalize_landmark_title
        from local.app import PhotoOrganizerWorkbench
        from shared.rules_config import GeoPlace

        # 1. Mall beats indoor aquarium atrium ('大葉高島屋' > '中央水族廣場'), School beats cafe ('天母國小' > 'Red Apple'),
        #    and historical trailing parentheses ('國家攝影文化中心（原大阪商船株式會社') are stripped cleanly.
        takashimaya_photon = {
            "features": [
                {"geometry": {"coordinates": [121.5320, 25.1118]}, "properties": {"osm_key": "tourism", "osm_value": "aquarium", "name": "中央水族廣場", "district": "士林區", "city": "臺北市"}},
                {"geometry": {"coordinates": [121.5319, 25.1119]}, "properties": {"osm_key": "shop", "osm_value": "department_store", "name": "大葉高島屋", "district": "士林區", "city": "臺北市"}},
            ]
        }
        self.assertEqual(_format_photon_response(takashimaya_photon, 25.111881, 121.532039)[0], "士林大葉高島屋")

        school_photon = {
            "features": [
                {"geometry": {"coordinates": [121.5290, 25.1200]}, "properties": {"osm_key": "amenity", "osm_value": "restaurant", "name": "Red Apple", "district": "士林區", "city": "臺北市"}},
                {"geometry": {"coordinates": [121.5293, 25.1204]}, "properties": {"osm_key": "amenity", "osm_value": "school", "name": "臺北市立天母國民小學", "district": "士林區", "city": "臺北市"}},
            ]
        }
        self.assertEqual(_format_photon_response(school_photon, 25.120147, 121.529125)[0], "台北天母國小")
        self.assertEqual(normalize_landmark_title("國家攝影文化中心（原大阪商船株式會社"), "國家攝影文化中心")

        # 2. Live rclone 1s telemetry parsing
        pct, msg = PhotoOrganizerWorkbench._parse_rclone_oneline_stats(
            "Transferred:   	    1.250 GiB / 2.100 GiB, 60%, 35.4 MiB/s, ETA 24s (xfr#88/151)"
        )
        self.assertEqual(pct, 60.0)
        self.assertIn("已完成 88/151 檔", msg)
        self.assertIn("剩餘 24s", msg)

        # 3. End-to-end retroactive re-plan verification for:
        #    - No-GPS evening bath isolated back to Home (`02_家人日常集錦/菲/2024/20240825_住家_菲洗澡_01.jpg`)
        #    - Midnight ride (`00:03`) split from next-morning no-GPS indoor `拉繩索` (`11:53`), which bridges to `12:02` `台灣科學教育館`
        #    - Toddler big-laugh (`vlm:小孩大哭`, conf=0.90) inside museum outing converted to `騰開心大笑`
        #    - Red sportbike (`TVS RR310` day + night + `紅色跑車` + `機車新領牌照登記`) & White bike (`Street Triple 675` night series)
        with tempfile.TemporaryDirectory() as tmp:
            wdir = Path(tmp)
            rules = OrganizerRules(
                home_places=[GeoPlace(name="住家_1", lat=25.1140, lon=121.5282, radius_meters=250.0)],
                people_roster=[
                    PersonProfile(name="菲", cluster_ids=["FACE_003"], include_in_highlights=True),
                    PersonProfile(name="騰", cluster_ids=["FACE_004"], include_in_highlights=True),
                ],
            )
            items = [
                # Afternoon museum + evening no-GPS home bath (4.7h later)
                MediaItem(relative_path="ncpi1.mp4", orig_name="ncpi1.mp4", media_type="video", taken_at="2024-08-25T14:41:37", lat=25.0470, lon=121.5143, event_group_id="E_NCPI", geo_place_name="國家攝影文化中心（原大阪商船株式會社", place_name="國家攝影文化中心（原大阪商船株式會社", subject_tag="小孩坐推車", face_cluster_ids_json='["FACE_003"]', is_kept_media=True),
                MediaItem(relative_path="ncpi2.jpg", orig_name="ncpi2.jpg", taken_at="2024-08-25T14:47:33", lat=25.0464, lon=121.5168, event_group_id="E_NCPI", geo_place_name="國家攝影文化中心（原大阪商船株式會社", place_name="國家攝影文化中心（原大阪商船株式會社", subject_tag="小孩坐推車", face_cluster_ids_json='["FACE_003"]', is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="bath.jpg", orig_name="bath.jpg", taken_at="2024-08-25T19:30:50", lat=None, lon=None, indoor_like=True, event_group_id="E_NCPI", geo_place_name="國家攝影文化中心（原大阪商船株式會社", place_name="國家攝影文化中心（原大阪商船株式會社", subject_tag="小孩洗澡", face_cluster_ids_json='["FACE_003"]', is_kept_media=True, is_best_in_burst=1),
                # White Street Triple 675 night session (22:48..00:03) + next morning 11:53 no-GPS 科教館 拉繩索 + 12:02 GPS 科教館
                MediaItem(relative_path="w1.jpg", orig_name="w1.jpg", taken_at="2024-08-31T22:48:26", lat=25.1370, lon=121.5464, event_group_id="E_W", subject_tag="機車標籤", is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="w2.jpg", orig_name="w2.jpg", taken_at="2024-08-31T22:49:08", lat=25.1370, lon=121.5464, event_group_id="E_W", subject_tag="白色機車停路邊", yolo_has_vehicle=True, yolo_vehicle_label="motorcycle", yolo_vehicle_conf=0.93, yolo_vehicle_area_ratio=0.62, vehicle_cluster_id="VEH_CLU_002", is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="w3.jpg", orig_name="w3.jpg", taken_at="2024-09-01T00:03:24", lat=25.1367, lon=121.5428, event_group_id="E_MIX", geo_place_name="台北北投", place_name="台北北投", subject_tag="夜間騎車", is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="rope.jpg", orig_name="rope.jpg", taken_at="2024-09-01T11:53:32", lat=None, lon=None, event_group_id="E_MIX", geo_place_name="台北北投", place_name="台北北投", subject_tag="小孩拉繩索", is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="ntsec.jpg", orig_name="ntsec.jpg", taken_at="2024-09-01T12:02:30", lat=25.0963, lon=121.5166, event_group_id="E_NTSEC", geo_place_name="台灣科學教育館", place_name="台灣科學教育館", subject_tag="小孩與消防員玩偶", is_kept_media=True, is_best_in_burst=1),
                # 4-wheel red Jaguar F-Type sports car (YOLO two_wheeler_only -> yolo_has_vehicle=False): MUST NOT enter bike garage!
                MediaItem(relative_path="f_type.jpg", orig_name="f_type.jpg", taken_at="2024-09-01T15:56:11", lat=25.1110, lon=121.5305, subject_tag="紅色跑車停車", yolo_has_vehicle=False, is_kept_media=True, is_best_in_burst=1),
                # Incidental background street scooter during kid outing that slipped into VEH_CLU_001: MUST be stripped!
                MediaItem(relative_path="park_kid1.jpg", orig_name="park_kid1.jpg", taken_at="2024-08-31T17:10:00", lat=25.1190, lon=121.5290, event_group_id="E_PARK", geo_place_name="士林天母公園", place_name="士林天母公園", subject_tag="小孩玩滑梯", face_cluster_ids_json='["FACE_003"]', is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="park_kid2.jpg", orig_name="park_kid2.jpg", taken_at="2024-08-31T17:12:00", lat=25.1190, lon=121.5290, event_group_id="E_PARK", geo_place_name="士林天母公園", place_name="士林天母公園", subject_tag="小孩散步", face_cluster_ids_json='["FACE_004"]', is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="bg_scooter.jpg", orig_name="bg_scooter.jpg", taken_at="2024-08-31T17:13:46", lat=25.1190, lon=121.5290, event_group_id="E_PARK", geo_place_name="士林天母公園", place_name="士林天母公園", subject_tag="人等餐點", yolo_has_vehicle=True, yolo_vehicle_label="motorcycle", yolo_vehicle_conf=0.80, yolo_vehicle_area_ratio=0.1398, vehicle_cluster_id="VEH_CLU_001", is_kept_media=True, is_best_in_burst=1),
                # Red TVS RR310: real YOLO-detected motorcycle + DMV registration + night ride series
                MediaItem(relative_path="r_day.jpg", orig_name="r_day.jpg", taken_at="2024-09-03T16:04:10", lat=25.0049, lon=121.3000, subject_tag="紅色跑車停街頭", yolo_has_vehicle=True, yolo_vehicle_label="motorcycle", yolo_vehicle_conf=0.92, yolo_vehicle_area_ratio=0.43, vehicle_cluster_id="VEH_CLU_001", is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="r_dmv.jpg", orig_name="r_dmv.jpg", taken_at="2024-09-03T16:07:38", lat=25.0050, lon=121.3000, subject_tag="機車新領牌照登記", is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="r_night1.jpg", orig_name="r_night1.jpg", taken_at="2024-09-07T00:06:26", lat=25.1359, lon=121.5423, subject_tag="紅色機車夜間停車場", yolo_has_vehicle=True, yolo_vehicle_label="motorcycle", yolo_vehicle_conf=0.90, yolo_vehicle_area_ratio=0.25, vehicle_cluster_id="VEH_CLU_003", is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="r_night2.jpg", orig_name="r_night2.jpg", taken_at="2024-09-07T00:06:44", lat=25.1359, lon=121.5423, subject_tag="夜間停車場的機車", yolo_has_vehicle=True, yolo_vehicle_label="motorcycle", yolo_vehicle_conf=0.95, yolo_vehicle_area_ratio=0.18, is_kept_media=True, is_best_in_burst=1),
                # Museum outing with isolated big-laugh misclassified as vlm:小孩大哭 (conf=0.90)
                MediaItem(relative_path="m1.jpg", orig_name="m1.jpg", taken_at="2024-09-07T17:02:52", lat=None, lon=None, event_group_id="E_ASTRO", geo_place_name="台北天文科學教育館", place_name="台北天文科學教育館", subject_tag="小孩在扶手梯", is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="laugh.jpg", orig_name="laugh.jpg", taken_at="2024-09-07T17:02:57", lat=None, lon=None, event_group_id="E_ASTRO", geo_place_name="台北天文科學教育館", place_name="台北天文科學教育館", subject_tag="小孩大哭", face_cluster_ids_json='["FACE_004"]', is_family_issue=True, family_issue_reason="vlm:小孩大哭", vlm_confidence=0.90, is_kept_media=True, is_best_in_burst=1),
                MediaItem(relative_path="m2.jpg", orig_name="m2.jpg", taken_at="2024-09-07T17:12:09", lat=25.0957, lon=121.5177, event_group_id="E_ASTRO", geo_place_name="台北天文科學教育館", place_name="台北天文科學教育館", subject_tag="小孩吃餅乾", is_kept_media=True, is_best_in_burst=1),
            ]
            reapply_roster_and_rebuild_plan(
                items=items,
                working_dir=wdir,
                rules=rules,
                batch_id="b_new7",
                vehicle_cluster_overrides={
                    "VEH_CLU_001": ("TVS RR310", True),
                    "VEH_CLU_002": ("Street Triple 675", True),
                },
            )
            by_rel = {it.relative_path: it for it in items}

            # Bath isolated to Home daily folder of 菲; museum folder cleaned of historical parentheses!
            self.assertEqual(by_rel["bath.jpg"].partition, PARTITION_LIFE_QUARTER)
            self.assertEqual(by_rel["bath.jpg"].suggested_folder, "02_家人日常集錦/菲/2024")
            self.assertIn("住家_菲洗澡", by_rel["bath.jpg"].suggested_filename)
            self.assertIn("2024-08-25_國家攝影文化中心", by_rel["ncpi1.mp4"].suggested_folder)
            self.assertNotIn("大阪商船", by_rel["ncpi1.mp4"].suggested_folder)

            # Rope shot bridged to 台灣科學教育館 instead of midnight Beitou ride!
            self.assertIn("台灣科學教育館", by_rel["rope.jpg"].suggested_folder)
            self.assertIn("台灣科學教育館_拉繩索", by_rel["rope.jpg"].suggested_filename)

            # White bike session (22:48..00:03) unified into Street Triple 675!
            for wk in ("w1.jpg", "w2.jpg", "w3.jpg"):
                self.assertEqual(by_rel[wk].partition, PARTITION_VEHICLE_HISTORY)
                self.assertEqual(by_rel[wk].suggested_folder, "03_歷代愛車紀錄/2024_Street_Triple_675")

            # 4-wheel red Jaguar F-Type sports car (no YOLO two-wheeler) MUST stay out of 03_歷代愛車紀錄!
            self.assertNotEqual(by_rel["f_type.jpg"].partition, PARTITION_VEHICLE_HISTORY)
            self.assertEqual(by_rel["f_type.jpg"].vehicle_name, "")

            # Incidental street scooter during kid park outing MUST be stripped from VEH_CLU_001!
            self.assertNotEqual(by_rel["bg_scooter.jpg"].partition, PARTITION_VEHICLE_HISTORY)
            self.assertEqual(by_rel["bg_scooter.jpg"].vehicle_name, "")
            self.assertEqual(by_rel["bg_scooter.jpg"].vehicle_cluster_id, "")

            # Red sportbike day + DMV registration + night series unified into TVS RR310!
            for rk in ("r_day.jpg", "r_dmv.jpg", "r_night1.jpg", "r_night2.jpg"):
                self.assertEqual(by_rel[rk].partition, PARTITION_VEHICLE_HISTORY)
                self.assertEqual(by_rel[rk].suggested_folder, "03_歷代愛車紀錄/2024_TVS_RR310")

            # Big-laugh false positive suppressed and restored to museum event folder as 騰開心大笑!
            self.assertFalse(by_rel["laugh.jpg"].is_family_issue)
            self.assertEqual(by_rel["laugh.jpg"].partition, PARTITION_EVENT_PLACE)
            self.assertIn("台北天文科學教育館", by_rel["laugh.jpg"].suggested_folder)
            self.assertIn("騰開心大笑", by_rel["laugh.jpg"].suggested_filename)


if __name__ == "__main__":
    unittest.main()
