"""Shared JSON-serializable schemas for Local UI <-> Google Drive <-> Colab handoff."""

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
    """Metadata for a single local photo or MP4 registered in manifest.json."""

    relative_path: str
    size_bytes: int
    mtime_iso: str
    extension: str
    media_type: str = "photo"  # "photo" | "video"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceFileEntry:
        ext = str(data["extension"]).lower()
        return cls(
            relative_path=str(data["relative_path"]),
            size_bytes=int(data["size_bytes"]),
            mtime_iso=str(data["mtime_iso"]),
            extension=ext,
            media_type=str(data.get("media_type", "video" if ext == ".mp4" else "photo")),
        )


@dataclass
class BatchManifest:
    """Created locally and uploaded to incoming/<batch_id>/manifest.json."""

    batch_id: str
    created_at: str
    source_label: str
    total_files: int
    total_bytes: int
    photo_count: int = 0
    video_count: int = 0
    excluded_trash_count: int = 0
    files: list[SourceFileEntry] = field(default_factory=list)
    schema_version: str = "2.0"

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
            files=files,
            schema_version=str(data.get("schema_version", "2.0")),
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
    state: str = "queued"  # queued | running | pending_gpu | completed | failed
    current_stage: str = ""
    processed_count: int = 0
    total_count: int = 0
    current_item: str = ""
    items_per_sec: float = 0.0
    eta_seconds: float | None = None
    completed_stages: list[str] = field(default_factory=list)
    updated_at: str = field(default_factory=utc_now_iso)
    runtime_info: RuntimeInfo = field(default_factory=RuntimeInfo)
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
            error=str(data.get("error", "")),
            notes=str(data.get("notes", "")),
        )


@dataclass
class MediaItem:
    """Full analytical record for one photo or MP4 stored in SQLite catalog.db."""

    relative_path: str
    orig_name: str
    media_type: str = "photo"  # "photo" | "video"
    size_bytes: int = 0
    mtime_iso: str = ""

    # S1: Metadata, GPS, thumbnails
    taken_at: str = ""
    time_source: str = ""  # exif | mp4_meta | filename | folder | mtime
    camera_model: str = ""
    lat: float | None = None
    lon: float | None = None
    width: int = 0
    height: int = 0
    duration_sec: float = 0.0
    grid_thumb_rel: str = ""
    compare_thumb_rel: str = ""
    contact_sheet_rel: str = ""

    # S2: Dedupe, quality, indoor & burst
    sha256: str = ""
    is_exact_dup: bool = False
    dup_of_path: str = ""
    dhash: str = ""
    cull_score: float = 0.0
    indoor_like: bool = False
    burst_group_id: str = ""
    is_best_in_burst: int = 1
    best_ref_src: str = ""
    best_ref_score: float = 0.0
    is_bad_quality: bool = False

    # S3: YOLO vehicle detection
    yolo_has_vehicle: bool = False
    yolo_vehicle_label: str = ""
    yolo_vehicle_conf: float = 0.0
    yolo_vehicle_area_ratio: float = 0.0

    # S4: Places, home, vehicles (Tier 1/2/3), family issues, event grouping
    is_home: bool = False
    is_other_home: bool = False
    is_custom_place: bool = False
    place_name: str = ""
    geo_place_name: str = ""
    vehicle_name: str = ""
    vehicle_tier: int = 0  # 0=none, 1=folder, 2=neighbor, 3=vlm
    vehicle_cluster_id: str = ""
    vehicle_tier3_candidate: bool = False
    is_family_issue: bool = False
    family_issue_reason: str = ""
    audio_transcript: str = ""
    audio_peak_db: float = 0.0
    is_kept_media: bool = True
    event_group_id: str = ""

    # S5: Rich VLM enrichment (extracted once so future searches never need re-running AI)
    scene_tag: str = ""
    place_hint: str = ""
    subject_tag: str = ""
    event_theme: str = ""
    keywords_json: str = "[]"
    vlm_confidence: float = 0.0
    vlm_status: str = "pending"  # pending | done | skipped | pending_gpu

    # S6: Preview plan (virtual organization; no physical file move in v1)
    partition: str = ""
    suggested_folder: str = ""
    suggested_filename: str = ""

    # Per-item resumability flags
    s1_done: bool = False
    s2_done: bool = False
    s3_done: bool = False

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
