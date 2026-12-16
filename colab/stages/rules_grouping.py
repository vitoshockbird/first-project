"""S4: Location/Home resolution, 4-Layer Two-Wheeler High-Turnover Ownership Funnel
(Folder Anchor -> Visual/Temporal Same-Bike Propagation -> Anti-Bike-Show Ownership Clustering),
Family Issues path protection, and Spatial/Temporal Event Clustering (v3.1)."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import median

from PIL import Image, ImageOps

from colab.stages.dedupe_quality import _compare_thumb_path
from colab.stages.face_clustering import cosine_similarity
from colab.stages.geocoder import CachedReverseGeocoder
from colab.stages.scan_metadata import save_resized_thumb
from shared.constants import DIR_THUMBS_VEHICLES, FILE_VEHICLE_DISCOVERY, FILE_VEHICLE_ROSTER
from shared.rules_config import GeoPlace, OrganizerRules
from shared.schemas import MediaItem, VehicleClusterInfo, read_json, write_json_atomic

_GENERIC_DATE_FOLDER_RE = re.compile(r"^(?:19|20)\d{2}(?:[-_]?(?:0[1-9]|1[0-2]))?(?:[-_]?(?:0[1-9]|[12]\d|3[01]))?$")

# Heuristic regex for folder names written as bike/scooter models even if not yet in bike_garage!
_AUTO_BIKE_FOLDER_MODEL_RE = re.compile(
    r"(?i)\b(?:cbr\d+|cb\d+r?|mt[-_]?\d+|yzf[-_]?r\d+|ninja\s*\d*|zx[-_]?\d+r?|z\d{3,4}|"
    r"sv\d+|gsx[-_]?r?\d+|tuono\s*\d*|rs\d{3}|duke\s*\d+|rc\d{3}|trident\s*660|daytona\s*\d+|"
    r"xmax|tmax|nmax|bws|force\s*2?\.?0?|smax|augur|勁戰|六代戰|五代戰|drg\s*bt?|mmbcu|曼巴|"
    r"jet\s*s[lr]?|fiddle|krv|rts\s*\d*|racing\s*s?|雷霆|新名流|大地名流|gogoro|vespa|偉士牌|"
    r"ct125|monkey\s*125|msx\s*125|grom|crf\d+|adv\s*\d+|forza\s*\d+|rebel\s*\d+|cl\d{3})\b"
)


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
    """Tier 1: match two-wheeler model against garage aliases OR recognizable scooter/motorcycle folder names."""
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
        # Dynamic recognition if user named a folder after a new scooter/bike model not yet in garage!
        m = _AUTO_BIKE_FOLDER_MODEL_RE.search(folder)
        if m:
            return m.group(0).strip().upper()
    return ""


def _yolo_qualifies_vehicle(item: MediaItem, rules: OrganizerRules) -> bool:
    if rules.two_wheeler_only and item.yolo_vehicle_label and item.yolo_vehicle_label != "motorcycle":
        return False
    return (
        item.yolo_has_vehicle
        and item.yolo_vehicle_conf >= rules.vehicle_conf_threshold
        and item.yolo_vehicle_area_ratio >= rules.vehicle_min_area_ratio
    )


def _parse_sig(item: MediaItem) -> list[float]:
    if not item.vehicle_signature_json or item.vehicle_signature_json == "[]":
        return []
    try:
        raw = json.loads(item.vehicle_signature_json)
        return [float(x) for x in raw] if isinstance(raw, list) else []
    except Exception:
        return []


def _load_vehicle_roster_overrides(models_dir: Path | None) -> dict[str, tuple[str, bool]]:
    """Return {cluster_id: (assigned_bike_name, confirmed_own_bike)} from Drive models/vehicle_roster.json."""
    if models_dir is None:
        return {}
    p = models_dir / FILE_VEHICLE_ROSTER
    if not p.exists():
        return {}
    try:
        raw = read_json(p)
        if isinstance(raw, dict):
            out: dict[str, tuple[str, bool]] = {}
            for cid, val in raw.items():
                if isinstance(val, dict):
                    out[str(cid)] = (str(val.get("name", "")), bool(val.get("confirmed_own_bike", True)))
                elif isinstance(val, str):
                    out[str(cid)] = (val, True)
            return out
    except Exception:
        pass
    return {}


def run_rules_and_grouping_stage(
    items: list[MediaItem],
    photos_root: Path,
    working_dir: Path,
    rules: OrganizerRules,
    geocoder: CachedReverseGeocoder | None = None,
    models_dir: Path | None = None,
) -> list[MediaItem]:
    """Apply location, home, family_issues protection, 4-Layer Two-Wheeler Funnel, and event grouping."""
    ignore_set = {f.strip().lower() for f in rules.ignore_folder_names}
    keywords_lower = [k.strip().lower() for k in rules.keywords_in_path if k.strip()]
    vehicle_roster_map = _load_vehicle_roster_overrides(models_dir)

    # 1. Location, home inference, path-based family_issues, and Tier-1 folder vehicle match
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

        if not item.is_screenshot:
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

        if not item.is_exact_dup and not item.is_near_dup and not item.is_screenshot:
            t1_bike = _match_tier1_vehicle_from_path(item.relative_path, rules, ignore_set)
            if t1_bike:
                item.vehicle_name = t1_bike
                item.vehicle_tier = 1

    # 2. Tier-2 Two-Wheeler Inheritance:
    #    (a) Same calendar day or +-12h of confirmed Tier-1 bike + YOLO motorcycle hit
    #    (b) Visual Paint/Shape Appearance Match (>= vehicle_visual_sim_threshold) within +-90 days of Tier-1 bike!
    tier1_anchors: list[tuple[datetime | None, str, list[float]]] = []
    for item in items:
        if item.vehicle_tier == 1 and item.vehicle_name:
            tier1_anchors.append((_parse_dt(item.taken_at), item.vehicle_name, _parse_sig(item)))

    neighbor_secs = rules.vehicle_neighbor_hours * 3600.0
    ownership_era_secs = 90.0 * 86400.0
    vis_thresh = rules.vehicle_visual_sim_threshold

    for item in items:
        if item.is_exact_dup or item.is_near_dup or item.is_screenshot or item.vehicle_tier > 0:
            continue
        if not _yolo_qualifies_vehicle(item, rules):
            continue
        dt = _parse_dt(item.taken_at)
        sig = _parse_sig(item)
        best_bike = ""
        best_score = -1.0

        for anchor_dt, bike_name, anchor_sig in tier1_anchors:
            # Temporal neighbor match (same day or +-12h)
            if dt is not None and anchor_dt is not None:
                delta = abs((dt - anchor_dt).total_seconds())
                same_day = dt.date() == anchor_dt.date()
                if same_day or delta <= neighbor_secs:
                    score = 2.0 - (delta / max(1.0, neighbor_secs))
                    if score > best_score:
                        best_score = score
                        best_bike = bike_name
                        continue
                # Visual appearance match across high-turnover ownership era (<= 90 days)
                if sig and anchor_sig and delta <= ownership_era_secs:
                    sim = cosine_similarity(sig, anchor_sig)
                    if sim >= max(0.84, vis_thresh) and sim > best_score:
                        best_score = sim
                        best_bike = bike_name

        if best_bike:
            item.vehicle_name = best_bike
            item.vehicle_tier = 2

    # 3. Anti-Bike-Show & Anti-Background-Scooter Check + Visual/Temporal Ownership Clustering
    # Pre-check coarse 1-hour windows: ignore small background scooters (< 18% frame area) inside family/kid outings!
    all_dated_candidates = sorted(
        [it for it in items if not it.is_exact_dup and not it.is_near_dup and not it.is_screenshot],
        key=lambda x: (x.taken_at or "9999", x.relative_path),
    )

    def _is_incidental_background_scooter(cand: MediaItem) -> bool:
        if cand.yolo_vehicle_area_ratio >= 0.20:
            return False
        # If this shot itself has recognized/detected family faces and bike is < 20% of frame, bike is background
        if cand.face_count > 0 and cand.yolo_vehicle_area_ratio < 0.18:
            return True
        c_dt = _parse_dt(cand.taken_at)
        if c_dt is None:
            return False
        peers = [
            p
            for p in all_dated_candidates
            if (p_dt := _parse_dt(p.taken_at)) is not None and abs((p_dt - c_dt).total_seconds()) <= 3600.0
        ]
        if len(peers) >= 4:
            face_peers = sum(1 for p in peers if p.face_count > 0)
            hero_bike_peers = sum(1 for p in peers if p.yolo_has_vehicle and p.yolo_vehicle_area_ratio >= 0.20)
            if face_peers >= 2 and hero_bike_peers == 0:
                return True
        return False

    unmatched_vehicles = [
        it
        for it in items
        if not it.is_exact_dup
        and not it.is_near_dup
        and not it.is_screenshot
        and it.vehicle_tier == 0
        and _yolo_qualifies_vehicle(it, rules)
        and not _is_incidental_background_scooter(it)
    ]
    unmatched_vehicles.sort(key=lambda x: (x.taken_at or "9999", x.relative_path))

    # Detect motorcycle show / parking-lot gathering bursts (>= 5 visually diverse bikes within 2 hours)
    bike_show_paths: set[str] = set()
    for i, pivot in enumerate(unmatched_vehicles):
        p_dt = _parse_dt(pivot.taken_at)
        p_sig = _parse_sig(pivot)
        if p_dt is None or not p_sig or pivot.is_home:
            continue
        window_peers = [
            other
            for other in unmatched_vehicles
            if (o_dt := _parse_dt(other.taken_at)) is not None and abs((o_dt - p_dt).total_seconds()) <= 7200.0
        ]
        if len(window_peers) >= 5:
            # Count how many distinct paint/shape clusters exist in this 2-hour window
            distinct_sigs: list[list[float]] = []
            for peer in window_peers:
                ps = _parse_sig(peer)
                if not ps:
                    continue
                if not any(cosine_similarity(ps, ds) >= 0.76 for ds in distinct_sigs):
                    distinct_sigs.append(ps)
            if len(distinct_sigs) >= 4:
                for peer in window_peers:
                    bike_show_paths.add(peer.relative_path)

    own_candidates = [it for it in unmatched_vehicles if it.relative_path not in bike_show_paths]

    # Cluster by visual paint/shape similarity + ownership window (default 45 days)
    window_secs = rules.vehicle_tier3_window_days * 86400.0
    v_clusters: list[list[MediaItem]] = []
    v_centroids: list[list[float]] = []

    for cand in own_candidates:
        c_dt = _parse_dt(cand.taken_at)
        c_sig = _parse_sig(cand)
        matched_idx = -1
        best_sim = -1.0

        for idx_c, members in enumerate(v_clusters):
            last_dt = _parse_dt(members[-1].taken_at)
            time_ok = (c_dt is not None and last_dt is not None and abs((c_dt - last_dt).total_seconds()) <= window_secs)
            if not time_ok:
                continue
            cent = v_centroids[idx_c]
            if c_sig and cent:
                sim = cosine_similarity(c_sig, cent)
                # Tight temporal proximity (<= 3 days) allows slightly wider angle variation; longer gap requires high paint match
                min_req = (vis_thresh - 0.08) if abs((c_dt - last_dt).total_seconds()) <= 3 * 86400.0 else vis_thresh
                if sim >= min_req and sim > best_sim:
                    best_sim = sim
                    matched_idx = idx_c
            elif abs((c_dt - last_dt).total_seconds()) <= 3 * 86400.0:
                matched_idx = idx_c
                break

        if matched_idx >= 0:
            v_clusters[matched_idx].append(cand)
            if c_sig and v_centroids[matched_idx]:
                # Smoothly update cluster paint signature
                prev_c = v_centroids[matched_idx]
                merged = [0.75 * a + 0.25 * b for a, b in zip(prev_c, c_sig)]
                norm = math.sqrt(sum(x * x for x in merged)) or 1.0
                v_centroids[matched_idx] = [x / norm for x in merged]
        else:
            v_clusters.append([cand])
            v_centroids.append(c_sig)

    cluster_seq = 0
    discovered_v_clusters: list[VehicleClusterInfo] = []
    for idx_c, cluster in enumerate(v_clusters):
        distinct_days = {
            dt.date()
            for m in cluster
            if (dt := _parse_dt(m.taken_at)) is not None
        }
        if len(cluster) >= rules.vehicle_tier3_min_series or len(distinct_days) >= rules.vehicle_tier3_min_days:
            cluster_seq += 1
            cid = f"VEH_CLU_{cluster_seq:03d}"
            roster_hit = vehicle_roster_map.get(cid)
            if roster_hit and not roster_hit[1]:
                # User explicitly unchecked this cluster ("非自家車")
                continue
            assigned_bike_name = roster_hit[0].strip() if roster_hit else ""
            for member in cluster:
                member.vehicle_cluster_id = cid
                if assigned_bike_name:
                    member.vehicle_name = assigned_bike_name
                    member.vehicle_tier = 2
                else:
                    member.vehicle_tier3_candidate = True

            sorted_days = sorted(str(d) for d in distinct_days)
            span_txt = (
                f"{sorted_days[0]} ~ {sorted_days[-1]}"
                if len(sorted_days) >= 2
                else (sorted_days[0] if sorted_days else "未定日期")
            )
            thumbs: list[str] = []
            for m in sorted(cluster, key=lambda x: (-x.yolo_vehicle_area_ratio, x.relative_path))[:4]:
                stem = hashlib.sha1(m.relative_path.encode("utf-8")).hexdigest()[:14]
                rel_vt = f"{DIR_THUMBS_VEHICLES}/{stem}.jpg"
                if (working_dir / rel_vt).exists():
                    thumbs.append(rel_vt)
                elif m.grid_thumb_rel:
                    thumbs.append(m.grid_thumb_rel)
            discovered_v_clusters.append(
                VehicleClusterInfo(
                    cluster_id=cid,
                    occurrence_count=len(cluster),
                    distinct_days=max(1, len(distinct_days)),
                    date_span=span_txt,
                    inferred_name=assigned_bike_name,
                    sample_thumbs=thumbs,
                    centroid_signature=[round(x, 4) for x in v_centroids[idx_c][:24]],
                    confirmed_own_bike=True,
                )
            )

    if discovered_v_clusters:
        write_json_atomic(working_dir / FILE_VEHICLE_DISCOVERY, [vc.to_dict() for vc in discovered_v_clusters])

    # 4. Determine kept_media (protecting family_issues & favorited items; isolating duplicates/bursts/live companions)
    for item in items:
        if item.is_exact_dup or item.is_near_dup or item.is_live_companion:
            item.is_kept_media = False
        elif item.is_family_issue or item.is_favorited:
            item.is_kept_media = True
        elif item.is_screenshot:
            item.is_kept_media = not item.is_temp_junk
        elif item.media_type == "video":
            item.is_kept_media = not item.is_bad_quality
        else:
            item.is_kept_media = bool(item.is_best_in_burst == 1 and not item.is_bad_quality)

    # 5. Event / life-record clustering on non-family_issue, non-screenshot, non-home kept_media
    kept_non_issue = [
        it for it in items if it.is_kept_media and not it.is_family_issue and not it.is_screenshot
    ]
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
    no_gps_gap_secs = min(gap_secs, 2.5 * 3600.0)
    spatial_split_meters = 420.0
    ev_seq = 0
    current_ev_id = ""
    prev_dt: datetime | None = None
    prev_gps: tuple[float, float] | None = None
    saw_home_since_last_outing = False

    for dt, it in dated_kept:
        if it.is_home:
            it.event_group_id = ""
            saw_home_since_last_outing = True
            prev_dt = dt
            prev_gps = None
            continue

        cur_gps = (it.lat, it.lon) if (it.lat is not None and it.lon is not None) else None
        need_new_group = False
        if not current_ev_id or prev_dt is None:
            need_new_group = True
        elif saw_home_since_last_outing:
            need_new_group = True
        else:
            delta_secs = (dt - prev_dt).total_seconds()
            if delta_secs > gap_secs:
                need_new_group = True
            elif (cur_gps is None or prev_gps is None) and delta_secs >= no_gps_gap_secs:
                # Prevent no-GPS home evening shots (e.g. bath 4.7h later) or next-morning indoor museum shots
                # (e.g. 11.8h after a midnight ride) from being absorbed into an unrelated outing!
                need_new_group = True
            elif cur_gps is not None and prev_gps is not None:
                if haversine_meters(prev_gps[0], prev_gps[1], cur_gps[0], cur_gps[1]) >= spatial_split_meters:
                    need_new_group = True

        if need_new_group:
            ev_seq += 1
            current_ev_id = f"EVT_{dt.strftime('%Y%m%d')}_{ev_seq:03d}"
            saw_home_since_last_outing = False
            prev_gps = None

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
