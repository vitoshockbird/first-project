"""End-to-end tests covering all 6 Colab stages, domain rules, and restart resumability."""

from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from PIL import Image, ImageFilter

from colab.pipeline import discover_ready_batches, run_batch
from colab.stages.vlm_enrichment import VLMBackend
from local.batch_builder import scan_source_folder
from shared.catalog_db import CatalogDB
from shared.constants import (
    DIR_INCOMING,
    DIR_WORKING,
    FILE_CATALOG_DB,
    FILE_DONE_FLAG,
    FILE_MANIFEST,
    FILE_PREVIEW_SUMMARY,
    FILE_READY_FLAG,
    FILE_STATUS,
    PARTITION_CULL_BAD_QUALITY,
    PARTITION_CULL_BURST,
    PARTITION_EVENT_PLACE,
    PARTITION_EXACT_DUPLICATE,
    PARTITION_FAMILY_ISSUES,
    PARTITION_LIFE_QUARTER,
    PARTITION_VEHICLE_HISTORY,
)
from shared.rules_config import GeoPlace, OrganizerRules
from shared.schemas import read_json, write_json_atomic


def _deg_to_dms(val: float) -> tuple[float, float, float]:
    val = abs(val)
    d = int(val)
    rem = (val - d) * 60.0
    m = int(rem)
    s = (rem - m) * 60.0
    return (float(d), float(m), round(s, 4))


