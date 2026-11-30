"""rclone wrapper for resumable batch upload, live ETA status polling, and lightweight review bundle sync."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from typing import Callable

from local.archiver import build_archive_plan, write_archive_log_csv
from local.config import LocalConfig
from local.transfer_tracker import TransferTracker
from shared.catalog_db import CatalogDB
from shared.constants import (
    BYTES_PER_GB,
    DIR_THUMBS,
    FILE_ARCHIVED_FLAG,
    FILE_ARCHIVE_LOG_CSV,
    FILE_CATALOG_DB,
    FILE_DONE_FLAG,
    FILE_MANIFEST,
    FILE_PREVIEW_SUMMARY,
    FILE_READY_FLAG,
    FILE_REVIEW_OVERRIDES,
    FILE_RULES_CONFIG,
    FILE_STATUS,
    SUPPORTED_MEDIA_EXTENSIONS,
)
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
    """Resumable wrapper over rclone CLI for incoming upload and lightweight working review sync."""

    def __init__(
        self,
        config: LocalConfig,
        tracker: TransferTracker,
        log_cb: LogCallback | None = None,
    ) -> None:
        self.config = config
        self.tracker = tracker
        self.log_cb = log_cb or (lambda _msg: None)

    def _log(self, message: str) -> None:
        self.log_cb(message)

    def _resolve_rclone_exe(self) -> str | None:
        exe = self.config.rclone_executable
        if Path(exe).exists():
            return exe
        found = shutil.which(exe)
        if found:
            return found
        # Fallback for Windows WinGet installs in shells that haven't reloaded PATH yet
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
            proc = subprocess.run([resolved, "version"], capture_output=True, text=True, check=False, timeout=10)
            first_line = (proc.stdout or proc.stderr).splitlines()[0] if (proc.stdout or proc.stderr) else ""
            return proc.returncode == 0, first_line
        except Exception as exc:
            return False, str(exc)

    def _base_copy_args(self) -> list[str]:
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        args = [
            exe,
            "copy",
            f"--transfers={self.config.rclone_transfers}",
            f"--checkers={self.config.rclone_checkers}",
            "--retries=5",
            "--low-level-retries=10",
            "--stats=5s",
            "--stats-one-line",
            "--stats-log-level=NOTICE",
        ]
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
            )
        except subprocess.TimeoutExpired:
            self._log(f"[逾時] 指令執行超過 {timeout} 秒，略過此次查詢：{' '.join(cmd)}")
            return subprocess.CompletedProcess(cmd, returncode=124, stdout="", stderr="timeout")

    def upload_batch(self, source_dir: Path, manifest: BatchManifest, rules_config_path: Path | None = None) -> None:
        """Upload exact scanned photos/MP4 via --files-from-raw, then manifest.json, rules_config.json, and READY.flag."""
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

            # 1. Copy exact manifest files (resumable, zero --include/--exclude ordering conflict)
            cmd = self._base_copy_args()
            cmd.extend(["--files-from-raw", str(files_list_path), str(source_dir.resolve()), remote_photos])

            self._log(
                f"開始上傳批次 {manifest.batch_id}（{manifest.total_files} 個檔案）至 {remote_photos}（支援斷點續傳）..."
            )
            rc = self._run_streamed(cmd)
            if rc != 0:
                raise RuntimeError(f"rclone 上傳失敗（exit code {rc}），再次執行即可斷點續傳。")

            self.tracker.record_transfer("upload", manifest.total_bytes)

            # 2. Upload manifest.json, rules_config.json, and READY.flag last
            manifest_path = tmp_dir / FILE_MANIFEST
            ready_path = tmp_dir / FILE_READY_FLAG
            write_json_atomic(manifest_path, manifest.to_dict())
            ready_path.write_text(
                json.dumps({"batch_id": manifest.batch_id, "ready_at": utc_now_iso()}, indent=2),
                encoding="utf-8",
            )

            for local_f, remote_name in [(manifest_path, FILE_MANIFEST)]:
                if self._run_streamed([exe, "copyto", str(local_f), f"{remote_batch}/{remote_name}"]) != 0:
                    raise RuntimeError(f"上傳 {remote_name} 失敗。")

            if rules_config_path and rules_config_path.exists():
                if self._run_streamed(
                    [exe, "copyto", str(rules_config_path), f"{remote_batch}/{FILE_RULES_CONFIG}"]
                ) != 0:
                    raise RuntimeError(f"上傳 {FILE_RULES_CONFIG} 失敗。")

            if self._run_streamed(
                [exe, "copyto", str(ready_path), f"{remote_batch}/{FILE_READY_FLAG}"]
            ) != 0:
                raise RuntimeError(f"上傳 {FILE_READY_FLAG} 失敗。")

        self._log(f"批次 {manifest.batch_id} 上傳完成並已建立 {FILE_READY_FLAG}，可於 Colab 開工分析。")

    def _list_remote_tree_depth2(self, remote_path: str) -> tuple[set[str], set[str]]:
        """List direct batch folders and depth-2 files in ONE rclone call."""
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        proc = self._run_capture(
            [exe, "lsf", "-R", "--max-depth", "2", "--retries", "5", "--low-level-retries", "10", remote_path],
            timeout=90,
        )
        if proc.returncode != 0:
            err_lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip() and "NOTICE:" not in ln]
            err_msg = err_lines[-1] if err_lines else f"exit code {proc.returncode}"
            self._log(f"[警告] 查詢 {remote_path} 失敗：{err_msg}")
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
            if proc.returncode != 0:
                err_lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip() and "NOTICE:" not in ln]
                if err_lines:
                    self._log(f"[警告] 讀取 {remote_file} 失敗：{err_lines[-1]}")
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
            status_raw = (
                self._read_remote_json(f"{self.config.remote_working(batch_id)}/{FILE_STATUS}")
                if has_status
                else None
            )
            if status_raw:
                st = BatchStatus.from_dict(status_raw)
                results.append(
                    CloudBatchOverview(
                        batch_id=batch_id,
                        state="archived" if has_archived else st.state,
                        current_stage=st.current_stage,
                        processed_count=st.processed_count,
                        total_count=st.total_count,
                        current_item=st.current_item,
                        eta_text=format_eta(st.eta_seconds),
                        has_ready_flag=has_ready,
                        has_done_flag=has_done,
                        has_archived_flag=has_archived,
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

    def download_review_bundle(self, batch_id: str, local_cache_root: Path) -> Path:
        """Download ONLY lightweight catalog.db, summary, review_overrides, and thumbs/ (no big originals)."""
        snap = self.tracker.get_today_snapshot()
        if snap.is_download_capped:
            raise RuntimeError(
                f"今日已下載 {snap.downloaded_gb:.1f} GB，已達設定軟上限 {snap.soft_cap_gb:.0f} GB（Drive 上限約 750 GB）。"
            )

        remote_work = self.config.remote_working(batch_id)
        dest_dir = local_cache_root / batch_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        before_bytes = sum(p.stat().st_size for p in dest_dir.rglob("*") if p.is_file())

        cmd = self._base_copy_args()
        for inc in (
            FILE_CATALOG_DB,
            FILE_PREVIEW_SUMMARY,
            FILE_REVIEW_OVERRIDES,
            FILE_STATUS,
            FILE_DONE_FLAG,
            f"{DIR_THUMBS}/**",
        ):
            cmd.extend(["--include", inc])
        remaining_gb = max(1.0, snap.remaining_download_gb)
        cmd.extend([f"--max-transfer={int(remaining_gb)}G", "--cutoff-mode=soft", remote_work, str(dest_dir)])

        self._log(f"下載輕量審核預覽包（{batch_id}：catalog.db + thumbs/）至 {dest_dir}...")
        rc = self._run_streamed(cmd)

        after_bytes = sum(p.stat().st_size for p in dest_dir.rglob("*") if p.is_file())
        delta = max(0, after_bytes - before_bytes)
        if delta > 0:
            self.tracker.record_transfer("download", delta)
            self._log(f"審核包新增下載 {delta / BYTES_PER_GB:.3f} GB。")

        if rc not in (0, 10):
            raise RuntimeError(f"下載審核預覽包失敗（exit code {rc}）。")
        self._log(f"審核預覽包就緒：{dest_dir}")
        return dest_dir

    def upload_review_overrides(self, batch_id: str, overrides_path: Path) -> None:
        """Upload tiny review_overrides.json back to Drive working/<batch_id>/."""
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
        """Parallel server-side safe copy of approved items from incoming/<batch_id>/photos/ to final_library/.

        Uses ThreadPoolExecutor (6 workers) for 6-10x speedup, zero Colab GPU cost,
        zero home upload/download bandwidth, and never deletes incoming/ originals.
        """
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        db_path = review_dir / FILE_CATALOG_DB
        overrides_path = review_dir / FILE_REVIEW_OVERRIDES

        with CatalogDB(db_path) as db:
            db.export_overrides_json(overrides_path)
            effective_records = db.get_effective_records()

        self.upload_review_overrides(batch_id, overrides_path)

        plan = build_archive_plan(effective_records)
        to_copy = [p for p in plan if p.should_archive]
        total_copy = len(to_copy)
        excluded_items = [p for p in plan if not p.should_archive]
        excluded_count = len(excluded_items)

        self._log(
            f"開始執行雲端平行安全歸檔（{batch_id}）：{max_workers} 執行緒原地複製 {total_copy} 筆至 final_library/（不刪原檔、免開 GPU）..."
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
                "action": "kept_in_incoming_only",
                "source_relative_path": item.relative_path,
                "final_library_path": "",
                "partition": item.effective_partition,
                "media_type": item.media_type,
                "taken_at": item.taken_at,
                "cull_score": item.cull_score,
                "vehicle": item.effective_vehicle,
                "place": item.place_name,
                "place_hint": item.place_hint,
                "subject_tag": item.subject_tag,
                "keywords": _fmt_keywords(item.keywords_json),
                "family_issue_reason": item.family_issue_reason,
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
                "vehicle": item.effective_vehicle,
                "place": item.place_name,
                "place_hint": item.place_hint,
                "subject_tag": item.subject_tag,
                "keywords": _fmt_keywords(item.keywords_json),
                "family_issue_reason": item.family_issue_reason,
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

        # Write archive_log.csv locally & upload to Drive working/ + final_library/_archive_logs/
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
            f"雲端安全歸檔完成（{batch_id}）：成功歸檔 {copied_count} 筆、保留於原處未歸檔 {excluded_count} 筆、失敗 {failed_count} 筆。"
        )
        return {"copied": copied_count, "excluded": excluded_count, "failed": failed_count}

    def get_final_library_stats(self) -> tuple[int, int, list[str]]:
        """Return (file_count, total_bytes, top_folders) of cloud final_library/."""
        exe = self._resolve_rclone_exe() or self.config.rclone_executable
        remote_lib = self.config.remote_final_library()
        proc_size = self._run_capture([exe, "size", "--json", remote_lib], timeout=60)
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
        """Download only final_library/_archive_logs/ CSV reports for Excel review."""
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
        """Resumable batch download of cloud final_library/ to local hard drive under ~750 GB/day guardrail."""
        snap = self.tracker.get_today_snapshot()
        if enforce_daily_cap and snap.is_download_capped:
            raise RuntimeError(
                f"今日已下載 {snap.downloaded_gb:.1f} GB，已達設定軟上限 {snap.soft_cap_gb:.0f} GB "
                f"（Drive 單日上限約 750 GB），請明日再續傳。"
            )

        local_dest_dir.mkdir(parents=True, exist_ok=True)
        before_bytes = sum(p.stat().st_size for p in local_dest_dir.rglob("*") if p.is_file())

        cmd = self._base_copy_args()
        if enforce_daily_cap:
            remaining_gb = max(1.0, snap.remaining_download_gb)
            cmd.extend([f"--max-transfer={int(remaining_gb)}G", "--cutoff-mode=soft"])
            self._log(
                f"套用單日 750 GB 流量保護：本次最多下載 {int(remaining_gb)} GB（今日已用 {snap.downloaded_gb:.1f} GB）。"
            )
        cmd.extend([self.config.remote_final_library(), str(local_dest_dir)])

        self._log(f"開始分批下載最終相簿庫 {self.config.remote_final_library()} → {local_dest_dir}（支援斷點續傳）...")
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
        self._log(f"最終相簿庫下載完成：{local_dest_dir}")
        return local_dest_dir
