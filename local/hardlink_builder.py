"""Windows NTFS Hardlink builder for `00_人物成長集錦/<家庭成員>/<YYYY>_集錦/` (Zero Extra Disk Space!).

Why NTFS Hardlinks (`os.link`) solve the '女兒成長集錦 vs 不重複存照片' dilemma:
1. Both `01_重要活動與旅遊/.../photo.jpg` and `00_人物成長集錦/女兒/2025_集錦/photo.jpg` point to the
   EXACT SAME physical inode on disk -> 0 MB extra storage used, 0 extra cloud download bytes!
2. Unlike `.lnk` shortcuts, Windows Explorer, Photos app, video players, and video editors see
   real native `.jpg` / `.mp4` / `.mov` files with instant thumbnails and smooth slideshow browsing.
3. All hardlinks point strictly INSIDE `local_final_library_root` (`01_~05_`), so deleting old
   messy source folders on your PC NEVER breaks any hardlink!
"""

from __future__ import annotations

import csv
import os
from pathlib import Path
import re
import shutil

from shared.constants import FOLDER_PEOPLE_HIGHLIGHTS, FOLDER_TRASH
from shared.rules_config import OrganizerRules


def _clean_member_dir(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip())
    return cleaned.strip("._ ") or "家人"


def rebuild_people_highlight_hardlinks(
    local_final_library_root: Path,
    rules: OrganizerRules | None = None,
) -> dict[str, int]:
    """Scan `_archive_logs/*.csv` inside `local_final_library_root` and rebuild `00_人物成長集錦/` hardlinks.

    Returns `{member_name: linked_file_count}` plus `"_total_links"`.
    """
    lib_root = local_final_library_root.resolve()
    if not lib_root.exists():
        return {"_total_links": 0}

    highlights_root = lib_root / FOLDER_PEOPLE_HIGHLIGHTS
    # Safely clear and recreate 00_人物成長集錦/ (unlinking hardlink entries NEVER deletes the 01_~05_ originals!)
    if highlights_root.exists():
        shutil.rmtree(highlights_root, ignore_errors=True)

    allowed_members: dict[str, bool] | None = None  # {name: solo_and_small_group_only}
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

    csv_files = sorted(logs_dir.glob("*.csv"))
    for csv_file in csv_files:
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
                    year_tag = f"{taken_at[:4]}_集錦" if (len(taken_at) >= 4 and taken_at[:4].isdigit()) else "未定年份_集錦"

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
            # e.g. non-NTFS FAT32 USB stick that does not support hardlinks
            raise RuntimeError(
                f"建立 NTFS 硬連結失敗（請確認目標磁碟機為 Windows NTFS 格式）：{exc}"
            ) from exc

    member_counts["_total_links"] = total_links
    return member_counts