def _save_test_photo(
    path: Path,
    pattern: int = 1,
    blur_radius: float = 0.0,
    exif_dt: str | None = None,
    gps: tuple[float, float] | None = None,
    warm_indoor: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = 240, 180
    img = Image.new("RGB", (w, h))
    px = img.load()
    assert px is not None
    for y in range(h):
        for x in range(w):
            if warm_indoor:
                # Warm dim room + sharp texture
                r = 95 if (x // 6 + y // 6) % 2 == 0 else 45
                g = 75 if (x // 6 + y // 6) % 2 == 0 else 35
                b = 55 if (x // 6 + y // 6) % 2 == 0 else 25
            elif pattern == 1:
                # High-detail checkerboard + sky top
                if y < 50:
                    r, g, b = 110, 165, 230
                else:
                    r = 220 if (x // 8 + y // 8) % 2 == 0 else 40
                    g = 180 if (x // 8) % 2 == 0 else 50
                    b = 80
            elif pattern == 2:
                # Distinct diagonal stripes
                v = 230 if ((x + y) // 10) % 2 == 0 else 30
                r, g, b = v, 140, 210 - v // 2
            else:
                # Flat dark blurry surface
                r, g, b = 22, 22, 24
            px[x, y] = (r, g, b)

    if blur_radius > 0:
        img = img.filter(ImageFilter.GaussianBlur(radius=blur_radius))

    exif = img.getexif()
    if exif_dt:
        exif[306] = exif_dt
    if gps is not None:
        lat, lon = gps
        exif[34853] = {
            1: "N" if lat >= 0 else "S",
            2: _deg_to_dms(lat),
            3: "E" if lon >= 0 else "W",
            4: _deg_to_dms(lon),
        }
    img.save(path, format="JPEG", quality=92, exif=exif)


class _StubVLMBackend(VLMBackend):
    def __init__(self) -> None:
        self.vehicle_calls = 0

    def analyze_media(self, image_path: Path, is_video_sheet: bool) -> dict:
        del is_video_sheet
        name = image_path.name.lower()
        if "cry_visual" in name:
            return {
                "scene_tag": "客廳",
                "indoor_like": True,
                "is_family_issue": True,
                "family_issue_reason": "小孩大哭",
                "confidence": 0.92,
            }
        return {
            "scene_tag": "木育森林大熊合照",
            "place_hint": "木育森林",
            "subject_tag": "大熊合照",
            "event_theme": "親子出遊",
            "keywords": ["木育森林", "大熊", "親子"],
            "indoor_like": True if "20260820" in name else False,
            "is_family_issue": False,
            "family_issue_reason": "",
            "confidence": 0.85,
        }

    def identify_vehicle_cluster(self, image_paths: list[Path], known_garage: list[str]) -> str:
        del image_paths, known_garage
        self.vehicle_calls += 1
        return "MT-07"


class TestSixStageWorkbenchPipeline(unittest.TestCase):
    def test_all_domain_rules_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            drive_root = Path(tmp) / "ColabProjects" / "PhotoOrganizer"
            batch_id = "20261129_family"
            incoming_dir = drive_root / DIR_INCOMING / batch_id
            photos_dir = incoming_dir / "photos"

            # 1. Burst pair (2s apart, identical pattern): sharp winner + blurry loser -> best_ref_src
            p_burst_sharp = photos_dir / "DCIM" / "burst_sharp.jpg"
            _save_test_photo(p_burst_sharp, pattern=1, blur_radius=0.0, exif_dt="2026:11:01 09:00:00", gps=(25.11405, 121.52824))
            p_burst_blur = photos_dir / "DCIM" / "burst_blur.jpg"
            _save_test_photo(p_burst_blur, pattern=1, blur_radius=3.0, exif_dt="2026:11:01 09:00:02", gps=(25.11405, 121.52824))

            # 2. Exact duplicate of burst_sharp
            p_exact_dup = photos_dir / "DCIM" / "burst_sharp_copy.jpg"
            shutil.copy2(p_burst_sharp, p_exact_dup)

            # 3. Single terrible-quality photo (should be marked is_bad_quality)
            p_bad = photos_dir / "DCIM" / "too_blurry.jpg"
            _save_test_photo(p_bad, pattern=3, blur_radius=4.0, exif_dt="2026:11:02 14:00:00")

            # 4. Family issue via path keyword (EVEN IF blurry, must be exempted from quality cull!)
            p_issue_path = photos_dir / "小孩跌倒大哭" / "blurry_fall.jpg"
            _save_test_photo(p_issue_path, pattern=3, blur_radius=4.0, exif_dt="2026:11:02 15:00:00")

            # 5. Vehicle Tier 1 (folder name CBR500R across 2023 & 2025 -> 2023-2025_CBR500R)
            p_bike_t1_a = photos_dir / "CBR500R" / "ride_2023.jpg"
            _save_test_photo(p_bike_t1_a, pattern=2, exif_dt="2023:05:10 08:00:00")
            p_bike_t1_b = photos_dir / "CBR500R" / "ride_2025.jpg"
            _save_test_photo(p_bike_t1_b, pattern=2, exif_dt="2025:06:10 08:00:00")

            # 6. Vehicle Tier 2 (same day / within 12h of Tier 1 CBR500R, generic folder, YOLO hits motorcycle)
            p_bike_t2 = photos_dir / "DCIM" / "yolo_neighbor_bike.jpg"
            _save_test_photo(p_bike_t2, pattern=2, exif_dt="2025:06:10 11:00:00")

            # 7. Vehicle Tier 3 (2 distinct days within 3 days, YOLO hits motorcycle -> VLM returns MT-07)
            p_bike_t3_a = photos_dir / "DCIM" / "mystery_bike_day1.jpg"
            _save_test_photo(p_bike_t3_a, pattern=2, exif_dt="2026:03:01 10:00:00")
            p_bike_t3_b = photos_dir / "DCIM" / "mystery_bike_day2.jpg"
            _save_test_photo(p_bike_t3_b, pattern=2, exif_dt="2026:03:02 11:00:00")

            # 8. Custom place hit -> event_place partition
            p_custom = photos_dir / "DCIM" / "taipei101_visit.jpg"
            _save_test_photo(p_custom, pattern=1, exif_dt="2026:07:15 16:30:00", gps=(25.03396, 121.56447))

            # 9. Filename date fallback + indoor_like -> 其他住家
            p_other_home = photos_dir / "DCIM" / "IMG_20260820_201500.jpg"
            _save_test_photo(p_other_home, warm_indoor=True, exif_dt=None, gps=None)

            # 10. Android trash file -> must be excluded
            (photos_dir / "DCIM" / ".trashed-999-junk.jpg").write_bytes(b"junk")

            rules = OrganizerRules(
                custom_places=[GeoPlace(name="台北101", lat=25.03396, lon=121.56447, radius_meters=300.0)]
            )

            def fake_yolo(img_path: Path) -> tuple[str, float, float]:
                name = img_path.name.lower()
                if "bike" in name or "ride_" in name:
                    return "motorcycle", 0.88, 0.22
                return "", 0.0, 0.0

            stub_vlm = _StubVLMBackend()
            geo_calls = {"count": 0}

            def fake_geo(lat: float, lon: float) -> str:
                geo_calls["count"] += 1
                if abs(lat - 24.978) < 0.02 and abs(lon - 121.546) < 0.02:
                    return "新店裕隆城"
                return ""

            # 11. Non-custom GPS outside home -> auto reverse-geocoded into Scheme-A event folder!
            p_geo_mall = photos_dir / "DCIM" / "mall_visit.jpg"
            _save_test_photo(p_geo_mall, pattern=1, exif_dt="2024:04:28 13:59:46", gps=(24.9785, 121.5462))

            manifest = scan_source_folder(photos_dir, batch_id=batch_id)
            self.assertEqual(manifest.excluded_trash_count, 1)
            write_json_atomic(incoming_dir / FILE_MANIFEST, manifest.to_dict())
            write_json_atomic(incoming_dir / FILE_READY_FLAG, {"batch_id": batch_id})

            self.assertEqual(discover_ready_batches(drive_root), [batch_id])
            summary = run_batch(
                drive_project_root=drive_root,
                batch_id=batch_id,
                rules=rules,
                vehicle_detector=fake_yolo,
                vlm_backend=stub_vlm,
                geo_lookup_fn=fake_geo,
            )

            self.assertTrue(summary["all_gpu_stages_complete"])
            self.assertEqual(summary["total_items"], 13)
            self.assertEqual(stub_vlm.vehicle_calls, 1)
            self.assertEqual(geo_calls["count"], 1)

            work_dir = drive_root / DIR_WORKING / batch_id
            self.assertTrue((work_dir / FILE_CATALOG_DB).exists())
            self.assertTrue((work_dir / FILE_PREVIEW_SUMMARY).exists())
            self.assertTrue((work_dir / FILE_DONE_FLAG).exists())
            self.assertEqual(read_json(work_dir / FILE_STATUS)["state"], "archived")

            # Verify Auto-Pilot created final_library/ and NEVER copied 100% exact duplicates
            self.assertTrue((drive_root / "final_library").exists())

            with CatalogDB(work_dir / FILE_CATALOG_DB) as db:
                items = {it.relative_path: it for it in db.list_all_items()}

            # Check burst & best_ref_src + compare thumbs
            self.assertEqual(items["DCIM/burst_sharp.jpg"].is_best_in_burst, 1)
            self.assertEqual(items["DCIM/burst_blur.jpg"].is_best_in_burst, 0)
            self.assertEqual(items["DCIM/burst_blur.jpg"].best_ref_src, "DCIM/burst_sharp.jpg")
            self.assertEqual(items["DCIM/burst_blur.jpg"].partition, PARTITION_CULL_BURST)
            self.assertTrue(items["DCIM/burst_sharp.jpg"].is_home)
            self.assertEqual(items["DCIM/burst_sharp.jpg"].place_name, "住家_1")
            self.assertTrue((work_dir / items["DCIM/burst_blur.jpg"].compare_thumb_rel).exists())

            # Check exact duplicate
            self.assertTrue(items["DCIM/burst_sharp_copy.jpg"].is_exact_dup)
            self.assertEqual(items["DCIM/burst_sharp_copy.jpg"].partition, PARTITION_EXACT_DUPLICATE)

            # Check bad quality vs path-keyword family issue exemption
            self.assertTrue(items["DCIM/too_blurry.jpg"].is_bad_quality)
            self.assertEqual(items["DCIM/too_blurry.jpg"].partition, PARTITION_CULL_BAD_QUALITY)
            self.assertTrue(items["小孩跌倒大哭/blurry_fall.jpg"].is_family_issue)
            self.assertTrue(items["小孩跌倒大哭/blurry_fall.jpg"].is_kept_media)
            self.assertEqual(items["小孩跌倒大哭/blurry_fall.jpg"].partition, PARTITION_FAMILY_ISSUES)

            # Check 3-tier two-wheeler funnel + automatic year span folder under 03_歷代愛車紀錄/
            self.assertEqual(items["CBR500R/ride_2023.jpg"].vehicle_tier, 1)
            self.assertEqual(items["CBR500R/ride_2023.jpg"].suggested_folder, "03_歷代愛車紀錄/2023-2025_CBR500R")
            self.assertEqual(items["DCIM/yolo_neighbor_bike.jpg"].vehicle_tier, 2)
            self.assertEqual(items["DCIM/yolo_neighbor_bike.jpg"].vehicle_name, "CBR500R")
            self.assertEqual(items["DCIM/yolo_neighbor_bike.jpg"].partition, PARTITION_VEHICLE_HISTORY)
            self.assertEqual(items["DCIM/mystery_bike_day1.jpg"].vehicle_tier, 3)
            self.assertEqual(items["DCIM/mystery_bike_day1.jpg"].vehicle_name, "MT-07")
            self.assertEqual(items["DCIM/mystery_bike_day1.jpg"].suggested_folder, "03_歷代愛車紀錄/2026_MT-07")

            # Check custom_places & auto reverse-geocoded v3.1 event naming + filename fallback
            self.assertEqual(items["DCIM/taipei101_visit.jpg"].partition, PARTITION_EVENT_PLACE)
            self.assertEqual(items["DCIM/taipei101_visit.jpg"].suggested_folder, "01_重要活動與旅遊/2026/2026-07-15_台北101_親子出遊")
            self.assertTrue(items["DCIM/taipei101_visit.jpg"].suggested_filename.startswith("20260715_163000_台北101_"))
            self.assertEqual(items["DCIM/mall_visit.jpg"].partition, PARTITION_EVENT_PLACE)
            self.assertEqual(items["DCIM/mall_visit.jpg"].suggested_folder, "01_重要活動與旅遊/2024/2024-04-28_新店裕隆城_親子出遊")
            self.assertEqual(
                items["DCIM/mall_visit.jpg"].suggested_filename,
                "20240428_135946_新店裕隆城_木育森林_大熊合照_01.jpg",
            )
            self.assertEqual(items["DCIM/IMG_20260820_201500.jpg"].time_source, "filename")
            self.assertTrue(items["DCIM/IMG_20260820_201500.jpg"].is_other_home)
            self.assertEqual(items["DCIM/IMG_20260820_201500.jpg"].partition, PARTITION_LIFE_QUARTER)
            self.assertEqual(items["DCIM/IMG_20260820_201500.jpg"].suggested_folder, "02_居家與日常紀錄/2026/2026-08_日常紀錄")

            # Batch is now DONE; re-running is cleanly idempotent and doesn't re-invoke VLM
            self.assertEqual(discover_ready_batches(drive_root), [])
            run_batch(
                drive_root,
                batch_id=batch_id,
                rules=rules,
                vehicle_detector=fake_yolo,
                vlm_backend=stub_vlm,
                geo_lookup_fn=fake_geo,
            )
            self.assertEqual(stub_vlm.vehicle_calls, 1)


if __name__ == "__main__":
    unittest.main()
