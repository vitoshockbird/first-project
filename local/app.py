"""Lightweight Windows Tkinter Workbench for Family Album & MP4 Smart Organizer (v1).

Two tabs:
1. 批次建立與雲端進度監控: Select folder (photos + MP4, excluding Android .trashed*),
   upload to Drive incoming/<batch_id>/, monitor live progress + ETA, and fetch lightweight
   review bundles (catalog.db + thumbs/) under the ~750 GB/day guardrail.
2. 審核工作台: Inspect virtual partitions & folders, side-by-side compare
   ('目前選取' vs '同組最佳照 best_ref_src'), rename entire folder groups,
   multi-select one-click partition reassignment, and sync review_overrides.json back to Drive.
   (No physical file moving/archiving in v1.)
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
from pathlib import Path
import shutil
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any
import webbrowser

from PIL import Image, ImageOps, ImageTk

from local.batch_builder import generate_batch_id, scan_source_folder
from local.config import DEFAULT_STATE_DIR, LocalConfig, load_config, save_config
from local.sync_rclone import CloudBatchOverview, RcloneSyncClient
from local.transfer_tracker import TransferTracker
from shared.catalog_db import CatalogDB
from shared.constants import (
    ALL_PARTITIONS,
    BYTES_PER_GB,
    FILE_CATALOG_DB,
    FILE_REVIEW_OVERRIDES,
    PARTITION_LABELS_ZH,
)
from shared.schemas import BatchManifest


class PhotoOrganizerWorkbench:
    """Main Tkinter desktop workbench (lightweight UI, zero local heavy AI)."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("家庭相簿與 MP4 智能整理工作台 v1（分析與審核預覽版）")
        self.root.geometry("1220x820")

        self.config: LocalConfig = load_config()
        self.tracker = TransferTracker(
            ledger_path=DEFAULT_STATE_DIR / "transfer_ledger.json",
            warn_gb=self.config.daily_download_warn_gb,
            soft_cap_gb=self.config.daily_download_soft_cap_gb,
        )
        self.sync_client = RcloneSyncClient(self.config, self.tracker, log_cb=self.log_async)

        self.current_manifest: BatchManifest | None = None
        self.cloud_batches: dict[str, CloudBatchOverview] = {}
        self.auto_downloaded_batches: set[str] = set()
        self.is_busy = False
        self._poll_job_id: str | None = None

        # Review workbench state
        self.active_review_dir: Path | None = None
        self.active_review_batch_id: str = ""
        self.local_fallback_source_dir: Path | None = None
        self.review_records: list[dict[str, Any]] = []
        self.review_by_path: dict[str, dict[str, Any]] = {}
        self.tree_node_filter: dict[str, tuple[str, str]] = {}  # iid -> (partition, folder_or_empty)
        self._photo_ref_left: ImageTk.PhotoImage | None = None
        self._photo_ref_right: ImageTk.PhotoImage | None = None

        self._build_ui()
        self._refresh_quota_banner()
        self._check_rclone_on_startup()
        self._schedule_auto_poll(initial=True)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        self.tab_batch = ttk.Frame(self.notebook, padding=8)
        self.tab_review = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(self.tab_batch, text="1. 批次上傳與雲端進度監控")
        self.notebook.add(self.tab_review, text="2. 審核工作台（雙圖對比 / 整群改名 / 一鍵調分區）")

        self._build_batch_tab()
        self._build_review_tab()

    def _build_batch_tab(self) -> None:
        # 1. Config & Quota
        cfg_frame = ttk.LabelFrame(self.tab_batch, text="Google Drive / rclone 設定與單日 750 GB 流量保護", padding=8)
        cfg_frame.pack(fill=tk.X, pady=(0, 8))

        self.remote_var = tk.StringVar(value=self.config.rclone_remote)
        self.drive_root_var = tk.StringVar(value=self.config.drive_project_root)
        self.cache_root_var = tk.StringVar(value=self.config.local_review_cache_root)
        self.rules_path_var = tk.StringVar(value=self.config.rules_config_path)

        ttk.Label(cfg_frame, text="rclone Remote:").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        ttk.Entry(cfg_frame, textvariable=self.remote_var, width=14).grid(row=0, column=1, sticky=tk.W, padx=(0, 12))
        ttk.Label(cfg_frame, text="Drive 專案目錄:").grid(row=0, column=2, sticky=tk.W, padx=(0, 4))
        ttk.Entry(cfg_frame, textvariable=self.drive_root_var, width=34).grid(row=0, column=3, sticky=tk.W, padx=(0, 12))
        ttk.Button(cfg_frame, text="儲存設定", command=self._on_save_config).grid(row=0, column=4, sticky=tk.E)

        ttk.Label(cfg_frame, text="本機審核快取目錄:").grid(row=1, column=0, sticky=tk.W, pady=(6, 0), padx=(0, 4))
        ttk.Entry(cfg_frame, textvariable=self.cache_root_var, width=54).grid(
            row=1, column=1, columnspan=3, sticky=tk.EW, pady=(6, 0), padx=(0, 8)
        )
        ttk.Button(cfg_frame, text="選擇目錄", command=self._on_browse_cache_root).grid(row=1, column=4, pady=(6, 0))

        self.quota_var = tk.StringVar(value="")
        self.quota_label = ttk.Label(cfg_frame, textvariable=self.quota_var, foreground="#1f4e79")
        self.quota_label.grid(row=2, column=0, columnspan=5, sticky=tk.W, pady=(8, 0))

        # 2. Scan & Upload Batch
        up_frame = ttk.LabelFrame(
            self.tab_batch,
            text="建立待分析批次（支援照片 + MP4，自動排除 Android .trashed* 暫存檔）",
            padding=8,
        )
        up_frame.pack(fill=tk.X, pady=(0, 8))

        self.source_dir_var = tk.StringVar(value="")
        self.batch_id_var = tk.StringVar(value=generate_batch_id("family"))
        self.scan_summary_var = tk.StringVar(value="尚未掃描來源資料夾。")

        ttk.Label(up_frame, text="來源資料夾:").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        ttk.Entry(up_frame, textvariable=self.source_dir_var, width=68).grid(
            row=0, column=1, columnspan=2, sticky=tk.EW, padx=(0, 8)
        )
        ttk.Button(up_frame, text="瀏覽...", command=self._on_browse_source).grid(row=0, column=3)

        self.auto_open_colab_var = tk.BooleanVar(value=self.config.auto_open_colab_after_upload)

        ttk.Label(up_frame, text="批次 ID:").grid(row=1, column=0, sticky=tk.W, pady=(6, 0), padx=(0, 4))
        ttk.Entry(up_frame, textvariable=self.batch_id_var, width=36).grid(row=1, column=1, sticky=tk.W, pady=(6, 0))
        ttk.Button(up_frame, text="僅掃描預覽", command=self._on_scan_source).grid(row=1, column=2, pady=(6, 0), padx=6)
        ttk.Button(up_frame, text="一鍵掃描並上傳至 Drive", command=self._on_upload_batch).grid(row=1, column=3, pady=(6, 0))

        opt_row = ttk.Frame(up_frame)
        opt_row.grid(row=2, column=0, columnspan=4, sticky=tk.EW, pady=(6, 0))
        ttk.Label(opt_row, textvariable=self.scan_summary_var).pack(side=tk.LEFT)
        ttk.Button(opt_row, text="開啟 Colab Notebook", command=self._on_open_colab).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Checkbutton(
            opt_row,
            text="上傳完成自動開啟 Colab",
            variable=self.auto_open_colab_var,
            command=self._on_save_config,
        ).pack(side=tk.RIGHT)

        # 3. Cloud Batch Progress & ETA
        cloud_frame = ttk.LabelFrame(self.tab_batch, text="雲端分析進度與 ETA 監控（支援背景自動輪詢）", padding=8)
        cloud_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        self.auto_poll_var = tk.BooleanVar(value=self.config.auto_poll_enabled)
        self.auto_download_var = tk.BooleanVar(value=self.config.auto_download_done_bundle)

        bar = ttk.Frame(cloud_frame)
        bar.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(bar, text="立即重新整理", command=self._on_refresh_batches).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(bar, text="下載輕量審核預覽包並開啟審核", command=self._on_download_and_open_review).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(bar, text="開啟本機既有審核目錄...", command=self._on_open_local_review_dir).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Checkbutton(
            bar,
            text=f"每 {self.config.auto_poll_interval_sec} 秒自動輪詢",
            variable=self.auto_poll_var,
            command=self._on_toggle_auto_poll,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(
            bar,
            text="完成時自動下載審核包",
            variable=self.auto_download_var,
            command=self._on_save_config,
        ).pack(side=tk.LEFT)

        cols = ("batch_id", "state", "stage", "progress", "current_item", "eta", "ready", "done")
        self.batch_tree = ttk.Treeview(cloud_frame, columns=cols, show="headings", height=7)
        col_specs = {
            "batch_id": ("Batch ID", 180),
            "state": ("狀態", 100),
            "stage": ("目前階段", 155),
            "progress": ("已完成/總數", 95),
            "current_item": ("目前處理項目", 230),
            "eta": ("預估剩餘 (ETA)", 100),
            "ready": ("READY", 55),
            "done": ("DONE", 55),
        }
        for c, (label, w) in col_specs.items():
            self.batch_tree.heading(c, text=label)
            self.batch_tree.column(c, width=w, anchor=tk.W)
        self.batch_tree.pack(fill=tk.BOTH, expand=True)
        self.batch_tree.bind("<<TreeviewSelect>>", self._on_select_cloud_batch)

        prog_row = ttk.Frame(cloud_frame)
        prog_row.pack(fill=tk.X, pady=(6, 0))
        self.progress_bar = ttk.Progressbar(prog_row, mode="determinate", maximum=100)
        self.progress_bar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.progress_detail_var = tk.StringVar(value="選擇雲端批次可檢視進度條與 ETA。")
        ttk.Label(prog_row, textvariable=self.progress_detail_var).pack(side=tk.LEFT)

        # 4. Logs
        log_frame = ttk.LabelFrame(self.tab_batch, text="執行日誌", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)
        self.log_text = tk.Text(log_frame, height=8, state=tk.DISABLED, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _build_review_tab(self) -> None:
        # Top toolbar
        top = ttk.Frame(self.tab_review)
        top.pack(fill=tk.X, pady=(0, 6))

        self.review_banner_var = tk.StringVar(value="尚未載入審核批次（請先從分頁 1 下載預覽包或開啟本機快取目錄）。")
        ttk.Label(top, textvariable=self.review_banner_var, font=("Microsoft JhengHei UI", 10, "bold")).pack(
            side=tk.LEFT, padx=(0, 12)
        )
        ttk.Button(top, text="開啟審核目錄...", command=self._on_open_local_review_dir).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(top, text="指定本機原圖備援...", command=self._on_choose_fallback_source).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(top, text="儲存並同步修改回雲端", command=self._on_sync_overrides_to_cloud).pack(side=tk.RIGHT)

        # Main 3-pane PanedWindow
        paned = ttk.PanedWindow(self.tab_review, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True)

        # Left pane: Partition & Folder Tree + Group Rename
        left_pane = ttk.LabelFrame(paned, text="分區與虛擬資料夾（整群改名）", padding=6)
        self.partition_tree = ttk.Treeview(left_pane, show="tree", selectmode="browse")
        self.partition_tree.pack(fill=tk.BOTH, expand=True)
        self.partition_tree.bind("<<TreeviewSelect>>", self._on_partition_tree_select)

        ttk.Button(left_pane, text="整群資料夾改名...", command=self._on_rename_selected_folder).pack(
            fill=tk.X, pady=(6, 0)
        )
        paned.add(left_pane, weight=2)

        # Middle pane: Multi-select media list + One-click partition reassignment
        mid_pane = ttk.LabelFrame(paned, text="媒體清單（支援 Ctrl/Shift 多選）", padding=6)
        mcols = ("orig_name", "type", "taken_at", "score", "tag", "override")
        self.media_tree = ttk.Treeview(mid_pane, columns=mcols, show="headings", selectmode="extended")
        m_specs = {
            "orig_name": ("原檔名", 165),
            "type": ("類型", 48),
            "taken_at": ("拍攝時間", 135),
            "score": ("畫質分", 55),
            "tag": ("車款 / 地點 / 原因", 145),
            "override": ("人工調整", 65),
        }
        for c, (label, w) in m_specs.items():
            self.media_tree.heading(c, text=label)
            self.media_tree.column(c, width=w, anchor=tk.W)
        self.media_tree.pack(fill=tk.BOTH, expand=True)
        self.media_tree.bind("<<TreeviewSelect>>", self._on_media_select)

        action_box = ttk.LabelFrame(mid_pane, text="多選一鍵調整分區", padding=6)
        action_box.pack(fill=tk.X, pady=(6, 0))
        quick_buttons = [
            ("life_quarter", "→ 季度生活"),
            ("event_place", "→ 景點事件"),
            ("vehicle_history", "→ 歷代愛車"),
            ("family_issues", "→ 家庭問題"),
            ("cull_burst", "→ 連拍淘汰"),
            ("manual_trash", "→ 待刪隔離"),
        ]
        for idx, (part_key, label) in enumerate(quick_buttons):
            r, c = divmod(idx, 3)
            ttk.Button(
                action_box,
                text=label,
                command=lambda pk=part_key: self._on_bulk_move_partition(pk),
            ).grid(row=r, column=c, sticky=tk.EW, padx=3, pady=2)
            action_box.columnconfigure(c, weight=1)

        paned.add(mid_pane, weight=4)

        # Right pane: Dual Image Comparison (Selected vs Best in Burst)
        right_pane = ttk.LabelFrame(paned, text="雙圖對比（目前選取 vs 同組最佳照 best_ref）", padding=6)

        self.sel_title_var = tk.StringVar(value="目前選取：-")
        ttk.Label(right_pane, textvariable=self.sel_title_var, wraplength=340).pack(anchor=tk.W)
        self.sel_img_label = ttk.Label(right_pane, text="（無縮圖）", anchor=tk.CENTER, relief=tk.SUNKEN)
        self.sel_img_label.pack(fill=tk.BOTH, expand=True, pady=(2, 8))

        self.best_title_var = tk.StringVar(value="同組最佳照（best_ref）：-")
        ttk.Label(right_pane, textvariable=self.best_title_var, wraplength=340).pack(anchor=tk.W)
        self.best_img_label = ttk.Label(right_pane, text="（無對照圖）", anchor=tk.CENTER, relief=tk.SUNKEN)
        self.best_img_label.pack(fill=tk.BOTH, expand=True, pady=(2, 6))

        self.detail_info_var = tk.StringVar(value="點選左側媒體可檢視完整分析欄位與建議檔名。")
        ttk.Label(right_pane, textvariable=self.detail_info_var, wraplength=340, justify=tk.LEFT).pack(anchor=tk.W)
        paned.add(right_pane, weight=3)

    # ------------------------------------------------------------------
    # Logging & Background Runner
    # ------------------------------------------------------------------
    def log_async(self, message: str) -> None:
        self.root.after(0, lambda: self._append_log(message))

    def _append_log(self, message: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _run_in_background(self, task_name: str, fn, silent: bool = False) -> None:
        if self.is_busy:
            if not silent:
                messagebox.showinfo("執行中", "目前已有背景任務執行中，請稍候完成。")
            return
        self.is_busy = True

        def worker() -> None:
            try:
                fn()
            except Exception as exc:
                self.log_async(f"[錯誤] {task_name}: {exc}")
                if not silent:
                    self.root.after(0, lambda err=str(exc): messagebox.showerror(task_name, err))
            finally:
                self.is_busy = False
                self.root.after(0, self._refresh_quota_banner)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Tab 1 Handlers
    # ------------------------------------------------------------------
    def _check_rclone_on_startup(self) -> None:
        ok, info = self.sync_client.check_rclone_available()
        self._append_log(f"[就緒] 偵測到 rclone：{info}" if ok else f"[提醒] {info}")

    def _refresh_quota_banner(self) -> None:
        snap = self.tracker.get_today_snapshot()
        text = (
            f"今日流量（{snap.day}）｜已上傳：{snap.uploaded_gb:.2f} GB｜"
            f"已下載：{snap.downloaded_gb:.2f} GB / 軟上限 {snap.soft_cap_gb:.0f} GB"
            f"（Drive 單日上限約 {snap.hard_limit_gb:.0f} GB，審核預覽包僅含縮圖與索引，幾乎不佔額度）"
        )
        color = "#b00020" if snap.is_download_capped else ("#b26a00" if snap.is_download_warning else "#1f4e79")
        self.quota_var.set(text)
        self.quota_label.configure(foreground=color)

    def _on_save_config(self) -> None:
        self.config.rclone_remote = self.remote_var.get().strip() or "gdrive"
        self.config.drive_project_root = self.drive_root_var.get().strip().strip("/") or "ColabProjects/PhotoOrganizer"
        self.config.local_review_cache_root = self.cache_root_var.get().strip()
        self.config.auto_poll_enabled = bool(self.auto_poll_var.get())
        self.config.auto_download_done_bundle = bool(self.auto_download_var.get())
        self.config.auto_open_colab_after_upload = bool(self.auto_open_colab_var.get())
        save_config(self.config)

    def _on_open_colab(self) -> None:
        url = self.config.colab_notebook_url.strip()
        if url:
            webbrowser.open(url)
            self._append_log(f"[Colab] 已在瀏覽器開啟：{url}")

    def _on_toggle_auto_poll(self) -> None:
        self._on_save_config()
        if self.auto_poll_var.get():
            self._append_log(f"[自動監控] 已啟用每 {self.config.auto_poll_interval_sec} 秒自動更新雲端進度。")
            self._schedule_auto_poll(initial=True)
        else:
            if self._poll_job_id is not None:
                self.root.after_cancel(self._poll_job_id)
                self._poll_job_id = None
            self._append_log("[自動監控] 已暫停自動輪詢。")

    def _schedule_auto_poll(self, initial: bool = False) -> None:
        if self._poll_job_id is not None:
            self.root.after_cancel(self._poll_job_id)
            self._poll_job_id = None
        if not self.auto_poll_var.get():
            return
        delay_ms = 2500 if initial else max(10, self.config.auto_poll_interval_sec) * 1000
        self._poll_job_id = self.root.after(delay_ms, self._auto_poll_tick)

    def _auto_poll_tick(self) -> None:
        self._poll_job_id = None
        if not self.auto_poll_var.get():
            return
        if not self.is_busy:
            self._run_poll_once(silent=True)
        self._schedule_auto_poll(initial=False)

    def _run_poll_once(self, silent: bool = False) -> None:
        def task() -> None:
            batches = self.sync_client.list_batches()
            self.root.after(0, lambda b=batches: self._populate_cloud_batches(b))
            if not silent:
                self.log_async(f"已更新雲端批次狀態，共 {len(batches)} 筆。")

            # Auto-download review bundle once when a batch newly reaches DONE
            if self.auto_download_var.get():
                cache_root = Path(self.config.local_review_cache_root)
                for b in batches:
                    if not b.has_done_flag or b.batch_id in self.auto_downloaded_batches:
                        continue
                    local_done_flag = cache_root / b.batch_id / "DONE.flag"
                    if local_done_flag.exists():
                        self.auto_downloaded_batches.add(b.batch_id)
                        continue
                    self.log_async(f"[自動監控] 偵測到批次 {b.batch_id} 已分析完成，自動背景下載輕量審核包...")
                    local_dir = self.sync_client.download_review_bundle(b.batch_id, cache_root)
                    self.auto_downloaded_batches.add(b.batch_id)
                    self.log_async(f"[完成通知] 批次 {b.batch_id} 審核包已下載至 {local_dir}，可直接切換第 2 分頁開始審核！")
                    self.root.after(0, self.root.bell)

        self._run_in_background("更新雲端進度", task, silent=silent)

    def _on_browse_cache_root(self) -> None:
        chosen = filedialog.askdirectory(title="選擇本機審核快取目錄")
        if chosen:
            self.cache_root_var.set(chosen)

    def _on_browse_source(self) -> None:
        chosen = filedialog.askdirectory(title="選擇要分析的本機照片／MP4 資料夾")
        if chosen:
            self.source_dir_var.set(chosen)
            self.batch_id_var.set(generate_batch_id(Path(chosen).name))

    def _on_scan_source(self) -> None:
        src = self.source_dir_var.get().strip()
        if not src:
            messagebox.showwarning("缺少資料夾", "請先選擇來源資料夾。")
            return
        bid = self.batch_id_var.get().strip()

        def task() -> None:
            manifest = scan_source_folder(Path(src), batch_id=bid)
            self.current_manifest = manifest
            gb = manifest.total_bytes / BYTES_PER_GB
            msg = (
                f"掃描完成：照片 {manifest.photo_count} 張、MP4 {manifest.video_count} 支，"
                f"共 {gb:.2f} GB（已自動排除 Android 垃圾暫存檔 {manifest.excluded_trash_count} 筆）。"
            )
            self.root.after(0, lambda: self.batch_id_var.set(manifest.batch_id))
            self.root.after(0, lambda: self.scan_summary_var.set(msg))
            self.log_async(msg)

        self._run_in_background("掃描來源資料夾", task)

    def _on_upload_batch(self) -> None:
        src = self.source_dir_var.get().strip()
        if not src:
            messagebox.showwarning("缺少資料夾", "請先選擇來源資料夾。")
            return
        self._on_save_config()

        def task() -> None:
            manifest = scan_source_folder(Path(src), batch_id=self.batch_id_var.get().strip())
            self.current_manifest = manifest
            gb = manifest.total_bytes / BYTES_PER_GB
            msg = (
                f"掃描完成：照片 {manifest.photo_count} 張、MP4 {manifest.video_count} 支，"
                f"共 {gb:.2f} GB（已自動排除 Android 垃圾暫存檔 {manifest.excluded_trash_count} 筆）。"
            )
            self.root.after(0, lambda: self.batch_id_var.set(manifest.batch_id))
            self.root.after(0, lambda: self.scan_summary_var.set(msg))
            self.log_async(msg)
            if manifest.total_files == 0:
                raise RuntimeError("找不到支援的照片或 MP4 檔案。")
            rules_path = Path(self.config.rules_config_path)
            self.sync_client.upload_batch(Path(src), manifest, rules_config_path=rules_path)
            if self.auto_open_colab_var.get():
                self.root.after(0, self._on_open_colab)

        self._run_in_background("一鍵掃描並上傳批次", task)

    def _on_refresh_batches(self) -> None:
        self._on_save_config()
        self._run_poll_once(silent=False)

    def _populate_cloud_batches(self, batches: list[CloudBatchOverview]) -> None:
        self.cloud_batches = {b.batch_id: b for b in batches}
        for item in self.batch_tree.get_children():
            self.batch_tree.delete(item)
        for b in batches:
            prog = f"{b.processed_count}/{b.total_count}" if b.total_count else "-"
            self.batch_tree.insert(
                "",
                tk.END,
                iid=b.batch_id,
                values=(
                    b.batch_id,
                    b.state,
                    b.current_stage,
                    prog,
                    b.current_item,
                    b.eta_text,
                    "Y" if b.has_ready_flag else "N",
                    "Y" if b.has_done_flag else "N",
                ),
            )

    def _on_select_cloud_batch(self, _event=None) -> None:
        sel = self.batch_tree.selection()
        if not sel:
            return
        b = self.cloud_batches.get(sel[0])
        if not b:
            return
        pct = (b.processed_count / b.total_count * 100.0) if b.total_count > 0 else 0.0
        self.progress_bar["value"] = pct
        self.progress_detail_var.set(
            f"{b.batch_id}｜{b.current_stage}｜{b.processed_count}/{b.total_count} ({pct:.1f}%)｜ETA: {b.eta_text}"
        )

    def _on_download_and_open_review(self) -> None:
        sel = self.batch_tree.selection()
        if not sel:
            messagebox.showwarning("未選擇批次", "請先點選一個雲端批次。")
            return
        batch_id = sel[0]
        self._on_save_config()
        cache_root = Path(self.config.local_review_cache_root)

        def task() -> None:
            local_dir = self.sync_client.download_review_bundle(batch_id, cache_root)
            self.root.after(0, lambda d=local_dir, bid=batch_id: self._load_review_directory(d, bid))

        self._run_in_background("下載輕量審核預覽包", task)

    def _on_open_local_review_dir(self) -> None:
        chosen = filedialog.askdirectory(title="選擇含 catalog.db 的審核預覽目錄")
        if not chosen:
            return
        p = Path(chosen)
        if not (p / FILE_CATALOG_DB).exists():
            messagebox.showerror("找不到索引", f"目錄內找不到 {FILE_CATALOG_DB}：{p}")
            return
        self._load_review_directory(p, p.name)

    # ------------------------------------------------------------------
    # Tab 2: Review Workbench (Dual Compare, Group Rename, Bulk Partition)
    # ------------------------------------------------------------------
    def _load_review_directory(self, review_dir: Path, batch_id: str) -> None:
        db_path = review_dir / FILE_CATALOG_DB
        if not db_path.exists():
            messagebox.showwarning("尚未產出索引", f"找不到 {db_path}，請確認雲端分析已完成至少 S1。")
            return

        self.active_review_dir = review_dir
        self.active_review_batch_id = batch_id
        with CatalogDB(db_path) as db:
            ov_json = review_dir / FILE_REVIEW_OVERRIDES
            if ov_json.exists():
                db.import_overrides_json(ov_json)
            self.review_records = db.get_effective_records()

        self.review_by_path = {r["relative_path"]: r for r in self.review_records}
        self.review_banner_var.set(
            f"目前審核批次：{batch_id}（共 {len(self.review_records)} 筆；本版僅更新虛擬預覽與覆寫紀錄，不動原檔）"
        )
        self._rebuild_partition_tree()
        self.notebook.select(self.tab_review)

    def _rebuild_partition_tree(self) -> None:
        for node in self.partition_tree.get_children():
            self.partition_tree.delete(node)
        self.tree_node_filter.clear()

        by_part_folder: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        part_totals: dict[str, int] = defaultdict(int)
        for rec in self.review_records:
            p = rec["effective_partition"] or "life_quarter"
            f = rec["effective_folder"] or "(未指定)"
            part_totals[p] += 1
            by_part_folder[p][f] += 1

        for part_key in ALL_PARTITIONS:
            cnt = part_totals.get(part_key, 0)
            label = f"{PARTITION_LABELS_ZH.get(part_key, part_key)} ({cnt})"
            p_iid = f"PART::{part_key}"
            self.partition_tree.insert("", tk.END, iid=p_iid, text=label, open=(cnt > 0))
            self.tree_node_filter[p_iid] = (part_key, "")

            for folder_name, f_cnt in sorted(by_part_folder.get(part_key, {}).items()):
                f_iid = f"FOLDER::{part_key}::{folder_name}"
                self.partition_tree.insert(p_iid, tk.END, iid=f_iid, text=f"📁 {folder_name} ({f_cnt})")
                self.tree_node_filter[f_iid] = (part_key, folder_name)

    def _on_partition_tree_select(self, _event=None) -> None:
        sel = self.partition_tree.selection()
        if not sel:
            return
        part_key, folder_name = self.tree_node_filter.get(sel[0], ("", ""))
        filtered = [
            r
            for r in self.review_records
            if r["effective_partition"] == part_key and (not folder_name or r["effective_folder"] == folder_name)
        ]
        filtered.sort(key=lambda r: (r["taken_at"] or "9999", r["orig_name"]))
        self._populate_media_tree(filtered)

    def _populate_media_tree(self, records: list[dict[str, Any]]) -> None:
        for item in self.media_tree.get_children():
            self.media_tree.delete(item)
        for rec in records:
            tags = [x for x in (rec.get("effective_vehicle"), rec.get("place_name"), rec.get("family_issue_reason"), rec.get("scene_tag")) if x]
            self.media_tree.insert(
                "",
                tk.END,
                iid=rec["relative_path"],
                values=(
                    rec["orig_name"],
                    "MP4" if rec["media_type"] == "video" else "照片",
                    rec["taken_at"][:19] if rec["taken_at"] else "-",
                    f"{rec['cull_score']:.1f}",
                    " / ".join(tags)[:40],
                    "已調整" if rec["has_override"] else "",
                ),
            )

    def _on_choose_fallback_source(self) -> None:
        chosen = filedialog.askdirectory(title="選擇本機原圖資料夾（雲端縮圖缺失時自動顯示預覽）")
        if chosen:
            self.local_fallback_source_dir = Path(chosen)
            self._append_log(f"[審核] 已設定本機原圖預覽備援目錄：{chosen}")
            self._on_media_select()

    def _extract_local_mp4_preview(self, video_path: Path, cache_path: Path) -> Path | None:
        """Extract a representative MP4 preview locally (ffmpeg or cv2) when cloud sheet is missing."""
        if cache_path.exists():
            return cache_path
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if shutil.which("ffmpeg"):
            try:
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-ss",
                        "1.5",
                        "-i",
                        str(video_path),
                        "-frames:v",
                        "1",
                        "-q:v",
                        "4",
                        str(cache_path),
                    ],
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                if cache_path.exists():
                    return cache_path
            except Exception:
                pass
        try:
            import cv2  # type: ignore

            cap = cv2.VideoCapture(str(video_path))
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            target_idx = max(0, total_frames // 3)
            cap.set(cv2.CAP_PROP_POS_FRAMES, target_idx)
            ok, frame = cap.read()
            cap.release()
            if ok and frame is not None:
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                Image.fromarray(rgb).save(cache_path, format="JPEG", quality=82)
                return cache_path
        except Exception:
            pass
        return None

    def _load_thumb_photo(self, rec: dict[str, Any] | None, max_w: int = 340, max_h: int = 230) -> ImageTk.PhotoImage | None:
        if not rec or not self.active_review_dir:
            return None
        candidate_paths: list[Path] = []
        for key in ("compare_thumb_rel", "contact_sheet_rel", "grid_thumb_rel"):
            rel = rec.get(key)
            if rel:
                candidate_paths.append(self.active_review_dir / rel)

        # Local fallback when cloud thumbs are absent (e.g. older batch or offline preview)
        fallback_dirs: list[Path] = []
        if self.local_fallback_source_dir:
            fallback_dirs.append(self.local_fallback_source_dir)
        src_text = self.source_dir_var.get().strip()
        if src_text:
            fallback_dirs.append(Path(src_text))

        if rec.get("media_type") == "photo":
            for fb_dir in fallback_dirs:
                candidate_paths.append(fb_dir / rec["relative_path"])
        elif rec.get("media_type") == "video":
            stem = hashlib.sha1(rec["relative_path"].encode("utf-8")).hexdigest()[:16]
            local_mp4_thumb = self.active_review_dir / "thumbs" / "local_mp4" / f"{stem}.jpg"
            if local_mp4_thumb.exists():
                candidate_paths.append(local_mp4_thumb)
            else:
                for fb_dir in fallback_dirs:
                    vid_file = fb_dir / rec["relative_path"]
                    if vid_file.exists():
                        extracted = self._extract_local_mp4_preview(vid_file, local_mp4_thumb)
                        if extracted:
                            candidate_paths.append(extracted)
                        break

        for p in candidate_paths:
            if p.exists() and p.is_file():
                try:
                    with Image.open(p) as im:
                        im = ImageOps.exif_transpose(im).convert("RGB")
                        im.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
                        return ImageTk.PhotoImage(im)
                except Exception:
                    continue
        return None

    def _on_media_select(self, _event=None) -> None:
        sel = self.media_tree.selection()
        if not sel:
            return
        rec = self.review_by_path.get(sel[0])
        if not rec:
            return

        # Left / Top: currently selected item
        self._photo_ref_left = self._load_thumb_photo(rec)
        if self._photo_ref_left:
            self.sel_img_label.configure(image=self._photo_ref_left, text="")
        else:
            self.sel_img_label.configure(image="", text="（尚無縮圖）")
        self.sel_title_var.set(
            f"目前選取：{rec['orig_name']}｜畫質分：{rec['cull_score']:.1f}｜時間來源：{rec['time_source']}"
        )

        # Right / Bottom: best_ref_src in same burst (or dup_of_path for exact duplicates)
        ref_path = rec.get("best_ref_src") or rec.get("dup_of_path") or ""
        ref_rec = self.review_by_path.get(ref_path) if ref_path else None
        self._photo_ref_right = self._load_thumb_photo(ref_rec)
        if self._photo_ref_right:
            self.best_img_label.configure(image=self._photo_ref_right, text="")
        else:
            self.best_img_label.configure(image="", text="（無連拍或重複對照照）")

        if ref_rec:
            diff = rec["cull_score"] - float(rec.get("best_ref_score") or ref_rec["cull_score"])
            self.best_title_var.set(
                f"對照最佳照：{ref_rec['orig_name']}｜分數：{ref_rec['cull_score']:.1f}（差值 {diff:+.1f}）"
            )
        else:
            self.best_title_var.set("同組最佳照（best_ref）：單張無連拍對照")

        self.detail_info_var.set(
            f"虛擬資料夾：{rec['effective_folder']}\n"
            f"建議檔名：{rec['effective_filename']}\n"
            f"原路徑：{rec['relative_path']}\n"
            f"地點：{rec['place_name'] or '-'}｜愛車：{rec['effective_vehicle'] or '-'} (Tier {rec['vehicle_tier']})\n"
            f"家庭問題：{rec['family_issue_reason'] or '無'}"
        )

    def _on_rename_selected_folder(self) -> None:
        if not self.active_review_dir:
            return
        sel = self.partition_tree.selection()
        if not sel:
            messagebox.showwarning("未選擇資料夾", "請先在左側點選一個資料夾節點。")
            return
        part_key, current_folder = self.tree_node_filter.get(sel[0], ("", ""))
        if not current_folder:
            messagebox.showinfo("提示", "請點選資料夾子節點（📁），而非最外層分區。")
            return

        new_name = simpledialog.askstring(
            "整群資料夾改名（輸入同名資料夾可直接合併）",
            f"請輸入新的資料夾名稱（原名稱：{current_folder}）：",
            initialvalue=current_folder,
            parent=self.root,
        )
        if not new_name or new_name.strip() == current_folder:
            return

        with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
            moved_count = db.rename_effective_folder(part_key, current_folder, new_name.strip())
            db.export_overrides_json(self.active_review_dir / FILE_REVIEW_OVERRIDES)
            self.review_records = db.get_effective_records()

        self.review_by_path = {r["relative_path"]: r for r in self.review_records}
        self._rebuild_partition_tree()
        self._append_log(
            f"[審核] 已將「{current_folder}」（共 {moved_count} 筆）改名／合併至「{new_name.strip()}」。"
        )

    @staticmethod
    def _quarter_folder_for_record(rec: dict[str, Any]) -> str:
        ts = rec.get("taken_at") or ""
        if ts:
            try:
                dt = datetime.fromisoformat(ts)
                q = (dt.month - 1) // 3 + 1
                return f"{dt.year}_Q{q}_生活紀錄"
            except ValueError:
                pass
        return "未定年份_生活紀錄"

    def _choose_target_folder_dialog(
        self,
        title: str,
        prompt: str,
        existing_folders: list[str],
        default_value: str,
    ) -> str | None:
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.geometry("460x155")
        dlg.transient(self.root)
        dlg.grab_set()

        result: dict[str, str | None] = {"value": None}
        frame = ttk.Frame(dlg, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=prompt, wraplength=430).pack(anchor=tk.W, pady=(0, 8))
        var = tk.StringVar(value=default_value)
        combo = ttk.Combobox(frame, textvariable=var, values=existing_folders, width=54)
        combo.pack(fill=tk.X, pady=(0, 12))
        combo.focus_set()

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X)

        def on_ok() -> None:
            val = var.get().strip()
            if val:
                result["value"] = val
            dlg.destroy()

        ttk.Button(btns, text="確定", command=on_ok).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btns, text="取消", command=dlg.destroy).pack(side=tk.RIGHT)
        dlg.bind("<Return>", lambda _e: on_ok())
        self.root.wait_window(dlg)
        return result["value"]

    def _on_bulk_move_partition(self, target_partition: str) -> None:
        if not self.active_review_dir:
            return
        selected = list(self.media_tree.selection())
        if not selected:
            messagebox.showwarning("未選取媒體", "請先在中間清單選取一筆或多筆媒體。")
            return

        existing_in_target = sorted(
            {
                r["effective_folder"]
                for r in self.review_records
                if r["effective_partition"] == target_partition and r.get("effective_folder")
            }
        )

        folder_map: dict[str, str] = {}
        auto_quarter_option = "（依各照片拍攝時間自動歸入對應季度）"

        if target_partition == "life_quarter":
            # Always let user pick an existing subfolder if any exist (or auto-assign by date, or type new)
            if existing_in_target:
                choices = existing_in_target + [auto_quarter_option]
                chosen_folder = self._choose_target_folder_dialog(
                    title="選擇目標資料夾（季度生活紀錄）",
                    prompt="請選擇要移入的既有子資料夾、自動依季度分派，或直接輸入新資料夾名稱：",
                    existing_folders=choices,
                    default_value=existing_in_target[0],
                )
                if not chosen_folder:
                    return
                if chosen_folder == auto_quarter_option:
                    for rel in selected:
                        folder_map[rel] = self._quarter_folder_for_record(self.review_by_path.get(rel, {}))
                else:
                    for rel in selected:
                        folder_map[rel] = chosen_folder
            else:
                for rel in selected:
                    folder_map[rel] = self._quarter_folder_for_record(self.review_by_path.get(rel, {}))
        elif target_partition in ("event_place", "vehicle_history", "family_issues", "cull_burst"):
            first_rec = self.review_by_path.get(selected[0], {})
            ts = first_rec.get("taken_at") or ""
            ym = ts[:7] if len(ts) >= 7 else "未定日期"
            ymd = ts[:10] if len(ts) >= 10 else "未定日期"
            if existing_in_target:
                default_folder = existing_in_target[0]
            elif target_partition == "vehicle_history":
                default_folder = f"歷代愛車/{ts[:4] if len(ts) >= 4 else '未定年份'}_自訂車款"
            elif target_partition == "family_issues":
                default_folder = f"family_issues/{ym}_人工標記"
            elif target_partition == "cull_burst":
                gid = first_rec.get("burst_group_id") or "manual"
                default_folder = f"淘汰預覽/連拍淘汰/{gid}"
            else:
                default_folder = f"{ymd}_自訂事件"

            chosen_folder = self._choose_target_folder_dialog(
                title=f"選擇目標資料夾（{PARTITION_LABELS_ZH.get(target_partition, target_partition)}）",
                prompt="請從下拉清單選擇既有子資料夾，或直接輸入新的資料夾名稱：",
                existing_folders=existing_in_target,
                default_value=default_folder,
            )
            if not chosen_folder:
                return
            for rel in selected:
                folder_map[rel] = chosen_folder
        elif target_partition == "manual_trash":
            if len(existing_in_target) > 1:
                chosen_folder = self._choose_target_folder_dialog(
                    title="選擇目標資料夾（人工待刪隔離）",
                    prompt="請選擇既有的待刪子資料夾或輸入新名稱：",
                    existing_folders=existing_in_target,
                    default_value=existing_in_target[0],
                )
                if not chosen_folder:
                    return
                for rel in selected:
                    folder_map[rel] = chosen_folder
            else:
                for rel in selected:
                    folder_map[rel] = existing_in_target[0] if existing_in_target else "人工待刪隔離"

        with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
            db.bulk_set_partition(selected, target_partition, folder_map=folder_map)
            db.export_overrides_json(self.active_review_dir / FILE_REVIEW_OVERRIDES)
            self.review_records = db.get_effective_records()

        self.review_by_path = {r["relative_path"]: r for r in self.review_records}
        self._rebuild_partition_tree()
        self._append_log(
            f"[審核] 已將 {len(selected)} 筆媒體一鍵調整至「{PARTITION_LABELS_ZH.get(target_partition, target_partition)}」（資料夾已同步歸位）。"
        )

    def _on_sync_overrides_to_cloud(self) -> None:
        if not self.active_review_dir or not self.active_review_batch_id:
            messagebox.showwarning("未載入批次", "請先載入一個審核批次。")
            return
        overrides_path = self.active_review_dir / FILE_REVIEW_OVERRIDES
        with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
            db.export_overrides_json(overrides_path)
        self._on_save_config()

        bid = self.active_review_batch_id
        self._run_in_background(
            "同步審核修改回雲端",
            lambda: self.sync_client.upload_review_overrides(bid, overrides_path),
        )


def main() -> None:
    root = tk.Tk()
    PhotoOrganizerWorkbench(root)
    root.mainloop()


if __name__ == "__main__":
    main()
