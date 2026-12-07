"""Cross-batch & cross-source persistent deduplication registry (global_seen.db).

Prevents identical or re-compressed duplicate photos/videos from ever being
copied/downloaded twice across Local Folders (Branch A) and Google Photos Takeout (Branch B).
"""

from __future__ import annotations

from pathlib import Path
import shutil
import sqlite3
from typing import Any

from shared.schemas import MediaItem, utc_now_iso


def _hamming_hex(h1: str, h2: str) -> int:
    if not h1 or not h2 or len(h1) != len(h2):
        return 999
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return 999


class GlobalDedupeDB:
    """SQLite fingerprint ledger persisted at Drive `models/global_seen.db`."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> GlobalDedupeDB:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_media (
                sha256 TEXT PRIMARY KEY,
                phash TEXT NOT NULL DEFAULT '',
                dhash TEXT NOT NULL DEFAULT '',
                media_type TEXT NOT NULL DEFAULT 'photo',
                taken_at TEXT NOT NULL DEFAULT '',
                taken_day TEXT NOT NULL DEFAULT '',
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                duration_sec REAL NOT NULL DEFAULT 0.0,
                batch_id TEXT NOT NULL DEFAULT '',
                final_relative_path TEXT NOT NULL DEFAULT '',
                registered_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_seen_day ON seen_media(taken_day)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_seen_batch ON seen_media(batch_id)")
        self.conn.commit()

    def check_exact_sha256(self, sha256: str, exclude_batch_id: str = "") -> dict[str, Any] | None:
        """Return prior archived record if this exact SHA-256 already exists from another batch."""
        if not sha256:
            return None
        if exclude_batch_id:
            row = self.conn.execute(
                "SELECT * FROM seen_media WHERE sha256 = ? AND batch_id != ?",
                (sha256, exclude_batch_id),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM seen_media WHERE sha256 = ?",
                (sha256,),
            ).fetchone()
        return dict(row) if row else None

    def check_near_duplicate(
        self,
        item: MediaItem,
        max_phash_diff: int = 6,
        exclude_batch_id: str = "",
    ) -> dict[str, Any] | None:
        """Check if a re-compressed/resized version of this same moment was already archived."""
        taken_day = (item.taken_at or "")[:10]
        if not taken_day:
            return None
        rows = self.conn.execute(
            "SELECT * FROM seen_media WHERE taken_day = ? AND media_type = ?",
            (taken_day, item.media_type),
        ).fetchall()
        for row in rows:
            if exclude_batch_id and row["batch_id"] == exclude_batch_id:
                continue
            # Require timestamps within 2 seconds (or exact same second)
            t1 = (item.taken_at or "")[:19]
            t2 = str(row["taken_at"] or "")[:19]
            if t1 and t2 and t1[:16] != t2[:16]:
                continue
            if item.media_type == "video":
                dur_diff = abs(float(item.duration_sec or 0.0) - float(row["duration_sec"] or 0.0))
                if dur_diff > 0.35:
                    continue
            if item.phash and row["phash"]:
                if _hamming_hex(item.phash, str(row["phash"])) <= max_phash_diff:
                    return dict(row)
            elif item.dhash and row["dhash"]:
                if _hamming_hex(item.dhash, str(row["dhash"])) <= 4:
                    return dict(row)
        return None

    def register_items(
        self,
        batch_id: str,
        items_with_dest: list[tuple[MediaItem, str]],
    ) -> int:
        """Persist unique kept items and their final_relative_path into global_seen.db."""
        now = utc_now_iso()
        payload = []
        for it, final_rel in items_with_dest:
            if not it.sha256 or it.is_exact_dup:
                continue
            payload.append(
                (
                    it.sha256,
                    it.phash,
                    it.dhash,
                    it.media_type,
                    it.taken_at,
                    (it.taken_at or "")[:10],
                    it.width,
                    it.height,
                    it.size_bytes,
                    it.duration_sec,
                    batch_id,
                    final_rel,
                    now,
                )
            )
        if not payload:
            return 0
        self.conn.executemany(
            """
            INSERT INTO seen_media(
                sha256, phash, dhash, media_type, taken_at, taken_day,
                width, height, size_bytes, duration_sec, batch_id, final_relative_path, registered_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                phash=excluded.phash,
                final_relative_path=CASE
                    WHEN excluded.final_relative_path != '' THEN excluded.final_relative_path
                    ELSE seen_media.final_relative_path
                END,
                registered_at=excluded.registered_at
            """,
            payload,
        )
        self.conn.commit()
        return len(payload)

    def count_seen(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS cnt FROM seen_media").fetchone()
        return int(row["cnt"]) if row else 0

    def get_all_sha256_map(self) -> dict[str, str]:
        """Return {sha256: final_relative_path} across all registered batches."""
        rows = self.conn.execute("SELECT sha256, final_relative_path FROM seen_media").fetchall()
        return {str(r["sha256"]): str(r["final_relative_path"]) for r in rows}

    def snapshot_to(self, dest_path: Path) -> None:
        self.conn.commit()
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.OperationalError:
            pass
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest_path.with_suffix(".db.tmp")
        bconn = sqlite3.connect(str(tmp_dest))
        try:
            self.conn.backup(bconn)
        finally:
            bconn.close()
        if dest_path.exists():
            dest_path.unlink()
        shutil.move(str(tmp_dest), str(dest_path))
