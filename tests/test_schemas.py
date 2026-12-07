"""Unit tests for rules_config, SQLite CatalogDB, Android trash filtering, MP4 scanning, and quota tracker."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from colab.stages.audio_issues import run_audio_issues_stage
from colab.stages.geocoder import _format_photon_response, is_road_or_address_only
from colab.stages.scan_metadata import convert_utc_iso_to_local_naive
from colab.stages.vlm_enrichment import (
    clean_vlm_text,
    is_meaningful_place_hint,
    normalize_memory_phrase,
    validate_visual_family_issue,
)
from local.archiver import build_archive_plan, write_archive_log_csv
from local.batch_builder import scan_source_folder
from shared.schemas import RuntimeInfo
from local.config import LocalConfig
from local.transfer_tracker import TransferTracker
from shared.catalog_db import CatalogDB
from shared.constants import BYTES_PER_GB, is_android_trash_path
from shared.rules_config import OrganizerRules, load_rules
from shared.schemas import MediaItem, ReviewOverride


class TestCoreWorkbenchRules(unittest.TestCase):
    def test_prefilled_rules_config_json(self) -> None:
        rules_path = Path(__file__).resolve().parent.parent / "rules_config.json"
        rules = load_rules(rules_path)
        self.assertEqual(len(rules.home_places), 2)
        self.assertEqual(rules.home_places[0].name, "住家_1")
        self.assertAlmostEqual(rules.home_places[0].lat, 25.114053953731037, places=6)
        self.assertEqual(rules.home_places[0].radius_meters, 250.0)
        self.assertEqual(rules.home_places[1].name, "住家_2")
        self.assertEqual(rules.burst_seconds, 4.0)
        self.assertEqual(rules.hash_diff_threshold, 8)
        self.assertEqual(rules.near_tie_margin, 5.0)
        self.assertEqual(rules.blur_score_min, 18.0)
        self.assertEqual(rules.gap_hours_new_trip, 10.0)
        bike_names = {b.name for b in rules.bike_garage}
        for expected in (
            "CBR500R",
            "CB300R",
            "Gixxer SF250",
            "SFV650",
            "Street Triple 675",
            "TVS RR310",
            "Leoncino 250",
        ):
            self.assertIn(expected, bike_names)
        self.assertIn("哭", rules.keywords_in_path)
        self.assertIn("衝突", rules.keywords_in_path)

    def test_android_trash_exclusion_and_mp4_support(self) -> None:
        self.assertTrue(is_android_trash_path("DCIM/.trashed-1700000-IMG_01.jpg"))
        self.assertTrue(is_android_trash_path("Camera/trashed-video.mp4"))
        self.assertTrue(is_android_trash_path(".trash/photo.png"))
        self.assertFalse(is_android_trash_path("Camera/IMG_20261129_100000.jpg"))

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "phone"
            (src / "Camera").mkdir(parents=True)
            (src / ".trash").mkdir(parents=True)
            (src / "Camera" / "IMG_001.JPG").write_bytes(b"jpg")
            (src / "Camera" / "VID_002.mp4").write_bytes(b"mp4")
            (src / "Camera" / ".trashed-12345-IMG.jpg").write_bytes(b"junk")
            (src / ".trash" / "old.png").write_bytes(b"junk2")
            (src / "Camera" / "readme.txt").write_text("ignore", encoding="utf-8")

            manifest = scan_source_folder(src, batch_id="family_01")
            self.assertEqual(manifest.total_files, 2)
            self.assertEqual(manifest.photo_count, 1)
            self.assertEqual(manifest.video_count, 1)
            self.assertEqual(manifest.excluded_trash_count, 2)

    def test_catalog_db_overrides_and_group_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "catalog.db"
            ov_json = Path(tmp) / "review_overrides.json"
            with CatalogDB(db_path) as db:
                db.upsert_items(
                    [
                        MediaItem(
                            relative_path="a/1.jpg",
                            orig_name="1.jpg",
                            partition="life_quarter",
                            suggested_folder="2026_Q4_生活紀錄",
                            suggested_filename="20261129_客廳_1.jpg",
                        ),
                        MediaItem(
                            relative_path="a/2.jpg",
                            orig_name="2.jpg",
                            partition="cull_burst",
                            suggested_folder="淘汰預覽/連拍淘汰/BURST_0001",
                            suggested_filename="2.jpg",
                        ),
                    ]
                )
                db.set_group_rename("2026_Q4_生活紀錄", "2026_Q4_全家出遊")
                db.bulk_set_partition(["a/2.jpg"], "family_issues", note="手動救回")
                db.export_overrides_json(ov_json)

                eff = {r["relative_path"]: r for r in db.get_effective_records()}
                self.assertEqual(eff["a/1.jpg"]["effective_folder"], "2026_Q4_全家出遊")
                self.assertEqual(eff["a/2.jpg"]["effective_partition"], "family_issues")
                self.assertEqual(eff["a/2.jpg"]["override_note"], "手動救回")

                # Regression test: move item with folder_override back and rename/merge folder + sync filename place
                db.bulk_set_partition(["a/2.jpg"], "life_quarter", folder_map={"a/2.jpg": "2026_Q4_生活紀錄"})
                moved = db.rename_effective_folder(
                    "life_quarter",
                    "2026_Q4_生活紀錄",
                    "2026/2026-11-29_新店裕隆城_親子出遊",
                    sync_place_in_filenames="新店裕隆城",
                )
                self.assertEqual(moved, 1)
                eff2 = {r["relative_path"]: r for r in db.get_effective_records()}
                self.assertEqual(eff2["a/2.jpg"]["effective_folder"], "2026/2026-11-29_新店裕隆城_親子出遊")
                self.assertIn("新店裕隆城", eff2["a/2.jpg"]["effective_filename"])

            # Verify snapshot + re-importing overrides works cleanly
            snap_path = Path(tmp) / "snap.db"
            with CatalogDB(db_path) as db:
                db.snapshot_to(snap_path)
            with CatalogDB(snap_path) as db2:
                self.assertEqual(db2.count_items(), 2)
                self.assertEqual(db2.list_group_renames()["2026_Q4_生活紀錄"], "2026_Q4_全家出遊")

    def test_config_and_quota_tracker(self) -> None:
        cfg = LocalConfig(rclone_remote="gdrive", drive_project_root="ColabProjects/PhotoOrganizer")
        self.assertEqual(cfg.remote_incoming("b1"), "gdrive:ColabProjects/PhotoOrganizer/incoming/b1")
        self.assertEqual(cfg.remote_working("b1"), "gdrive:ColabProjects/PhotoOrganizer/working/b1")

        with tempfile.TemporaryDirectory() as tmp:
            tracker = TransferTracker(Path(tmp) / "ledger.json", warn_gb=650.0, soft_cap_gb=700.0)
            snap = tracker.record_transfer("download", int(660 * BYTES_PER_GB))
            self.assertTrue(snap.is_download_warning)
            self.assertFalse(snap.is_download_capped)
            snap2 = tracker.record_transfer("download", int(50 * BYTES_PER_GB))
            self.assertTrue(snap2.is_download_capped)

    def test_mp4_utc_to_taiwan_timezone_and_archive_plan(self) -> None:
        # MP4 creation_time in UTC ('Z') must shift +8h to Taiwan local time
        local_ts = convert_utc_iso_to_local_naive("2024-04-28T06:05:18.000000Z", tz_offset_hours=8.0)
        self.assertEqual(local_ts, "2024-04-28T14:05:18")

        # Archive plan keeps approved partitions, deduplicates collisions, excludes culls/trash
        records = [
            {
                "relative_path": "a/1.jpg",
                "orig_name": "1.jpg",
                "media_type": "photo",
                "effective_partition": "life_quarter",
                "effective_folder": "2024_Q2_生活紀錄",
                "effective_filename": "20240428_公園_1.jpg",
                "taken_at": "2024-04-28T14:00:00",
                "cull_score": 95.0,
            },
            {
                "relative_path": "b/1.jpg",
                "orig_name": "1.jpg",
                "media_type": "photo",
                "effective_partition": "life_quarter",
                "effective_folder": "2024_Q2_生活紀錄",
                "effective_filename": "20240428_公園_1.jpg",  # intentional collision
                "taken_at": "2024-04-28T14:00:01",
                "cull_score": 90.0,
            },
            {
                "relative_path": "a/burst.jpg",
                "orig_name": "burst.jpg",
                "media_type": "photo",
                "effective_partition": "cull_burst",
                "effective_folder": "淘汰預覽/連拍淘汰/BURST_0001",
                "effective_filename": "burst.jpg",
                "taken_at": "2024-04-28T14:00:02",
                "cull_score": 40.0,
            },
        ]
        plan = build_archive_plan(records)
        kept = [p for p in plan if p.should_archive]
        excluded = [p for p in plan if not p.should_archive]
        self.assertEqual(len(kept), 2)
        self.assertEqual(len(excluded), 1)
        self.assertEqual(kept[0].final_relative_path, "2024_Q2_生活紀錄/20240428_公園_1.jpg")
        self.assertEqual(kept[1].final_relative_path, "2024_Q2_生活紀錄/20240428_公園_1_2.jpg")

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "archive_log.csv"
            write_archive_log_csv(
                csv_path,
                [
                    {
                        "batch_id": "b1",
                        "action": "copied_to_final_library",
                        "source_relative_path": kept[0].relative_path,
                        "final_library_path": kept[0].final_relative_path,
                        "partition": kept[0].effective_partition,
                    }
                ],
            )
            content = csv_path.read_text(encoding="utf-8-sig")
            self.assertIn("居家與日常紀錄", content)
            self.assertIn("2024_Q2_生活紀錄/20240428_公園_1.jpg", content)

    def test_v22_vocabulary_family_issue_guardrails_geocoder_and_audio(self) -> None:
        # 1. Null/junk filtering & unified vocabulary
        self.assertEqual(clean_vlm_text("無"), "")
        self.assertEqual(clean_vlm_text("無。"), "")
        self.assertFalse(is_meaningful_place_hint("JW"))
        self.assertFalse(is_meaningful_place_hint("NEW DONUTS!"))
        self.assertTrue(is_meaningful_place_hint("木育森林"))
        self.assertEqual(normalize_memory_phrase("無小孩玩玩具", "小孩"), "小孩玩玩具")
        self.assertEqual(normalize_memory_phrase("JW兒童與大兔子雕像", "小孩"), "小孩與大兔子雕像")
        self.assertEqual(normalize_memory_phrase("睡著的嬰兒", "小孩"), "小孩睡覺")

        # 2. Strict family_issues anti-false-positive guardrail (blocks stroller sleep!)
        ok_sleep, reason_sleep = validate_visual_family_issue(
            True, "嬰兒推車上睡著的嬰兒看起來有點不舒服。", confidence=0.95
        )
        self.assertFalse(ok_sleep)
        self.assertEqual(reason_sleep, "")

        ok_low, _ = validate_visual_family_issue(True, "小孩大哭", confidence=0.70, min_confidence=0.85)
        self.assertFalse(ok_low)

        ok_real, reason_real = validate_visual_family_issue(True, "小孩大哭", confidence=0.92, min_confidence=0.85)
        self.assertTrue(ok_real)
        self.assertEqual(reason_real, "小孩大哭")

        # 3. Photon POI extraction & road rejection
        self.assertTrue(is_road_or_address_only("新店品牌路"))
        self.assertTrue(is_road_or_address_only("寶橋路205巷"))
        photon_sample = {
            "features": [
                {"properties": {"osm_key": "amenity", "osm_value": "restaurant", "name": "TOK盡興食光", "district": "新店區"}},
                {"properties": {"osm_key": "shop", "osm_value": "mall", "name": "Yes!Life裕隆城", "district": "新店區"}},
            ]
        }
        landmark, _dist = _format_photon_response(photon_sample)
        self.assertEqual(landmark, "新店裕隆城")

        # 4. MP4 audio scolding detection
        with tempfile.TemporaryDirectory() as tmp:
            photos_root = Path(tmp)
            (photos_root / "scold.mp4").write_bytes(b"mp4")
            (photos_root / "happy.mp4").write_bytes(b"mp4")
            items = [
                MediaItem(relative_path="scold.mp4", orig_name="scold.mp4", media_type="video"),
                MediaItem(relative_path="happy.mp4", orig_name="happy.mp4", media_type="video"),
            ]

            def fake_whisper(video_path: Path) -> tuple[str, float]:
                if "scold" in video_path.name:
                    return "講幾次了不要吵，給我閉嘴！", -8.5
                return "哇好棒喔我們去溜滑梯", -20.0

            rules = OrganizerRules()
            run_audio_issues_stage(items, photos_root, rules, RuntimeInfo(), transcriber_fn=fake_whisper)
            self.assertTrue(items[0].is_family_issue)
            self.assertIn("audio:語音衝突", items[0].family_issue_reason)
            self.assertIn("閉嘴", items[0].audio_transcript)
            self.assertFalse(items[1].is_family_issue)

    def test_v23_anti_restaurant_hallucination_and_temporal_consistency(self) -> None:
        from colab.stages.preview_planner import _select_group_event_theme
        from colab.stages.vlm_enrichment import apply_temporal_consistency, sanitize_dining_hallucination
        from shared.schemas import MediaItem

        # 1. Wood cabinet / kiosk without real food must NOT become '餐廳'
        h, s, t = sanitize_dining_hallucination(
            place_hint="餐廳",
            subject_tag="小孩在餐廳",
            event_theme="用餐",
            keywords=["小孩在餐廳", "小孩用餐"],
            has_food_or_dining=False,
        )
        self.assertEqual((h, s, t), ("", "", ""))

        # Even if has_food_or_dining is None (older mock), no concrete food word -> strip hallucination
        h2, s2, t2 = sanitize_dining_hallucination(
            place_hint="餐廳",
            subject_tag="小孩坐在馬上",
            event_theme="餐廳聚餐",
            keywords=["小孩坐馬"],
            has_food_or_dining=None,
        )
        self.assertEqual((h2, s2, t2), ("", "小孩坐在馬上", ""))

        # Real dining with actual food evidence MUST be preserved
        h3, s3, t3 = sanitize_dining_hallucination(
            place_hint="餐廳",
            subject_tag="小孩吃飯",
            event_theme="餐廳聚餐",
            keywords=["火鍋", "餐具", "吃飯"],
            has_food_or_dining=True,
        )
        self.assertEqual((h3, s3, t3), ("餐廳", "小孩吃飯", "餐廳聚餐"))

        # 2. Adjacent MP4s (music-box counter 2m22s apart) + burst horse shots + bunny statue pair
        v1 = MediaItem(
            relative_path="v1.mp4",
            orig_name="v1.mp4",
            media_type="video",
            taken_at="2024-04-28T14:05:18",
            event_group_id="EG_1",
            subject_tag="小孩操作展示櫃",
            scene_tag="小孩操作展示櫃",
            indoor_like=True,
            is_kept_media=True,
        )
        v2 = MediaItem(
            relative_path="v2.mp4",
            orig_name="v2.mp4",
            media_type="video",
            taken_at="2024-04-28T14:07:40",
            event_group_id="EG_1",
            subject_tag="",  # Cleared after dining hallucination guard
            scene_tag="",
            indoor_like=True,
            is_kept_media=True,
        )
        p_horse1 = MediaItem(
            relative_path="h1.jpg",
            orig_name="h1.jpg",
            media_type="photo",
            taken_at="2024-04-28T13:54:56",
            event_group_id="EG_1",
            place_hint="室內兒童遊戲區",
            subject_tag="小孩坐在馬上",
            event_theme="兒童活動",
            indoor_like=True,
            is_kept_media=True,
        )
        p_horse2 = MediaItem(
            relative_path="h2.jpg",
            orig_name="h2.jpg",
            media_type="photo",
            taken_at="2024-04-28T13:55:18",
            event_group_id="EG_1",
            place_hint="餐廳",
            subject_tag="小孩坐在馬上",
            event_theme="餐廳聚餐",
            indoor_like=True,
            is_kept_media=True,
        )
        p_bun1 = MediaItem(
            relative_path="b1.jpg",
            orig_name="b1.jpg",
            media_type="photo",
            taken_at="2024-04-28T16:22:44",
            event_group_id="EG_1",
            subject_tag="小孩在拍照",
            indoor_like=True,
            is_kept_media=True,
        )
        p_bun2 = MediaItem(
            relative_path="b2.jpg",
            orig_name="b2.jpg",
            media_type="photo",
            taken_at="2024-04-28T16:22:51",
            event_group_id="EG_1",
            subject_tag="小孩在大型兔子雕像前",
            indoor_like=True,
            is_kept_media=True,
        )

        apply_temporal_consistency([v1, v2, p_horse1, p_horse2, p_bun1, p_bun2], child_term="小孩")
        self.assertEqual(v2.subject_tag, "小孩操作展示櫃")
        self.assertEqual(p_horse2.place_hint, "室內兒童遊戲區")
        self.assertEqual(p_horse2.event_theme, "")
        self.assertEqual(p_bun1.subject_tag, "小孩在大型兔子雕像前")

        # 3. Minority dining theme should not hijack outing folder theme
        themed_members = [
            MediaItem(relative_path=f"a{i}.jpg", orig_name=f"a{i}.jpg", event_theme="兒童活動") for i in range(4)
        ] + [
            MediaItem(relative_path="d1.jpg", orig_name="d1.jpg", event_theme="餐廳聚餐"),
        ]
        self.assertEqual(_select_group_event_theme(themed_members, "小孩"), "親子遊玩")

    def test_v24_spatial_split_home_isolation_photon_poi_and_v2_family_verify(self) -> None:
        from colab.stages.geocoder import CachedReverseGeocoder, _format_photon_response, is_specific_landmark_name
        from colab.stages.preview_planner import _effective_item_place, run_build_preview_plan_stage
        from colab.stages.rules_grouping import run_rules_and_grouping_stage
        from colab.stages.vlm_enrichment import normalize_memory_phrase, validate_verified_family_issue
        from shared.rules_config import GeoPlace, OrganizerRules
        from shared.schemas import MediaItem

        # 1. Compound noun protection: 嬰兒車/兒童車 -> 推車 (never 小孩車!)
        self.assertEqual(normalize_memory_phrase("小孩推嬰兒車", "小孩"), "小孩推推車")
        self.assertEqual(normalize_memory_phrase("小孩坐在兒童車上", "小孩"), "小孩坐在推車上")
        self.assertEqual(normalize_memory_phrase("室內兒童遊戲區", "小孩"), "室內兒童遊戲區")

        # 2. 2-stage family_issues verification rejects calm/statue/smiling false positives
        ok_fp1, _ = validate_verified_family_issue(
            True,
            "小孩大哭",
            "媽媽微笑看著小孩，小孩坐在石牆上正常玩耍",
            issue_confidence=0.95,
            subject_tag="小孩在公園玩耍",
        )
        self.assertFalse(ok_fp1)

        ok_fp2, _ = validate_verified_family_issue(
            True,
            "明顯受傷",
            "小孩站在大型雞雕像前，沒有明顯外傷",
            issue_confidence=0.92,
            subject_tag="小孩在大型雞雕像前",
        )
        self.assertFalse(ok_fp2)

        ok_true, r_true = validate_verified_family_issue(
            True,
            "小孩大哭",
            "近距離清楚看到小孩張嘴大哭流淚，臉上滿是淚水",
            issue_confidence=0.96,
            subject_tag="小孩哭泣",
        )
        self.assertTrue(ok_true)
        self.assertEqual(r_true, "小孩大哭")

        # 3. Photon distance-weighted POI picks 致遠公園 (34m) & 大葉高島屋 (36m) cleanly
        park_geojson = {
            "features": [
                {
                    "geometry": {"coordinates": [121.5150, 25.1116]},
                    "properties": {"osm_key": "leisure", "osm_value": "park", "name": "致遠公園", "district": "北投區"},
                },
                {
                    "geometry": {"coordinates": [121.5156, 25.1114]},
                    "properties": {"osm_key": "amenity", "osm_value": "restaurant", "name": "立新豆漿", "district": "北投區"},
                },
            ]
        }
        lm, _ = _format_photon_response(park_geojson, query_lat=25.111383, query_lon=121.514964)
        self.assertEqual(lm, "北投致遠公園")
        self.assertTrue(is_specific_landmark_name("北投致遠公園"))
        self.assertFalse(is_specific_landmark_name("臺北北投"))

        # 4. _effective_item_place keeps concrete park name intact instead of downgrading to bare '公園'
        park_item = MediaItem(relative_path="p.jpg", orig_name="p.jpg", place_hint="公園")
        self.assertEqual(_effective_item_place(park_item, "北投致遠公園"), "北投致遠公園")
        self.assertEqual(_effective_item_place(park_item, "新店裕隆城"), "公園")

        # 5. Same-day spatial split (>= 420m) & home isolation: Park -> Home -> Takashimaya
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rules = OrganizerRules(
                home_places=[GeoPlace(name="住家_1", lat=25.113956, lon=121.528233, radius_meters=250.0)],
            )
            items = [
                MediaItem(
                    relative_path="park1.jpg",
                    orig_name="park1.jpg",
                    taken_at="2022-11-19T10:33:26",
                    lat=25.111383,
                    lon=121.514964,
                    is_best_in_burst=1,
                    place_hint="公園",
                    subject_tag="小孩盪鞦韆",
                    event_theme="公園玩耍",
                ),
                MediaItem(
                    relative_path="park2.jpg",
                    orig_name="park2.jpg",
                    taken_at="2022-11-19T10:35:00",
                    lat=25.111378,
                    lon=121.515044,
                    is_best_in_burst=1,
                    place_hint="公園",
                    subject_tag="小孩盪鞦韆",
                    event_theme="公園玩耍",
                ),
                MediaItem(
                    relative_path="home.jpg",
                    orig_name="home.jpg",
                    taken_at="2022-11-19T12:33:28",
                    lat=25.113956,
                    lon=121.528233,
                    is_best_in_burst=1,
                    subject_tag="小孩玩玩具",
                ),
                MediaItem(
                    relative_path="mall.jpg",
                    orig_name="mall.jpg",
                    taken_at="2022-11-19T16:52:38",
                    lat=25.111997,
                    lon=121.531931,
                    is_best_in_burst=1,
                    place_hint="兒童遊戲區",
                    subject_tag="小孩在玩具廚房",
                    event_theme="親子遊玩",
                ),
            ]

            def fake_lookup(lat: float, lon: float) -> str:
                if lon < 121.52:
                    return "北投致遠公園"
                return "士林大葉高島屋"

            geo = CachedReverseGeocoder(root / "geo.json", lookup_fn=fake_lookup, min_interval_sec=0.0)
            run_rules_and_grouping_stage(items, root, root, rules, geocoder=geo)
            run_build_preview_plan_stage("b24", items, root, rules)

            self.assertEqual(items[0].suggested_folder, "01_重要活動與旅遊/2022/2022-11-19_北投致遠公園_公園玩耍")
            self.assertIn("北投致遠公園", items[0].suggested_filename)
            self.assertEqual(items[2].suggested_folder, "02_居家與日常紀錄/2022/2022-11_日常紀錄")
            self.assertIn("住家_1", items[2].suggested_filename)
            self.assertEqual(items[3].suggested_folder, "01_重要活動與旅遊/2022/2022-11-19_士林大葉高島屋_親子遊玩")
            self.assertIn("士林大葉高島屋", items[3].suggested_filename)


if __name__ == "__main__":
    unittest.main()
