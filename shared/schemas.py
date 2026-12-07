"""Shared JSON-serializable schemas for Local UI <-> Google Drive <-> Colab handoff (v3.1)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class SourceFileEntry:
    """Metadata for a single local or Takeout photo/video registered in manifest.json."""

    relative_path: str
    size_bytes: int
    mtime_iso: str
    extension: str
    media_type: str = "photo"  # "photo" | "video"
    sha256_hint: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceFileEntry:
        ext = str(data["extension"]).lower()
        default_mtype = "video" if ext in {".mp4", ".mov", ".m4v", ".3gp", ".mkv"} else "photo"
        return cls(
            relative_path=str(data["relative_path"]),
            size_bytes=int(data["size_bytes"]),
            mtime_iso=str(data["mtime_iso"]),
            extension=ext,
            media_type=str(data.get("media_type", default_mtype)),
            sha256_hint=str(data.get("sha256_hint", "")),
        )


@dataclass
class BatchManifest:
    """Created locally or by Takeout ingestor and saved to incoming/<batch_id>/manifest.json."""

    batch_id: str
    created_at: str
    source_label: str
    total_files: int
    total_bytes: int
    photo_count: int = 0
    video_count: int = 0
    excluded_trash_count: int = 0
    source_branch: str = "local"  # "local" | "google_takeout"
    date_filter_start: str = ""   # Optional YYYY-MM-DD inclusive
    date_filter_end: str = ""     # Optional YYYY-MM-DD inclusive
    files: list[SourceFileEntry] = field(default_factory=list)
    schema_version: str = "3.1"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BatchManifest:
        files = [SourceFileEntry.from_dict(item) for item in data.get("files", [])]
        return cls(
            batch_id=str(data["batch_id"]),
            created_at=str(data["created_at"]),
            source_label=str(data.get("source_label", "")),
            total_files=int(data.get("total_files", len(files))),
            total_bytes=int(data.get("total_bytes", 0)),
            photo_count=int(data.get("photo_count", sum(1 for f in files if f.media_type == "photo"))),
            video_count=int(data.get("video_count", sum(1 for f in files if f.media_type == "video"))),
            excluded_trash_count=int(data.get("excluded_trash_count", 0)),
            source_branch=str(data.get("source_branch", "local")),
            date_filter_start=str(data.get("date_filter_start", "")),
            date_filter_end=str(data.get("date_filter_end", "")),
            files=files,
            schema_version=str(data.get("schema_version", "3.1")),
        )


@dataclass
class RuntimeInfo:
    """Captured Colab runtime hardware metrics and auto-selected model stack."""

    device: str = "cpu"
    gpu_name: str = ""
    vram_gb: float = 0.0
    ram_total_gb: float = 0.0
    ram_available_gb: float = 0.0
    recommended_batch_size: int = 16
    selected_yolo_model: str = ""
    selected_vlm_model: str = ""
    selected_vlm_quant: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RuntimeInfo:
        return cls(
            device=str(data.get("device", "cpu")),
            gpu_name=str(data.get("gpu_name", "")),
            vram_gb=float(data.get("vram_gb", 0.0)),
            ram_total_gb=float(data.get("ram_total_gb", 0.0)),
            ram_available_gb=float(data.get("ram_available_gb", 0.0)),
            recommended_batch_size=int(data.get("recommended_batch_size", 16)),
            selected_yolo_model=str(data.get("selected_yolo_model", "")),
            selected_vlm_model=str(data.get("selected_vlm_model", "")),
            selected_vlm_quant=str(data.get("selected_vlm_quant", "")),
        )


@dataclass
class BatchStatus:
    """Written by Colab to working/<batch_id>/status.json with progress & rolling ETA."""

    batch_id: str
    state: str = "queued"  # queued | running | pending_gpu | completed | archived | failed
    current_stage: str = ""
    processed_count: int = 0
    total_count: int = 0
    current_item: str = ""
    items_per_sec: float = 0.0
    eta_seconds: float | None = None
    completed_stages: list[str] = field(default_factory=list)
    updated_at: str = field(default_factory=utc_now_iso)
    runtime_info: RuntimeInfo = field(default_factory=RuntimeInfo)
    auto_archived: bool = False
    error: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BatchStatus:
        eta = data.get("eta_seconds")
        return cls(
            batch_id=str(data["batch_id"]),
            state=str(data.get("state", "queued")),
            current_stage=str(data.get("current_stage", "")),
            processed_count=int(data.get("processed_count", 0)),
            total_count=int(data.get("total_count", 0)),
            current_item=str(data.get("current_item", "")),
            items_per_sec=float(data.get("items_per_sec", 0.0)),
            eta_seconds=float(eta) if eta is not None else None,
            completed_stages=list(data.get("completed_stages", [])),
            updated_at=str(data.get("updated_at", utc_now_iso())),
            runtime_info=RuntimeInfo.from_dict(data.get("runtime_info", {})),
            auto_archived=bool(data.get("auto_archived", False)),
            error=str(data.get("error", "")),
            notes=str(data.get("notes", "")),
        )


@dataclass
class FaceClusterInfo:
    """Discovered frequent face cluster surfaced to the Local UI '常見人臉點名簿'."""

    cluster_id: str
    occurrence_count: int
    sample_thumbs: list[str] = field(default_factory=list)  # relative to working/<batch>/ or models/
    google_people_hint: str = ""  # Pre-filled hint if Google Photos Takeout 'people' tag existed
    centroid_embedding: list[float] = field(default_factory=list)
    assigned_name: str = ""
    include_in_highlights: bool = False
    first_seen_date: str = ""
    last_seen_date: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FaceClusterInfo:
        return cls(
            cluster_id=str(data["cluster_id"]),
            occurrence_count=int(data.get("occurrence_count", 0)),
            sample_thumbs=[str(p) for p in data.get("sample_thumbs", [])],
            google_people_hint=str(data.get("google_people_hint", "")),
            centroid_embedding=[float(x) for x in data.get("centroid_embedding", [])],
            assigned_name=str(data.get("assigned_name", "")),
            include_in_highlights=bool(data.get("include_in_highlights", False)),
            first_seen_date=str(data.get("first_seen_date", "")),
            last_seen_date=str(data.get("last_seen_date", "")),
        )


@dataclass
class VehicleClusterInfo:
    """Discovered 2-wheeler visual cluster (scooter/motorcycle) surfaced for auto/manual naming."""

    cluster_id: str
    occurrence_count: int
    distinct_days: int
    date_span: str
    inferred_name: str
    sample_thumbs: list[str] = field(default_factory=list)
    centroid_signature: list[float] = field(default_factory=list)
    confirmed_own_bike: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VehicleClusterInfo:
        return cls(
            cluster_id=str(data["cluster_id"]),
            occurrence_count=int(data.get("occurrence_count", 0)),
            distinct_days=int(data.get("distinct_days", 1)),
            date_span=str(data.get("date_span", "")),
            inferred_name=str(data.get("inferred_name", "")),
            sample_thumbs=[str(p) for p in data.get("sample_thumbs", [])],
            centroid_signature=[float(x) for x in data.get("centroid_signature", [])],
            confirmed_own_bike=bool(data.get("confirmed_own_bike", True)),
        )


@dataclass
class MediaItem:
    """Full analytical record for one photo or video stored in SQLite catalog.db (v3.1)."""

    relative_path: str
    orig_name: str
    media_type: str = "photo"  # "photo" | "video"
    size_bytes: int = 0
    mtime_iso: str = ""
    source_branch: str = "local"  # "local" | "google_takeout"

    # S1: Metadata, GPS, Takeout sidecar tags, thumbnails
    taken_at: str = ""
    time_source: str = ""  # takeout_json | exif | mp4_meta | filename | folder | mtime
    camera_model: str = ""
    lat: float | None = None
    lon: float | None = None
    width: int = 0
    height: int = 0
    duration_sec: float = 0.0
    is_favorited: bool = False
    takeout_people_json: str = "[]"
    grid_thumb_rel: str = ""
    compare_thumb_rel: str = ""
    contact_sheet_rel: str = ""

    # S2: Exact/Global/Perceptual dedupe, Live Photo pairing, Screenshots, Quality & Burst
    sha256: str = ""
    phash: str = ""
    is_exact_dup: bool = False
    is_global_dup: bool = False
    is_near_dup: bool = False
    dup_of_path: str = ""
    dhash: str = ""
    cull_score: float = 0.0
    indoor_like: bool = False
    burst_group_id: str = ""
    is_best_in_burst: int = 1
    best_ref_src: str = ""
    best_ref_score: float = 0.0
    is_bad_quality: bool = False
    is_live_companion: bool = False
    live_pair_path: str = ""
    is_screenshot: bool = False
    screenshot_category: str = ""
    is_temp_junk: bool = False

    # S3: Two-wheeler (scooter / motorcycle ONLY) detection & visual signature
    yolo_has_vehicle: bool = False
    yolo_vehicle_label: str = ""
    yolo_vehicle_conf: float = 0.0
    yolo_vehicle_area_ratio: float = 0.0
    vehicle_signature_json: str = "[]"

    # S3b: Multi-member face clustering & recognition
    face_count: int = 0
    face_quality_bonus: float = 0.0
    face_cluster_ids_json: str = "[]"
    person_names_json: str = "[]"

    # S4: Places, home, 2-wheeler ownership funnel, family issues, event grouping
    is_home: bool = False
    is_other_home: bool = False
    is_custom_place: bool = False
    place_name: str = ""
    geo_place_name: str = ""
    vehicle_name: str = ""
    vehicle_tier: int = 0  # 0=none, 1=folder, 2=visual_or_neighbor, 3=cluster_vlm
    vehicle_cluster_id: str = ""
    vehicle_tier3_candidate: bool = False
    is_family_issue: bool = False
    family_issue_reason: str = ""
    audio_transcript: str = ""
    audio_peak_db: float = 0.0
    is_kept_media: bool = True
    event_group_id: str = ""

    # S5: Rich VLM enrichment (7B-ready)
    scene_tag: str = ""
    place_hint: str = ""
    subject_tag: str = ""
    event_theme: str = ""
    keywords_json: str = "[]"
    vlm_confidence: float = 0.0
    vlm_status: str = "pending"  # pending | done | skipped | pending_gpu

    # S6: Virtual preview & v3.1 organization plan
    partition: str = ""
    suggested_folder: str = ""
    suggested_filename: str = ""

    # Per-item resumability flags
    s1_done: bool = False
    s2_done: bool = False
    s3_done: bool = False
    s3b_face_done: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReviewOverride:
    """User review decision stored separately from Colab analysis columns."""

    relative_path: str
    partition_override: str = ""
    folder_override: str = ""
    filename_override: str = ""
    vehicle_override: str = ""
    note: str = ""
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewOverride:
        return cls(
            relative_path=str(data["relative_path"]),
            partition_override=str(data.get("partition_override", "")),
            folder_override=str(data.get("folder_override", "")),
            filename_override=str(data.get("filename_override", "")),
            vehicle_override=str(data.get("vehicle_override", "")),
            note=str(data.get("note", "")),
            updated_at=str(data.get("updated_at", utc_now_iso())),
        )


def write_json_atomic(path: Path, payload: dict[str, Any] | list[Any]) -> None:
    """Write JSON atomically via temp file + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(path)


def read_json(path: Path) -> Any:
    """Read UTF-8 JSON file."""
    return json.loads(path.read_text(encoding="utf-8"))
