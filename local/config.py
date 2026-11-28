"""Local configuration loader/saver for the Family Album & MP4 Workbench."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from shared.constants import (
    DEFAULT_DAILY_SOFT_CAP_GB,
    DEFAULT_DAILY_WARN_GB,
    DEFAULT_DRIVE_PROJECT_ROOT,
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


@dataclass
class LocalConfig:
    """User-configurable settings stored in local config.json (gitignored)."""

    rclone_executable: str = "rclone"
    rclone_remote: str = "gdrive"
    drive_project_root: str = DEFAULT_DRIVE_PROJECT_ROOT
    local_review_cache_root: str = str(DEFAULT_STATE_DIR / "review_cache")
    rules_config_path: str = str(DEFAULT_RULES_PATH)
    daily_download_warn_gb: float = DEFAULT_DAILY_WARN_GB
    daily_download_soft_cap_gb: float = DEFAULT_DAILY_SOFT_CAP_GB
    rclone_transfers: int = 4
    rclone_checkers: int = 8
    rclone_bwlimit: str = ""

    def remote_root(self) -> str:
        root = self.drive_project_root.strip("/")
        return f"{self.rclone_remote}:{root}"

    def remote_incoming(self, batch_id: str = "") -> str:
        base = f"{self.remote_root()}/{DIR_INCOMING}"
        return f"{base}/{batch_id}" if batch_id else base

    def remote_working(self, batch_id: str = "") -> str:
        base = f"{self.remote_root()}/{DIR_WORKING}"
        return f"{base}/{batch_id}" if batch_id else base

    def remote_models(self) -> str:
        return f"{self.remote_root()}/{DIR_MODELS}"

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
            rules_config_path=str(data.get("rules_config_path", defaults.rules_config_path)),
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
