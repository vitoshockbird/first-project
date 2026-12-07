"""Shared constants for the Family Album & Google Photos Dual-Track Smart Organizer (v3.1)."""

from __future__ import annotations

# Google Drive root (multi-project top folder -> project folder)
DEFAULT_DRIVE_PARENT_DIR = "ColabProjects"
DEFAULT_PROJECT_NAME = "PhotoOrganizer"
DEFAULT_DRIVE_PROJECT_ROOT = f"{DEFAULT_DRIVE_PARENT_DIR}/{DEFAULT_PROJECT_NAME}"

# Drive subdirectories
DIR_INCOMING = "incoming"
DIR_CLOUD_INBOX = "cloud_inbox"  # Google Takeout .zip/.tgz or cloud photo exports
DIR_WORKING = "working"
DIR_FINAL_LIBRARY = "final_library"
DIR_READY_BATCHES = "ready_to_download"  # Optional per-batch packaged outputs
DIR_ARCHIVE_LOGS = "final_library/_archive_logs"
DIR_MODELS = "models"
DIR_THUMBS = "thumbs"
DIR_THUMBS_GRID = "thumbs/grid"
DIR_THUMBS_COMPARE = "thumbs/compare"
DIR_THUMBS_FACES = "thumbs/faces"
DIR_THUMBS_VEHICLES = "thumbs/vehicles"

# Top-level v3.2 Zero-Duplication human-intuitive folder taxonomy (Option A: Events intact + Daily split by member)
FOLDER_PEOPLE_HIGHLIGHTS = "00_人物成長集錦"  # Legacy hardlink dir (auto-cleaned to prevent duplicate files)
FOLDER_EVENTS = "01_重要活動與旅遊"
FOLDER_DAILY = "02_家人日常集錦"
FOLDER_DAILY_GROUP_SUBDIR = "家人合照與生活"
FOLDER_VEHICLES = "03_歷代愛車紀錄"
FOLDER_SCREENSHOTS = "04_資訊截圖與單據"
FOLDER_FAMILY_ISSUES = "05_家庭特別紀錄"
FOLDER_TRASH = "99_待清理回收桶"

# Screenshot sub-categories under 04_資訊截圖與單據/
SCREENSHOT_CAT_BILLING = "billing"
SCREENSHOT_CAT_CHAT = "chat"
SCREENSHOT_CAT_INFO = "parenting_info"
SCREENSHOT_CAT_ID_DOC = "id_contract"
SCREENSHOT_CAT_OTHER = "other_screen"
SCREENSHOT_CAT_TEMP_JUNK = "temp_junk"

SCREENSHOT_SUBFOLDERS = {
    SCREENSHOT_CAT_BILLING: f"{FOLDER_SCREENSHOTS}/01_帳單收據與網購訂單",
    SCREENSHOT_CAT_CHAT: f"{FOLDER_SCREENSHOTS}/02_對話與社群截圖",
    SCREENSHOT_CAT_INFO: f"{FOLDER_SCREENSHOTS}/03_育兒學校與實用資訊",
    SCREENSHOT_CAT_ID_DOC: f"{FOLDER_SCREENSHOTS}/04_證件與重要文件翻拍",
    SCREENSHOT_CAT_OTHER: f"{FOLDER_SCREENSHOTS}/05_其他資訊截圖",
}

# Handoff & persistent registry filenames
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
FILE_GLOBAL_SEEN_DB = "global_seen.db"
FILE_FACE_DISCOVERY = "face_discovery.json"
FILE_FACE_ROSTER = "face_roster.json"
FILE_VEHICLE_DISCOVERY = "vehicle_discovery.json"
FILE_VEHICLE_ROSTER = "vehicle_roster.json"
FILE_TAKEOUT_PROGRESS = "takeout_progress.json"

# Ordered Colab pipeline stages (v3.1: S0 Takeout -> S1..S6 Analysis -> S7 Cloud Auto-Archive)
STAGE_TAKEOUT_INGEST = "S0_takeout_ingest"
STAGE_SCAN_METADATA = "S1_scan_metadata"
STAGE_DEDUPE_QUALITY = "S2_dedupe_and_quality"
STAGE_YOLO_VEHICLES = "S3_yolo_vehicles"
STAGE_FACE_CLUSTERING = "S3b_face_clustering"
STAGE_RULES_GROUPING = "S4_rules_and_grouping"
STAGE_VLM_ENRICHMENT = "S5_vlm_enrichment"
STAGE_BUILD_PREVIEW = "S6_build_preview_plan"
STAGE_CLOUD_ARCHIVE = "S7_cloud_auto_archive"

PIPELINE_STAGES = (
    STAGE_SCAN_METADATA,
    STAGE_DEDUPE_QUALITY,
    STAGE_YOLO_VEHICLES,
    STAGE_FACE_CLUSTERING,
    STAGE_RULES_GROUPING,
    STAGE_VLM_ENRICHMENT,
    STAGE_BUILD_PREVIEW,
)

