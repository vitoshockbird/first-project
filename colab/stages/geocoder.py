"""Fast, major-landmark-first GPS reverse geocoder (OSM Photon POI+Building + Nominatim) with Drive cache.

Improvements in v3.2:
- Queries Photon with POI + institutional/industrial building & office tags (`limit=30`) so major
  museums & tech campuses (`國立故宮博物院正館`, `臺北市立美術館`, `國立臺灣博物館`, `東京威力科創`)
  are never hidden by restrictive tag filters or urban street clutter.
- Multi-tier landmark ranking: Major institutions (`博物院/博物館/美術館/動物園/國家公園`, Tier 0) and
  major malls (`百貨/高島屋/裕隆城`, Tier 1) outrank adjacent minor pavilions/statues (`故事館/後樂園/節孝坊/銅牛`, Tier 4).
- Strict utility blacklist (`拖吊場`, `停車場`, `郵局`, `派出所`, `公車站`, `販賣機`, generic commercial `*大樓/*大廈`).
- Normalizes verbose official titles into crisp album labels (`臺北市立美術館` -> `台北美術館`,
  `國立故宮博物院正館` -> `故宮博物院`, `國立臺灣博物館` -> `台灣博物館`, `東京威力科創` in 新竹市 -> `新竹東京威力`).
- Cache key `v4:` auto-refreshes stale `v3:` Drive cache entries seamlessly.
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

_ROAD_SUFFIX_RE = re.compile(
    r"(?:路|街|巷|弄|段|大道|交流道|快速道路|公路|橋|隧道|地下道|號|Road|Rd|Street|St|Ave|Lane)\s*$",
    re.IGNORECASE,
)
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
        "post_office",
        "police",
        "fire_station",
        "vending_machine",
        "recycling",
        "drinking_water",
        "telephone",
        "shelter",
        "kindergarten",
        "bus_station",
    }
)
_BORING_LEISURE_VALUES = frozenset({"pitch", "track", "fitness_station", "bleachers", "picnic_table"})
_UTILITY_BLACKLIST_WORDS = (
    "拖吊場",
    "停車場",
    "停車塔",
    "加油站",
    "充電站",
    "郵局",
    "中華郵政",
    "派出所",
    "警局",
    "消防",
    "垃圾",
    "回收",
    "公廁",
    "廁所",
    "販賣機",
    "捐血",
    "補習班",
    "留學",
    "美語",
    "英語",
    "心算",
    "公職",
    "義塾",
    "助聽器",
    "藥局",
    "診所",
    "人壽",
    "金融控股",
    "合作金庫",
    "銀行",
    "婦女會",
    "投資台灣",
    "永慶房屋",
    "信義房屋",
    "住商不動產",
    "地檢署",
    "地政事務所",
    "蝦皮店到店",
    "直營門市",
)
_GENERIC_TOWER_RE = re.compile(r"(?:商業大樓|聯合大廈|辦公大樓|住商大樓|企業大樓|摩天大樓|大樓|大廈|社區|公寓|華廈|新村)$")
_SUB_BUILDING_SUFFIX_RE = re.compile(r"(?:正館|本館|主館|第一展覽館|第二展覽館|[A-Z]棟)$")
_TRAILING_PAREN_NOTE_RE = re.compile(r"\s*[(\[（【][^)\]）】]*[)\]）】]?\s*$")
_CORP_TAIL_RE = re.compile(r"(?:科創)?(?:股份有限公司|有限公司|股份)$")
_PROMO_PREFIX_RE = re.compile(r"^[A-Za-z0-9!.\-_\s]{2,16}(?=[\u4e00-\u9fff]{2,})")
_LEADING_PAREN_RE = re.compile(r"^[(\[（【][^)\]）】]{1,8}[)\]）】]")

_MAJOR_INSTITUTION_WORDS = (
    "博物院",
    "博物館",
    "美術館",
    "動物園",
    "海生館",
    "水族館",
    "科教館",
    "科學教育館",
    "科博館",
    "天文館",
    "國家公園",
    "主題樂園",
    "兒童新樂園",
    "紀念堂",
    "國家攝影文化中心",
)
_MINOR_SUBFEATURE_WORDS = (
    "故事館",
    "後樂園",
    "節孝坊",
    "銅牛",
    "舊址",
    "蒸汽車頭",
    "騰雲號",
    "石器區",
    "後院",
    "水池",
    "教育中心",
    "紀念碑",
    "水族廣場",
    "地下街",
    "休息室",
)
_KNOWN_REGION_PREFIXES = (
    "台北",
    "新北",
    "桃園",
    "新竹",
    "苗栗",
    "台中",
    "彰化",
    "南投",
    "雲林",
    "嘉義",
    "台南",
    "高雄",
    "屏東",
    "宜蘭",
    "花蓮",
    "台東",
    "基隆",
    "澎湖",
    "金門",
    "台灣",
    "國家",
    "故宮",
    "陽明山",
    "阿里山",
    "日月潭",
    "墾丁",
    "太魯閣",
    "士林",
    "北投",
    "內湖",
    "中山",
    "中正",
    "信義",
    "大安",
    "松山",
    "萬華",
    "文山",
    "南港",
    "大同",
    "板橋",
    "新店",
    "中和",
    "永和",
    "三重",
    "新莊",
    "淡水",
    "林口",
    "竹北",
)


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


def is_utility_or_generic_building(name: str) -> bool:
    cleaned = (name or "").strip()
    if not cleaned:
        return True
    if any(w in cleaned for w in _UTILITY_BLACKLIST_WORDS):
        return True
    if _GENERIC_TOWER_RE.search(cleaned) and not any(m in cleaned for m in _MAJOR_INSTITUTION_WORDS):
        return True
    return False


def is_specific_landmark_name(name: str) -> bool:
    """Return True if label represents a concrete POI/landmark rather than a generic city+district."""
    cleaned = (name or "").strip()
    if not cleaned or is_road_or_address_only(cleaned) or is_utility_or_generic_building(cleaned):
        return False
    if len(cleaned) <= 4 and not any(
        tok in cleaned
        for tok in ("城", "園", "館", "院", "屋", "站", "山", "湖", "海", "寺", "廟", "宮", "港", "場", "村", "威力", "科技")
    ):
        return False
    return True


def normalize_landmark_title(raw_name: str) -> str:
    """Normalize verbose official OSM titles into clean, human-natural Traditional Chinese landmark names."""
    name = (raw_name or "").strip()
    if not name:
        return ""
    name = _LEADING_PAREN_RE.sub("", name).strip()
    paren_stripped = _TRAILING_PAREN_NOTE_RE.sub("", name).strip()
    if len(paren_stripped) >= 3:
        name = paren_stripped
    stripped = _PROMO_PREFIX_RE.sub("", name).strip()
    if stripped and len(stripped) >= 2:
        name = stripped

    name = name.replace("國民小學", "國小").replace("國民中學", "國中")

    # Unify '臺' -> '台' for concise, consistent search & display (e.g. 臺北市立美術館 -> 台北市立美術館)
    if any(tok in name for tok in ("臺北", "臺灣", "臺中", "臺南", "臺東")):
        name = (
            name.replace("臺北市立", "台北")
            .replace("台北市立", "台北")
            .replace("新北市立", "新北")
            .replace("桃園市立", "桃園")
            .replace("臺中市立", "台中")
            .replace("台中市立", "台中")
            .replace("臺南市立", "台南")
            .replace("台南市立", "台南")
            .replace("高雄市立", "高雄")
            .replace("國立臺灣", "台灣")
            .replace("國立台灣", "台灣")
        )
        name = (
            name.replace("臺北", "台北")
            .replace("臺灣", "台灣")
            .replace("臺中", "台中")
            .replace("臺南", "台南")
            .replace("臺東", "台東")
        )
    else:
        for city_p in ("台北市立", "新北市立", "桃園市立", "台中市立", "台南市立", "高雄市立"):
            if name.startswith(city_p) and len(name) > len(city_p) + 1:
                name = city_p[:2] + name[len(city_p) :]
                break

    if name.startswith("國立") and len(name) >= 6:
        name = name[2:]

    # Strip sub-building suffixes like '故宮博物院正館' -> '故宮博物院', '聯發科技E棟' -> '聯發科技'
    sub_stripped = _SUB_BUILDING_SUFFIX_RE.sub("", name).strip()
    if len(sub_stripped) >= 4:
        name = sub_stripped

    # Clean corporate suffixes like '東京威力科創股份有限公司' / '新竹東京威力科創' -> preserve city prefix ('新竹東京威力')
    if "東京威力" in name:
        name = re.sub(r"東京威力.*$", "東京威力", name)
    else:
        corp_stripped = _CORP_TAIL_RE.sub("", name).strip()
        if len(corp_stripped) >= 3:
            name = corp_stripped

    return name.strip()


def _clean_poi_name(raw_name: str, district: str = "", city: str = "") -> str:
    name = normalize_landmark_title(raw_name)
    if not name or is_road_or_address_only(name) or is_utility_or_generic_building(name):
        return ""

    # Do not prepend district if name already carries a city/region prefix or is a famous national institution
    if name.startswith(_KNOWN_REGION_PREFIXES) or any(
        inst in name for inst in ("故宮博物院", "自然科學博物館", "科學工藝博物館", "海洋生物博物館")
    ):
        return name[:18]

    short_dist = district[:-1] if district.endswith(("區", "鄉", "鎮", "市")) and len(district) >= 3 else district
    short_city = city[:-1] if city.endswith(("市", "縣")) and len(city) >= 3 else city

    # Village names ('科園里') or directional 2-char districts ('東區'/'北區'/'中區') are much clearer with city name ('新竹東京威力')
    if (district.endswith(("里", "村")) or short_dist in ("東區", "西區", "南區", "北區", "中區")) and short_city:
        prefix = short_city
    else:
        prefix = short_dist or short_city

    if prefix and prefix not in name and len(name) <= 10:
        return f"{prefix}{name}"[:18]
    return name[:18]


def _photon_feature_priority(osm_key: str, osm_val: str, name: str) -> int:
    """Lower number = higher priority landmark; returns 999 to ignore."""
    if not name or is_road_or_address_only(name) or is_utility_or_generic_building(name):
        return 999
    k, v = osm_key.lower(), osm_val.lower()
    if k in ("highway", "place", "water", "information", "railway", "aeroway", "boundary"):
        return 999
    if k == "leisure" and v in _BORING_LEISURE_VALUES:
        return 999
    if k == "amenity" and v in _BORING_AMENITY_VALUES:
        return 999
    if k == "tourism" and v in ("artwork", "information", "viewpoint", "picnic_site"):
        return 999
    if k == "building" and v in ("apartments", "residential", "house", "detached", "terrace", "roof", "garage"):
        return 999

    # Demote minor pavilions/monuments/indoor-mall-atrium-plazas inside or beside larger venues
    is_minor_sub = any(sub in name for sub in _MINOR_SUBFEATURE_WORDS)
    is_true_aquarium = any(aq in name.lower() for aq in ("水族館", "海生館", "海洋", "xpark"))

    # Tier 0: Major Museums, Art Museums, National Palace Museum, Zoos, Standalone Aquariums, Theme Parks
    if not is_minor_sub and (
        (k == "tourism" and v in ("museum", "zoo", "theme_park"))
        or (k == "tourism" and v == "aquarium" and is_true_aquarium)
        or any(tok in name for tok in _MAJOR_INSTITUTION_WORDS)
    ):
        return 0

    # Tier 1: Major Shopping Malls & Department Stores (e.g. 大葉高島屋, 裕隆城, SOGO, 新光三越)
    if not is_minor_sub and (
        (k == "shop" and v in ("mall", "department_store"))
        or (k == "landuse" and v == "retail")
        or any(tok in name for tok in ("百貨", "高島屋", "裕隆城", "巨城", "商城", "購物中心", "新光三越", "101"))
    ):
        return 1

    # Tier 2: Parks, Playgrounds, Nature Reserves, and Public School Campuses/Sports Fields (國小/國中/高中/大學)
    if not is_minor_sub and (
        (k == "leisure" and v in ("park", "playground", "nature_reserve", "water_park"))
        or (k == "amenity" and v in ("school", "university"))
        or any(tok in name for tok in ("公園", "樂園", "國小", "國中", "高中", "大學"))
    ):
        return 2

    # Tier 3: Libraries, Arts Centres, Cultural Centers (non-sub-center)
    if not is_minor_sub and (
        (k == "amenity" and v in ("library", "arts_centre"))
        or "文化中心" in name
    ):
        return 3

    # Tier 4: General tourist attractions, gardens, historic memorials, minor sub-features
    if (
        (k == "tourism" and v in ("attraction", "gallery"))
        or (k == "leisure" and v == "garden")
        or k == "historic"
        or is_minor_sub
    ):
        return 4

    # Tier 5: Named industrial/tech campus buildings & corporate offices (e.g. 東京威力科創, 聯發科技)
    if k == "building" and v in ("industrial", "public", "office", "commercial", "university"):
        return 5
    if k == "office" and v in ("company", "it", "research", "corporation"):
        return 5

    # Tier 6: Other non-boring amenities (restaurants, cafes, schools, marketplaces)
    if k == "amenity":
        return 6
    if k == "shop" and v not in ("convenience", "gift", "kiosk", "ticket"):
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
    best_city = ""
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

        dist_m = 60.0
        if query_lat is not None and query_lon is not None:
            coords = (feat.get("geometry") or {}).get("coordinates")
            if isinstance(coords, list) and len(coords) >= 2:
                try:
                    dist_m = _haversine_m(query_lat, query_lon, float(coords[1]), float(coords[0]))
                except (TypeError, ValueError):
                    dist_m = 60.0

        # Major museums/campuses have large footprints (allow up to 280m from building centroid);
        # minor offices/shops must be very close (<= 85m).
        if prio == 0:
            max_dist = 280.0
        elif prio <= 2:
            max_dist = 220.0
        elif prio <= 4:
            max_dist = 140.0
        elif prio == 5:
            max_dist = 95.0
        else:
            max_dist = 75.0
        if dist_m > max_dist:
            continue

        effective_prio = prio
        if prefer_park and (v in ("park", "playground") or "公園" in name):
            effective_prio = 0
        # 90m per priority tier ensures Tier-0 museum at 60m decisively beats Tier-4 pavilion at 20m
        score = effective_prio * 90.0 + dist_m
        if score < best_score:
            best_score = score
            best_name = name
            best_district = dist
            best_city = city

    landmark = (
        _clean_poi_name(best_name, best_district or fallback_dist, best_city or fallback_city)
        if best_name
        else ""
    )
    short_city = fallback_city[:-1] if fallback_city.endswith(("市", "縣")) and len(fallback_city) >= 3 else fallback_city
    short_dist = fallback_dist[:-1] if fallback_dist.endswith(("區", "鄉", "鎮", "市")) and len(fallback_dist) >= 3 else fallback_dist
    district_label = (
        f"{short_city}{short_dist}"
        if (short_city and short_dist and short_city != short_dist)
        else (fallback_dist or fallback_city)
    )
    return landmark, district_label[:16]


def _format_nominatim_label(data: dict) -> str:
    """Formatter for Nominatim zoom=18 exact building/venue polygon containment."""
    addr = data.get("address") or {}
    district = str(addr.get("suburb") or addr.get("city_district") or addr.get("town") or addr.get("district") or "").strip()
    city = str(addr.get("city") or addr.get("county") or "").strip()
    cat = str(data.get("category") or "").lower()
    typ = str(data.get("type") or "").lower()

    if cat not in ("highway", "place", "boundary") and typ not in _BORING_AMENITY_VALUES:
        for cand in (
            addr.get("museum"),
            addr.get("arts_centre"),
            addr.get("mall"),
            addr.get("shopping_mall"),
            addr.get("park"),
            addr.get("leisure"),
            addr.get("tourism"),
            data.get("name"),
            addr.get("building"),
            addr.get("industrial"),
            addr.get("amenity"),
        ):
            if cand:
                cleaned = _clean_poi_name(str(cand), district, city)
                if cleaned:
                    return cleaned

    short_city = city[:-1] if city.endswith(("市", "縣")) and len(city) >= 3 else city
    short_dist = district[:-1] if district.endswith(("區", "鄉", "鎮", "市")) and len(district) >= 3 else district
    if short_city and short_dist and short_city != short_dist:
        return f"{short_city}{short_dist}"
    return (district or city)[:16]


_PHOTON_POI_BUILDING_TAGS = (
    "&osm_tag=tourism:museum"
    "&osm_tag=tourism:zoo"
    "&osm_tag=tourism:aquarium"
    "&osm_tag=tourism:theme_park"
    "&osm_tag=tourism:attraction"
    "&osm_tag=tourism:gallery"
    "&osm_tag=amenity:arts_centre"
    "&osm_tag=amenity:library"
    "&osm_tag=amenity:school"
    "&osm_tag=amenity:university"
    "&osm_tag=shop:mall"
    "&osm_tag=shop:department_store"
    "&osm_tag=leisure:park"
    "&osm_tag=leisure:playground"
    "&osm_tag=leisure:nature_reserve"
    "&osm_tag=leisure:water_park"
    "&osm_tag=leisure:garden"
    "&osm_tag=building:public"
    "&osm_tag=building:industrial"
    "&osm_tag=building:office"
    "&osm_tag=building:commercial"
    "&osm_tag=office"
)


def _default_landmark_lookup(lat: float, lon: float, timeout: float = 8.0, prefer_park: bool = False) -> str:
    """Fast POI+Building Photon lookup (~0.4s) prioritizing major venues, with Nominatim fallback."""
    headers = {"User-Agent": "FamilyPhotoOrganizerWorkbench/3.3"}
    photon_district = ""
    try:
        tag_filter = "&osm_tag=leisure" if prefer_park else _PHOTON_POI_BUILDING_TAGS
        p_url = f"https://photon.komoot.io/reverse?lat={lat:.6f}&lon={lon:.6f}&radius=0.35&limit=30{tag_filter}"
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
    """Persistent grid-cached reverse geocoder (~110m precision, cache v5)."""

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
                    # Keep only v5 entries to auto-refresh legacy v2/v3/v4 lookups
                    self._cache = {
                        str(k): str(v)
                        for k, v in loaded.items()
                        if str(k).startswith("v5:") and str(v) and not is_road_or_address_only(str(v))
                    }
            except Exception:
                self._cache = {}

    @staticmethod
    def _grid_key(lat: float, lon: float, prefix: str = "v5") -> str:
        return f"{prefix}:{lat:.3f},{lon:.3f}"

    def resolve(self, lat: float, lon: float) -> str:
        key = self._grid_key(lat, lon, "v5")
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
        key = self._grid_key(lat, lon, "v5p")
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
