"""Local configuration loader/saver for the Family Album & Google Photos Workbench (v3.1)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from shared.constants import (
    DEFAULT_DAILY_SOFT_CAP_GB,
    DEFAULT_DAILY_WARN_GB,
    DEFAULT_DRIVE_PROJECT_ROOT,
    DIR_ARCHIVE_LOGS,
    DIR_CLOUD_INBOX,
    DIR_FINAL_LIBRARY,
    DIR_INCOMING,
    DIR_MODELS,
    DIR_WORKING,
    FILE_RULES_CONFIG,
)
from shared.schemas import read_json, write_json_atomic

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config.example.json"
DEFAULT_STATE_DIR = PROJECT_ROOT / ".state"
DEFAULT_RULES_PATH = PROJECT_ROOT / FILE_RULES_CONFIG


DEFAULT_COLAB_NOTEBOOK_URL = (
    "https://colab.research.google.com/github/vitoshockbird/first-project/blob/main/colab/photo_pipeline.ipynb"
)


@dataclass
class LocalConfig:
    """User-configurable settings stored in local config.json (gitignored)."""

    rclone_executable: str = "rclone"
    rclone_remote: str = "gdrive"
    drive_project_root: str = DEFAULT_DRIVE_PROJECT_ROOT
    local_review_cache_root: str = str(DEFAULT_STATE_DIR / "review_cache")
    local_final_download_root: str = str(PROJECT_ROOT / "final_library")
    rules_config_path: str = str(DEFAULT_RULES_PATH)
    colab_notebook_url: str = DEFAULT_COLAB_NOTEBOOK_URL
    auto_poll_enabled: bool = True
    auto_poll_interval_sec: int = 30
    auto_download_done_bundle: bool = True
    auto_open_colab_after_upload: bool = False
    daily_download_warn_gb: float = DEFAULT_DAILY_WARN_GB
    daily_download_soft_cap_gb: float = DEFAULT_DAILY_SOFT_CAP_GB
    rclone_transfers: int = 6
    rclone_checkers: int = 12
    rclone_bwlimit: str = ""

    def remote_root(self) -> str:
        root = self.drive_project_root.strip("/")
        return f"{self.rclone_remote}:{root}"

    def remote_incoming(self, batch_id: str = "") -> str:
        base = f"{self.remote_root()}/{DIR_INCOMING}"
        return f"{base}/{batch_id}" if batch_id else base

    def remote_cloud_inbox(self) -> str:
        return f"{self.remote_root()}/{DIR_CLOUD_INBOX}"

    def remote_drive_takeout(self) -> str:
        return f"{self.rclone_remote}:Takeout"

    def remote_working(self, batch_id: str = "") -> str:
        base = f"{self.remote_root()}/{DIR_WORKING}"
        return f"{base}/{batch_id}" if batch_id else base

    def remote_models(self) -> str:
        return f"{self.remote_root()}/{DIR_MODELS}"

    def remote_final_library(self) -> str:
        return f"{self.remote_root()}/{DIR_FINAL_LIBRARY}"

    def remote_archive_logs(self) -> str:
        return f"{self.remote_root()}/{DIR_ARCHIVE_LOGS}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LocalConfig:
        defaults = cls()
        return cls(
            rclone_executable=str(data.get("rclone_executable", defaults.rclone_executable)),
            rclone_remote=str(data.get("rclone_remote", defaults.rclone_remote)),
            drive_project_root=str(data.get("drive_project_root", defaults.drive_project_root)),
            local_review_cache_root=str(
                data.get("local_review_cache_root", defaults.local_review_cache_root)
            ),
            local_final_download_root=str(
                data.get("local_final_download_root", defaults.local_final_download_root)
            ),
            rules_config_path=str(data.get("rules_config_path", defaults.rules_config_path)),
            colab_notebook_url=str(data.get("colab_notebook_url", defaults.colab_notebook_url)),
            auto_poll_enabled=bool(data.get("auto_poll_enabled", defaults.auto_poll_enabled)),
            auto_poll_interval_sec=int(data.get("auto_poll_interval_sec", defaults.auto_poll_interval_sec)),
            auto_download_done_bundle=bool(
                data.get("auto_download_done_bundle", defaults.auto_download_done_bundle)
            ),
            auto_open_colab_after_upload=bool(
                data.get("auto_open_colab_after_upload", defaults.auto_open_colab_after_upload)
            ),
            daily_download_warn_gb=float(
                data.get("daily_download_warn_gb", defaults.daily_download_warn_gb)
            ),
            daily_download_soft_cap_gb=float(
                data.get("daily_download_soft_cap_gb", defaults.daily_download_soft_cap_gb)
            ),
            rclone_transfers=int(data.get("rclone_transfers", defaults.rclone_transfers)),
            rclone_checkers=int(data.get("rclone_checkers", defaults.rclone_checkers)),
            rclone_bwlimit=str(data.get("rclone_bwlimit", defaults.rclone_bwlimit)),
        )


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> LocalConfig:
    if config_path.exists():
        return LocalConfig.from_dict(read_json(config_path))
    if EXAMPLE_CONFIG_PATH.exists():
        return LocalConfig.from_dict(read_json(EXAMPLE_CONFIG_PATH))
    return LocalConfig()


def save_config(config: LocalConfig, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    write_json_atomic(config_path, config.to_dict())
