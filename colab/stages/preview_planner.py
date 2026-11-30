"""S6: Build Scheme-A memory-first virtual organization plan (folders + searchable filenames).

Scheme A filename convention (self-contained, instant full-disk search without re-running AI):
  - Event / Place:  {YYYY}/{YYYY-MM-DD}_{地點}_{主題}/
                    {YYYYMMDD}_{HHMMSS}_{地點}_{具體畫面記憶點}_{序號:02d}{ext}
  - Life Quarter:   {YYYY}/{YYYY}_Q{1..4}_生活紀錄/
                    {YYYYMMDD}_{HHMMSS}_{地點或行車外出}_{具體畫面記憶點}_{序號:02d}{ext}
  - Vehicle:        歷代愛車/{最早年-最晚年}_{車款}/
                    {YYYYMMDD}_{HHMMSS}_{車款}_{具體畫面記憶點}_{序號:02d}{ext}
  - Family Issues:  family_issues/{YYYY-MM}_{原因}/
                    {YYYYMMDD}_{HHMMSS}_{原因}_{具體畫面記憶點}_{序號:02d}{ext}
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
    return cleaned[:48] if cleaned else fallback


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
    return f"{dt.year}/{dt.year}_Q{quarter}_生活紀錄"


def _memory_subject_label(item: MediaItem, place_label: str = "") -> str:
    """Build a crisp, non-redundant memory label combining place_hint + subject_tag (or scene_tag)."""
    hint = sanitize_segment(item.place_hint, fallback="") if item.place_hint else ""
    subj = sanitize_segment(item.subject_tag or item.scene_tag, fallback="") if (item.subject_tag or item.scene_tag) else ""

    if hint and subj:
        if hint in subj or (place_label and hint in place_label):
            return subj[:22]
        if subj in hint:
            return hint[:22]
        return f"{hint}{subj}"[:24]
    if subj:
        return subj[:22]
    if hint and (not place_label or hint not in place_label):
        return hint[:22]
    return "紀錄"


def run_build_preview_plan_stage(
    batch_id: str,
    items: list[MediaItem],
    working_dir: Path,
    rules: OrganizerRules,
    all_gpu_stages_complete: bool = True,
) -> dict:
    """Populate Scheme-A virtual partition, folder, and searchable filename for every item."""
    ignore_set = {f.strip().lower() for f in rules.ignore_folder_names}

    # 1. Vehicle year-span folder map: {最早年}_{車款} or {最早年-最晚年}_{車款}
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

    # 2. Event group promotion (same day + same non-home place -> unified event folder!)
    event_groups: dict[str, list[MediaItem]] = defaultdict(list)
    for it in items:
        if it.is_kept_media and not it.is_family_issue and not it.vehicle_name and it.event_group_id:
            event_groups[it.event_group_id].append(it)

    event_folder_map: dict[str, tuple[str, str]] = {}  # gid -> (folder_path, primary_place_label)
    for gid, members in event_groups.items():
        dts = [dt for m in members if (dt := _parse_dt(m.taken_at)) is not None]
        dates = sorted({dt.date() for dt in dts})
        min_dt = min(dts) if dts else None
        if min_dt is not None:
            year_prefix = f"{min_dt.year}"
            if len(dates) == 1:
                date_prefix = min_dt.strftime("%Y-%m-%d")
            else:
                date_prefix = f"{dates[0].strftime('%Y-%m-%d')}_{dates[-1].strftime('%m-%d')}"
        else:
            year_prefix = "未定年份"
            date_prefix = "未定日期"

        themes = [sanitize_segment(m.event_theme, fallback="") for m in members if m.event_theme]
        top_theme = Counter(t for t in themes if t and t != "居家日常").most_common(1)[0][0] if any(
            t for t in themes if t and t != "居家日常"
        ) else ""

        # Priority A: custom_places hit
        custom_hits = [m.place_name for m in members if m.is_custom_place and m.place_name]
        if custom_hits:
            top_place = sanitize_segment(Counter(custom_hits).most_common(1)[0][0])
            suffix = f"_{top_theme}" if (top_theme and top_theme not in top_place) else ""
            event_folder_map[gid] = (f"{year_prefix}/{date_prefix}_{top_place}{suffix}", top_place)
            continue

        # Priority B: GPS reverse-geocoded real place (non-home)
        geo_hits = [m.geo_place_name for m in members if m.geo_place_name and not m.is_home]
        if geo_hits:
            top_place = sanitize_segment(Counter(geo_hits).most_common(1)[0][0])
            suffix = f"_{top_theme}" if (top_theme and top_theme not in top_place) else ""
            event_folder_map[gid] = (f"{year_prefix}/{date_prefix}_{top_place}{suffix}", top_place)
            continue

        # Priority C: >= min_group_size_for_folder_label (default 3) & meaningful parent folder
        if len(members) >= rules.min_group_size_for_folder_label:
            folder_votes = [
                lbl for m in members if (lbl := _meaningful_parent_folder(m.relative_path, ignore_set))
            ]
            if folder_votes:
                top_folder = Counter(folder_votes).most_common(1)[0][0]
                suffix = f"_{top_theme}" if (top_theme and top_theme not in top_folder) else ""
                event_folder_map[gid] = (f"{year_prefix}/{date_prefix}_{top_folder}{suffix}", top_folder)

    # 3. Assign Scheme-A partition, folder, and self-contained searchable filename
    folder_seq_counter: Counter[str] = Counter()
    used_virtual_paths: set[str] = set()

    for it in sorted(items, key=lambda x: (x.taken_at or "9999", x.relative_path)):
        ext = Path(it.orig_name).suffix.lower() or ".jpg"
        dt = _parse_dt(it.taken_at)
        ymd = dt.strftime("%Y%m%d") if dt else "undated"
        hms = dt.strftime("%H%M%S") if dt else "000000"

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
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            subj = _memory_subject_label(it, reason_tag)
            mid = f"{reason_tag}_{subj}" if subj and subj not in reason_tag and subj != "紀錄" else reason_tag
            it.suggested_filename = f"{ymd}_{hms}_{mid}_{seq:02d}{ext}"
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
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            safe_bike = sanitize_segment(it.vehicle_name)
            subj = _memory_subject_label(it, safe_bike)
            it.suggested_filename = f"{ymd}_{hms}_{safe_bike}_{subj}_{seq:02d}{ext}"
        elif it.event_group_id in event_folder_map:
            it.partition = PARTITION_EVENT_PLACE
            folder_path, group_place = event_folder_map[it.event_group_id]
            it.suggested_folder = folder_path
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            subj = _memory_subject_label(it, group_place)
            it.suggested_filename = f"{ymd}_{hms}_{group_place}_{subj}_{seq:02d}{ext}"
        else:
            it.partition = PARTITION_LIFE_QUARTER
            it.suggested_folder = _quarter_folder(dt)
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            if it.is_home or it.is_other_home:
                place_token = sanitize_segment(it.place_name or "住家")
            elif it.lat is None and not it.indoor_like:
                place_token = "行車外出"
            elif it.place_name:
                place_token = sanitize_segment(it.place_name)
            else:
                place_token = "生活"
            subj = _memory_subject_label(it, place_token)
            if subj == place_token or subj == "紀錄":
                it.suggested_filename = f"{ymd}_{hms}_{place_token}_{seq:02d}{ext}"
            else:
                it.suggested_filename = f"{ymd}_{hms}_{place_token}_{subj}_{seq:02d}{ext}"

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
        "naming_scheme": "Scheme A (YYYYMMDD_HHMMSS_PlaceOrVehicle_Subject_Seq)",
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
