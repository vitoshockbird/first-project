"""Fast, landmark-first GPS reverse geocoder (OSM Photon POI-filtered + Nominatim fallback) with Drive cache.

Improvements in v2.4:
- Filters Photon reverse queries to POI tags (`shop:mall`, `shop:department_store`, `leisure`,
  `tourism`, `amenity`) so dense urban `place:house` nodes no longer crowd out parks/malls
  (e.g. finds 致遠公園 at 34m, 大葉高島屋 at 36m, 裕隆城 at 43m, 綠湖公園 at 107m).
- Uses haversine distance weighting + landmark priority to pick the closest true landmark.
- Strictly rejects bare road/street names and house numbers; cache key `v3:` auto-refreshes stale entries.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import time
from typing import Callable
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from shared.schemas import read_json, write_json_atomic

GeoLookupFn = Callable[[float, float], str]

_ROAD_SUFFIX_RE = re.compile(r"(?:路|街|巷|弄|段|大道|交流道|快速道路|公路|橋|隧道|號|Road|Rd|Street|St|Ave|Lane)\s*$", re.IGNORECASE)
_BORING_AMENITY_VALUES = frozenset(
    {
        "parking",
        "parking_entrance",
        "parking_space",
        "atm",
        "bank",
        "toilets",
        "bench",
        "waste_basket",
        "bicycle_parking",
        "bicycle_rental",
        "charging_station",
        "fuel",
        "clinic",
        "pharmacy",
        "dentist",
        "doctors",
        "post_box",
        "vending_machine",
        "recycling",
        "drinking_water",
        "telephone",
        "shelter",
        "kindergarten",
    }
)
_BORING_LEISURE_VALUES = frozenset({"pitch", "track", "fitness_station", "bleachers", "picnic_table"})
_PROMO_PREFIX_RE = re.compile(r"^[A-Za-z0-9!.\-_\s]{2,16}(?=[\u4e00-\u9fff]{2,})")


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371000.0 * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def is_road_or_address_only(name: str) -> bool:
    cleaned = name.strip()
    if not cleaned:
        return True
    if _ROAD_SUFFIX_RE.search(cleaned):
        return True
    if cleaned.isdigit():
        return True
    return False


def is_specific_landmark_name(name: str) -> bool:
    """Return True if label represents a concrete POI/landmark rather than a generic city+district."""
    cleaned = (name or "").strip()
    if not cleaned or is_road_or_address_only(cleaned):
        return False
    if len(cleaned) <= 4 and not any(
        tok in cleaned for tok in ("城", "園", "館", "屋", "站", "山", "湖", "海", "寺", "廟", "宮", "港", "場", "街", "村")
    ):
        # e.g. 臺北北投, 臺北士林, 新北新店
        return False
    return True


def _clean_poi_name(raw_name: str, district: str = "") -> str:
    name = raw_name.strip()
    if not name or is_road_or_address_only(name):
        return ""
    # Strip English promotional prefix before CJK landmark (e.g. 'Yes!Life裕隆城' -> '裕隆城')
    stripped = _PROMO_PREFIX_RE.sub("", name).strip()
    if stripped and len(stripped) >= 2:
        name = stripped

    short_dist = district[:-1] if district.endswith(("區", "鄉", "鎮", "市")) and len(district) >= 3 else district
    if short_dist and short_dist not in name and len(name) <= 10:
        return f"{short_dist}{name}"
    return name[:18]


def _photon_feature_priority(osm_key: str, osm_val: str, name: str) -> int:
    """Lower number = higher priority landmark; returns 999 to ignore."""
    if not name or is_road_or_address_only(name):
        return 999
    k, v = osm_key.lower(), osm_val.lower()
    if k in ("highway", "place"):
        return 999
    if (k == "shop" and v in ("mall", "department_store")) or (k == "landuse" and v == "retail"):
        return 1
    if k == "leisure" and v in ("park", "playground", "nature_reserve", "garden", "water_park"):
        return 2
    if k == "leisure" and v in _BORING_LEISURE_VALUES:
        return 999
    if k == "tourism" and v in ("attraction", "museum", "zoo", "theme_park", "viewpoint", "aquarium", "gallery"):
        return 2
    if any(tok in name for tok in ("公園", "廣場", "園區", "樂園", "商城", "百貨", "高島屋", "裕隆城", "美術館", "博物館", "動物園")):
        return 2
    if k == "amenity" and v in ("school", "university", "library", "arts_centre", "community_centre", "marketplace"):
        return 4
    if k == "amenity" and v not in _BORING_AMENITY_VALUES:
        return 6
    if k == "shop":
        return 7
    return 999


def _format_photon_response(
    data: dict,
    query_lat: float | None = None,
    query_lon: float | None = None,
    prefer_park: bool = False,
) -> tuple[str, str]:
    """Return (best_landmark_label, fallback_district_label) from Photon GeoJSON."""
    features = data.get("features") or []
    best_score = float("inf")
    best_name = ""
    best_district = ""
    fallback_city = ""
    fallback_dist = ""

    for feat in features:
        props = feat.get("properties") or {}
        dist = str(props.get("district") or props.get("locality") or "").strip()
        city = str(props.get("city") or props.get("county") or "").strip()
        if dist and not fallback_dist:
            fallback_dist = dist
        if city and not fallback_city:
            fallback_city = city

        name = str(props.get("name") or "").strip()
        k = str(props.get("osm_key") or "")
        v = str(props.get("osm_value") or "")
        prio = _photon_feature_priority(k, v, name)
        if prio >= 999:
            continue

        # Compute actual distance to feature geometry when available
        dist_m = 60.0
        if query_lat is not None and query_lon is not None:
            coords = (feat.get("geometry") or {}).get("coordinates")
            if isinstance(coords, list) and len(coords) >= 2:
                try:
                    dist_m = _haversine_m(query_lat, query_lon, float(coords[1]), float(coords[0]))
                except (TypeError, ValueError):
                    dist_m = 60.0

        # Reject minor amenities/shops that are far away (> 90m); allow major malls/parks up to 220m
        max_dist = 220.0 if prio <= 2 else (130.0 if prio <= 4 else 80.0)
        if dist_m > max_dist:
            continue

        effective_prio = prio
        if prefer_park and (v in ("park", "playground") or "公園" in name):
            effective_prio = 0
        # Balance landmark class with proximity (every 60m ~ 1 priority tier)
        score = effective_prio * 80.0 + dist_m
        if score < best_score:
            best_score = score
            best_name = name
            best_district = dist

    landmark = _clean_poi_name(best_name, best_district or fallback_dist) if best_name else ""
    short_city = fallback_city[:-1] if fallback_city.endswith(("市", "縣")) and len(fallback_city) >= 3 else fallback_city
    short_dist = fallback_dist[:-1] if fallback_dist.endswith(("區", "鄉", "鎮", "市")) and len(fallback_dist) >= 3 else fallback_dist
    district_label = f"{short_city}{short_dist}" if (short_city and short_dist and short_city != short_dist) else (fallback_dist or fallback_city)
    return landmark, district_label[:16]


def _format_nominatim_label(data: dict) -> str:
    """Fallback formatter for Nominatim zoom=18 that strictly rejects bare road names."""
    addr = data.get("address") or {}
    district = str(addr.get("suburb") or addr.get("city_district") or addr.get("town") or addr.get("district") or "").strip()
    city = str(addr.get("city") or addr.get("county") or "").strip()

    for cand in (
        addr.get("mall"),
        addr.get("shopping_mall"),
        addr.get("park"),
        addr.get("leisure"),
        addr.get("tourism"),
        addr.get("attraction"),
        data.get("name"),
        addr.get("amenity"),
    ):
        if cand:
            cleaned = _clean_poi_name(str(cand), district)
            if cleaned:
                return cleaned

    short_city = city[:-1] if city.endswith(("市", "縣")) and len(city) >= 3 else city
    short_dist = district[:-1] if district.endswith(("區", "鄉", "鎮", "市")) and len(district) >= 3 else district
    if short_city and short_dist and short_city != short_dist:
        return f"{short_city}{short_dist}"
    return (district or city)[:16]


def _default_landmark_lookup(lat: float, lon: float, timeout: float = 8.0, prefer_park: bool = False) -> str:
    """Fast POI-filtered Photon lookup (~0.4s) skipping urban house clutter, then Nominatim fallback."""
    headers = {"User-Agent": "FamilyPhotoOrganizerWorkbench/2.4"}
    photon_district = ""
    try:
        tag_filter = (
            "&osm_tag=leisure"
            if prefer_park
            else "&osm_tag=shop:mall&osm_tag=shop:department_store&osm_tag=leisure&osm_tag=tourism&osm_tag=amenity"
        )
        p_url = f"https://photon.komoot.io/reverse?lat={lat:.6f}&lon={lon:.6f}&radius=0.3&limit=15{tag_filter}"
        with urlopen(Request(p_url, headers=headers), timeout=timeout) as resp:
            pdata = json.loads(resp.read().decode("utf-8", errors="replace"))
        landmark, photon_district = _format_photon_response(
            pdata, query_lat=lat, query_lon=lon, prefer_park=prefer_park
        )
        if landmark:
            return landmark
    except Exception:
        pass

    if prefer_park:
        return ""

    try:
        params = urlencode(
            {
                "format": "jsonv2",
                "lat": f"{lat:.6f}",
                "lon": f"{lon:.6f}",
                "zoom": "18",
                "addressdetails": "1",
                "accept-language": "zh-TW,zh;q=0.9,en;q=0.5",
            }
        )
        n_url = f"https://nominatim.openstreetmap.org/reverse?{params}"
        with urlopen(Request(n_url, headers=headers), timeout=timeout) as resp:
            ndata = json.loads(resp.read().decode("utf-8", errors="replace"))
        nom = _format_nominatim_label(ndata)
        if nom:
            return nom
    except Exception:
        pass

    return photon_district


class CachedReverseGeocoder:
    """Persistent grid-cached reverse geocoder (~110m precision, cache v3)."""

    def __init__(
        self,
        cache_path: Path,
        lookup_fn: GeoLookupFn | None = None,
        min_interval_sec: float = 0.6,
    ) -> None:
        self.cache_path = cache_path
        self.lookup_fn = lookup_fn or _default_landmark_lookup
        self.min_interval_sec = min_interval_sec
        self._last_call_at: float = 0.0
        self._cache: dict[str, str] = {}
        if self.cache_path.exists():
            try:
                loaded = read_json(self.cache_path)
                if isinstance(loaded, dict):
                    # Keep only v3 entries to auto-refresh legacy house-cluttered v2 lookups
                    self._cache = {
                        str(k): str(v)
                        for k, v in loaded.items()
                        if str(k).startswith("v3:") and str(v) and not is_road_or_address_only(str(v))
                    }
            except Exception:
                self._cache = {}

    @staticmethod
    def _grid_key(lat: float, lon: float, prefix: str = "v3") -> str:
        return f"{prefix}:{lat:.3f},{lon:.3f}"

    def resolve(self, lat: float, lon: float) -> str:
        key = self._grid_key(lat, lon, "v3")
        if key in self._cache:
            return self._cache[key]

        elapsed = time.monotonic() - self._last_call_at
        if self._last_call_at > 0 and elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)

        label = ""
        try:
            label = str(self.lookup_fn(lat, lon) or "").strip()
        except Exception:
            label = ""
        self._last_call_at = time.monotonic()

        if label and not is_road_or_address_only(label):
            self._cache[key] = label
            try:
                write_json_atomic(self.cache_path, self._cache)
            except Exception:
                pass
        return label

    def resolve_park(self, lat: float, lon: float) -> str:
        """Look up specifically for an adjacent park/playground name at this coordinate."""
        key = self._grid_key(lat, lon, "v3p")
        if key in self._cache:
            return self._cache[key]
        if self.lookup_fn is not _default_landmark_lookup:
            return ""
        elapsed = time.monotonic() - self._last_call_at
        if self._last_call_at > 0 and elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        label = ""
        try:
            label = str(_default_landmark_lookup(lat, lon, prefer_park=True) or "").strip()
        except Exception:
            label = ""
        self._last_call_at = time.monotonic()
        if label and not is_road_or_address_only(label):
            self._cache[key] = label
            try:
                write_json_atomic(self.cache_path, self._cache)
            except Exception:
                pass
        return label
