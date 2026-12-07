"""SQLite-backed catalog store shared by Colab analysis and Local Tkinter Workbench (v3.1).

Design advantages:
- Fast transactional updates on Colab /content/tmp/ SSD with flat RAM footprint.
- Periodic atomic snapshot sync to Google Drive working/<batch_id>/catalog.db.
- Seamless automatic column migration for older v1/v2 catalog.db files.
- Separate `review_overrides` and `group_renames` tables so user edits are NEVER
  clobbered if Colab resumes or re-runs a stage.
"""

from __future__ import annotations

from dataclasses import fields
import json
from pathlib import Path
import shutil
import sqlite3
from typing import Any

from shared.schemas import (
    FaceClusterInfo,
    MediaItem,
    ReviewOverride,
    VehicleClusterInfo,
    read_json,
    utc_now_iso,
    write_json_atomic,
)

_MEDIA_FIELDS = [f.name for f in fields(MediaItem)]
_BOOL_FIELDS = {
    "is_favorited",
    "is_exact_dup",
    "is_global_dup",
    "is_near_dup",
    "indoor_like",
    "is_bad_quality",
    "is_live_companion",
    "is_screenshot",
    "is_temp_junk",
    "yolo_has_vehicle",
    "is_home",
    "is_other_home",
    "is_custom_place",
    "vehicle_tier3_candidate",
    "is_family_issue",
    "is_kept_media",
    "s1_done",
    "s2_done",
    "s3_done",
    "s3b_face_done",
}