# Review & organization partitions
PARTITION_EVENT_PLACE = "event_place"
PARTITION_LIFE_QUARTER = "life_quarter"
PARTITION_VEHICLE_HISTORY = "vehicle_history"
PARTITION_SCREENSHOT_DOC = "screenshot_doc"
PARTITION_FAMILY_ISSUES = "family_issues"
PARTITION_NEAR_DUPLICATE = "near_duplicate"
PARTITION_CULL_BURST = "cull_burst"
PARTITION_CULL_BAD_QUALITY = "cull_bad_quality"
PARTITION_TRASH_SCREENSHOT = "trash_screenshot"
PARTITION_LIVE_COMPANION = "live_companion"
PARTITION_MANUAL_TRASH = "manual_trash"
PARTITION_EXACT_DUPLICATE = "exact_duplicate"

PARTITION_LABELS_ZH = {
    PARTITION_EVENT_PLACE: "重要活動與旅遊",
    PARTITION_LIFE_QUARTER: "家人日常集錦",
    PARTITION_VEHICLE_HISTORY: "歷代愛車紀錄(二輪)",
    PARTITION_SCREENSHOT_DOC: "資訊截圖與單據",
    PARTITION_FAMILY_ISSUES: "家庭特別紀錄",
    PARTITION_NEAR_DUPLICATE: "轉檔壓縮次佳副本",
    PARTITION_CULL_BURST: "連拍淘汰",
    PARTITION_CULL_BAD_QUALITY: "畫質不良與誤觸淘汰",
    PARTITION_TRASH_SCREENSHOT: "過期臨時截圖回收",
    PARTITION_LIVE_COMPANION: "原況照片伴生微短片",
    PARTITION_MANUAL_TRASH: "人工待刪隔離",
    PARTITION_EXACT_DUPLICATE: "100%完全重複(不下載)",
}

ALL_PARTITIONS = tuple(PARTITION_LABELS_ZH.keys())

# Trash subfolder mapping under 99_待清理回收桶/
TRASH_SUBFOLDERS = {
    PARTITION_NEAR_DUPLICATE: f"{FOLDER_TRASH}/01_轉檔壓縮次佳副本",
    PARTITION_CULL_BURST: f"{FOLDER_TRASH}/02_連拍次佳淘汰",
    PARTITION_CULL_BAD_QUALITY: f"{FOLDER_TRASH}/03_嚴重模糊與誤觸廢片",
    PARTITION_TRASH_SCREENSHOT: f"{FOLDER_TRASH}/04_過期臨時截圖與雜物",
    PARTITION_LIVE_COMPANION: f"{FOLDER_TRASH}/05_原況照片伴生微短片",
    PARTITION_MANUAL_TRASH: f"{FOLDER_TRASH}/06_人工待刪隔離",
}

# Primary kept album partitions (01_ ~ 05_)
PRIMARY_KEEP_PARTITIONS = frozenset(
    {
        PARTITION_LIFE_QUARTER,
        PARTITION_EVENT_PLACE,
        PARTITION_VEHICLE_HISTORY,
        PARTITION_SCREENSHOT_DOC,
        PARTITION_FAMILY_ISSUES,
    }
)

# Trash bin partitions placed inside 99_待清理回收桶/ when include_trash_bin_in_library=True
TRASH_BIN_PARTITIONS = frozenset(TRASH_SUBFOLDERS.keys())

# Backward-compatible alias for primary kept partitions
ARCHIVE_KEEP_PARTITIONS = PRIMARY_KEEP_PARTITIONS

# 100% identical files are NEVER copied to final_library or downloaded back to local
NEVER_DOWNLOAD_PARTITIONS = frozenset({PARTITION_EXACT_DUPLICATE})

# Comprehensive photo + video format support (including iPhone .mov/.heic, Pixel .mp.jpg, .m4v, .3gp, .mkv)
SUPPORTED_PHOTO_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".heic",
        ".heif",
        ".gif",
        ".dng",
    }
)
SUPPORTED_VIDEO_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mov",
        ".m4v",
        ".3gp",
        ".mkv",
    }
)
SUPPORTED_MEDIA_EXTENSIONS = SUPPORTED_PHOTO_EXTENSIONS | SUPPORTED_VIDEO_EXTENSIONS

# Google Drive transfer quota guardrails (~750 GB/day)
DRIVE_DAILY_LIMIT_GB = 750.0
DEFAULT_DAILY_WARN_GB = 650.0
DEFAULT_DAILY_SOFT_CAP_GB = 700.0
BYTES_PER_GB = 1024 ** 3


def is_android_trash_path(relative_path: str) -> bool:
    """Detect Android / Google Takeout trash or hidden temporary files."""
    parts = [p.lower() for p in relative_path.replace("\\", "/").split("/") if p]
    for part in parts:
        if (
            part in {".trash", ".trashed", "trash", "archive_browser.html"}
            or part.startswith(".trashed-")
            or part.startswith("trashed-")
            or part.startswith(".trash-")
        ):
            return True
    return False
