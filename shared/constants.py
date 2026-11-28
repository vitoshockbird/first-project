"""Shared constants for the Family Album & MP4 Smart Organizer Workbench (v1)."""

from __future__ import annotations

# Google Drive root (multi-project top folder -> project folder)
DEFAULT_DRIVE_PARENT_DIR = "ColabProjects"
DEFAULT_PROJECT_NAME = "PhotoOrganizer"
DEFAULT_DRIVE_PROJECT_ROOT = f"{DEFAULT_DRIVE_PARENT_DIR}/{DEFAULT_PROJECT_NAME}"

# Drive subdirectories
DIR_INCOMING = "incoming"
DIR_WORKING = "working"
DIR_FINAL_LIBRARY = "final_library"
DIR_ARCHIVE_LOGS = "final_library/_archive_logs"
DIR_MODELS = "models"
DIR_THUMBS = "thumbs"
DIR_THUMBS_GRID = "thumbs/grid"
DIR_THUMBS_COMPARE = "thumbs/compare"

# Handoff filenames
FILE_MANIFEST = "manifest.json"
FILE_RULES_CONFIG = "rules_config.json"
FILE_READY_FLAG = "READY.flag"
FILE_STATUS = "status.json"
FILE_CATALOG_DB = "catalog.db"
FILE_REVIEW_OVERRIDES = "review_overrides.json"
FILE_PREVIEW_SUMMARY = "preview_summary.json"
FILE_DONE_FLAG = "DONE.flag"
FILE_ARCHIVE_LOG_CSV = "archive_log.csv"
FILE_ARCHIVED_FLAG = "ARCHIVED.flag"

# Ordered 6-stage Colab pipeline (v1: analysis + preview plan only, no file moving)
STAGE_SCAN_METADATA = "S1_scan_metadata"
STAGE_DEDUPE_QUALITY = "S2_dedupe_and_quality"
STAGE_YOLO_VEHICLES = "S3_yolo_vehicles"
STAGE_RULES_GROUPING = "S4_rules_and_grouping"
STAGE_VLM_ENRICHMENT = "S5_vlm_enrichment"
STAGE_BUILD_PREVIEW = "S6_build_preview_plan"

PIPELINE_STAGES = (
    STAGE_SCAN_METADATA,
    STAGE_DEDUPE_QUALITY,
    STAGE_YOLO_VEHICLES,
    STAGE_RULES_GROUPING,
    STAGE_VLM_ENRICHMENT,
    STAGE_BUILD_PREVIEW,
)

# Review partitions displayed in the Local UI workbench
PARTITION_LIFE_QUARTER = "life_quarter"
PARTITION_EVENT_PLACE = "event_place"
PARTITION_VEHICLE_HISTORY = "vehicle_history"
PARTITION_FAMILY_ISSUES = "family_issues"
PARTITION_CULL_BURST = "cull_burst"
PARTITION_CULL_BAD_QUALITY = "cull_bad_quality"
PARTITION_EXACT_DUPLICATE = "exact_duplicate"
PARTITION_MANUAL_TRASH = "manual_trash"

PARTITION_LABELS_ZH = {
    PARTITION_LIFE_QUARTER: "季度生活紀錄",
    PARTITION_EVENT_PLACE: "景點／事件群組",
    PARTITION_VEHICLE_HISTORY: "歷代愛車紀錄",
    PARTITION_FAMILY_ISSUES: "家庭問題紀錄",
    PARTITION_CULL_BURST: "連拍淘汰",
    PARTITION_CULL_BAD_QUALITY: "畫質不良淘汰",
    PARTITION_EXACT_DUPLICATE: "完全重複",
    PARTITION_MANUAL_TRASH: "人工待刪隔離",
}

ALL_PARTITIONS = tuple(PARTITION_LABELS_ZH.keys())

# Partitions included in the final archived album library (others stay safely in incoming/ or excluded)
ARCHIVE_KEEP_PARTITIONS = frozenset(
    {
        PARTITION_LIFE_QUARTER,
        PARTITION_EVENT_PLACE,
        PARTITION_VEHICLE_HISTORY,
        PARTITION_FAMILY_ISSUES,
    }
)

# Supported media extensions (photos + MP4)
SUPPORTED_PHOTO_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".heic",
        ".heif",
    }
)
SUPPORTED_VIDEO_EXTENSIONS = frozenset({".mp4"})
SUPPORTED_MEDIA_EXTENSIONS = SUPPORTED_PHOTO_EXTENSIONS | SUPPORTED_VIDEO_EXTENSIONS

# Google Drive transfer quota guardrails (~750 GB/day)
DRIVE_DAILY_LIMIT_GB = 750.0
DEFAULT_DAILY_WARN_GB = 650.0
DEFAULT_DAILY_SOFT_CAP_GB = 700.0
BYTES_PER_GB = 1024 ** 3


def is_android_trash_path(relative_path: str) -> bool:
    """Detect Android trash / temporary files such as .trashed-*, trashed-*, .trash."""
    parts = [p.lower() for p in relative_path.replace("\\", "/").split("/") if p]
    for part in parts:
        if (
            part == ".trash"
            or part == ".trashed"
            or part.startswith(".trashed-")
            or part.startswith("trashed-")
            or part.startswith(".trash-")
        ):
            return True
    return False
