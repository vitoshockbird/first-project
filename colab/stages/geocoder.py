"""Free GPS reverse-geocoding helper (OpenStreetMap Nominatim) with persistent Drive cache.

Queries ONLY ONCE per rounded coordinate grid (~110m) per event group,
caches results in Drive `models/geo_cache.json`, and fails gracefully if offline.
"""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Callable
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from shared.schemas import read_json, write_json_atomic

GeoLookupFn = Callable[[float, float], str]


def _format_nominatim_label(data: dict) -> str:
    """Turn Nominatim JSON response into a crisp Traditional Chinese landmark/district label."""
    addr = data.get("address") or {}
    poi = (
        data.get("name")
        or addr.get("mall")
        or addr.get("shopping_mall")
        or addr.get("park")
        or addr.get("leisure")
        or addr.get("tourism")
        or addr.get("attraction")
        or addr.get("amenity")
        or addr.get("shop")
        or ""
    ).strip()

    district = (
        addr.get("suburb")
        or addr.get("city_district")
        or addr.get("town")
        or addr.get("district")
        or ""
    ).strip()
    city = (addr.get("city") or addr.get("county") or "").strip()

    # Trim generic suffix like "新北市" -> "新北", "新店區" -> "新店" when combining with POI
    short_district = district[:-1] if district.endswith(("區", "鄉", "鎮", "市")) and len(district) >= 3 else district
    short_city = city[:-1] if city.endswith(("市", "縣")) and len(city) >= 3 else city

    if poi:
        # Avoid duplicating district if POI already contains it (e.g. "新店裕隆城")
        if short_district and short_district not in poi and len(poi) <= 10:
            return f"{short_district}{poi}"
        return poi[:18]
    if short_city and short_district and short_city != short_district:
        return f"{short_city}{short_district}"
    return (district or city)[:18]


def _nominatim_http_lookup(lat: float, lon: float, timeout: float = 8.0) -> str:
    params = urlencode(
        {
            "format": "jsonv2",
            "lat": f"{lat:.6f}",
            "lon": f"{lon:.6f}",
            "zoom": "17",
            "addressdetails": "1",
            "accept-language": "zh-TW,zh;q=0.9,en;q=0.5",
        }
    )
    url = f"https://nominatim.openstreetmap.org/reverse?{params}"
    req = Request(url, headers={"User-Agent": "FamilyPhotoOrganizerWorkbench/2.1"})
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    return _format_nominatim_label(data)


class CachedReverseGeocoder:
    """Persistent grid-cached reverse geocoder (~110m precision)."""

    def __init__(
        self,
        cache_path: Path,
        lookup_fn: GeoLookupFn | None = None,
        min_interval_sec: float = 1.1,
    ) -> None:
        self.cache_path = cache_path
        self.lookup_fn = lookup_fn or _nominatim_http_lookup
        self.min_interval_sec = min_interval_sec
        self._last_call_at: float = 0.0
        self._cache: dict[str, str] = {}
        if self.cache_path.exists():
            try:
                loaded = read_json(self.cache_path)
                if isinstance(loaded, dict):
                    self._cache = {str(k): str(v) for k, v in loaded.items()}
            except Exception:
                self._cache = {}

    @staticmethod
    def _grid_key(lat: float, lon: float) -> str:
        # 3 decimal places ~ 110 meters
        return f"{lat:.3f},{lon:.3f}"

    def resolve(self, lat: float, lon: float) -> str:
        key = self._grid_key(lat, lon)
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

        if label:
            self._cache[key] = label
            try:
                write_json_atomic(self.cache_path, self._cache)
            except Exception:
                pass
        return label
