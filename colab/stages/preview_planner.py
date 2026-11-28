"""S6: Build virtual organization preview plan (NO physical file moving or archive copy in v1).

Assigns every item's preview `partition`, `suggested_folder`, and `suggested_filename`
according to the Family Album & MP4 rules, writes `preview_summary.json` and `DONE.flag`
under working/<batch_id>/.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
import re

from shared.constants import (
    FILE_DONE_FLAG,
    FILE_PREVIEW_SUMMARY,
    PARTITION_CULL_BAD_QUALITY,
    PARTITION_CULL_BURST,
    PARTITION_EVENT_PLACE,
    PARTITION_EXACT_DUPLICATE,
    PARTITION_FAMILY_ISSUES,
    PARTITION_LIFE_QUARTER,
    PARTITION_VEHICLE_HISTORY,
)
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem, utc_now_iso, write_json_atomic

_GENERIC_DATE_RE = re.compile(r"^(?:19|20)\d{2}(?:[-_]?(?:0[1-9]|1[0-2]))?(?:[-_]?(?:0[1-9]|[12]\d|3[01]))?$")


def sanitize_segment(text: str, fallback: str = "未分類") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", text.strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")
    return cleaned[:60] if cleaned else fallback


def _short_orig_stem(orig_name: str, max_len: int = 24) -> str:
    stem = sanitize_segment(Path(orig_name).stem, fallback="media")
    return stem[-max_len:] if len(stem) > max_len else stem


def _parse_dt(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _meaningful_parent_folder(relative_path: str, ignore_set: set[str]) -> str:
    parts = list(Path(relative_path).parts[:-1])
    for folder in reversed(parts):
        low = folder.strip().lower()
        if not low or low in ignore_set or _GENERIC_DATE_RE.match(low):
            continue
        return sanitize_segment(folder, fallback="")
    return ""


def _quarter_folder(dt: datetime | None) -> str:
    if dt is None:
        return "未定年份_生活紀錄"
    quarter = (dt.month - 1) // 3 + 1
    return f"{dt.year}_Q{quarter}_生活紀錄"


def run_build_preview_plan_stage(
    batch_id: str,
    items: list[MediaItem],
    working_dir: Path,
    rules: OrganizerRules,
    all_gpu_stages_complete: bool = True,
) -> dict:
    """Populate preview partition / suggested_folder / suggested_filename (virtual only, no moves)."""
    ignore_set = {f.strip().lower() for f in rules.ignore_folder_names}

    # 1. Compute automatic year-span folder label for each confirmed vehicle:
    #    {最早年}_{車款} or {最早年-最晚年}_{車款}
    vehicle_years: dict[str, set[int]] = defaultdict(set)
    for it in items:
        if it.is_kept_media and it.vehicle_name:
            dt = _parse_dt(it.taken_at)
            if dt is not None:
                vehicle_years[it.vehicle_name].add(dt.year)

    vehicle_folder_map: dict[str, str] = {}
    for bike, years in vehicle_years.items():
        safe_bike = sanitize_segment(bike)
        if not years:
            vehicle_folder_map[bike] = f"歷代愛車/{safe_bike}"
        else:
            y_min, y_max = min(years), max(years)
            span = f"{y_min}" if y_min == y_max else f"{y_min}-{y_max}"
            vehicle_folder_map[bike] = f"歷代愛車/{span}_{safe_bike}"

    # 2. Inspect event groups to determine custom_place / meaningful parent folder promotion
    event_groups: dict[str, list[MediaItem]] = defaultdict(list)
    for it in items:
        if it.is_kept_media and not it.is_family_issue and not it.vehicle_name and it.event_group_id:
            event_groups[it.event_group_id].append(it)

    event_folder_override: dict[str, str] = {}
    for gid, members in event_groups.items():
        dts = [dt for m in members if (dt := _parse_dt(m.taken_at)) is not None]
        dates = {dt.date() for dt in dts}
        min_dt = min(dts) if dts else None
        date_prefix = (
            (min_dt.strftime("%Y-%m-%d") if len(dates) == 1 else min_dt.strftime("%Y-%m"))
            if min_dt
            else "未定日期"
        )

        # Priority A: custom_places hit in this group
        custom_hits = [m.place_name for m in members if m.is_custom_place and m.place_name]
        if custom_hits:
            top_place = Counter(custom_hits).most_common(1)[0][0]
            event_folder_override[gid] = f"{date_prefix}_{sanitize_segment(top_place)}"
            continue

        # Priority B: >= min_group_size_for_folder_label (default 3) & meaningful non-ignored parent folder
        if len(members) >= rules.min_group_size_for_folder_label:
            folder_votes = [
                lbl for m in members if (lbl := _meaningful_parent_folder(m.relative_path, ignore_set))
            ]
            if folder_votes:
                top_folder = Counter(folder_votes).most_common(1)[0][0]
                event_folder_override[gid] = f"{date_prefix}_{top_folder}"

    # 3. Assign preview partition, suggested_folder, and suggested_filename to every item
    used_virtual_paths: set[str] = set()
    for it in sorted(items, key=lambda x: (x.taken_at or "9999", x.relative_path)):
        ext = Path(it.orig_name).suffix.lower() or ".jpg"
        short_orig = _short_orig_stem(it.orig_name)
        dt = _parse_dt(it.taken_at)

        if it.is_exact_dup:
            it.partition = PARTITION_EXACT_DUPLICATE
            it.suggested_folder = "淘汰預覽/完全重複"
            it.suggested_filename = it.orig_name
            continue

        if it.is_family_issue:
            it.partition = PARTITION_FAMILY_ISSUES
            ym = dt.strftime("%Y-%m") if dt else "未定日期"
            reason_tag = sanitize_segment(it.family_issue_reason.split(";")[0].split(":")[-1], fallback="家庭紀錄")
            it.suggested_folder = f"family_issues/{ym}_{reason_tag}"
            date_tag = dt.strftime("%Y%m%d_%H%M%S") if dt else "undated"
            it.suggested_filename = f"{date_tag}_{short_orig}{ext}"
        elif it.media_type == "photo" and it.is_best_in_burst == 0:
            it.partition = PARTITION_CULL_BURST
            it.suggested_folder = f"淘汰預覽/連拍淘汰/{it.burst_group_id or 'burst'}"
            it.suggested_filename = it.orig_name
        elif it.media_type == "photo" and it.is_bad_quality:
            it.partition = PARTITION_CULL_BAD_QUALITY
            it.suggested_folder = "淘汰預覽/畫質不良"
            it.suggested_filename = it.orig_name
        elif it.vehicle_name:
            it.partition = PARTITION_VEHICLE_HISTORY
            it.suggested_folder = vehicle_folder_map.get(
                it.vehicle_name, f"歷代愛車/{sanitize_segment(it.vehicle_name)}"
            )
            date_tag = dt.strftime("%Y%m%d") if dt else "undated"
            it.suggested_filename = f"{date_tag}_{sanitize_segment(it.vehicle_name)}_{short_orig}{ext}"
        elif it.event_group_id in event_folder_override:
            it.partition = PARTITION_EVENT_PLACE
            it.suggested_folder = event_folder_override[it.event_group_id]
            hms = dt.strftime("%H%M%S") if dt else "000000"
            it.suggested_filename = f"{hms}_{short_orig}{ext}"
        else:
            it.partition = PARTITION_LIFE_QUARTER
            it.suggested_folder = _quarter_folder(dt)
            date_tag = dt.strftime("%Y%m%d") if dt else "undated"
            if it.scene_tag:
                scene = sanitize_segment(it.scene_tag)
            elif it.is_home or it.is_other_home:
                scene = sanitize_segment(it.place_name or "住家")
            elif it.lat is None and not it.indoor_like:
                scene = "行車外出"
            else:
                scene = "生活紀錄"
            it.suggested_filename = f"{date_tag}_{scene}_{short_orig}{ext}"

        # Deduplicate virtual target path
        vpath = f"{it.suggested_folder}/{it.suggested_filename}"
        if vpath in used_virtual_paths:
            stem = Path(it.suggested_filename).stem
            c = 2
            while f"{it.suggested_folder}/{stem}_{c}{ext}" in used_virtual_paths:
                c += 1
            it.suggested_filename = f"{stem}_{c}{ext}"
            vpath = f"{it.suggested_folder}/{it.suggested_filename}"
        used_virtual_paths.add(vpath)

    partition_counts = Counter(it.partition for it in items)
    summary = {
        "batch_id": batch_id,
        "generated_at": utc_now_iso(),
        "scope_note": "v1 analysis & preview plan only (no physical files moved or copied).",
        "all_gpu_stages_complete": all_gpu_stages_complete,
        "total_items": len(items),
        "photo_count": sum(1 for it in items if it.media_type == "photo"),
        "video_count": sum(1 for it in items if it.media_type == "video"),
        "kept_media_count": sum(1 for it in items if it.is_kept_media),
        "partition_counts": dict(partition_counts),
        "vehicle_folders": vehicle_folder_map,
        "pending_gpu_vlm_count": sum(1 for it in items if it.vlm_status == "pending_gpu"),
    }
    write_json_atomic(working_dir / FILE_PREVIEW_SUMMARY, summary)
    if all_gpu_stages_complete:
        write_json_atomic(working_dir / FILE_DONE_FLAG, {"batch_id": batch_id, "done_at": utc_now_iso()})
    return summary
