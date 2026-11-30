"""S4: Location/Home resolution, 3-Tier Vehicle Funnel (Tiers 1-2 + Tier-3 candidates),
Family Issues path keyword protection, and Event/Life-Record clustering."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import math
from pathlib import Path
import re
from statistics import median

from PIL import Image, ImageOps

from colab.stages.dedupe_quality import _compare_thumb_path
from colab.stages.geocoder import CachedReverseGeocoder
from colab.stages.scan_metadata import save_resized_thumb
from shared.rules_config import GeoPlace, OrganizerRules
from shared.schemas import MediaItem

_GENERIC_DATE_FOLDER_RE = re.compile(r"^(?:19|20)\d{2}(?:[-_]?(?:0[1-9]|1[0-2]))?(?:[-_]?(?:0[1-9]|[12]\d|3[01]))?$")


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters between two WGS84 coordinates."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def _match_nearest_place(lat: float, lon: float, places: list[GeoPlace]) -> GeoPlace | None:
    best_place: GeoPlace | None = None
    best_dist = float("inf")
    for place in places:
        dist = haversine_meters(lat, lon, place.lat, place.lon)
        if dist <= place.radius_meters and dist < best_dist:
            best_dist = dist
            best_place = place
    return best_place


def _parse_dt(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _is_ignored_folder(folder_name: str, ignore_set: set[str]) -> bool:
    low = folder_name.strip().lower()
    if not low or low in ignore_set:
        return True
    if _GENERIC_DATE_FOLDER_RE.match(low):
        return True
    return False


def _match_tier1_vehicle_from_path(relative_path: str, rules: OrganizerRules, ignore_set: set[str]) -> str:
    """Tier 1: match vehicle canonical name or alias against non-ignored parent folder names."""
    parts = [p for p in Path(relative_path).parts[:-1] if not _is_ignored_folder(p, ignore_set)]
    if not parts:
        return ""
    for folder in reversed(parts):
        low = folder.lower()
        for profile in rules.bike_garage:
            candidates = [profile.name.lower()] + [a.lower() for a in profile.aliases]
            for alias in candidates:
                if alias and alias in low:
                    return profile.name
    return ""


def _yolo_qualifies_vehicle(item: MediaItem, rules: OrganizerRules) -> bool:
    return (
        item.yolo_has_vehicle
        and item.yolo_vehicle_conf >= rules.vehicle_conf_threshold
        and item.yolo_vehicle_area_ratio >= rules.vehicle_min_area_ratio
    )


def run_rules_and_grouping_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    rules: OrganizerRules,
    geocoder: CachedReverseGeocoder | None = None,
) -> list[MediaItem]:
    """Apply location, home, family_issues path keywords, vehicle Tier 1/2/3-candidate, and event grouping."""
    ignore_set = {f.strip().lower() for f in rules.ignore_folder_names}
    keywords_lower = [k.strip().lower() for k in rules.keywords_in_path if k.strip()]

    # 1. Location, home inference, path-based family_issues (exempt from quality cull), Tier-1 vehicle
    for item in items:
        item.is_home = False
        item.is_other_home = False
        item.is_custom_place = False
        item.place_name = ""
        item.vehicle_name = ""
        item.vehicle_tier = 0
        item.vehicle_cluster_id = ""
        item.vehicle_tier3_candidate = False
        item.event_group_id = ""

        # Path keyword check for family_issues (runs before quality cull protection)
        low_path = item.relative_path.lower()
        matched_kw = next((kw for kw in keywords_lower if kw in low_path), "")
        if matched_kw:
            item.is_family_issue = True
            if f"path_keyword:{matched_kw}" not in item.family_issue_reason:
                item.family_issue_reason = (
                    f"{item.family_issue_reason};path_keyword:{matched_kw}"
                    if item.family_issue_reason
                    else f"path_keyword:{matched_kw}"
                )
            # Ensure crisp 960px compare thumbnail exists for review
            if item.media_type == "photo" and not item.compare_thumb_rel:
                rel_cmp, abs_cmp = _compare_thumb_path(working_dir, item.relative_path)
                src_file = photos_root / item.relative_path
                if src_file.exists():
                    try:
                        with Image.open(src_file) as im:
                            im = ImageOps.exif_transpose(im)
                            save_resized_thumb(im, abs_cmp, max_side=960, quality=84)
                        item.compare_thumb_rel = rel_cmp
                    except Exception:
                        pass

        # Location & Home
        if item.lat is not None and item.lon is not None:
            home_hit = _match_nearest_place(item.lat, item.lon, rules.home_places)
            if home_hit:
                item.is_home = True
                item.place_name = home_hit.name
            else:
                custom_hit = _match_nearest_place(item.lat, item.lon, rules.custom_places)
                if custom_hit:
                    item.is_custom_place = True
                    item.place_name = custom_hit.name
        elif rules.enable_other_home_inference and item.indoor_like:
            item.is_other_home = True
            item.place_name = "其他住家"

        # Tier-1 vehicle match from parent folder name
        if not item.is_exact_dup:
            t1_bike = _match_tier1_vehicle_from_path(item.relative_path, rules, ignore_set)
            if t1_bike:
                item.vehicle_name = t1_bike
                item.vehicle_tier = 1

    # 2. Tier-2 vehicle inheritance: same calendar day or within +-12h of confirmed Tier-1 vehicle + YOLO hit
    tier1_anchors: list[tuple[datetime, str]] = []
    for item in items:
        if item.vehicle_tier == 1 and item.vehicle_name:
            dt = _parse_dt(item.taken_at)
            if dt is not None:
                tier1_anchors.append((dt, item.vehicle_name))

    neighbor_secs = rules.vehicle_neighbor_hours * 3600.0
    for item in items:
        if item.is_exact_dup or item.vehicle_tier > 0:
            continue
        if not _yolo_qualifies_vehicle(item, rules):
            continue
        dt = _parse_dt(item.taken_at)
        if dt is None:
            continue
        best_bike = ""
        best_delta = float("inf")
        for anchor_dt, bike_name in tier1_anchors:
            delta = abs((dt - anchor_dt).total_seconds())
            same_day = dt.date() == anchor_dt.date()
            if (same_day or delta <= neighbor_secs) and delta < best_delta:
                best_delta = delta
                best_bike = bike_name
        if best_bike:
            item.vehicle_name = best_bike
            item.vehicle_tier = 2

    # 3. Tier-3 vehicle candidate clustering: >= min_series items OR >= min_days distinct days within window
    unmatched_vehicles = [
        it
        for it in items
        if not it.is_exact_dup and it.vehicle_tier == 0 and _yolo_qualifies_vehicle(it, rules)
    ]
    unmatched_vehicles.sort(key=lambda x: (x.taken_at or "9999", x.relative_path))

    window_secs = rules.vehicle_tier3_window_days * 86400.0
    v_clusters: list[list[MediaItem]] = []
    for cand in unmatched_vehicles:
        dt = _parse_dt(cand.taken_at)
        if not v_clusters or dt is None:
            v_clusters.append([cand])
            continue
        prev_dt = _parse_dt(v_clusters[-1][-1].taken_at)
        if prev_dt is not None and abs((dt - prev_dt).total_seconds()) <= window_secs:
            v_clusters[-1].append(cand)
        else:
            v_clusters.append([cand])

    cluster_seq = 0
    for cluster in v_clusters:
        distinct_days = {
            _parse_dt(m.taken_at).date()
            for m in cluster
            if _parse_dt(m.taken_at) is not None
        }
        if len(cluster) >= rules.vehicle_tier3_min_series or len(distinct_days) >= rules.vehicle_tier3_min_days:
            cluster_seq += 1
            cid = f"VEH_CLU_{cluster_seq:03d}"
            for member in cluster:
                member.vehicle_tier3_candidate = True
                member.vehicle_cluster_id = cid

    # 4. Determine kept_media (protecting path-matched family_issues from quality cull)
    for item in items:
        if item.is_exact_dup:
            item.is_kept_media = False
        elif item.is_family_issue:
            item.is_kept_media = True
        elif item.media_type == "video":
            item.is_kept_media = True
        else:
            item.is_kept_media = bool(item.is_best_in_burst == 1 and not item.is_bad_quality)

    # 5. Event / life-record clustering on non-family_issue, non-home kept_media
    # Home photos stay in life_quarter and act as natural trip boundaries between morning/afternoon outings.
    kept_non_issue = [it for it in items if it.is_kept_media and not it.is_family_issue]
    dated_kept: list[tuple[datetime, MediaItem]] = []
    undated_kept: list[MediaItem] = []
    for it in kept_non_issue:
        dt = _parse_dt(it.taken_at)
        if dt is not None:
            dated_kept.append((dt, it))
        else:
            undated_kept.append(it)

    dated_kept.sort(key=lambda pair: (pair[0], pair[1].relative_path))
    gap_secs = rules.gap_hours_new_trip * 3600.0
    spatial_split_meters = 420.0
    ev_seq = 0
    current_ev_id = ""
    prev_dt: datetime | None = None
    prev_gps: tuple[float, float] | None = None
    saw_home_since_last_outing = False

    for dt, it in dated_kept:
        if it.is_home:
            # Home shots belong in 家庭生活紀錄, never merged into an outside event folder
            it.event_group_id = ""
            saw_home_since_last_outing = True
            prev_dt = dt
            continue

        cur_gps = (it.lat, it.lon) if (it.lat is not None and it.lon is not None) else None
        need_new_group = False
        if not current_ev_id or prev_dt is None:
            need_new_group = True
        elif saw_home_since_last_outing:
            need_new_group = True
        else:
            same_day = dt.date() == prev_dt.date()
            if not same_day and (dt - prev_dt).total_seconds() > gap_secs:
                need_new_group = True
            elif same_day and cur_gps is not None and prev_gps is not None:
                if haversine_meters(prev_gps[0], prev_gps[1], cur_gps[0], cur_gps[1]) >= spatial_split_meters:
                    need_new_group = True

        if need_new_group:
            ev_seq += 1
            current_ev_id = f"EVT_{dt.strftime('%Y%m%d')}_{ev_seq:03d}"
            saw_home_since_last_outing = False

        it.event_group_id = current_ev_id
        prev_dt = dt
        if cur_gps is not None:
            prev_gps = cur_gps

    for it in undated_kept:
        if not it.is_home:
            it.event_group_id = "EVT_UNDATED"

    # 6. Auto GPS reverse-geocoding (1 lookup per non-home/non-custom event group, cached!)
    if geocoder is not None:
        groups_by_id: dict[str, list[MediaItem]] = defaultdict(list)
        for it in kept_non_issue:
            if it.event_group_id and it.event_group_id != "EVT_UNDATED":
                groups_by_id[it.event_group_id].append(it)

        group_meta: list[tuple[str, str, str, list[MediaItem]]] = []
        for gid, members in sorted(groups_by_id.items()):
            # Skip groups already matched to custom_places
            if any(m.is_custom_place for m in members):
                continue
            non_home_gps = [m for m in members if (not m.is_home) and m.lat is not None and m.lon is not None]
            if not non_home_gps:
                continue

            rep_lat = float(median([m.lat for m in non_home_gps if m.lat is not None]))
            rep_lon = float(median([m.lon for m in non_home_gps if m.lon is not None]))
            geo_label = geocoder.resolve(rep_lat, rep_lon)
            if geo_label:
                for m in members:
                    if not m.is_home and not m.is_custom_place:
                        m.geo_place_name = geo_label
                        if not m.place_name or m.place_name == "其他住家":
                            m.place_name = geo_label
                            m.is_other_home = False
                day_key = (members[0].taken_at or "")[:10]
                group_meta.append((gid, day_key, geo_label, members))

        # Re-merge consecutive same-day groups that resolved to the exact same landmark (e.g. large scenic park)
        seen_day_place: dict[tuple[str, str], str] = {}
        for gid, day_key, geo_label, members in group_meta:
            key = (day_key, geo_label)
            if day_key and geo_label and key in seen_day_place:
                target_gid = seen_day_place[key]
                for m in members:
                    m.event_group_id = target_gid
            elif day_key and geo_label:
                seen_day_place[key] = gid

    return items
