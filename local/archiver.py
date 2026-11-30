"""Archive planner and CSV audit logger for v2 cloud-side safe copy into final_library/."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shared.constants import ARCHIVE_KEEP_PARTITIONS, PARTITION_LABELS_ZH


@dataclass
class ArchivePlanItem:
    """One media file's resolved cloud archive action."""

    relative_path: str
    media_type: str
    effective_partition: str
    effective_folder: str
    effective_filename: str
    final_relative_path: str  # empty when excluded
    should_archive: bool
    taken_at: str
    cull_score: float
    effective_vehicle: str
    place_name: str
    place_hint: str
    subject_tag: str
    keywords_json: str
    family_issue_reason: str
    override_note: str


def build_archive_plan(effective_records: list[dict[str, Any]]) -> list[ArchivePlanItem]:
    """Resolve final collision-free destination paths for kept records; leave culls/trash excluded."""
    used_targets: set[str] = set()
    plan: list[ArchivePlanItem] = []

    for rec in sorted(effective_records, key=lambda r: (r.get("taken_at") or "9999", r["relative_path"])):
        part = str(rec.get("effective_partition") or "")
        should_copy = part in ARCHIVE_KEEP_PARTITIONS
        folder = str(rec.get("effective_folder") or "").strip("/")
        filename = str(rec.get("effective_filename") or rec.get("orig_name") or "media.jpg").strip("/")
        final_rel = ""

        if should_copy:
            candidate = f"{folder}/{filename}" if folder else filename
            if candidate in used_targets:
                stem = Path(filename).stem
                ext = Path(filename).suffix
                c = 2
                while (f"{folder}/{stem}_{c}{ext}" if folder else f"{stem}_{c}{ext}") in used_targets:
                    c += 1
                filename = f"{stem}_{c}{ext}"
                candidate = f"{folder}/{filename}" if folder else filename
            used_targets.add(candidate)
            final_rel = candidate

        plan.append(
            ArchivePlanItem(
                relative_path=str(rec["relative_path"]),
                media_type=str(rec.get("media_type", "photo")),
                effective_partition=part,
                effective_folder=folder,
                effective_filename=filename,
                final_relative_path=final_rel,
                should_archive=should_copy,
                taken_at=str(rec.get("taken_at", "")),
                cull_score=float(rec.get("cull_score", 0.0)),
                effective_vehicle=str(rec.get("effective_vehicle", "")),
                place_name=str(rec.get("place_name", "")),
                place_hint=str(rec.get("place_hint", "")),
                subject_tag=str(rec.get("subject_tag") or rec.get("scene_tag") or ""),
                keywords_json=str(rec.get("keywords_json", "[]")),
                family_issue_reason=str(rec.get("family_issue_reason", "")),
                override_note=str(rec.get("override_note", "")),
            )
        )
    return plan


def write_archive_log_csv(dest_path: Path, rows: list[dict[str, Any]]) -> None:
    """Write UTF-8 with BOM CSV so Windows Excel opens Traditional Chinese columns cleanly."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "batch_id",
        "action",
        "source_relative_path",
        "final_library_path",
        "partition",
        "partition_zh",
        "media_type",
        "taken_at",
        "cull_score",
        "vehicle",
        "place",
        "place_hint",
        "subject_tag",
        "keywords",
        "family_issue_reason",
        "override_note",
        "error",
    ]
    tmp_path = dest_path.with_suffix(".csv.tmp")
    with tmp_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            part = str(row.get("partition", ""))
            writer.writerow(
                {
                    "batch_id": row.get("batch_id", ""),
                    "action": row.get("action", ""),
                    "source_relative_path": row.get("source_relative_path", ""),
                    "final_library_path": row.get("final_library_path", ""),
                    "partition": part,
                    "partition_zh": PARTITION_LABELS_ZH.get(part, part),
                    "media_type": row.get("media_type", ""),
                    "taken_at": row.get("taken_at", ""),
                    "cull_score": row.get("cull_score", ""),
                    "vehicle": row.get("vehicle", ""),
                    "place": row.get("place", ""),
                    "place_hint": row.get("place_hint", ""),
                    "subject_tag": row.get("subject_tag", ""),
                    "keywords": row.get("keywords", ""),
                    "family_issue_reason": row.get("family_issue_reason", ""),
                    "override_note": row.get("override_note", ""),
                    "error": row.get("error", ""),
                }
            )
    tmp_path.replace(dest_path)
