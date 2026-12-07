"""Archive planner and CSV audit logger for v3.1 Cloud & Local Library Organization.

Guarantees:
- 100% exact duplicates (`exact_duplicate`) are NEVER archived or downloaded back to local.
- Primary kept partitions (`01_~05_`) are always archived collision-free.
- Trash bin partitions (`99_待清理回收桶/01~06`) are included when `include_trash_bin=True` so the
  user receives a self-contained local library with an easy-to-empty recycle bin, while legacy
  `include_trash_bin=False` keeps culls excluded in `incoming/`.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from shared.constants import (
    NEVER_DOWNLOAD_PARTITIONS,
    PARTITION_LABELS_ZH,
    PRIMARY_KEEP_PARTITIONS,
    TRASH_BIN_PARTITIONS,
    TRASH_SUBFOLDERS,
)


@dataclass
class ArchivePlanItem:
    """One media file's resolved archive action."""

    relative_path: str
    media_type: str
    effective_partition: str
    effective_folder: str
    effective_filename: str
    final_relative_path: str  # empty when excluded (e.g. 100% exact duplicate)
    should_archive: bool
    sha256: str
    dup_of_path: str
    taken_at: str
    cull_score: float
    effective_vehicle: str
    person_names: list[str]
    place_name: str
    place_hint: str
    subject_tag: str
    keywords_json: str
    family_issue_reason: str
    override_note: str


def build_archive_plan(
    effective_records: list[dict[str, Any]],
    include_trash_bin: bool = False,
) -> list[ArchivePlanItem]:
    """Resolve final collision-free destination paths; NEVER archive 100% exact duplicates."""
    used_targets: set[str] = set()
    plan: list[ArchivePlanItem] = []

    for rec in sorted(effective_records, key=lambda r: (r.get("taken_at") or "9999", r["relative_path"])):
        part = str(rec.get("effective_partition") or "")
        folder = str(rec.get("effective_folder") or "").strip("/")
        filename = str(rec.get("effective_filename") or rec.get("orig_name") or "media.jpg").strip("/")

        if part in NEVER_DOWNLOAD_PARTITIONS or bool(rec.get("is_exact_dup", False)):
            should_copy = False
        elif part in PRIMARY_KEEP_PARTITIONS:
            should_copy = True
        elif include_trash_bin and part in TRASH_BIN_PARTITIONS:
            should_copy = True
            if not folder or folder.startswith("淘汰預覽"):
                folder = TRASH_SUBFOLDERS.get(part, "99_待清理回收桶/06_人工待刪隔離")
        else:
            should_copy = False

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

        raw_persons = rec.get("person_names")
        if isinstance(raw_persons, list):
            persons = [str(p) for p in raw_persons if p]
        else:
            try:
                persons = [str(p) for p in json.loads(str(rec.get("person_names_json") or "[]")) if p]
            except Exception:
                persons = []

        plan.append(
            ArchivePlanItem(
                relative_path=str(rec["relative_path"]),
                media_type=str(rec.get("media_type", "photo")),
                effective_partition=part,
                effective_folder=folder,
                effective_filename=filename,
                final_relative_path=final_rel,
                should_archive=should_copy,
                sha256=str(rec.get("sha256", "")),
                dup_of_path=str(rec.get("dup_of_path", "")),
                taken_at=str(rec.get("taken_at", "")),
                cull_score=float(rec.get("cull_score", 0.0)),
                effective_vehicle=str(rec.get("effective_vehicle", "")),
                person_names=persons,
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
        "persons",
        "vehicle",
        "place",
        "place_hint",
        "subject_tag",
        "keywords",
        "family_issue_reason",
        "sha256",
        "dup_of_path",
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
                    "persons": row.get("persons", ""),
                    "vehicle": row.get("vehicle", ""),
                    "place": row.get("place", ""),
                    "place_hint": row.get("place_hint", ""),
                    "subject_tag": row.get("subject_tag", ""),
                    "keywords": row.get("keywords", ""),
                    "family_issue_reason": row.get("family_issue_reason", ""),
                    "sha256": row.get("sha256", ""),
                    "dup_of_path": row.get("dup_of_path", ""),
                    "override_note": row.get("override_note", ""),
                    "error": row.get("error", ""),
                }
            )
    tmp_path.replace(dest_path)
