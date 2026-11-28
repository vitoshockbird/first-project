"""Daily transfer quota tracker for Google Drive's ~750 GB/day guardrail."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

from shared.constants import (
    BYTES_PER_GB,
    DEFAULT_DAILY_SOFT_CAP_GB,
    DEFAULT_DAILY_WARN_GB,
    DRIVE_DAILY_LIMIT_GB,
)
from shared.schemas import read_json, write_json_atomic


@dataclass
class QuotaSnapshot:
    """Summary of today's recorded upload/download usage."""

    day: str
    uploaded_bytes: int
    downloaded_bytes: int
    warn_gb: float
    soft_cap_gb: float
    hard_limit_gb: float = DRIVE_DAILY_LIMIT_GB

    @property
    def uploaded_gb(self) -> float:
        return self.uploaded_bytes / BYTES_PER_GB

    @property
    def downloaded_gb(self) -> float:
        return self.downloaded_bytes / BYTES_PER_GB

    @property
    def remaining_download_gb(self) -> float:
        return max(0.0, self.soft_cap_gb - self.downloaded_gb)

    @property
    def is_download_warning(self) -> bool:
        return self.downloaded_gb >= self.warn_gb

    @property
    def is_download_capped(self) -> bool:
        return self.downloaded_gb >= self.soft_cap_gb


class TransferTracker:
    """Persist daily upload/download bytes in a lightweight local JSON ledger."""

    def __init__(
        self,
        ledger_path: Path,
        warn_gb: float = DEFAULT_DAILY_WARN_GB,
        soft_cap_gb: float = DEFAULT_DAILY_SOFT_CAP_GB,
    ) -> None:
        self.ledger_path = ledger_path
        self.warn_gb = warn_gb
        self.soft_cap_gb = soft_cap_gb

    def _today_key(self) -> str:
        return date.today().isoformat()

    def _load_ledger(self) -> dict[str, dict[str, int]]:
        if not self.ledger_path.exists():
            return {}
        data = read_json(self.ledger_path)
        if not isinstance(data, dict):
            return {}
        return data

    def get_today_snapshot(self) -> QuotaSnapshot:
        day = self._today_key()
        ledger = self._load_ledger()
        day_rec = ledger.get(day, {})
        return QuotaSnapshot(
            day=day,
            uploaded_bytes=int(day_rec.get("uploaded_bytes", 0)),
            downloaded_bytes=int(day_rec.get("downloaded_bytes", 0)),
            warn_gb=self.warn_gb,
            soft_cap_gb=self.soft_cap_gb,
        )

    def record_transfer(self, direction: str, num_bytes: int) -> QuotaSnapshot:
        """Record completed bytes for 'upload' or 'download'."""
        if direction not in {"upload", "download"}:
            raise ValueError(f"Unsupported direction: {direction}")
        if num_bytes < 0:
            raise ValueError("num_bytes must be non-negative")

        day = self._today_key()
        ledger = self._load_ledger()
        day_rec = ledger.setdefault(day, {"uploaded_bytes": 0, "downloaded_bytes": 0})
        key = "uploaded_bytes" if direction == "upload" else "downloaded_bytes"
        day_rec[key] = int(day_rec.get(key, 0)) + int(num_bytes)
        write_json_atomic(self.ledger_path, ledger)
        return self.get_today_snapshot()
