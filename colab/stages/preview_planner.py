"""S6: Build v3.1 intuitive folder hierarchy & person-aware searchable filenames.

Supports:
- `folder_layout_version == "v3"` (default):
  - `01_重要活動與旅遊/YYYY/YYYY-MM-DD_地點_主題` (including home celebrations like 慶生/除夕/抓周!)
  - `02_居家與日常紀錄/YYYY/YYYY-MM_日常紀錄` (+ automatic `MM-DD_微事件` sub-folders when >=3 same-activity shots!)
  - `03_歷代愛車紀錄/YYYY-YYYY_二輪車款`
  - `04_資訊截圖與單據/01_帳單收據與網購訂單` .. `05_其他資訊截圖`
  - `05_家庭特別紀錄/YYYY-MM_原因`
  - `99_待清理回收桶/01_轉檔壓縮次佳副本` .. `05_原況照片伴生微短片`
  - `exact_duplicate` -> marked `exact_duplicate` (NEVER copied/downloaded!)
- `folder_layout_version == "v2_legacy"`: classic v2.2 paths for backward compatibility.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import re

from colab.stages.geocoder import is_specific_landmark_name
from colab.stages.vlm_enrichment import (
    classify_screenshot_category,
    clean_vlm_text,
    is_meaningful_place_hint,
    normalize_memory_phrase,
)
from shared.constants import (
    FILE_DONE_FLAG,
    FILE_PREVIEW_SUMMARY,
    FOLDER_DAILY,
    FOLDER_EVENTS,
    FOLDER_FAMILY_ISSUES,
    FOLDER_VEHICLES,
    PARTITION_CULL_BAD_QUALITY,
    PARTITION_CULL_BURST,
    PARTITION_EVENT_PLACE,
    PARTITION_EXACT_DUPLICATE,
    PARTITION_FAMILY_ISSUES,
    PARTITION_LIFE_QUARTER,
    PARTITION_LIVE_COMPANION,
    PARTITION_NEAR_DUPLICATE,
    PARTITION_SCREENSHOT_DOC,
    PARTITION_TRASH_SCREENSHOT,
    PARTITION_VEHICLE_HISTORY,
    SCREENSHOT_CAT_TEMP_JUNK,
    SCREENSHOT_SUBFOLDERS,
    TRASH_SUBFOLDERS,
)
from shared.rules_config import OrganizerRules
from shared.schemas import MediaItem, utc_now_iso, write_json_atomic

_GENERIC_DATE_RE = re.compile(r"^(?:19|20)\d{2}(?:[-_]?(?:0[1-9]|1[0-2]))?(?:[-_]?(?:0[1-9]|[12]\d|3[01]))?$")
_DINING_THEME_TOKENS = ("餐廳", "用餐", "聚餐")
_HOME_MILESTONE_WORDS = (
    "慶生", "生日", "蠟燭", "抓周", "收涎", "滿月", "除夕", "圍爐", "年夜飯",
    "過年", "紅包", "聖誕", "萬聖節", "中秋", "端午", "母親節", "父親節",
)
_THEME_NORMALIZATION = {
    "兒童遊戲": "親子遊玩",
    "小孩遊戲": "親子遊玩",
    "兒童活動": "親子遊玩",
    "小孩活動": "親子遊玩",
    "兒童節慶": "親子遊玩",
    "小孩節慶": "親子遊玩",
    "家庭遊戲時間": "親子遊玩",
    "學習與遊戲": "親子遊玩",
    "室內遊戲": "親子遊玩",
    "家庭旅遊": "親子出遊",
    "逛街遊玩": "親子出遊",
    "購物": "逛街出遊",
}


def _select_group_event_theme(members: list[MediaItem], child_term: str) -> str:
    """Choose a balanced, natural folder theme; prevent minority dining guesses from hijacking a whole outing."""
    raw_themes: list[str] = []
    for m in members:
        t = sanitize_segment(normalize_memory_phrase(m.event_theme, child_term), fallback="")
        if not t or t in ("居家日常", "家庭日常", "日常生活", "日常活動"):
            continue
        t = _THEME_NORMALIZATION.get(t, t)
        raw_themes.append(t)
    if not raw_themes:
        return ""
    counts = Counter(raw_themes)
    total = len(raw_themes)
    for theme, cnt in counts.most_common():
        if any(tok in theme for tok in _DINING_THEME_TOKENS):
            if cnt >= 2 and (cnt / total) >= 0.35:
                return theme
            continue
        return theme
    return ""


def sanitize_segment(text: str, fallback: str = "") -> str:
    cleaned = clean_vlm_text(text, max_len=48)
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", cleaned)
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


def _quarter_folder_legacy(dt: datetime | None) -> str:
    if dt is None:
        return "未定年份_生活紀錄"
    quarter = (dt.month - 1) // 3 + 1
    return f"{dt.year}/{dt.year}_Q{quarter}_生活紀錄"


def _monthly_daily_folder_v3(dt: datetime | None, micro_topic: str = "") -> str:
    if dt is None:
        return f"{FOLDER_DAILY}/未定年份_日常紀錄"
    base = f"{FOLDER_DAILY}/{dt.year}/{dt.strftime('%Y-%m')}_日常紀錄"
    if micro_topic:
        return f"{base}/{dt.strftime('%m-%d')}_{micro_topic}"
    return base


def _parse_person_names(item: MediaItem) -> list[str]:
    if not item.person_names_json or item.person_names_json == "[]":
        return []
    try:
        raw = json.loads(item.person_names_json)
        return [sanitize_segment(str(p)) for p in raw if sanitize_segment(str(p))]
    except Exception:
        return []


def _inject_person_names_into_subject(subj: str, person_names: list[str], child_term: str) -> str:
    """Replace generic `小孩` with specific family name(s) (e.g. `女兒`, `女兒與老婆`) when recognized."""
    if not person_names:
        return subj
    if len(person_names) == 1:
        who = person_names[0]
    elif len(person_names) == 2:
        who = f"{person_names[0]}與{person_names[1]}"
    else:
        who = f"{person_names[0]}與家人"

    if not subj or subj == "紀錄":
        return who
    if who in subj:
        return subj[:24]
    if child_term and child_term in subj and len(person_names) == 1:
        return subj.replace(child_term, who, 1)[:24]
    return f"{who}_{subj}"[:26]


def _memory_subject_label(item: MediaItem, place_label: str, child_term: str) -> str:
    """Build a crisp, person-aware memory label with zero '無'/acronym junk."""
    hint = sanitize_segment(item.place_hint, fallback="") if is_meaningful_place_hint(item.place_hint) else ""
    subj = sanitize_segment(
        normalize_memory_phrase(item.subject_tag or item.scene_tag, child_term=child_term),
        fallback="",
    )
    person_names = _parse_person_names(item)
    subj = _inject_person_names_into_subject(subj, person_names, child_term)

    if hint and place_label and hint in place_label:
        hint = ""
    if hint and subj:
        if hint in subj:
            return subj[:24]
        if subj in hint:
            return hint[:24]
        return f"{hint}_{subj}"[:26]
    if subj:
        return subj[:24]
    if hint:
        return hint[:24]
    return "紀錄"


def _effective_item_place(item: MediaItem, group_place: str) -> str:
    """Keep concrete park/landmark names intact; only tag '公園' when stepping out of a non-park mall/venue."""
    if "公園" in (group_place or ""):
        return group_place
    if item.place_hint and "公園" in item.place_hint:
        hint_clean = sanitize_segment(item.place_hint, fallback="公園")
        return hint_clean if hint_clean != "公園" else "公園"
    return group_place


def run_build_preview_plan_stage(
    batch_id: str,
    items: list[MediaItem],
    working_dir: Path,
    rules: OrganizerRules,
    all_gpu_stages_complete: bool = True,
) -> dict:
    """Populate clean v3.1 (or v2_legacy) virtual partition, folder, and searchable filename for every item."""
    use_v3 = rules.folder_layout_version != "v2_legacy"
    ignore_set = {f.strip().lower() for f in rules.ignore_folder_names}
    child_term = rules.child_term or "小孩"

    ev_root = f"{FOLDER_EVENTS}/" if use_v3 else ""
    veh_root = FOLDER_VEHICLES if use_v3 else "歷代愛車"
    issue_root = FOLDER_FAMILY_ISSUES if use_v3 else "family_issues"

    # 1. Two-Wheeler year-span folder map
    vehicle_years: dict[str, set[int]] = defaultdict(set)
    for it in items:
        if it.is_kept_media and it.vehicle_name and not it.is_screenshot:
            dt = _parse_dt(it.taken_at)
            if dt is not None:
                vehicle_years[it.vehicle_name].add(dt.year)

    vehicle_folder_map: dict[str, str] = {}
    for bike, years in vehicle_years.items():
        safe_bike = sanitize_segment(bike, fallback="愛車")
        if not years:
            vehicle_folder_map[bike] = f"{veh_root}/{safe_bike}"
        else:
            y_min, y_max = min(years), max(years)
            span = f"{y_min}" if y_min == y_max else f"{y_min}-{y_max}"
            vehicle_folder_map[bike] = f"{veh_root}/{span}_{safe_bike}"

    # 2. Outing Event group promotion
    event_groups: dict[str, list[MediaItem]] = defaultdict(list)
    for it in items:
        if (
            it.is_kept_media
            and not it.is_family_issue
            and not it.vehicle_name
            and not it.is_screenshot
            and it.event_group_id
        ):
            event_groups[it.event_group_id].append(it)

    event_folder_map: dict[str, tuple[str, str]] = {}
    for gid, members in event_groups.items():
        dts = [dt for m in members if (dt := _parse_dt(m.taken_at)) is not None]
        dates = sorted({dt.date() for dt in dts})
        min_dt = min(dts) if dts else None
        if min_dt is not None:
            year_prefix = f"{ev_root}{min_dt.year}"
            date_prefix = (
                min_dt.strftime("%Y-%m-%d")
                if len(dates) == 1
                else f"{dates[0].strftime('%Y-%m-%d')}_{dates[-1].strftime('%m-%d')}"
            )
        else:
            year_prefix = f"{ev_root}未定年份"
            date_prefix = "未定日期"

        top_theme = _select_group_event_theme(members, child_term)

        custom_hits = [m.place_name for m in members if m.is_custom_place and m.place_name]
        if custom_hits:
            top_place = sanitize_segment(Counter(custom_hits).most_common(1)[0][0], fallback="地點")
            suffix = f"_{top_theme}" if (top_theme and top_theme not in top_place) else ""
            event_folder_map[gid] = (f"{year_prefix}/{date_prefix}_{top_place}{suffix}", top_place)
            continue

        geo_hits = [m.geo_place_name for m in members if m.geo_place_name and not m.is_home]
        if geo_hits:
            top_place = sanitize_segment(Counter(geo_hits).most_common(1)[0][0], fallback="出遊")
            is_major_dest = any(
                tok in top_place
                for tok in ("百貨", "高島屋", "裕隆城", "商城", "地質公園", "樂園", "動物園", "博物館", "美術館", "國家公園", "101")
            )
            should_promote = (
                (len(members) >= 2 and is_specific_landmark_name(top_place))
                or (len(members) == 1 and is_major_dest)
                or (len(members) >= 3)
            )
            if should_promote:
                suffix = f"_{top_theme}" if (top_theme and top_theme not in top_place) else ""
                event_folder_map[gid] = (f"{year_prefix}/{date_prefix}_{top_place}{suffix}", top_place)
                continue

        if len(members) >= rules.min_group_size_for_folder_label:
            folder_votes = [
                lbl for m in members if (lbl := _meaningful_parent_folder(m.relative_path, ignore_set))
            ]
            if folder_votes:
                top_folder = Counter(folder_votes).most_common(1)[0][0]
                suffix = f"_{top_theme}" if (top_theme and top_theme not in top_folder) else ""
                event_folder_map[gid] = (f"{year_prefix}/{date_prefix}_{top_folder}{suffix}", top_folder)

    # 2.5 v3 Home Celebrations (慶生/除夕/抓周 -> 01_重要活動與旅遊) & Home Micro-Events (02_居家與日常紀錄/YYYY-MM/MM-DD_主題)
    home_milestone_map: dict[str, tuple[str, str]] = {}
    home_micro_topic_map: dict[str, str] = {}
    if use_v3:
        daily_candidates_by_day: dict[str, list[MediaItem]] = defaultdict(list)
        for it in items:
            if (
                it.is_kept_media
                and not it.is_family_issue
                and not it.vehicle_name
                and not it.is_screenshot
                and it.event_group_id not in event_folder_map
                and len(it.taken_at or "") >= 10
            ):
                daily_candidates_by_day[it.taken_at[:10]].append(it)

        for day_str, day_items in daily_candidates_by_day.items():
            # Check for major family milestone/celebration at home (even >= 2 photos!)
            milestone_hits: list[str] = []
            for m in day_items:
                combined = f"{m.event_theme} {m.subject_tag} {m.audio_transcript}"
                for mw in _HOME_MILESTONE_WORDS:
                    if mw in combined:
                        lbl = sanitize_segment(m.event_theme or m.subject_tag or mw, fallback=mw)
                        milestone_hits.append(lbl)
                        break
            if len(milestone_hits) >= 2 or (len(day_items) == 1 and milestone_hits and "生日" in milestone_hits[0]):
                top_ms = Counter(milestone_hits).most_common(1)[0][0]
                yr = day_str[:4]
                for m in day_items:
                    home_milestone_map[m.relative_path] = (
                        f"{FOLDER_EVENTS}/{yr}/{day_str}_住家_{top_ms}",
                        "住家",
                    )
                continue

            # Check for same-day home micro-event (>= home_micro_event_min_count items sharing a crisp topic)
            if len(day_items) >= max(2, rules.home_micro_event_min_count):
                topics = [
                    _memory_subject_label(m, "住家", child_term)
                    for m in day_items
                ]
                meaningful_topics = [t for t in topics if t and t not in {"紀錄", "小孩", "住家"}]
                if meaningful_topics:
                    best_topic, cnt = Counter(meaningful_topics).most_common(1)[0]
                    if cnt >= 2:
                        for m in day_items:
                            home_micro_topic_map[m.relative_path] = best_topic[:18]

    # 3. Assign partition, folder, and clean searchable filename for every item
    folder_seq_counter: Counter[str] = Counter()
    used_virtual_paths: set[str] = set()

    for it in sorted(items, key=lambda x: (x.taken_at or "9999", x.relative_path)):
        ext = Path(it.orig_name).suffix.lower() or ".jpg"
        dt = _parse_dt(it.taken_at)
        ymd = dt.strftime("%Y%m%d") if dt else "undated"
        hms = dt.strftime("%H%M%S") if dt else "000000"

        if it.is_exact_dup:
            it.partition = PARTITION_EXACT_DUPLICATE
            it.suggested_folder = "不下載_100%完全重複" if use_v3 else "淘汰預覽/完全重複"
            it.suggested_filename = it.orig_name
            continue

        if use_v3 and it.is_near_dup:
            it.partition = PARTITION_NEAR_DUPLICATE
            it.suggested_folder = TRASH_SUBFOLDERS[PARTITION_NEAR_DUPLICATE]
            it.suggested_filename = f"{ymd}_{hms}_{it.orig_name}"
        elif use_v3 and it.is_live_companion:
            it.partition = PARTITION_LIVE_COMPANION
            it.suggested_folder = TRASH_SUBFOLDERS[PARTITION_LIVE_COMPANION]
            it.suggested_filename = f"{ymd}_{hms}_{it.orig_name}"
        elif it.is_family_issue:
            it.partition = PARTITION_FAMILY_ISSUES
            ym = dt.strftime("%Y-%m") if dt else "未定日期"
            raw_reason = it.family_issue_reason.split(";")[0].split(":")[-1]
            reason_tag = sanitize_segment(raw_reason, fallback="家庭紀錄")[:14]
            it.suggested_folder = f"{issue_root}/{ym}_{reason_tag}"
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            subj = _memory_subject_label(it, reason_tag, child_term)
            mid = f"{reason_tag}_{subj}" if (subj and subj not in reason_tag and subj != "紀錄") else reason_tag
            it.suggested_filename = f"{ymd}_{hms}_{mid}_{seq:02d}{ext}"
        elif use_v3 and it.is_screenshot:
            cat = it.screenshot_category or classify_screenshot_category("", it.subject_tag, [], it.orig_name)
            it.screenshot_category = cat
            if cat == SCREENSHOT_CAT_TEMP_JUNK or it.is_temp_junk:
                it.partition = PARTITION_TRASH_SCREENSHOT
                it.suggested_folder = TRASH_SUBFOLDERS[PARTITION_TRASH_SCREENSHOT]
                it.suggested_filename = f"{ymd}_{hms}_臨時截圖_{it.orig_name}"
            else:
                it.partition = PARTITION_SCREENSHOT_DOC
                it.suggested_folder = SCREENSHOT_SUBFOLDERS.get(cat, SCREENSHOT_SUBFOLDERS["other_screen"])
                folder_seq_counter[it.suggested_folder] += 1
                seq = folder_seq_counter[it.suggested_folder]
                subj = sanitize_segment(it.subject_tag or it.scene_tag, fallback="截圖")[:22]
                it.suggested_filename = f"{ymd}_{hms}_{subj}_{seq:02d}{ext}"
        elif it.media_type == "photo" and it.is_best_in_burst == 0:
            it.partition = PARTITION_CULL_BURST
            if use_v3:
                it.suggested_folder = f"{TRASH_SUBFOLDERS[PARTITION_CULL_BURST]}/{it.burst_group_id or 'burst'}"
            else:
                it.suggested_folder = f"淘汰預覽/連拍淘汰/{it.burst_group_id or 'burst'}"
            it.suggested_filename = it.orig_name
        elif it.is_bad_quality or (use_v3 and it.is_temp_junk):
            it.partition = PARTITION_CULL_BAD_QUALITY
            it.suggested_folder = TRASH_SUBFOLDERS[PARTITION_CULL_BAD_QUALITY] if use_v3 else "淘汰預覽/畫質不良"
            it.suggested_filename = it.orig_name
        elif it.vehicle_name:
            it.partition = PARTITION_VEHICLE_HISTORY
            it.suggested_folder = vehicle_folder_map.get(
                it.vehicle_name, f"{veh_root}/{sanitize_segment(it.vehicle_name, fallback='愛車')}"
            )
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            safe_bike = sanitize_segment(it.vehicle_name, fallback="愛車")
            subj = _memory_subject_label(it, safe_bike, child_term)
            it.suggested_filename = f"{ymd}_{hms}_{safe_bike}_{subj}_{seq:02d}{ext}"
        elif it.relative_path in home_milestone_map:
            it.partition = PARTITION_EVENT_PLACE
            folder_path, place_token = home_milestone_map[it.relative_path]
            it.suggested_folder = folder_path
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            subj = _memory_subject_label(it, place_token, child_term)
            it.suggested_filename = f"{ymd}_{hms}_{place_token}_{subj}_{seq:02d}{ext}"
        elif it.event_group_id in event_folder_map:
            it.partition = PARTITION_EVENT_PLACE
            folder_path, group_place = event_folder_map[it.event_group_id]
            it.suggested_folder = folder_path
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            place_token = _effective_item_place(it, group_place)
            subj = _memory_subject_label(it, place_token, child_term)
            if subj == place_token or subj == "紀錄":
                it.suggested_filename = f"{ymd}_{hms}_{place_token}_{seq:02d}{ext}"
            else:
                it.suggested_filename = f"{ymd}_{hms}_{place_token}_{subj}_{seq:02d}{ext}"
        else:
            it.partition = PARTITION_LIFE_QUARTER
            if use_v3:
                micro_topic = home_micro_topic_map.get(it.relative_path, "")
                it.suggested_folder = _monthly_daily_folder_v3(dt, micro_topic=micro_topic)
            else:
                it.suggested_folder = _quarter_folder_legacy(dt)
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            if it.is_home or it.is_other_home:
                place_token = sanitize_segment(it.place_name or "住家", fallback="住家")
            elif it.lat is None and not it.indoor_like:
                place_token = "行車外出"
            elif it.place_name:
                place_token = sanitize_segment(it.place_name, fallback="生活")
            else:
                place_token = "生活"
            subj = _memory_subject_label(it, place_token, child_term)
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
    person_counts: Counter[str] = Counter()
    for it in items:
        if it.is_kept_media:
            for pname in _parse_person_names(it):
                person_counts[pname] += 1

    summary = {
        "batch_id": batch_id,
        "generated_at": utc_now_iso(),
        "naming_scheme": "Scheme A v3.1 (00_人物集錦 + 01~05_主分類 + 99_回收桶, 100%重複檔不下載)" if use_v3 else "Scheme A v2.2",
        "folder_layout_version": rules.folder_layout_version,
        "all_gpu_stages_complete": all_gpu_stages_complete,
        "total_items": len(items),
        "photo_count": sum(1 for it in items if it.media_type == "photo"),
        "video_count": sum(1 for it in items if it.media_type == "video"),
        "kept_media_count": sum(1 for it in items if it.is_kept_media),
        "exact_duplicate_skipped_count": partition_counts.get(PARTITION_EXACT_DUPLICATE, 0),
        "partition_counts": dict(partition_counts),
        "person_counts": dict(person_counts),
        "vehicle_folders": vehicle_folder_map,
        "pending_gpu_vlm_count": sum(1 for it in items if it.vlm_status == "pending_gpu"),
    }
    write_json_atomic(working_dir / FILE_PREVIEW_SUMMARY, summary)
    if all_gpu_stages_complete:
        write_json_atomic(working_dir / FILE_DONE_FLAG, {"batch_id": batch_id, "done_at": utc_now_iso()})
    return summary


def reapply_roster_and_rebuild_plan(
    items: list[MediaItem],
    working_dir: Path,
    rules: OrganizerRules,
    batch_id: str,
    vehicle_cluster_overrides: dict[str, tuple[str, bool]] | None = None,
) -> dict:
    """Instant (<0.2s) re-mapping of family member names & 2-wheeler names without re-running GPU stages!"""
    from colab.stages.face_clustering import resolve_item_person_names

    v_map = vehicle_cluster_overrides or {}
    for it in items:
        try:
            cids = [str(x) for x in json.loads(it.face_cluster_ids_json or "[]") if x]
        except Exception:
            cids = []
        try:
            t_people = [str(x) for x in json.loads(it.takeout_people_json or "[]") if x]
        except Exception:
            t_people = []
        resolved = resolve_item_person_names(cids, t_people, rules.people_roster)
        it.person_names_json = json.dumps(resolved, ensure_ascii=False)

        if it.vehicle_cluster_id and it.vehicle_cluster_id in v_map:
            bname, is_own = v_map[it.vehicle_cluster_id]
            if is_own and bname.strip():
                it.vehicle_name = bname.strip()
            elif not is_own:
                it.vehicle_name = ""

    return run_build_preview_plan_stage(
        batch_id=batch_id,
        items=items,
        working_dir=working_dir,
        rules=rules,
        all_gpu_stages_complete=True,
    )
