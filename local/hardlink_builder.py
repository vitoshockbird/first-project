"""Windows NTFS Hardlink builder & Retroactive Roster Sync for `00_人物成長集錦/<家庭成員>/` (v3.2).

Solves the 'First-Batch Naming Order' problem completely:
- Even if a batch finished cloud auto-archiving (or was already downloaded to local disk!) BEFORE
  the user named discovered faces (e.g. `FACE_003 -> 菲`, `FACE_004 -> 騰`, `FACE_011 -> Vito`),
  `rebuild_people_highlight_hardlinks()` automatically cross-references `.state/review_cache/*/catalog.db`,
  retroactively updates `persons` and person-aware filenames in `final_library/` + `_archive_logs/*.csv`,
  and builds `00_人物成長集錦/<成員>/<YYYY>_集錦/` hardlinks with 0 MB extra disk space!
"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import re
import shutil

from colab.stages.face_clustering import resolve_item_person_names
from colab.stages.preview_planner import reapply_roster_and_rebuild_plan
from shared.catalog_db import CatalogDB
from shared.constants import FILE_CATALOG_DB, FOLDER_PEOPLE_HIGHLIGHTS, FOLDER_TRASH
from shared.rules_config import OrganizerRules


def _clean_member_dir(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip())
    return cleaned.strip("._ ") or "家人"


def _sync_cached_catalogs_to_archive_logs(
    lib_root: Path,
    review_cache_root: Path | None,
    rules: OrganizerRules | None,
) -> None:
    """Retroactively resolve newly named face clusters into cached `catalog.db`, local filenames, and CSV logs."""
    if rules is None or not rules.people_roster or review_cache_root is None or not review_cache_root.exists():
        return

    logs_dir = lib_root / "_archive_logs"
    if not logs_dir.exists():
        return

    for batch_cache_dir in sorted(review_cache_root.iterdir()):
        db_path = batch_cache_dir / FILE_CATALOG_DB
        if not db_path.exists():
            continue
        batch_id = batch_cache_dir.name

        # 1. Re-apply roster names to cached catalog.db so suggested_filename & person_names_json are fresh
        rel_to_persons: dict[str, list[str]] = {}
        rel_to_new_fname: dict[str, str] = {}
        with CatalogDB(db_path) as db:
            items = db.list_all_items()
            if not items:
                continue
            reapply_roster_and_rebuild_plan(items, batch_cache_dir, rules, batch_id=batch_id)
            db.upsert_items(items)
            for it in items:
                try:
                    cids = [str(x) for x in json.loads(it.face_cluster_ids_json or "[]") if x]
                except Exception:
                    cids = []
                try:
                    tp = [str(x) for x in json.loads(it.takeout_people_json or "[]") if x]
                except Exception:
                    tp = []
                pnames = resolve_item_person_names(cids, tp, rules.people_roster)
                if pnames:
                    rel_to_persons[it.relative_path] = pnames
                if it.suggested_filename:
                    rel_to_new_fname[it.relative_path] = it.suggested_filename

        csv_file = logs_dir / f"{batch_id}_archive_log.csv"
        if not csv_file.exists():
            continue

        # 2. Update local CSV rows & rename already-downloaded local files in-place if person tag changed filename!
        try:
            with csv_file.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                fieldnames = list(reader.fieldnames or [])
                rows = list(reader)
        except Exception:
            continue

        if "persons" not in fieldnames:
            fieldnames.insert(9, "persons")

        changed = False
        for row in rows:
            src_rel = str(row.get("source_relative_path") or "").strip()
            if not src_rel:
                continue
            resolved_p = rel_to_persons.get(src_rel, [])
            new_p_str = ";".join(resolved_p)
            if new_p_str and row.get("persons", "") != new_p_str:
                row["persons"] = new_p_str
                changed = True

            cur_final_rel = str(row.get("final_library_path") or "").strip().replace("\\", "/")
            new_fname = rel_to_new_fname.get(src_rel, "")
            if (
                resolved_p
                and cur_final_rel
                and new_fname
                and not cur_final_rel.startswith(FOLDER_TRASH)
                and not cur_final_rel.startswith(FOLDER_PEOPLE_HIGHLIGHTS)
            ):
                cur_abs = lib_root / cur_final_rel
                if cur_abs.exists() and cur_abs.name != new_fname:
                    target_abs = cur_abs.parent / new_fname
                    if target_abs.exists() and target_abs != cur_abs:
                        stem, ext = Path(new_fname).stem, Path(new_fname).suffix
                        c = 2
                        while (cur_abs.parent / f"{stem}_{c}{ext}").exists():
                            c += 1
                        target_abs = cur_abs.parent / f"{stem}_{c}{ext}"
                    try:
                        cur_abs.rename(target_abs)
                        row["final_library_path"] = target_abs.relative_to(lib_root).as_posix()
                        changed = True
                    except OSError:
                        pass

        if changed:
            tmp_csv = csv_file.with_suffix(".csv.tmp")
            with tmp_csv.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)
            tmp_csv.replace(csv_file)


def rebuild_people_highlight_hardlinks(
    local_final_library_root: Path,
    rules: OrganizerRules | None = None,
    review_cache_root: Path | None = None,
) -> dict[str, int]:
    """Retroactively apply latest member names to local library & rebuild `00_人物成長集錦/` NTFS hardlinks."""
    lib_root = local_final_library_root.resolve()
    if not lib_root.exists():
        return {"_total_links": 0}

    if review_cache_root is None:
        default_cache = Path(__file__).resolve().parent.parent / ".state" / "review_cache"
        if default_cache.exists():
            review_cache_root = default_cache

    _sync_cached_catalogs_to_archive_logs(lib_root, review_cache_root, rules)

    highlights_root = lib_root / FOLDER_PEOPLE_HIGHLIGHTS
    if highlights_root.exists():
        shutil.rmtree(highlights_root, ignore_errors=True)

    allowed_members: dict[str, bool] | None = None
    if rules is not None and rules.people_roster:
        allowed_members = {
            p.name.strip(): p.solo_and_small_group_only
            for p in rules.people_roster
            if p.name.strip() and p.include_in_highlights
        }

    logs_dir = lib_root / "_archive_logs"
    if not logs_dir.exists():
        return {"_total_links": 0}

    member_counts: dict[str, int] = {}
    total_links = 0
    used_link_paths: set[str] = set()

    for csv_file in sorted(logs_dir.glob("*.csv")):
        try:
            with csv_file.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    final_rel = str(row.get("final_library_path") or "").strip().replace("\\", "/")
                    if not final_rel or final_rel.startswith(FOLDER_TRASH) or final_rel.startswith(FOLDER_PEOPLE_HIGHLIGHTS):
                        continue
                    persons_raw = str(row.get("persons") or "").strip()
                    if not persons_raw:
                        continue
                    persons = [p.strip() for p in persons_raw.split(";") if p.strip()]
                    if not persons:
                        continue

                    src_abs = lib_root / final_rel
                    if not src_abs.exists() or not src_abs.is_file():
                        continue

                    taken_at = str(row.get("taken_at") or "").strip()
                    year_tag = (
                        f"{taken_at[:4]}_集錦"
                        if (len(taken_at) >= 4 and taken_at[:4].isdigit())
                        else "未定年份_集錦"
                    )

                    for person in persons:
                        if allowed_members is not None:
                            if person not in allowed_members:
                                continue
                            if allowed_members[person] and len(persons) > 2:
                                continue

                        safe_person = _clean_member_dir(person)
                        target_dir = highlights_root / safe_person / year_tag
                        target_dir.mkdir(parents=True, exist_ok=True)

                        fname = src_abs.name
                        rel_key = f"{safe_person}/{year_tag}/{fname}"
                        if rel_key in used_link_paths:
                            stem, ext = src_abs.stem, src_abs.suffix
                            c = 2
                            while f"{safe_person}/{year_tag}/{stem}_{c}{ext}" in used_link_paths:
                                c += 1
                            fname = f"{stem}_{c}{ext}"
                            rel_key = f"{safe_person}/{year_tag}/{fname}"

                        dst_abs = target_dir / fname
                        if dst_abs.exists():
                            dst_abs.unlink()
                        os.link(src_abs, dst_abs)
                        used_link_paths.add(rel_key)
                        member_counts[person] = member_counts.get(person, 0) + 1
                        total_links += 1
        except OSError as exc:
            raise RuntimeError(
                f"建立 NTFS 硬連結失敗（請確認目標磁碟機為 Windows NTFS 格式）：{exc}"
            ) from exc

    member_counts["_total_links"] = total_links
    return member_counts
