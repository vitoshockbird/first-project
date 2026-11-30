"""Configurable rules for locations, vehicles, family issues, and thresholds."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from shared.schemas import read_json, write_json_atomic


@dataclass
class GeoPlace:
    """Named geographic location with matching radius in meters."""

    name: str
    lat: float
    lon: float
    radius_meters: float = 250.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GeoPlace:
        return cls(
            name=str(data["name"]),
            lat=float(data["lat"]),
            lon=float(data["lon"]),
            radius_meters=float(data.get("radius_meters", 250.0)),
        )


@dataclass
class VehicleProfile:
    """Canonical vehicle model and folder/path aliases for Tier-1 matching."""

    name: str
    aliases: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VehicleProfile:
        return cls(
            name=str(data["name"]),
            aliases=[str(a) for a in data.get("aliases", [])],
        )


@dataclass
class OrganizerRules:
    """All domain rules and tunable thresholds shared between Local UI and Colab."""

    # Section 1: Timezone normalization & unified vocabulary
    local_timezone_offset_hours: float = 8.0
    child_term: str = "小孩"

    # Section 2: Burst & quality culling
    burst_seconds: float = 4.0
    hash_diff_threshold: int = 8
    burst_anchor_max_diff: int = 12
    near_tie_margin: float = 5.0
    blur_score_min: float = 18.0

    # Section 3: Location, home inference & event clustering
    enable_other_home_inference: bool = True
    gap_hours_new_trip: float = 10.0
    min_group_size_for_folder_label: int = 3
    home_places: list[GeoPlace] = field(
        default_factory=lambda: [
            GeoPlace(
                name="住家_1",
                lat=25.114053953731037,
                lon=121.52824428511244,
                radius_meters=250.0,
            ),
            GeoPlace(
                name="住家_2",
                lat=25.113925612447673,
                lon=121.5301914112046,
                radius_meters=250.0,
            ),
        ]
    )
    custom_places: list[GeoPlace] = field(default_factory=list)

    # Section 4: 3-Tier vehicle identification
    vehicle_conf_threshold: float = 0.35
    vehicle_min_area_ratio: float = 0.04
    vehicle_neighbor_hours: float = 12.0
    vehicle_tier3_window_days: int = 3
    vehicle_tier3_min_series: int = 3
    vehicle_tier3_min_days: int = 2
    bike_garage: list[VehicleProfile] = field(
        default_factory=lambda: [
            VehicleProfile("CBR500R", ["cbr500r", "cbr500", "500r"]),
            VehicleProfile("CB300R", ["cb300r", "cb300", "300r"]),
            VehicleProfile("Gixxer SF250", ["gixxer sf250", "gixxer250", "sf250", "gixxer"]),
            VehicleProfile("SFV650", ["sfv650", "gladius", "sfv"]),
            VehicleProfile("Street Triple 675", ["street triple 675", "street triple", "triple 675", "st675"]),
            VehicleProfile("TVS RR310", ["tvs rr310", "rr310", "apache rr310"]),
            VehicleProfile("Leoncino 250", ["leoncino 250", "leoncino250", "leoncino"]),
        ]
    )

    # Section 5: Family issues path keywords, visual confidence & MP4 audio scolding keywords
    keywords_in_path: list[str] = field(
        default_factory=lambda: ["哭", "摔", "受傷", "跌倒", "撞到", "吵架", "衝突"]
    )
    family_issue_min_confidence: float = 0.85
    enable_audio_issue_detection: bool = True
    audio_issue_keywords: list[str] = field(
        default_factory=lambda: [
            "閉嘴",
            "滾",
            "不要吵",
            "白癡",
            "笨蛋",
            "欠打",
            "打你",
            "給我過來",
            "講幾次",
            "聽不懂",
            "哭什麼",
            "別哭",
            "吵死",
            "神經病",
            "煩死",
            "他媽",
            "靠北",
        ]
    )

    # Generic folders excluded from meaningful event/vehicle folder name extraction
    ignore_folder_names: list[str] = field(
        default_factory=lambda: [
            "dcim",
            "camera",
            "photos",
            "photo",
            "pictures",
            "images",
            "image",
            "download",
            "downloads",
            "screenshots",
            "screenshot",
            "incoming",
            "working",
            "tmp",
            "temp",
            "backup",
            "misc",
            "unsorted",
            "new folder",
            "新增資料夾",
            "line",
            "whatsapp",
            "messenger",
            "100apple",
            "100andro",
            "100media",
            "movies",
            "video",
            "videos",
        ]
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OrganizerRules:
        defaults = cls()
        return cls(
            local_timezone_offset_hours=float(
                data.get("local_timezone_offset_hours", defaults.local_timezone_offset_hours)
            ),
            child_term=str(data.get("child_term", defaults.child_term)),
            burst_seconds=float(data.get("burst_seconds", defaults.burst_seconds)),
            hash_diff_threshold=int(data.get("hash_diff_threshold", defaults.hash_diff_threshold)),
            burst_anchor_max_diff=int(data.get("burst_anchor_max_diff", defaults.burst_anchor_max_diff)),
            near_tie_margin=float(data.get("near_tie_margin", defaults.near_tie_margin)),
            blur_score_min=float(data.get("blur_score_min", defaults.blur_score_min)),
            enable_other_home_inference=bool(
                data.get("enable_other_home_inference", defaults.enable_other_home_inference)
            ),
            gap_hours_new_trip=float(data.get("gap_hours_new_trip", defaults.gap_hours_new_trip)),
            min_group_size_for_folder_label=int(
                data.get("min_group_size_for_folder_label", defaults.min_group_size_for_folder_label)
            ),
            home_places=[
                GeoPlace.from_dict(p) for p in data.get("home_places", [asdict(x) for x in defaults.home_places])
            ],
            custom_places=[GeoPlace.from_dict(p) for p in data.get("custom_places", [])],
            vehicle_conf_threshold=float(data.get("vehicle_conf_threshold", defaults.vehicle_conf_threshold)),
            vehicle_min_area_ratio=float(data.get("vehicle_min_area_ratio", defaults.vehicle_min_area_ratio)),
            vehicle_neighbor_hours=float(data.get("vehicle_neighbor_hours", defaults.vehicle_neighbor_hours)),
            vehicle_tier3_window_days=int(
                data.get("vehicle_tier3_window_days", defaults.vehicle_tier3_window_days)
            ),
            vehicle_tier3_min_series=int(data.get("vehicle_tier3_min_series", defaults.vehicle_tier3_min_series)),
            vehicle_tier3_min_days=int(data.get("vehicle_tier3_min_days", defaults.vehicle_tier3_min_days)),
            bike_garage=[
                VehicleProfile.from_dict(v)
                for v in data.get("bike_garage", [asdict(x) for x in defaults.bike_garage])
            ],
            keywords_in_path=[str(k) for k in data.get("keywords_in_path", defaults.keywords_in_path)],
            family_issue_min_confidence=float(
                data.get("family_issue_min_confidence", defaults.family_issue_min_confidence)
            ),
            enable_audio_issue_detection=bool(
                data.get("enable_audio_issue_detection", defaults.enable_audio_issue_detection)
            ),
            audio_issue_keywords=[
                str(k) for k in data.get("audio_issue_keywords", defaults.audio_issue_keywords)
            ],
            ignore_folder_names=[str(f) for f in data.get("ignore_folder_names", defaults.ignore_folder_names)],
        )


def load_rules(path: Path) -> OrganizerRules:
    if path.exists():
        return OrganizerRules.from_dict(read_json(path))
    return OrganizerRules()


def save_rules(rules: OrganizerRules, path: Path) -> None:
    write_json_atomic(path, rules.to_dict())
