"""S6: Build v3.2 Zero-Duplication intuitive folder hierarchy & crisp HHMMSS-free filenames.

Supports:
- `folder_layout_version == "v3"` (default — Option A Zero-Duplication Single-Home Taxonomy):
  - `01_重要活動與旅遊/YYYY/YYYY-MM-DD_地點_主題`: keeps 100% of outing/travel & home celebration photos intact
    in one event folder (never split or duplicated elsewhere).
  - `02_家人日常集錦/<成員>/YYYY`: solo daily photos of a single recognized family member go directly here!
  - `02_家人日常集錦/家人合照與生活/YYYY`: multi-person daily group shots & general daily life records.
  - `03_歷代愛車紀錄/YYYY-YYYY_二輪車款`
  - `04_資訊截圖與單據/01_帳單收據與網購訂單` .. `05_其他資訊截圖`
  - `05_家庭特別紀錄/YYYY-MM_原因`
  - `99_待清理回收桶/01_轉檔壓縮次佳副本` .. `05_原況照片伴生微短片`
  - `exact_duplicate` -> marked `exact_duplicate` (NEVER copied/downloaded!)
- Filenames in v3 omit `_HHMMSS`, drop generic sub-zone clutter (`兒童遊戲區`, `博物館`, `辦公室`),
  and merge recognized member names naturally into action phrases (`Vito抱菲`, `菲坐階梯`, `Vito自拍`).
- `folder_layout_version == "v2_legacy"`: classic v2.2 paths for backward compatibility.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
from statistics import median
import re

from colab.stages.geocoder import (
    CachedReverseGeocoder,
    is_road_or_address_only,
    is_specific_landmark_name,
    is_utility_or_generic_building,
    normalize_landmark_title,
)
from colab.stages.vlm_enrichment import (
    classify_screenshot_category,
    clean_vlm_text,
    infer_item_bike_paint_color,
    is_meaningful_place_hint,
    isolate_private_home_no_gps_activities,
    normalize_memory_phrase,
    propagate_two_wheeler_riding_sessions,
    suppress_outing_laugh_cry_false_positives,
)
from shared.constants import (
    FILE_DONE_FLAG,
    FILE_PREVIEW_SUMMARY,
    FOLDER_DAILY,
    FOLDER_DAILY_GROUP_SUBDIR,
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
_NUMBERED_HOME_RE = re.compile(r"^住家[_-]?\d+$")
_ADULT_CHILD_INTERACT_RE = re.compile(r"^(?:爸爸|父親|媽媽|母親|父母|大人)([\u4e00-\u9fff]{1,4}?)(?:小孩|兒童|孩子|寶寶|嬰兒)$")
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
    "親子活動": "親子遊玩",
    "親子互動": "親子遊玩",
    "博物館活動": "博物館參觀",
    "家庭旅遊": "親子出遊",
    "逛街遊玩": "親子出遊",
    "購物": "逛街出遊",
}
_REDUNDANT_FILENAME_SUBZONES = frozenset(
    {
        "兒童遊戲區",
        "室內兒童遊戲區",
        "遊戲區",
        "親子遊戲區",
        "博物館",
        "美術館",
        "博物院",
        "展覽館",
        "展廳",
        "藝術館",
        "辦公室",
        "會議室",
        "公司",
        "工廠",
        "居家",
        "住家",
        "客廳",
        "臥室",
        "房間",
        "餐廳",
        "廚房",
        "馬路邊",
        "路邊",
        "街道",
        "人行道",
        "騎樓",
        "公園",
        "廣場",
        "商場",
        "百貨",
        "購物中心",
        "室內",
        "戶外",
        "室外",
    }
)
_ADULT_NAME_HINTS = (
    "爸", "媽", "父", "母", "老公", "老婆", "先生", "太太", "自己",
    "阿公", "阿嬤", "爺", "奶", "外公", "外婆", "叔", "姨", "舅", "姑",
)
_INDOOR_MALL_TOKENS = ("裕隆城", "百貨", "高島屋", "商城", "購物中心", "巨城", "101")
_MINOR_STALE_GEO_WORDS = ("故事館", "後樂園", "節孝坊", "銅牛", "水族廣場", "Red Apple", "Red_Apple", "（原", "(原")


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


def _daily_single_home_folder_v3(dt: datetime | None, highlight_persons: list[str]) -> str:
    """Option A Zero-Duplication Daily Routing:
    - Exactly 1 recognized family member -> `02_家人日常集錦/<成員>/<YYYY>`
    - 2+ members or 0 specific members -> `02_家人日常集錦/家人合照與生活/<YYYY>`
    """
    yr = str(dt.year) if dt is not None else "未定年份"
    if len(highlight_persons) == 1:
        member = sanitize_segment(highlight_persons[0], fallback=FOLDER_DAILY_GROUP_SUBDIR)
        return f"{FOLDER_DAILY}/{member}/{yr}"
    return f"{FOLDER_DAILY}/{FOLDER_DAILY_GROUP_SUBDIR}/{yr}"


def _parse_person_names(item: MediaItem) -> list[str]:
    if not item.person_names_json or item.person_names_json == "[]":
        return []
    try:
        raw = json.loads(item.person_names_json)
        return [sanitize_segment(str(p)) for p in raw if sanitize_segment(str(p))]
    except Exception:
        return []


def _canonical_order_persons(person_names: list[str], rules: OrganizerRules | None = None) -> list[str]:
    """Keep multi-person order deterministic across adjacent shots (following roster order)."""
    if len(person_names) <= 1:
        return list(dict.fromkeys(person_names))
    unique = list(dict.fromkeys(person_names))
    if rules and rules.people_roster:
        rank = {sanitize_segment(p.name): idx for idx, p in enumerate(rules.people_roster)}
        unique.sort(key=lambda n: (rank.get(n, 999), n))
    return unique


def _is_likely_adult_name(name: str) -> bool:
    if not name:
        return False
    if re.search(r"[A-Za-z]", name):
        return True
    return any(tok in name for tok in _ADULT_NAME_HINTS)


def _tighten_action_phrase(subj: str) -> str:
    """Shorten verbose VLM action phrases into crisp, natural album descriptions."""
    if not subj:
        return ""
    s = subj.replace("觀看", "看").replace("手牽手", "牽手")
    s = re.sub(r"(?:坐在|在)([\u4e00-\u9fff]{1,5})上睡覺$", r"坐\1睡覺", s)
    s = re.sub(r"坐在([\u4e00-\u9fff]{2,5})上$", r"坐\1", s)
    s = re.sub(r"在(沙坑|球池|水池|草地|滑梯|鞦韆)玩耍$", r"玩\1", s)
    return s


def _inject_person_names_into_subject(
    subj: str,
    person_names: list[str],
    child_term: str,
    rules: OrganizerRules | None = None,
) -> str:
    """Merge recognized family member name(s) cleanly into action phrase without redundant role words."""
    ordered = _canonical_order_persons(person_names, rules)
    s = _tighten_action_phrase(subj)

    if not ordered:
        # When no specific member was recognized (e.g. back turned at museum), drop generic leading '小孩' on clear actions
        if child_term and s.startswith(child_term) and len(s) - len(child_term) >= 3:
            return s[len(child_term) :][:22]
        return s[:22]

    if len(ordered) == 1:
        who = ordered[0]
        if not s or s == "紀錄":
            return who
        if "自拍" in s:
            return f"{who}自拍"[:22]
        if who in s:
            return s[:22]
        if child_term and child_term in s and not _is_likely_adult_name(who):
            return s.replace(child_term, who, 1)[:22]
        if _is_likely_adult_name(who):
            for role_w in ("爸爸", "父親", "媽媽", "母親", "大人"):
                if role_w in s:
                    return s.replace(role_w, who, 1)[:22]
        if child_term and s.startswith(child_term) and len(s) > len(child_term):
            s = s[len(child_term) :]
        return (f"{who}{s}" if len(s) <= 5 else f"{who}_{s}")[:24]

    if len(ordered) == 2:
        p1, p2 = ordered[0], ordered[1]
        who = f"{p1}與{p2}"
        if not s or s == "紀錄":
            return who
        if "自拍" in s:
            return f"{who}自拍"[:22]

        # Adult-child interaction (e.g. '爸爸抱小孩' + ['菲', 'Vito'] -> 'Vito抱菲')
        m_act = _ADULT_CHILD_INTERACT_RE.match(s)
        if m_act:
            verb = m_act.group(1)
            adults = [p for p in ordered if _is_likely_adult_name(p)]
            kids = [p for p in ordered if not _is_likely_adult_name(p)]
            if len(adults) == 1 and len(kids) == 1:
                return f"{adults[0]}{verb}{kids[0]}"[:22]
            return f"{who}{verb}"[:22]

        # Two children doing an activity together (e.g. '小孩牽手' + ['菲', '騰'] -> '菲與騰牽手')
        if child_term and s.startswith(child_term) and not any(_is_likely_adult_name(p) for p in ordered):
            rest = s[len(child_term) :]
            return (f"{who}{rest}" if rest else who)[:24]

        if child_term and s.startswith(child_term) and len(s) > len(child_term):
            s = s[len(child_term) :]
        if who in s:
            return s[:24]
        return f"{who}_{s}"[:24]

    who_many = f"{ordered[0]}與家人"
    if not s or s == "紀錄":
        return who_many
    if child_term and s.startswith(child_term) and len(s) > len(child_term):
        s = s[len(child_term) :]
    return f"{who_many}_{s}"[:24]


def _memory_subject_label(
    item: MediaItem,
    place_label: str,
    child_term: str,
    rules: OrganizerRules | None = None,
) -> str:
    """Build a crisp, person-aware memory label omitting redundant sub-zone hints ('兒童遊戲區', '博物館', '辦公室')."""
    raw_hint = sanitize_segment(item.place_hint, fallback="") if is_meaningful_place_hint(item.place_hint) else ""
    if raw_hint in _REDUNDANT_FILENAME_SUBZONES:
        hint = ""
    elif raw_hint and place_label and (
        raw_hint in place_label or normalize_landmark_title(raw_hint) in place_label
    ):
        hint = ""
    else:
        hint = raw_hint

    raw_subj = sanitize_segment(
        normalize_memory_phrase(item.subject_tag or item.scene_tag, child_term=child_term),
        fallback="",
    )
    if raw_subj and place_label and normalize_landmark_title(raw_subj) in place_label:
        raw_subj = ""

    person_names = _parse_person_names(item)
    subj = _inject_person_names_into_subject(raw_subj, person_names, child_term, rules=rules)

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
    """Keep museum/park/campus landmark names intact; only tag '公園' when stepping outside an indoor shopping mall."""
    gp = group_place or ""
    if not gp:
        return gp
    if "公園" in gp:
        return gp
    if item.place_hint and "公園" in item.place_hint and any(m in gp for m in _INDOOR_MALL_TOKENS):
        hint_clean = sanitize_segment(item.place_hint, fallback="公園")
        return hint_clean if hint_clean != "公園" else "公園"
    return gp


def _clean_home_place_token(raw_place: str) -> str:
    tok = sanitize_segment(raw_place or "住家", fallback="住家")
    return "住家" if _NUMBERED_HOME_RE.match(tok) else tok


def run_build_preview_plan_stage(
    batch_id: str,
    items: list[MediaItem],
    working_dir: Path,
    rules: OrganizerRules,
    all_gpu_stages_complete: bool = True,
) -> dict:
    """Populate clean v3.2 Zero-Duplication virtual partition, folder, and HHMMSS-free filename for every item."""
    use_v3 = rules.folder_layout_version != "v2_legacy"
    ignore_set = {f.strip().lower() for f in rules.ignore_folder_names}
    child_term = rules.child_term or "小孩"

    allowed_highlight_members: set[str] | None = None
    if rules.people_roster:
        allowed_highlight_members = {
            sanitize_segment(p.name)
            for p in rules.people_roster
            if p.name.strip() and p.include_in_highlights
        }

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
            raw_top_place = Counter(geo_hits).most_common(1)[0][0]
            norm_place = normalize_landmark_title(raw_top_place) or raw_top_place
            top_place = sanitize_segment(norm_place, fallback="出遊")
            is_major_dest = any(
                tok in top_place
                for tok in (
                    "百貨", "高島屋", "裕隆城", "商城", "地質公園", "樂園", "動物園",
                    "博物院", "博物館", "美術館", "國家公園", "101", "東京威力",
                )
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

    # 2.5 v3 Home Celebrations (慶生/除夕/抓周 -> 01_重要活動與旅遊)
    home_milestone_map: dict[str, tuple[str, str]] = {}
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

    # 3. Assign partition, single-home folder, and crisp HHMMSS-free filename for every item
    folder_seq_counter: Counter[str] = Counter()
    used_virtual_paths: set[str] = set()

    for it in sorted(items, key=lambda x: (x.taken_at or "9999", x.relative_path)):
        ext = Path(it.orig_name).suffix.lower() or ".jpg"
        dt = _parse_dt(it.taken_at)
        ymd = dt.strftime("%Y%m%d") if dt else "undated"
        hms = dt.strftime("%H%M%S") if dt else "000000"
        ts_prefix = ymd if use_v3 else f"{ymd}_{hms}"

        if it.is_exact_dup:
            it.partition = PARTITION_EXACT_DUPLICATE
            it.suggested_folder = "不下載_100%完全重複" if use_v3 else "淘汰預覽/完全重複"
            it.suggested_filename = it.orig_name
            continue

        if use_v3 and it.is_near_dup:
            it.partition = PARTITION_NEAR_DUPLICATE
            it.suggested_folder = TRASH_SUBFOLDERS[PARTITION_NEAR_DUPLICATE]
            it.suggested_filename = f"{ymd}_{it.orig_name}"
        elif use_v3 and it.is_live_companion:
            it.partition = PARTITION_LIVE_COMPANION
            it.suggested_folder = TRASH_SUBFOLDERS[PARTITION_LIVE_COMPANION]
            it.suggested_filename = f"{ymd}_{it.orig_name}"
        elif it.is_family_issue:
            it.partition = PARTITION_FAMILY_ISSUES
            ym = dt.strftime("%Y-%m") if dt else "未定日期"
            raw_reason = it.family_issue_reason.split(";")[0].split(":")[-1]
            reason_tag = sanitize_segment(raw_reason, fallback="家庭紀錄")[:14]
            it.suggested_folder = f"{issue_root}/{ym}_{reason_tag}"
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            subj = _memory_subject_label(it, reason_tag, child_term, rules=rules)
            mid = f"{reason_tag}_{subj}" if (subj and subj not in reason_tag and subj != "紀錄") else reason_tag
            it.suggested_filename = f"{ts_prefix}_{mid}_{seq:02d}{ext}"
        elif use_v3 and it.is_screenshot:
            cat = it.screenshot_category or classify_screenshot_category("", it.subject_tag, [], it.orig_name)
            it.screenshot_category = cat
            if cat == SCREENSHOT_CAT_TEMP_JUNK or it.is_temp_junk:
                it.partition = PARTITION_TRASH_SCREENSHOT
                it.suggested_folder = TRASH_SUBFOLDERS[PARTITION_TRASH_SCREENSHOT]
                it.suggested_filename = f"{ymd}_臨時截圖_{it.orig_name}"
            else:
                it.partition = PARTITION_SCREENSHOT_DOC
                it.suggested_folder = SCREENSHOT_SUBFOLDERS.get(cat, SCREENSHOT_SUBFOLDERS["other_screen"])
                folder_seq_counter[it.suggested_folder] += 1
                seq = folder_seq_counter[it.suggested_folder]
                subj = sanitize_segment(it.subject_tag or it.scene_tag, fallback="截圖")[:22]
                it.suggested_filename = f"{ymd}_{subj}_{seq:02d}{ext}"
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
            subj = _memory_subject_label(it, safe_bike, child_term, rules=rules)
            if subj in ("", "紀錄", safe_bike):
                it.suggested_filename = f"{ts_prefix}_{safe_bike}_{seq:02d}{ext}"
            else:
                it.suggested_filename = f"{ts_prefix}_{safe_bike}_{subj}_{seq:02d}{ext}"
        elif it.relative_path in home_milestone_map:
            it.partition = PARTITION_EVENT_PLACE
            folder_path, place_token = home_milestone_map[it.relative_path]
            it.suggested_folder = folder_path
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            subj = _memory_subject_label(it, place_token, child_term, rules=rules)
            if subj in ("", "紀錄", place_token):
                it.suggested_filename = f"{ts_prefix}_{place_token}_{seq:02d}{ext}"
            else:
                it.suggested_filename = f"{ts_prefix}_{place_token}_{subj}_{seq:02d}{ext}"
        elif it.event_group_id in event_folder_map:
            it.partition = PARTITION_EVENT_PLACE
            folder_path, group_place = event_folder_map[it.event_group_id]
            it.suggested_folder = folder_path
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            place_token = _effective_item_place(it, group_place)
            subj = _memory_subject_label(it, place_token, child_term, rules=rules)
            if subj in ("", "紀錄", place_token):
                it.suggested_filename = f"{ts_prefix}_{place_token}_{seq:02d}{ext}"
            else:
                it.suggested_filename = f"{ts_prefix}_{place_token}_{subj}_{seq:02d}{ext}"
        else:
            it.partition = PARTITION_LIFE_QUARTER
            if use_v3:
                ordered_p = _canonical_order_persons(_parse_person_names(it), rules)
                if allowed_highlight_members is not None:
                    hl_persons = [p for p in ordered_p if p in allowed_highlight_members]
                else:
                    hl_persons = ordered_p
                it.suggested_folder = _daily_single_home_folder_v3(dt, hl_persons)
            else:
                it.suggested_folder = _quarter_folder_legacy(dt)
            folder_seq_counter[it.suggested_folder] += 1
            seq = folder_seq_counter[it.suggested_folder]
            if it.is_home or it.is_other_home:
                place_token = _clean_home_place_token(it.place_name or "住家")
            elif it.lat is None and not it.indoor_like:
                place_token = "行車外出"
            elif it.place_name:
                norm_p = normalize_landmark_title(it.place_name) or it.place_name
                place_token = sanitize_segment(norm_p, fallback="生活")
            else:
                place_token = "生活"
            subj = _memory_subject_label(it, place_token, child_term, rules=rules)
            if subj in ("", "紀錄", place_token):
                it.suggested_filename = f"{ts_prefix}_{place_token}_{seq:02d}{ext}"
            else:
                it.suggested_filename = f"{ts_prefix}_{place_token}_{subj}_{seq:02d}{ext}"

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
        "naming_scheme": (
            "Scheme A v3.2 (Option A 零重複單一歸位: 01_活動完整保留 + 02_日常按成員分流, 無時分秒精簡檔名)"
            if use_v3
            else "Scheme A v2.2"
        ),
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


def _refresh_stale_event_places(
    items: list[MediaItem],
    geocoder: CachedReverseGeocoder | None = None,
) -> None:
    """Upgrade legacy utility/minor event place names via VLM sign fusion and optional v4 geocoder lookup."""
    groups: dict[str, list[MediaItem]] = defaultdict(list)
    for it in items:
        if it.is_kept_media and it.event_group_id and not it.is_home and not it.is_custom_place and not it.is_screenshot:
            groups[it.event_group_id].append(it)

    for _gid, members in sorted(groups.items()):
        cur_geo = next((m.geo_place_name for m in members if m.geo_place_name), "")
        needs_upgrade = (
            not cur_geo
            or is_utility_or_generic_building(cur_geo)
            or any(w in cur_geo for w in _MINOR_STALE_GEO_WORDS)
            or not is_specific_landmark_name(cur_geo)
        )
        if not needs_upgrade:
            continue

        upgraded = ""
        # 1. Offline VLM sign fusion (e.g. '東京威力科創股份' -> '新竹東京威力')
        for m in members:
            raw_h = (m.place_hint or "").strip()
            if not raw_h or raw_h in _REDUNDANT_FILENAME_SUBZONES:
                continue
            norm_h = normalize_landmark_title(raw_h)
            if (
                len(norm_h) >= 4
                and norm_h not in _REDUNDANT_FILENAME_SUBZONES
                and not is_road_or_address_only(norm_h)
                and not is_utility_or_generic_building(norm_h)
            ):
                if norm_h == "東京威力" and (
                    any(24.70 < (x.lat or 0.0) < 24.85 for x in members)
                    or "新竹" in cur_geo
                    or "科園" in cur_geo
                ):
                    upgraded = "新竹東京威力"
                else:
                    upgraded = norm_h
                break

        # 2. Optional live/cached v4 geocoder refresh for minor pavilions ('故事館' -> '台北美術館', '後樂園' -> '故宮博物院')
        if not upgraded and geocoder is not None:
            gps_pts = [(m.lat, m.lon) for m in members if m.lat is not None and m.lon is not None]
            if gps_pts:
                rep_lat = float(median([p[0] for p in gps_pts if p[0] is not None]))
                rep_lon = float(median([p[1] for p in gps_pts if p[1] is not None]))
                resolved = geocoder.resolve(rep_lat, rep_lon)
                if resolved and not is_utility_or_generic_building(resolved):
                    upgraded = resolved

        if upgraded:
            for m in members:
                if not m.is_home and not m.is_custom_place:
                    m.geo_place_name = upgraded
                    m.place_name = upgraded


def _repair_cached_event_group_splits(items: list[MediaItem], rules: OrganizerRules) -> None:
    """Split legacy cross-hour no-GPS event merges (>=2.5h gap) and bridge indoor GPS-dropout shots
    to adjacent same-venue GPS shots within <=35 minutes (e.g. 11:53 拉繩索 -> 12:02 台灣科學教育館).
    """
    no_gps_gap = min(rules.gap_hours_new_trip * 3600.0, 2.5 * 3600.0)
    by_gid: dict[str, list[MediaItem]] = defaultdict(list)
    for it in items:
        if it.is_kept_media and it.event_group_id and not it.is_home and not it.is_screenshot:
            by_gid[it.event_group_id].append(it)

    split_counter = 0
    for gid, members in list(by_gid.items()):
        ordered = sorted(members, key=lambda x: (x.taken_at or "9999", x.relative_path))
        if len(ordered) < 2:
            continue
        sub_idx = 0
        prev_dt: datetime | None = None
        prev_has_gps = False
        for m in ordered:
            dt = _parse_dt(m.taken_at)
            has_gps = m.lat is not None and m.lon is not None
            if prev_dt is not None and dt is not None:
                if (not has_gps or not prev_has_gps) and (dt - prev_dt).total_seconds() >= no_gps_gap:
                    sub_idx += 1
                    split_counter += 1
            if sub_idx > 0:
                m.event_group_id = f"{gid}_S{sub_idx}"
                if not has_gps:
                    m.geo_place_name = ""
                    m.place_name = ""
            prev_dt = dt
            prev_has_gps = has_gps

    # Bridge no-GPS outing items (including newly un-flagged laugh shots or indoor museum shots) to adjacent <=35m GPS group
    gps_anchors = [
        (it, _parse_dt(it.taken_at))
        for it in items
        if it.is_kept_media
        and not it.is_home
        and not it.is_screenshot
        and not it.is_family_issue
        and it.event_group_id
        and it.geo_place_name
        and it.lat is not None
        and _parse_dt(it.taken_at) is not None
    ]
    for it in items:
        if (
            not it.is_kept_media
            or it.is_home
            or it.is_screenshot
            or it.is_family_issue
            or it.vehicle_name
            or it.lat is not None
        ):
            continue
        dt = _parse_dt(it.taken_at)
        if dt is None:
            continue
        best_anc: MediaItem | None = None
        best_gap = float("inf")
        for anc, a_dt in gps_anchors:
            assert a_dt is not None
            gap = abs((dt - a_dt).total_seconds())
            if gap <= 35 * 60.0 and gap < best_gap:
                best_gap = gap
                best_anc = anc
        if best_anc is not None:
            it.event_group_id = best_anc.event_group_id
            it.geo_place_name = best_anc.geo_place_name
            it.place_name = best_anc.place_name
            it.is_other_home = False


def reapply_roster_and_rebuild_plan(
    items: list[MediaItem],
    working_dir: Path,
    rules: OrganizerRules,
    batch_id: str,
    vehicle_cluster_overrides: dict[str, tuple[str, bool]] | None = None,
    geocoder: CachedReverseGeocoder | None = None,
) -> dict:
    """Instant (<0.2s) re-mapping of family member names, 2-wheeler names & Option A single-home routing!"""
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
                if it.vehicle_tier == 0:
                    it.vehicle_tier = 2
            elif not is_own:
                it.vehicle_name = ""

    # Apply domain consistency & error-correction guards retroactively on cached items
    suppress_outing_laugh_cry_false_positives(items, child_term=rules.child_term)
    isolate_private_home_no_gps_activities(items, rules=rules)

    # Ensure unnamed hero motorcycle clusters get paint-unified or fallback own-bike names, then propagate riding sessions
    by_vcid: dict[str, list[MediaItem]] = defaultdict(list)
    for it in items:
        if it.vehicle_cluster_id and not it.is_exact_dup and not it.is_near_dup:
            by_vcid[it.vehicle_cluster_id].append(it)
    color_to_named: dict[str, str] = {}
    vcid_color: dict[str, str] = {}
    for vcid, members in sorted(by_vcid.items()):
        if vcid in v_map and not v_map[vcid][1]:
            continue
        ranked = sorted(members, key=lambda m: -m.yolo_vehicle_area_ratio)
        cols = [infer_item_bike_paint_color(m, working_dir) for m in ranked[:3]]
        cols = [c for c in cols if c != "other"]
        col = cols[0] if cols else "other"
        vcid_color[vcid] = col
        existing_name = next((m.vehicle_name for m in members if m.vehicle_name), "")
        if existing_name and col != "other" and not existing_name.startswith("自家"):
            color_to_named.setdefault(col, existing_name)

    for vcid, members in sorted(by_vcid.items()):
        if vcid in v_map and not v_map[vcid][1]:
            continue
        existing_name = next((m.vehicle_name for m in members if m.vehicle_name), "")
        col = vcid_color.get(vcid, "other")
        if (not existing_name or existing_name.startswith("自家")) and col in color_to_named:
            for m in members:
                m.vehicle_name = color_to_named[col]
                if m.vehicle_tier == 0:
                    m.vehicle_tier = 3
        elif not existing_name:
            max_area = max((m.yolo_vehicle_area_ratio for m in members), default=0.0)
            has_faces = any((m.person_names_json and m.person_names_json != "[]") for m in members)
            if max_area >= 0.22 and not has_faces and len(members) >= 2:
                has_sport = any("跑車" in (m.subject_tag or "") for m in members)
                fb = "自家紅跑車" if (col == "red" and has_sport) else ("自家紅檔車" if col == "red" else ("自家白街車" if col == "white" else "自家愛車"))
                for m in members:
                    m.vehicle_name = fb
                    m.vehicle_tier = 3

    propagate_two_wheeler_riding_sessions(items, working_dir, rules=rules)
    _repair_cached_event_group_splits(items, rules=rules)
    _refresh_stale_event_places(items, geocoder=geocoder)

    return run_build_preview_plan_stage(
        batch_id=batch_id,
        items=items,
        working_dir=working_dir,
        rules=rules,
        all_gpu_stages_complete=True,
    )
