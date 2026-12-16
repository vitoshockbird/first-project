"""rclone wrapper for Dual-Track Local + Google Photos sync, Roster sync, and Auto-Pilot download (v3.1)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from typing import Callable

_NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

from local.archiver import build_archive_plan, write_archive_log_csv
from local.config import LocalConfig
from local.transfer_tracker import TransferTracker
from shared.catalog_db import CatalogDB
from shared.constants import (
    BYTES_PER_GB,
    DIR_THUMBS,
    DIR_THUMBS_FACES,
    DIR_THUMBS_VEHICLES,
    FILE_ARCHIVED_FLAG,
    FILE_ARCHIVE_LOG_CSV,
    FILE_CATALOG_DB,
    FILE_DONE_FLAG,
    FILE_FACE_DISCOVERY,
    FILE_FACE_ROSTER,
    FILE_MANIFEST,
    FILE_PREVIEW_SUMMARY,
    FILE_READY_FLAG,
    FILE_REVIEW_OVERRIDES,
    FILE_RULES_CONFIG,
    FILE_STATUS,
    FILE_VEHICLE_DISCOVERY,
    FILE_VEHICLE_ROSTER,
)
from shared.rules_config import load_rules
from shared.schemas import BatchManifest, BatchStatus, utc_now_iso, write_json_atomic

LogCallback = Callable[[str], None]
ArchiveProgressCallback = Callable[[int, int, str], None]


def format_eta(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


@dataclass
class CloudBatchOverview:
    """Combined progress + ETA view of a batch on Google Drive."""

    batch_id: str
    state: str
    current_stage: str
    processed_count: int
    total_count: int
    current_item: str
    eta_text: str
    has_ready_flag: bool
    has_done_flag: bool
    has_archived_flag: bool = False
    updated_at: str = "-"
    notes: str = ""


class RcloneSyncClient:
    """Resumable wrapper over rclone CLI for Dual-Track upload, Takeout triggers, roster sync, and download."""

    def __init__(
        self,
        config: LocalConfig,
        tracker: TransferTracker,
        log_cb: LogCallback | None = None,
    ) -> None:
        self.config = config
        self.tracker = tracker
        self.log_cb = log_cb or (lambda _msg: None)
        self._finished_status_cache: dict[str, dict] = {}

    def _log(self, message: str) -> None:
        self.log_cb(message)

    def _resolve_rclone_exe(self) -> str | None:
        exe = self.config.rclone_executable
        if Path(exe).exists():
            return exe
        found = shutil.which(exe)
        if found:
            return found
        local_app = Path.home() / "AppData" / "Local"
        candidates = [local_app / "Microsoft" / "WinGet" / "Links" / "rclone.exe"]
        winget_pkgs = local_app / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.exists():
            candidates.extend(sorted(winget_pkgs.glob("Rclone.Rclone*/**/rclone.exe"), reverse=True))
        for cand in candidates:
            if cand.exists():
                self.config.rclone_executable = str(cand)
                return str(cand)
        return None

    def check_rclone_available(self) -> tuple[bool, str]:
        resolved = self._resolve_rclone_exe()
        if not resolved:
            return False, f"找不到 rclone 執行檔（{self.config.rclone_executable}），請先安裝並設定 rclone remote。"
        try:
            proc = subprocess.run(
                [resolved, "version"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
                creationflags=_NO_WINDOW_FLAGS,
            )
            first_line = (proc.stdout or proc.stderr).splitlines()[0] if (proc.stdout or proc.stderr) else ""
            return proc.returncode == 0, first_line
        except Exception as exc:
            return False, str(exc)

    def check_remote_auth(self) -> tuple[bool, str]:
        """Verify `rclone_remote:` OAuth token is valid (catches 7-day `invalid_grant` expiry immediately)."""
        resolved = self._resolve_rclone_exe()
        if not resolved:
            return False, "rclone_missing"
        proc = self._run_capture([resolved, "about", f"{self.config.rclone_remote}:", "--json"], timeout=15)
        if proc.returncode == 0:
            return True, "ok"
        err = (proc.stderr or proc.stdout or "").strip()
        if "invalid_grant" in err or "token expired" in err or "couldn't fetch token" in err:
            return False, "token_expired"
        return False, err.splitlines()[-1] if err else f"exit code {proc.returncode}"

    def reconnect_remote_oauth(self) -> tuple[bool, str]:
        """Open browser via `rclone config reconnect <remote>: --auto-confirm` to refresh Google Drive OAuth."""
        resolved = self._resolve_rclone_exe()
        if not resolved:
            return False, "找不到 rclone 執行檔。"
        self._log(f"正在開啟瀏覽器重新授權 {self.config.rclone_remote}: （請在跳出的 Google 網頁完成登入允許）...")
        rc = self._run_streamed([resolved, "config", "reconnect", f"{self.config.rclone_remote}:", "--auto-confirm"])
        if rc == 0:
            self._log(f"✅ {self.config.rclone_remote}: Google Drive 重新授權成功！")
            return True, "重新授權成功！"
        return False, f"重新授權未完成（exit code {rc}）。"

    def _base_copy_args(self, fast_list: bool = False) -> list[str]:
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        args = [
            exe,
            "copy",
            f"--transfers={max(4, self.config.rclone_transfers)}",
            f"--checkers={max(8, self.config.rclone_checkers)}",
            "--drive-chunk-size=64M",
            "--retries=5",
            "--low-level-retries=10",
            "--stats=1s",
            "--stats-one-line",
            "--stats-log-level=NOTICE",
        ]
        if fast_list:
            args.append("--fast-list")
        if self.config.rclone_bwlimit.strip():
            args.append(f"--bwlimit={self.config.rclone_bwlimit.strip()}")
        return args

    def _run_streamed(self, cmd: list[str]) -> int:
        self._log(f"$ {' '.join(cmd)}")
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_NO_WINDOW_FLAGS,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            stripped = line.strip()
            if stripped:
                self._log(stripped)
        return proc.wait()

    def _run_capture(self, cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout,
                creationflags=_NO_WINDOW_FLAGS,
            )
        except subprocess.TimeoutExpired:
            self._log(f"[逾時] 指令執行超過 {timeout} 秒，略過此次查詢：{' '.join(cmd)}")
            return subprocess.CompletedProcess(cmd, returncode=124, stdout="", stderr="timeout")

    def merge_duplicate_drive_folders(self) -> None:
        """Merge any duplicate-named Google Drive folders under project root (fixes parallel mkdir races)."""
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        self._run_capture(
            [exe, "dedupe", "--dedupe-mode", "merge", "-q", self.config.remote_root()],
            timeout=90,
        )

    def upload_batch(self, source_dir: Path, manifest: BatchManifest, rules_config_path: Path | None = None) -> None:
        """Upload exact scanned photos/videos via --files-from-raw, then manifest.json, rules_config.json, READY.flag."""
        remote_batch = self.config.remote_incoming(manifest.batch_id)
        remote_photos = f"{remote_batch}/photos"
        exe = self._resolve_rclone_exe() or self.config.rclone_executable

        with tempfile.TemporaryDirectory(prefix="photo_handoff_") as tmp:
            tmp_dir = Path(tmp)
            files_list_path = tmp_dir / "files_list.txt"
            files_list_path.write_text(
                "\n".join(entry.relative_path for entry in manifest.files) + "\n",
                encoding="utf-8",
            )

            cmd = self._base_copy_args()
            cmd.extend(["--files-from-raw", str(files_list_path), str(source_dir.resolve()), remote_photos])

            self._log(
                f"開始上傳批次 {manifest.batch_id}（{manifest.total_files} 個媒體檔）至 {remote_photos}（支援斷點續傳）..."
            )
            rc = self._run_streamed(cmd)
            if rc != 0:
                raise RuntimeError(f"rclone 上傳失敗（exit code {rc}），再次執行即可斷點續傳。")

            self.tracker.record_transfer("upload", manifest.total_bytes)

            manifest_path = tmp_dir / FILE_MANIFEST
            ready_path = tmp_dir / FILE_READY_FLAG
            write_json_atomic(manifest_path, manifest.to_dict())
            ready_path.write_text(
                json.dumps({"batch_id": manifest.batch_id, "ready_at": utc_now_iso()}, indent=2),
                encoding="utf-8",
            )

            if self._run_streamed([exe, "copyto", str(manifest_path), f"{remote_batch}/{FILE_MANIFEST}"]) != 0:
                raise RuntimeError(f"上傳 {FILE_MANIFEST} 失敗。")

            if rules_config_path and rules_config_path.exists():
                self._run_streamed([exe, "copyto", str(rules_config_path), f"{remote_batch}/{FILE_RULES_CONFIG}"])
                self._run_streamed([exe, "copyto", str(rules_config_path), f"{self.config.remote_root()}/{FILE_RULES_CONFIG}"])

            if self._run_streamed([exe, "copyto", str(ready_path), f"{remote_batch}/{FILE_READY_FLAG}"]) != 0:
                raise RuntimeError(f"上傳 {FILE_READY_FLAG} 失敗。")

        self._log(f"批次 {manifest.batch_id} 上傳完成並已建立 {FILE_READY_FLAG}，Colab 將自動完成分類與歸檔。")

    # ------------------------------------------------------------------
    # Branch B: Google Photos Takeout Cloud Inbox & Date-Range Trigger
    # ------------------------------------------------------------------
    def list_cloud_takeout_sources(self) -> list[str]:
        """List Takeout `.zip`/`.tgz` or exported folders found in `cloud_inbox/` or `MyDrive/Takeout/`."""
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        found: list[str] = []
        for label, rem in [
            ("cloud_inbox", self.config.remote_cloud_inbox()),
            ("Takeout", self.config.remote_drive_takeout()),
        ]:
            proc = self._run_capture([exe, "lsf", rem], timeout=45)
            if proc.returncode == 0 and proc.stdout.strip():
                for ln in proc.stdout.splitlines():
                    item = ln.strip()
                    if item and item != "TAKEOUT_TRIGGER.json":
                        found.append(f"{label}/{item}")
        return found

    def trigger_google_takeout_range(
        self,
        date_start: str,
        date_end: str,
        batch_id: str = "",
        rules_config_path: Path | None = None,
    ) -> str:
        """Upload `cloud_inbox/TAKEOUT_TRIGGER.json` so Colab processes the specified Google Photos date range."""
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        if not batch_id.strip():
            s_tag = (date_start or "all").replace("-", "").replace("/", "")[:6]
            e_tag = (date_end or "all").replace("-", "").replace("/", "")[:6]
            from datetime import datetime

            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            batch_id = f"{stamp}_gphotos_{s_tag}_{e_tag}"

        payload = {
            "batch_id": batch_id,
            "date_start": date_start.strip(),
            "date_end": date_end.strip(),
            "requested_at": utc_now_iso(),
        }
        with tempfile.TemporaryDirectory(prefix="takeout_trig_") as tmp:
            trig_file = Path(tmp) / "TAKEOUT_TRIGGER.json"
            write_json_atomic(trig_file, payload)
            if rules_config_path and rules_config_path.exists():
                self._run_streamed(
                    [exe, "copyto", str(rules_config_path), f"{self.config.remote_root()}/{FILE_RULES_CONFIG}"]
                )
            rc = self._run_streamed(
                [exe, "copyto", str(trig_file), f"{self.config.remote_cloud_inbox()}/TAKEOUT_TRIGGER.json"]
            )
            if rc != 0:
                raise RuntimeError(f"上傳雲端相簿區間觸發指令失敗（exit code {rc}）。")
        self._log(
            f"已送出雲端相簿區間分類任務：{batch_id}（區間：{date_start or '不限'} ~ {date_end or '不限'}），原雲端相簿保持不動！"
        )
        return batch_id

    # ------------------------------------------------------------------
    # Multi-Member Face & Two-Wheeler Roster Sync
    # ------------------------------------------------------------------
    def download_global_discovery_rosters(self, local_state_dir: Path) -> Path:
        """Download `models/face_discovery.json`, `face_roster.json`, and avatar thumbnails for the Naming Roster UI."""
        dest = local_state_dir / "global_roster_cache"
        dest.mkdir(parents=True, exist_ok=True)
        cmd = self._base_copy_args()
        for inc in (
            FILE_FACE_DISCOVERY,
            FILE_FACE_ROSTER,
            FILE_VEHICLE_DISCOVERY,
            FILE_VEHICLE_ROSTER,
            f"{DIR_THUMBS_FACES}/**",
        ):
            cmd.extend(["--include", inc])
        cmd.extend([self.config.remote_models(), str(dest)])
        self._run_capture(cmd, timeout=90)
        return dest

    def upload_rosters_and_rules(
        self,
        rules_path: Path,
        face_roster_path: Path | None = None,
        vehicle_roster_path: Path | None = None,
    ) -> None:
        """Sync updated family member names & 2-wheeler names to Drive so future batches auto-apply them."""
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        if rules_path.exists():
            self._run_streamed([exe, "copyto", str(rules_path), f"{self.config.remote_root()}/{FILE_RULES_CONFIG}"])
        if face_roster_path and face_roster_path.exists():
            self._run_streamed([exe, "copyto", str(face_roster_path), f"{self.config.remote_models()}/{FILE_FACE_ROSTER}"])
        if vehicle_roster_path and vehicle_roster_path.exists():
            self._run_streamed(
                [exe, "copyto", str(vehicle_roster_path), f"{self.config.remote_models()}/{FILE_VEHICLE_ROSTER}"]
            )
        self._log("已將最新「家庭成員與二輪愛車點名簿」同步至雲端模型庫！")

    # ------------------------------------------------------------------
    # Batch Monitoring & Lightweight Review Bundle Sync
    # ------------------------------------------------------------------
    def _list_remote_tree_depth2(self, remote_path: str) -> tuple[set[str], set[str]]:
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        proc = self._run_capture(
            [exe, "lsf", "-R", "--max-depth", "2", "--retries", "5", "--low-level-retries", "10", remote_path],
            timeout=90,
        )
        if proc.returncode != 0:
            return set(), set()
        dirs: set[str] = set()
        files: set[str] = set()
        for raw in proc.stdout.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.endswith("/"):
                top = line.rstrip("/").split("/")[0]
                if top:
                    dirs.add(top)
            else:
                files.add(line)
                top = line.split("/")[0]
                if top:
                    dirs.add(top)
        return dirs, files

    def _read_remote_json(self, remote_file: str) -> dict | None:
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        proc = self._run_capture(
            [exe, "cat", "--retries", "5", "--low-level-retries", "10", remote_file],
            timeout=60,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None

    def list_batches(self) -> list[CloudBatchOverview]:
        incoming_ids, incoming_files = self._list_remote_tree_depth2(self.config.remote_incoming())
        working_ids, working_files = self._list_remote_tree_depth2(self.config.remote_working())
        all_ids = sorted(incoming_ids | working_ids, reverse=True)

        results: list[CloudBatchOverview] = []
        for batch_id in all_ids:
            has_ready = f"{batch_id}/{FILE_READY_FLAG}" in incoming_files
            has_done = f"{batch_id}/{FILE_DONE_FLAG}" in working_files
            has_archived = f"{batch_id}/{FILE_ARCHIVED_FLAG}" in working_files
            has_status = f"{batch_id}/{FILE_STATUS}" in working_files
            if has_status and (has_done or has_archived) and batch_id in self._finished_status_cache:
                status_raw = self._finished_status_cache[batch_id]
            elif has_status:
                status_raw = self._read_remote_json(f"{self.config.remote_working(batch_id)}/{FILE_STATUS}")
                if status_raw and (has_done or has_archived):
                    self._finished_status_cache[batch_id] = status_raw
            else:
                status_raw = None
            if status_raw:
                st = BatchStatus.from_dict(status_raw)
                results.append(
                    CloudBatchOverview(
                        batch_id=batch_id,
                        state="archived" if (has_archived or st.auto_archived) else st.state,
                        current_stage=st.current_stage,
                        processed_count=st.processed_count,
                        total_count=st.total_count,
                        current_item=st.current_item,
                        eta_text=format_eta(st.eta_seconds),
                        has_ready_flag=has_ready,
                        has_done_flag=has_done,
                        has_archived_flag=has_archived or st.auto_archived,
                        updated_at=st.updated_at,
                        notes=st.error or st.notes,
                    )
                )
            else:
                inferred = (
                    "archived"
                    if has_archived
                    else ("completed" if has_done else ("ready_for_colab" if has_ready else "uploading"))
                )
                results.append(
                    CloudBatchOverview(
                        batch_id=batch_id,
                        state=inferred,
                        current_stage="-",
                        processed_count=0,
                        total_count=0,
                        current_item="-",
                        eta_text="-",
                        has_ready_flag=has_ready,
                        has_done_flag=has_done,
                        has_archived_flag=has_archived,
                        updated_at="-",
                    )
                )
        return results

    def download_light_metadata_bundle(self, batch_id: str, local_cache_root: Path) -> Path:
        """Fast (~2s) post-Colab sync of catalog.db + face/vehicle rosters WITHOUT hundreds of grid thumbs!"""
        remote_work = self.config.remote_working(batch_id)
        dest_dir = local_cache_root / batch_id
        dest_dir.mkdir(parents=True, exist_ok=True)

        cmd = self._base_copy_args()
        for inc in (
            FILE_CATALOG_DB,
            FILE_PREVIEW_SUMMARY,
            FILE_REVIEW_OVERRIDES,
            FILE_FACE_DISCOVERY,
            FILE_VEHICLE_DISCOVERY,
            FILE_ARCHIVE_LOG_CSV,
            FILE_ARCHIVED_FLAG,
            "batch_final_files.txt",
            FILE_STATUS,
            FILE_DONE_FLAG,
            f"{DIR_THUMBS_FACES}/**",
            f"{DIR_THUMBS_VEHICLES}/**",
        ):
            cmd.extend(["--include", inc])
        cmd.extend([remote_work, str(dest_dir)])
        self._run_capture(cmd, timeout=90)
        return dest_dir

    def download_review_bundle(self, batch_id: str, local_cache_root: Path) -> Path:
        """On-demand full preview bundle download (including `thumbs/grid` & `thumbs/compare` for Spot-Check UI)."""
        snap = self.tracker.get_today_snapshot()
        if snap.is_download_capped:
            raise RuntimeError(
                f"今日已下載 {snap.downloaded_gb:.1f} GB，已達設定軟上限 {snap.soft_cap_gb:.0f} GB（Drive 上限約 750 GB）。"
            )

        remote_work = self.config.remote_working(batch_id)
        dest_dir = local_cache_root / batch_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        before_bytes = sum(p.stat().st_size for p in dest_dir.rglob("*") if p.is_file())

        cmd = self._base_copy_args(fast_list=True)
        for inc in (
            FILE_CATALOG_DB,
            FILE_PREVIEW_SUMMARY,
            FILE_REVIEW_OVERRIDES,
            FILE_FACE_DISCOVERY,
            FILE_VEHICLE_DISCOVERY,
            FILE_ARCHIVE_LOG_CSV,
            FILE_ARCHIVED_FLAG,
            "batch_final_files.txt",
            FILE_STATUS,
            FILE_DONE_FLAG,
            f"{DIR_THUMBS}/**",
        ):
            cmd.extend(["--include", inc])
        remaining_gb = max(1.0, snap.remaining_download_gb)
        cmd.extend([f"--max-transfer={int(remaining_gb)}G", "--cutoff-mode=soft", remote_work, str(dest_dir)])

        self._log(f"下載抽查縮圖與點名包（{batch_id}）至 {dest_dir}...")
        rc = self._run_streamed(cmd)

        after_bytes = sum(p.stat().st_size for p in dest_dir.rglob("*") if p.is_file())
        delta = max(0, after_bytes - before_bytes)
        if delta > 0:
            self.tracker.record_transfer("download", delta)
            self._log(f"預覽包新增下載 {delta / BYTES_PER_GB:.3f} GB。")

        if rc not in (0, 10):
            raise RuntimeError(f"下載預覽包失敗（exit code {rc}）。")
        self._log(f"預覽與點名包就緒：{dest_dir}")
        return dest_dir

    def upload_review_overrides(self, batch_id: str, overrides_path: Path) -> None:
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        remote_target = f"{self.config.remote_working(batch_id)}/{FILE_REVIEW_OVERRIDES}"
        self._log(f"上傳審核覆寫檔 {overrides_path.name} → {remote_target} ...")
        rc = self._run_streamed([exe, "copyto", str(overrides_path), remote_target])
        if rc != 0:
            raise RuntimeError(f"上傳 {FILE_REVIEW_OVERRIDES} 失敗（exit code {rc}）。")
        self._log("審核修改已同步回雲端（原始分析結果保留不受覆蓋）。")

    def archive_batch_on_cloud(
        self,
        batch_id: str,
        review_dir: Path,
        progress_cb: ArchiveProgressCallback | None = None,
        max_workers: int = 6,
    ) -> dict[str, int]:
        """Server-side copy of approved items (plus 99_待清理回收桶, NEVER 100% exact duplicates) to final_library/."""
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        db_path = review_dir / FILE_CATALOG_DB
        overrides_path = review_dir / FILE_REVIEW_OVERRIDES
        rules = load_rules(Path(self.config.rules_config_path))

        with CatalogDB(db_path) as db:
            db.export_overrides_json(overrides_path)
            effective_records = db.get_effective_records()

        self.upload_review_overrides(batch_id, overrides_path)

        plan = build_archive_plan(effective_records, include_trash_bin=rules.include_trash_bin_in_library)
        to_copy = [p for p in plan if p.should_archive]
        total_copy = len(to_copy)
        excluded_items = [p for p in plan if not p.should_archive]
        excluded_count = len(excluded_items)

        # Pre-create final_library root & merge any historical duplicate Drive folders FIRST!
        self.merge_duplicate_drive_folders()
        self._run_capture([exe, "mkdir", self.config.remote_final_library()], timeout=30)
        top_dirs = sorted({p.final_relative_path.split("/")[0] for p in to_copy if "/" in p.final_relative_path})
        for td in top_dirs:
            self._run_capture([exe, "mkdir", f"{self.config.remote_final_library()}/{td}"], timeout=30)

        self._log(
            f"開始執行雲端歸檔（{batch_id}）：複製 {total_copy} 筆至 final_library/（100% 重複檔已自動略過 {excluded_count} 筆）..."
        )

        def _fmt_keywords(kw_json: str) -> str:
            try:
                parsed = json.loads(kw_json)
                if isinstance(parsed, list):
                    return ";".join(str(x) for x in parsed if x)
            except Exception:
                pass
            return ""

        log_rows: list[dict] = [
            {
                "batch_id": batch_id,
                "action": "skipped_exact_duplicate_no_download"
                if item.effective_partition == "exact_duplicate"
                else "kept_in_incoming_only",
                "source_relative_path": item.relative_path,
                "final_library_path": "",
                "partition": item.effective_partition,
                "media_type": item.media_type,
                "taken_at": item.taken_at,
                "cull_score": item.cull_score,
                "persons": ";".join(item.person_names),
                "vehicle": item.effective_vehicle,
                "place": item.place_name,
                "place_hint": item.place_hint,
                "subject_tag": item.subject_tag,
                "keywords": _fmt_keywords(item.keywords_json),
                "family_issue_reason": item.family_issue_reason,
                "sha256": item.sha256,
                "dup_of_path": item.dup_of_path,
                "override_note": item.override_note,
                "error": "",
            }
            for item in excluded_items
        ]

        copied_count = 0
        failed_count = 0
        done_copy = 0
        lock = threading.Lock()

        def copy_one(item) -> dict:
            src_remote = f"{self.config.remote_incoming(batch_id)}/photos/{item.relative_path}"
            dst_remote = f"{self.config.remote_final_library()}/{item.final_relative_path}"
            proc = self._run_capture(
                [
                    exe,
                    "copyto",
                    "--drive-server-side-across-configs",
                    "--retries",
                    "5",
                    "--low-level-retries",
                    "10",
                    src_remote,
                    dst_remote,
                ],
                timeout=120,
            )
            if proc.returncode == 0:
                action, err = "copied_to_final_library", ""
            else:
                err_lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip()]
                action = "failed"
                err = err_lines[-1] if err_lines else f"exit code {proc.returncode}"
                self._log(f"[歸檔失敗] {item.relative_path} → {err}")
            return {
                "batch_id": batch_id,
                "action": action,
                "source_relative_path": item.relative_path,
                "final_library_path": item.final_relative_path,
                "partition": item.effective_partition,
                "media_type": item.media_type,
                "taken_at": item.taken_at,
                "cull_score": item.cull_score,
                "persons": ";".join(item.person_names),
                "vehicle": item.effective_vehicle,
                "place": item.place_name,
                "place_hint": item.place_hint,
                "subject_tag": item.subject_tag,
                "keywords": _fmt_keywords(item.keywords_json),
                "family_issue_reason": item.family_issue_reason,
                "sha256": item.sha256,
                "dup_of_path": item.dup_of_path,
                "override_note": item.override_note,
                "error": err,
                "_fname": item.effective_filename,
            }

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futures = [pool.submit(copy_one, it) for it in to_copy]
            for fut in as_completed(futures):
                row = fut.result()
                fname = row.pop("_fname", "")
                with lock:
                    done_copy += 1
                    if row["action"] == "copied_to_final_library":
                        copied_count += 1
                    else:
                        failed_count += 1
                    log_rows.append(row)
                    if progress_cb:
                        progress_cb(done_copy, total_copy, fname)

        log_rows.sort(key=lambda r: (r["taken_at"] or "9999", r["source_relative_path"]))

        local_csv = review_dir / FILE_ARCHIVE_LOG_CSV
        write_archive_log_csv(local_csv, log_rows)
        self._run_streamed(
            [exe, "copyto", str(local_csv), f"{self.config.remote_working(batch_id)}/{FILE_ARCHIVE_LOG_CSV}"]
        )
        self._run_streamed(
            [exe, "copyto", str(local_csv), f"{self.config.remote_archive_logs()}/{batch_id}_{FILE_ARCHIVE_LOG_CSV}"]
        )

        if failed_count == 0:
            flag_path = review_dir / FILE_ARCHIVED_FLAG
            write_json_atomic(
                flag_path,
                {
                    "batch_id": batch_id,
                    "archived_at": utc_now_iso(),
                    "copied_count": copied_count,
                    "excluded_count": excluded_count,
                },
            )
            self._run_streamed(
                [exe, "copyto", str(flag_path), f"{self.config.remote_working(batch_id)}/{FILE_ARCHIVED_FLAG}"]
            )

        self._log(
            f"雲端歸檔完成（{batch_id}）：成功歸檔 {copied_count} 筆、略過重複檔 {excluded_count} 筆、失敗 {failed_count} 筆。"
        )
        return {"copied": copied_count, "excluded": excluded_count, "failed": failed_count}

    def get_final_library_stats(self) -> tuple[int, int, list[str]]:
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        remote_lib = self.config.remote_final_library()
        proc_size = self._run_capture([exe, "size", "--fast-list", "--json", remote_lib], timeout=60)
        count, total_bytes = 0, 0
        if proc_size.returncode == 0 and proc_size.stdout.strip():
            try:
                data = json.loads(proc_size.stdout)
                count = int(data.get("count", 0))
                total_bytes = int(data.get("bytes", 0))
            except (ValueError, json.JSONDecodeError):
                pass
        proc_dirs = self._run_capture([exe, "lsf", "--dirs-only", remote_lib], timeout=60)
        folders = (
            sorted(ln.strip().rstrip("/") for ln in proc_dirs.stdout.splitlines() if ln.strip())
            if proc_dirs.returncode == 0
            else []
        )
        return count, total_bytes, folders

    def download_archive_logs_only(self, local_dest_dir: Path) -> Path:
        dest = local_dest_dir / "_archive_logs"
        dest.mkdir(parents=True, exist_ok=True)
        cmd = self._base_copy_args()
        cmd.extend([self.config.remote_archive_logs(), str(dest)])
        self._log(f"下載歸檔總表 CSV 至 {dest} ...")
        rc = self._run_streamed(cmd)
        if rc != 0:
            raise RuntimeError(f"下載歸檔總表失敗（exit code {rc}）。")
        self._log(f"歸檔總表已下載：{dest}")
        return dest

    def download_final_library(self, local_dest_dir: Path, enforce_daily_cap: bool = True) -> Path:
        """Resumable high-speed download of cloud final_library/ to local hard drive under ~750 GB/day guardrail."""
        snap = self.tracker.get_today_snapshot()
        if enforce_daily_cap and snap.is_download_capped:
            raise RuntimeError(
                f"今日已下載 {snap.downloaded_gb:.1f} GB，已達設定軟上限 {snap.soft_cap_gb:.0f} GB "
                f"（Drive 單日上限約 750 GB），請明日再續傳。"
            )

        local_dest_dir.mkdir(parents=True, exist_ok=True)
        self._log("正在掃描本機已下載檔案以計算增量差異...")
        before_bytes = sum(p.stat().st_size for p in local_dest_dir.rglob("*") if p.is_file())

        cmd = self._base_copy_args(fast_list=True)
        if enforce_daily_cap:
            remaining_gb = max(1.0, snap.remaining_download_gb)
            cmd.extend([f"--max-transfer={int(remaining_gb)}G", "--cutoff-mode=soft"])
            self._log(
                f"套用單日 750 GB 流量保護：本次最多下載 {int(remaining_gb)} GB（今日已用 {snap.downloaded_gb:.1f} GB）。"
            )
        cmd.extend([self.config.remote_final_library(), str(local_dest_dir)])

        self._log(f"開始高速增量下載分類相簿庫 {self.config.remote_final_library()} → {local_dest_dir}（排除 100% 重複檔）...")
        rc = self._run_streamed(cmd)

        after_bytes = sum(p.stat().st_size for p in local_dest_dir.rglob("*") if p.is_file())
        delta = max(0, after_bytes - before_bytes)
        if delta > 0:
            self.tracker.record_transfer("download", delta)
            self._log(f"本次新增下載 {delta / BYTES_PER_GB:.2f} GB，已寫入今日流量帳本。")

        if rc == 10:
            self._log("已達今日設定的下載軟上限並安全暫停，明日再按一次下載即可無縫斷點續傳！")
            return local_dest_dir
        if rc != 0:
            raise RuntimeError(f"下載中斷（exit code {rc}），再次點擊即可斷點續傳。")
        self._log(f"分類相簿庫下載完成：{local_dest_dir}")
        return local_dest_dir

    def cleanup_cloud_batch_staging(self, batch_id: str) -> None:
        """Delete cloud `incoming/<batch_id>` staging files after local download is verified (preserves global_seen.db!)."""
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        rem_inc = self.config.remote_incoming(batch_id)
        self._log(f"釋放雲端暫存來源檔：{rem_inc} ...")
        rc = self._run_streamed([exe, "purge", rem_inc])
        if rc != 0:
            raise RuntimeError(f"清除雲端暫存 {rem_inc} 失敗（exit code {rc}）。")
        self._log(f"已釋放雲端批次 {batch_id} 的 incoming 暫存空間（全域去重指紋庫保留完整）。")