class CatalogDB:
    """SQLite database wrapper for one batch's media catalog, clusters, and review overrides."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> CatalogDB:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS media_items (
                relative_path TEXT PRIMARY KEY,
                orig_name TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'photo',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                mtime_iso TEXT NOT NULL DEFAULT '',
                source_branch TEXT NOT NULL DEFAULT 'local',
                taken_at TEXT NOT NULL DEFAULT '',
                time_source TEXT NOT NULL DEFAULT '',
                camera_model TEXT NOT NULL DEFAULT '',
                lat REAL,
                lon REAL,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                duration_sec REAL NOT NULL DEFAULT 0.0,
                is_favorited INTEGER NOT NULL DEFAULT 0,
                takeout_people_json TEXT NOT NULL DEFAULT '[]',
                grid_thumb_rel TEXT NOT NULL DEFAULT '',
                compare_thumb_rel TEXT NOT NULL DEFAULT '',
                contact_sheet_rel TEXT NOT NULL DEFAULT '',
                sha256 TEXT NOT NULL DEFAULT '',
                phash TEXT NOT NULL DEFAULT '',
                is_exact_dup INTEGER NOT NULL DEFAULT 0,
                is_global_dup INTEGER NOT NULL DEFAULT 0,
                is_near_dup INTEGER NOT NULL DEFAULT 0,
                dup_of_path TEXT NOT NULL DEFAULT '',
                dhash TEXT NOT NULL DEFAULT '',
                cull_score REAL NOT NULL DEFAULT 0.0,
                indoor_like INTEGER NOT NULL DEFAULT 0,
                burst_group_id TEXT NOT NULL DEFAULT '',
                is_best_in_burst INTEGER NOT NULL DEFAULT 1,
                best_ref_src TEXT NOT NULL DEFAULT '',
                best_ref_score REAL NOT NULL DEFAULT 0.0,
                is_bad_quality INTEGER NOT NULL DEFAULT 0,
                is_live_companion INTEGER NOT NULL DEFAULT 0,
                live_pair_path TEXT NOT NULL DEFAULT '',
                is_screenshot INTEGER NOT NULL DEFAULT 0,
                screenshot_category TEXT NOT NULL DEFAULT '',
                is_temp_junk INTEGER NOT NULL DEFAULT 0,
                yolo_has_vehicle INTEGER NOT NULL DEFAULT 0,
                yolo_vehicle_label TEXT NOT NULL DEFAULT '',
                yolo_vehicle_conf REAL NOT NULL DEFAULT 0.0,
                yolo_vehicle_area_ratio REAL NOT NULL DEFAULT 0.0,
                vehicle_signature_json TEXT NOT NULL DEFAULT '[]',
                face_count INTEGER NOT NULL DEFAULT 0,
                face_quality_bonus REAL NOT NULL DEFAULT 0.0,
                face_cluster_ids_json TEXT NOT NULL DEFAULT '[]',
                person_names_json TEXT NOT NULL DEFAULT '[]',
                is_home INTEGER NOT NULL DEFAULT 0,
                is_other_home INTEGER NOT NULL DEFAULT 0,
                is_custom_place INTEGER NOT NULL DEFAULT 0,
                place_name TEXT NOT NULL DEFAULT '',
                geo_place_name TEXT NOT NULL DEFAULT '',
                vehicle_name TEXT NOT NULL DEFAULT '',
                vehicle_tier INTEGER NOT NULL DEFAULT 0,
                vehicle_cluster_id TEXT NOT NULL DEFAULT '',
                vehicle_tier3_candidate INTEGER NOT NULL DEFAULT 0,
                is_family_issue INTEGER NOT NULL DEFAULT 0,
                family_issue_reason TEXT NOT NULL DEFAULT '',
                audio_transcript TEXT NOT NULL DEFAULT '',
                audio_peak_db REAL NOT NULL DEFAULT 0.0,
                is_kept_media INTEGER NOT NULL DEFAULT 1,
                event_group_id TEXT NOT NULL DEFAULT '',
                scene_tag TEXT NOT NULL DEFAULT '',
                place_hint TEXT NOT NULL DEFAULT '',
                subject_tag TEXT NOT NULL DEFAULT '',
                event_theme TEXT NOT NULL DEFAULT '',
                keywords_json TEXT NOT NULL DEFAULT '[]',
                vlm_confidence REAL NOT NULL DEFAULT 0.0,
                vlm_status TEXT NOT NULL DEFAULT 'pending',
                partition TEXT NOT NULL DEFAULT '',
                suggested_folder TEXT NOT NULL DEFAULT '',
                suggested_filename TEXT NOT NULL DEFAULT '',
                s1_done INTEGER NOT NULL DEFAULT 0,
                s2_done INTEGER NOT NULL DEFAULT 0,
                s3_done INTEGER NOT NULL DEFAULT 0,
                s3b_face_done INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS review_overrides (
                relative_path TEXT PRIMARY KEY,
                partition_override TEXT NOT NULL DEFAULT '',
                folder_override TEXT NOT NULL DEFAULT '',
                filename_override TEXT NOT NULL DEFAULT '',
                vehicle_override TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS group_renames (
                original_folder TEXT PRIMARY KEY,
                new_folder TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_media_partition ON media_items(partition)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_media_folder ON media_items(suggested_folder)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_media_taken ON media_items(taken_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_media_sha256 ON media_items(sha256)")
        self._migrate_columns(cur)
        self.conn.commit()

    @staticmethod
    def _migrate_columns(cur: sqlite3.Cursor) -> None:
        """Auto-add newer v2.x and v3.1 columns when opening an older catalog.db seamlessly."""
        existing_cols = {row[1] for row in cur.execute("PRAGMA table_info(media_items)").fetchall()}
        migrations = (
            ("source_branch", "TEXT NOT NULL DEFAULT 'local'"),
            ("is_favorited", "INTEGER NOT NULL DEFAULT 0"),
            ("takeout_people_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("phash", "TEXT NOT NULL DEFAULT ''"),
            ("is_global_dup", "INTEGER NOT NULL DEFAULT 0"),
            ("is_near_dup", "INTEGER NOT NULL DEFAULT 0"),
            ("is_live_companion", "INTEGER NOT NULL DEFAULT 0"),
            ("live_pair_path", "TEXT NOT NULL DEFAULT ''"),
            ("is_screenshot", "INTEGER NOT NULL DEFAULT 0"),
            ("screenshot_category", "TEXT NOT NULL DEFAULT ''"),
            ("is_temp_junk", "INTEGER NOT NULL DEFAULT 0"),
            ("vehicle_signature_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("face_count", "INTEGER NOT NULL DEFAULT 0"),
            ("face_quality_bonus", "REAL NOT NULL DEFAULT 0.0"),
            ("face_cluster_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("person_names_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("geo_place_name", "TEXT NOT NULL DEFAULT ''"),
            ("place_hint", "TEXT NOT NULL DEFAULT ''"),
            ("subject_tag", "TEXT NOT NULL DEFAULT ''"),
            ("event_theme", "TEXT NOT NULL DEFAULT ''"),
            ("keywords_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("audio_transcript", "TEXT NOT NULL DEFAULT ''"),
            ("audio_peak_db", "REAL NOT NULL DEFAULT 0.0"),
            ("s3b_face_done", "INTEGER NOT NULL DEFAULT 0"),
        )
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                cur.execute(f"ALTER TABLE media_items ADD COLUMN {col_name} {col_def}")

    # ------------------------------------------------------------------
    # Meta, Stage Checkpointing & Discovered Clusters
    # ------------------------------------------------------------------
    def set_meta(self, key: str, value: Any) -> None:
        raw = json.dumps(value, ensure_ascii=False)
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, raw),
        )
        self.conn.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        return json.loads(row["value"])

    def get_completed_stages(self) -> list[str]:
        return list(self.get_meta("completed_stages", []))

    def mark_stage_completed(self, stage: str) -> None:
        stages = self.get_completed_stages()
        if stage not in stages:
            stages.append(stage)
            self.set_meta("completed_stages", stages)

    def save_face_clusters(self, clusters: list[FaceClusterInfo]) -> None:
        self.set_meta("face_clusters", [c.to_dict() for c in clusters])

    def load_face_clusters(self) -> list[FaceClusterInfo]:
        raw = self.get_meta("face_clusters", [])
        return [FaceClusterInfo.from_dict(x) for x in raw if isinstance(x, dict)]

    def save_vehicle_clusters(self, clusters: list[VehicleClusterInfo]) -> None:
        self.set_meta("vehicle_clusters", [c.to_dict() for c in clusters])

    def load_vehicle_clusters(self) -> list[VehicleClusterInfo]:
        raw = self.get_meta("vehicle_clusters", [])
        return [VehicleClusterInfo.from_dict(x) for x in raw if isinstance(x, dict)]

    # ------------------------------------------------------------------
    # Media Item CRUD
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> MediaItem:
        kwargs: dict[str, Any] = {}
        row_keys = set(row.keys())
        for name in _MEDIA_FIELDS:
            if name not in row_keys:
                continue
            val = row[name]
            if name in _BOOL_FIELDS:
                kwargs[name] = bool(val)
            else:
                kwargs[name] = val
        return MediaItem(**kwargs)

    @staticmethod
    def _item_to_tuple(item: MediaItem) -> tuple[Any, ...]:
        vals: list[Any] = []
        for name in _MEDIA_FIELDS:
            val = getattr(item, name)
            if name in _BOOL_FIELDS:
                vals.append(1 if val else 0)
            else:
                vals.append(val)
        return tuple(vals)

    def upsert_items(self, items: list[MediaItem]) -> None:
        if not items:
            return
        cols = ", ".join(_MEDIA_FIELDS)
        placeholders = ", ".join("?" for _ in _MEDIA_FIELDS)
        updates = ", ".join(f"{c}=excluded.{c}" for c in _MEDIA_FIELDS if c != "relative_path")
        sql = (
            f"INSERT INTO media_items ({cols}) VALUES ({placeholders}) "
            f"ON CONFLICT(relative_path) DO UPDATE SET {updates}"
        )
        self.conn.executemany(sql, [self._item_to_tuple(it) for it in items])
        self.conn.commit()

    def list_all_items(self) -> list[MediaItem]:
        rows = self.conn.execute("SELECT * FROM media_items ORDER BY relative_path").fetchall()
        return [self._row_to_item(r) for r in rows]

    def get_item(self, relative_path: str) -> MediaItem | None:
        row = self.conn.execute(
            "SELECT * FROM media_items WHERE relative_path = ?", (relative_path,)
        ).fetchone()
        return self._row_to_item(row) if row else None

    def count_items(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS cnt FROM media_items").fetchone()
        return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # Review Overrides & Group Renames (Local UI edits)
    # ------------------------------------------------------------------
    def set_override(self, override: ReviewOverride) -> None:
        override.updated_at = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO review_overrides(
                relative_path, partition_override, folder_override,
                filename_override, vehicle_override, note, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(relative_path) DO UPDATE SET
                partition_override=excluded.partition_override,
                folder_override=excluded.folder_override,
                filename_override=excluded.filename_override,
                vehicle_override=excluded.vehicle_override,
                note=excluded.note,
                updated_at=excluded.updated_at
            """,
            (
                override.relative_path,
                override.partition_override,
                override.folder_override,
                override.filename_override,
                override.vehicle_override,
                override.note,
                override.updated_at,
            ),
        )
        self.conn.commit()

    def bulk_set_partition(
        self,
        relative_paths: list[str],
        new_partition: str,
        note: str = "",
        folder_map: dict[str, str] | None = None,
    ) -> None:
        now = utc_now_iso()
        folder_map = folder_map or {}
        for rel in relative_paths:
            existing = self.get_override(rel)
            ov = existing or ReviewOverride(relative_path=rel)
            ov.partition_override = new_partition
            if rel in folder_map and folder_map[rel]:
                ov.folder_override = folder_map[rel]
            if note:
                ov.note = note
            ov.updated_at = now
            self.set_override(ov)

    def get_override(self, relative_path: str) -> ReviewOverride | None:
        row = self.conn.execute(
            "SELECT * FROM review_overrides WHERE relative_path = ?", (relative_path,)
        ).fetchone()
        if not row:
            return None
        return ReviewOverride(**dict(row))

    def list_overrides(self) -> dict[str, ReviewOverride]:
        rows = self.conn.execute("SELECT * FROM review_overrides").fetchall()
        return {r["relative_path"]: ReviewOverride(**dict(r)) for r in rows}

    def set_group_rename(self, original_folder: str, new_folder: str) -> None:
        self.conn.execute(
            """
            INSERT INTO group_renames(original_folder, new_folder, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(original_folder) DO UPDATE SET
                new_folder=excluded.new_folder,
                updated_at=excluded.updated_at
            """,
            (original_folder, new_folder, utc_now_iso()),
        )
        self.conn.commit()

    def rename_effective_folder(
        self,
        partition: str,
        current_folder: str,
        new_folder: str,
        sync_place_in_filenames: str = "",
    ) -> int:
        new_folder = new_folder.strip()
        place_tag = sync_place_in_filenames.strip()
        if not new_folder:
            return 0
        if new_folder == current_folder and not place_tag:
            return 0
        now = utc_now_iso()
        records = self.get_effective_records()
        affected_items = [
            r
            for r in records
            if r["effective_partition"] == partition and r["effective_folder"] == current_folder
        ]
        if not affected_items:
            return 0

        for idx, rec in enumerate(affected_items, start=1):
            rel = rec["relative_path"]
            ov = self.get_override(rel)
            if new_folder != current_folder:
                if ov and (ov.folder_override or ov.partition_override):
                    ov.folder_override = new_folder
                    ov.updated_at = now
                    self.set_override(ov)
                else:
                    orig = rec["suggested_folder"]
                    if orig:
                        self.set_group_rename(orig, new_folder)
                    else:
                        ov = ov or ReviewOverride(relative_path=rel)
                        ov.folder_override = new_folder
                        ov.updated_at = now
                        self.set_override(ov)

            if place_tag:
                ov = self.get_override(rel) or ReviewOverride(relative_path=rel)
                ov.filename_override = self._rewrite_scheme_a_filename(rec, place_tag, idx)
                ov.updated_at = now
                self.set_override(ov)
        return len(affected_items)

    @staticmethod
    def _rewrite_scheme_a_filename(rec: dict[str, Any], place_tag: str, seq: int) -> str:
        import re

        def _clean(s: str) -> str:
            c = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", s.strip())
            c = re.sub(r"\s+", "_", c).strip("._ ")
            return c[:40]

        ext = Path(rec.get("orig_name") or rec.get("effective_filename") or "photo.jpg").suffix.lower() or ".jpg"
        ts = str(rec.get("taken_at") or "")
        if len(ts) >= 19:
            ymd = ts[:10].replace("-", "")
            hms = ts[11:19].replace(":", "")
        elif len(ts) >= 10:
            ymd = ts[:10].replace("-", "")
            hms = "000000"
        else:
            ymd, hms = "undated", "000000"

        subject = _clean(
            rec.get("subject_tag")
            or rec.get("place_hint")
            or rec.get("scene_tag")
            or "紀錄"
        )
        safe_place = _clean(place_tag) or "地點"
        if subject == safe_place:
            return f"{ymd}_{hms}_{safe_place}_{seq:02d}{ext}"
        return f"{ymd}_{hms}_{safe_place}_{subject}_{seq:02d}{ext}"

    def list_group_renames(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT original_folder, new_folder FROM group_renames").fetchall()
        return {r["original_folder"]: r["new_folder"] for r in rows}

    def get_effective_records(self) -> list[dict[str, Any]]:
        """Return all media items merged with group_renames and per-item review_overrides."""
        items = self.list_all_items()
        overrides = self.list_overrides()
        renames = self.list_group_renames()
        merged: list[dict[str, Any]] = []
        for it in items:
            d = it.to_dict()
            ov = overrides.get(it.relative_path)
            eff_partition = ov.partition_override if (ov and ov.partition_override) else it.partition
            base_folder = renames.get(it.suggested_folder, it.suggested_folder)
            eff_folder = ov.folder_override if (ov and ov.folder_override) else base_folder
            eff_filename = ov.filename_override if (ov and ov.filename_override) else it.suggested_filename
            eff_vehicle = ov.vehicle_override if (ov and ov.vehicle_override) else it.vehicle_name
            try:
                person_names = json.loads(it.person_names_json) if it.person_names_json else []
            except Exception:
                person_names = []
            d["person_names"] = [str(p) for p in person_names if p]
            d["effective_partition"] = eff_partition
            d["effective_folder"] = eff_folder
            d["effective_filename"] = eff_filename
            d["effective_vehicle"] = eff_vehicle
            d["override_note"] = ov.note if ov else ""
            d["has_override"] = bool(ov or it.suggested_folder in renames)
            merged.append(d)
        return merged

    def export_overrides_json(self, path: Path) -> None:
        payload = {
            "exported_at": utc_now_iso(),
            "group_renames": self.list_group_renames(),
            "item_overrides": {k: v.to_dict() for k, v in self.list_overrides().items()},
        }
        write_json_atomic(path, payload)

    def import_overrides_json(self, path: Path) -> None:
        if not path.exists():
            return
        payload = read_json(path)
        for orig, renamed in payload.get("group_renames", {}).items():
            self.set_group_rename(str(orig), str(renamed))
        for item_data in payload.get("item_overrides", {}).values():
            self.set_override(ReviewOverride.from_dict(item_data))

    def snapshot_to(self, dest_path: Path) -> None:
        """Atomically flush WAL and copy a clean single-file SQLite snapshot to Google Drive."""
        self.conn.commit()
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.OperationalError:
            pass
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest_path.with_suffix(".db.tmp")
        backup_conn = sqlite3.connect(str(tmp_dest))
        try:
            self.conn.backup(backup_conn)
        finally:
            backup_conn.close()
        if dest_path.exists():
            dest_path.unlink()
        shutil.move(str(tmp_dest), str(dest_path))
