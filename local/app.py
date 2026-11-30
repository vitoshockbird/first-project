"""Guided 4-Step Windows Tkinter Workbench for Family Album & MP4 Smart Organizer (v2).

Clear numbered workflow across 3 focused tabs (advanced settings tucked in ⚙ dialog):
  Tab 1 (① 上傳與雲端分析): Step 1 One-click scan & upload -> Step 2 Open Colab & monitor -> Enter Step 3
  Tab 2 (② 審核微調與雲端歸檔): Smart single/dual preview, group rename/merge, subfolder-aware one-click move,
                                save overrides with inline feedback -> Step 3 Server-side safe archive to final_library/
  Tab 3 (③ 完工分批下載回本機): Step 4 Inspect cloud final_library/ -> Resumable download under ~750 GB/day guardrail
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
    ARCHIVE_KEEP_PARTITIONS,
    BYTES_PER_GB,
    FILE_CATALOG_DB,
    FILE_DONE_FLAG,
    FILE_REVIEW_OVERRIDES,
    PARTITION_LABELS_ZH,
)
from shared.schemas import BatchManifest


class PhotoOrganizerWorkbench:
    """Guided 4-step Tkinter workbench (lightweight local UI, zero heavy local AI)."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("家庭相簿與 MP4 智能整理工作台 v2")
        self.root.geometry("1260x840")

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
        self.is_polling = False
        self._poll_job_id: str | None = None

        # Review workbench state
        self.active_review_dir: Path | None = None
        self.active_review_batch_id: str = ""
        self.local_fallback_source_dir: Path | None = None
        self.review_records: list[dict[str, Any]] = []
        self.review_by_path: dict[str, dict[str, Any]] = {}
        self.tree_node_filter: dict[str, tuple[str, str]] = {}
        self._photo_ref_top: ImageTk.PhotoImage | None = None
        self._photo_ref_bottom: ImageTk.PhotoImage | None = None

        self._configure_styles()
        self._build_ui()
        self._refresh_quota_banner()
        self._check_rclone_on_startup()
        self._schedule_auto_poll(initial=True)

    # ------------------------------------------------------------------
    # Styling & Main Layout
    # ------------------------------------------------------------------
    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        style.configure("Primary.TButton", font=("Microsoft JhengHei UI", 10, "bold"), padding=(12, 6))
        style.configure("StepTitle.TLabelframe.Label", font=("Microsoft JhengHei UI", 10, "bold"), foreground="#1a4d80")
        style.configure("Banner.TLabel", font=("Microsoft JhengHei UI", 10, "bold"), foreground="#143d66")

    def _build_ui(self) -> None:
        # Top Guided Workflow Header + Compact Settings Button
        header = ttk.Frame(self.root, padding=(10, 8, 10, 4))
        header.pack(fill=tk.X)

        ttk.Label(
            header,
            text="操作流程：  ① 選資料夾上傳  ➜  ② 開 Colab 分析  ➜  ③ 審核並執行雲端歸檔  ➜  ④ 完工分批下載回本機",
            style="Banner.TLabel",
        ).pack(side=tk.LEFT)
        ttk.Button(header, text="⚙ 連線與進階設定", command=self._open_settings_dialog).pack(side=tk.RIGHT)

        self.quota_var = tk.StringVar(value="")
        self.quota_label = ttk.Label(self.root, textvariable=self.quota_var, foreground="#1f4e79", padding=(12, 0, 12, 4))
        self.quota_label.pack(fill=tk.X)

        # 3 Sequential Numbered Tabs
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 8))

        self.tab_upload = ttk.Frame(self.notebook, padding=10)
        self.tab_review = ttk.Frame(self.notebook, padding=10)
        self.tab_download = ttk.Frame(self.notebook, padding=10)

        self.notebook.add(self.tab_upload, text="  ① 上傳與雲端分析（步驟 1～2）  ")
        self.notebook.add(self.tab_review, text="  ② 審核微調與雲端歸檔（步驟 3）  ")
        self.notebook.add(self.tab_download, text="  ③ 完工分批下載回本機（步驟 4）  ")

        self._build_tab_upload()
        self._build_tab_review()
        self._build_tab_download()

    # ------------------------------------------------------------------
    # Tab 1: Step 1 (Upload) + Step 2 (Colab & Live Monitor)
    # ------------------------------------------------------------------
    def _build_tab_upload(self) -> None:
        # Step 1
        step1 = ttk.LabelFrame(
            self.tab_upload,
            text="步驟 1：選擇本機照片／MP4 資料夾並上傳至 Google Drive",
            style="StepTitle.TLabelframe",
            padding=10,
        )
        step1.pack(fill=tk.X, pady=(0, 10))

        self.source_dir_var = tk.StringVar(value="")
        self.batch_id_var = tk.StringVar(value=generate_batch_id("family"))
        self.scan_summary_var = tk.StringVar(value="請點「瀏覽...」選取要整理的本機照片資料夾（自動支援 MP4 並排除 Android .trashed* 暫存檔）。")
        self.auto_open_colab_var = tk.BooleanVar(value=self.config.auto_open_colab_after_upload)

        row0 = ttk.Frame(step1)
        row0.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(row0, text="來源資料夾：", width=11).pack(side=tk.LEFT)
        ttk.Entry(row0, textvariable=self.source_dir_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(row0, text="瀏覽...", command=self._on_browse_source).pack(side=tk.LEFT)

        row1 = ttk.Frame(step1)
        row1.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(row1, text="批次名稱：", width=11).pack(side=tk.LEFT)
        ttk.Entry(row1, textvariable=self.batch_id_var, width=34).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(
            row1,
            text="▶ 步驟 1：掃描並上傳至雲端",
            style="Primary.TButton",
            command=self._on_upload_batch,
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Checkbutton(
            row1,
            text="上傳完成自動開啟 Colab",
            variable=self.auto_open_colab_var,
            command=self._persist_toggle_prefs,
        ).pack(side=tk.LEFT)

        ttk.Label(step1, textvariable=self.scan_summary_var, foreground="#333333").pack(anchor=tk.W)

        # Step 2
        step2 = ttk.LabelFrame(
            self.tab_upload,
            text="步驟 2：於 Colab 啟動 GPU 分析並等待完成（每 30 秒自動更新）",
            style="StepTitle.TLabelframe",
            padding=10,
        )
        step2.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        self.auto_poll_var = tk.BooleanVar(value=self.config.auto_poll_enabled)
        self.auto_download_var = tk.BooleanVar(value=self.config.auto_download_done_bundle)

        top2 = ttk.Frame(step2)
        top2.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(
            top2,
            text="☁ 步驟 2：開啟 Colab Notebook（按 Ctrl+F9 開跑）",
            style="Primary.TButton",
            command=self._on_open_colab,
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(top2, text="🔄 立即刷新", command=self._on_refresh_batches).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            top2,
            text=f"每 {self.config.auto_poll_interval_sec} 秒自動監控進度",
            variable=self.auto_poll_var,
            command=self._on_toggle_auto_poll,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            top2,
            text="分析完成自動預載縮圖包",
            variable=self.auto_download_var,
            command=self._persist_toggle_prefs,
        ).pack(side=tk.LEFT)

        cols = ("batch_id", "state", "stage", "progress", "current_item", "eta", "ready", "done", "archived")
        self.batch_tree = ttk.Treeview(step2, columns=cols, show="headings", height=7)
        col_specs = {
            "batch_id": ("批次 ID", 185),
            "state": ("狀態", 95),
            "stage": ("目前階段", 145),
            "progress": ("進度", 80),
            "current_item": ("目前處理項目", 210),
            "eta": ("預估剩餘", 85),
            "ready": ("已上傳", 55),
            "done": ("已分析", 55),
            "archived": ("已歸檔", 55),
        }
        for c, (label, w) in col_specs.items():
            self.batch_tree.heading(c, text=label)
            self.batch_tree.column(c, width=w, anchor=tk.W)
        self.batch_tree.pack(fill=tk.BOTH, expand=True)
        self.batch_tree.bind("<<TreeviewSelect>>", self._on_select_cloud_batch)
        self.batch_tree.bind("<Double-1>", lambda _e: self._on_enter_step3_review())

        prog_row = ttk.Frame(step2)
        prog_row.pack(fill=tk.X, pady=(8, 0))
        self.progress_bar = ttk.Progressbar(prog_row, mode="determinate", maximum=100)
        self.progress_bar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        self.progress_detail_var = tk.StringVar(value="點選已分析完成（已分析=Y）的批次，按右側按鈕進入步驟 3 審核。")
        ttk.Label(prog_row, textvariable=self.progress_detail_var).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(
            prog_row,
            text="👀 進入步驟 3：審核所選批次 ➜",
            style="Primary.TButton",
            command=self._on_enter_step3_review,
        ).pack(side=tk.RIGHT)

        # Compact log output
        log_frame = ttk.LabelFrame(self.tab_upload, text="執行日誌", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=False)
        self.log_text = tk.Text(log_frame, height=6, state=tk.DISABLED, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # Tab 2: Step 3 (Review, Group Rename, One-Click Move & Cloud Archive)
    # ------------------------------------------------------------------
    def _build_tab_review(self) -> None:
        top = ttk.Frame(self.tab_review)
        top.pack(fill=tk.X, pady=(0, 6))

        left_info = ttk.Frame(top)
        left_info.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.review_banner_var = tk.StringVar(value="尚未載入審核批次：請先在「① 上傳與雲端分析」選取已分析批次並按「進入步驟 3」。")
        ttk.Label(left_info, textvariable=self.review_banner_var, style="Banner.TLabel").pack(anchor=tk.W)
        self.review_status_var = tk.StringVar(value="提示：修改分區或資料夾名稱後，可按「儲存審核修改」，確認全部滿意再按「執行雲端歸檔」。")
        self.review_status_label = ttk.Label(left_info, textvariable=self.review_status_var, foreground="#1f6e3d")
        self.review_status_label.pack(anchor=tk.W)

        btns_right = ttk.Frame(top)
        btns_right.pack(side=tk.RIGHT)
        ttk.Button(btns_right, text="💾 儲存審核修改", command=self._on_sync_overrides_to_cloud).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            btns_right,
            text="✅ 步驟 3 完成：執行雲端歸檔至 final_library/",
            style="Primary.TButton",
            command=self._on_archive_batch_on_cloud,
        ).pack(side=tk.LEFT)

        # Archive progress bar (inline on Tab 2)
        self.archive_prog_bar = ttk.Progressbar(self.tab_review, mode="determinate", maximum=100)
        self.archive_prog_bar.pack(fill=tk.X, pady=(0, 6))

        # Main 3-pane PanedWindow
        paned = ttk.PanedWindow(self.tab_review, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True)

        # Left pane: Partition & Folder Tree
        left_pane = ttk.LabelFrame(paned, text="分區與虛擬資料夾", padding=6)
        self.partition_tree = ttk.Treeview(left_pane, show="tree", selectmode="browse")
        self.partition_tree.pack(fill=tk.BOTH, expand=True)
        self.partition_tree.bind("<<TreeviewSelect>>", self._on_partition_tree_select)
        ttk.Button(left_pane, text="✏ 整群資料夾改名／合併...", command=self._on_rename_selected_folder).pack(
            fill=tk.X, pady=(6, 0)
        )
        paned.add(left_pane, weight=2)

        # Middle pane: Multi-select media list + One-click move
        mid_pane = ttk.LabelFrame(paned, text="媒體清單（可 Ctrl / Shift 多選）", padding=6)
        mcols = ("orig_name", "type", "taken_at", "score", "tag", "override")
        self.media_tree = ttk.Treeview(mid_pane, columns=mcols, show="headings", selectmode="extended")
        m_specs = {
            "orig_name": ("原檔名", 165),
            "type": ("類型", 48),
            "taken_at": ("拍攝時間", 135),
            "score": ("畫質分", 55),
            "tag": ("場景 / 車款 / 地點 / 原因", 160),
            "override": ("人工調整", 65),
        }
        for c, (label, w) in m_specs.items():
            self.media_tree.heading(c, text=label)
            self.media_tree.column(c, width=w, anchor=tk.W)
        self.media_tree.pack(fill=tk.BOTH, expand=True)
        self.media_tree.bind("<<TreeviewSelect>>", self._on_media_select)

        action_box = ttk.LabelFrame(mid_pane, text="多選一鍵調整分區（目的地有子資料夾時可手動挑選）", padding=6)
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

        # Right pane: Smart Single / Dual Comparison Preview
        self.right_pane = ttk.LabelFrame(paned, text="智慧預覽（單張大圖／連拍自動雙圖對比）", padding=6)

        self.sel_title_var = tk.StringVar(value="請點選左側照片或 MP4 檢視預覽")
        ttk.Label(self.right_pane, textvariable=self.sel_title_var, wraplength=380).pack(anchor=tk.W)
        self.sel_img_label = ttk.Label(self.right_pane, text="（尚無預覽）", anchor=tk.CENTER, relief=tk.SUNKEN)
        self.sel_img_label.pack(fill=tk.BOTH, expand=True, pady=(2, 6))

        # Dual comparison bottom block (packed dynamically ONLY when comparing burst/duplicate!)
        self.compare_frame = ttk.Frame(self.right_pane)
        self.best_title_var = tk.StringVar(value="")
        ttk.Label(self.compare_frame, textvariable=self.best_title_var, wraplength=380, foreground="#8a4b00").pack(anchor=tk.W)
        self.best_img_label = ttk.Label(self.compare_frame, text="", anchor=tk.CENTER, relief=tk.SUNKEN)
        self.best_img_label.pack(fill=tk.BOTH, expand=True, pady=(2, 6))

        self.detail_info_var = tk.StringVar(value="")
        ttk.Label(self.right_pane, textvariable=self.detail_info_var, wraplength=380, justify=tk.LEFT).pack(anchor=tk.W)
        paned.add(self.right_pane, weight=3)

    # ------------------------------------------------------------------
    # Tab 3: Step 4 (Final Library Resumable Batch Download)
    # ------------------------------------------------------------------
    def _build_tab_download(self) -> None:
        info_frame = ttk.LabelFrame(
            self.tab_download,
            text="步驟 4：專案完工後，分批將雲端最終相簿庫（final_library/）下載回本機",
            style="StepTitle.TLabelframe",
            padding=12,
        )
        info_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(
            info_frame,
            text="說明：您在「② 審核微調與雲端歸檔」按下執行歸檔後，所有保留照片與 MP4 都會先安全整理在 Google Drive 的 final_library/。\n"
            "等所有批次都整理定案後，再從這裡分批慢慢下載回本機硬碟（內建斷點續傳與單日 750 GB 流量保護，隔天再按自動接續）。",
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 10))

        self.final_stats_var = tk.StringVar(value="點選「查詢雲端最終相簿庫」以檢視目前已歸檔的總檔案數與容量。")
        stat_row = ttk.Frame(info_frame)
        stat_row.pack(fill=tk.X, pady=(0, 10))
        ttk.Button(stat_row, text="🔄 查詢雲端最終相簿庫", command=self._on_refresh_final_library).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(stat_row, textvariable=self.final_stats_var, font=("Microsoft JhengHei UI", 10, "bold")).pack(side=tk.LEFT)

        dest_row = ttk.Frame(info_frame)
        dest_row.pack(fill=tk.X, pady=(0, 12))
        self.final_dest_var = tk.StringVar(value=self.config.local_final_download_root)
        ttk.Label(dest_row, text="本機最終存放資料夾：", width=18).pack(side=tk.LEFT)
        ttk.Entry(dest_row, textvariable=self.final_dest_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(dest_row, text="選擇資料夾...", command=self._on_browse_final_dest).pack(side=tk.LEFT)

        btn_row = ttk.Frame(info_frame)
        btn_row.pack(fill=tk.X)
        ttk.Button(
            btn_row,
            text="⬇ 步驟 4：分批下載 final_library/ 回本機（斷點續傳）",
            style="Primary.TButton",
            command=self._on_download_final_library,
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(
            btn_row,
            text="📄 僅下載歸檔對照表 (archive_log.csv)",
            command=self._on_download_archive_logs,
        ).pack(side=tk.LEFT)

        folders_frame = ttk.LabelFrame(self.tab_download, text="雲端 final_library/ 目前頂層資料夾清單", padding=8)
        folders_frame.pack(fill=tk.BOTH, expand=True)
        self.final_folders_list = tk.Listbox(folders_frame, font=("Microsoft JhengHei UI", 10))
        self.final_folders_list.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # Compact Settings Dialog (keeps main workflow clean)
    # ------------------------------------------------------------------
    def _open_settings_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("連線與進階設定")
        dlg.geometry("560x310")
        dlg.transient(self.root)
        dlg.grab_set()

        f = ttk.Frame(dlg, padding=14)
        f.pack(fill=tk.BOTH, expand=True)

        remote_v = tk.StringVar(value=self.config.rclone_remote)
        drive_v = tk.StringVar(value=self.config.drive_project_root)
        cache_v = tk.StringVar(value=self.config.local_review_cache_root)
        colab_v = tk.StringVar(value=self.config.colab_notebook_url)

        rows = [
            ("rclone Remote：", remote_v),
            ("Drive 專案目錄：", drive_v),
            ("本機審核快取目錄：", cache_v),
            ("Colab Notebook 網址：", colab_v),
        ]
        for idx, (lbl, var) in enumerate(rows):
            ttk.Label(f, text=lbl).grid(row=idx, column=0, sticky=tk.W, pady=5, padx=(0, 8))
            ttk.Entry(f, textvariable=var, width=52).grid(row=idx, column=1, sticky=tk.EW, pady=5)
        f.columnconfigure(1, weight=1)

        util_row = ttk.Frame(f)
        util_row.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(12, 8))
        ttk.Button(
            util_row,
            text="開啟本機既有審核快取目錄...",
            command=lambda: (dlg.destroy(), self._on_open_local_review_dir()),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            util_row,
            text="指定本機原圖預覽備援目錄...",
            command=lambda: (dlg.destroy(), self._on_choose_fallback_source()),
        ).pack(side=tk.LEFT)

        btn_row = ttk.Frame(f)
        btn_row.grid(row=5, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))

        def on_save() -> None:
            self.config.rclone_remote = remote_v.get().strip() or "gdrive"
            self.config.drive_project_root = drive_v.get().strip().strip("/") or "ColabProjects/PhotoOrganizer"
            self.config.local_review_cache_root = cache_v.get().strip()
            self.config.colab_notebook_url = colab_v.get().strip()
            save_config(self.config)
            self._append_log(f"[設定] 已更新連線設定：{self.config.remote_root()}")
            dlg.destroy()

        ttk.Button(btn_row, text="儲存設定", style="Primary.TButton", command=on_save).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(btn_row, text="取消", command=dlg.destroy).pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # Logging, Quota & Background Runner
    # ------------------------------------------------------------------
    def log_async(self, message: str) -> None:
        self.root.after(0, lambda: self._append_log(message))

    def _append_log(self, message: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _set_review_status(self, message: str, color: str = "#1f6e3d") -> None:
        self.root.after(0, lambda: (self.review_status_var.set(message), self.review_status_label.configure(foreground=color)))

    def _run_in_background(
        self,
        task_name: str,
        fn,
        silent: bool = False,
        is_poll: bool = False,
        on_error=None,
    ) -> bool:
        if is_poll:
            if self.is_polling or self.is_busy:
                return False
            self.is_polling = True
        else:
            if self.is_busy:
                if not silent:
                    messagebox.showinfo("執行中", "目前已有操作執行中，請稍候完成。")
                return False
            self.is_busy = True

        def worker() -> None:
            try:
                fn()
            except Exception as exc:
                self.log_async(f"[錯誤] {task_name}: {exc}")
                if on_error:
                    on_error(str(exc))
                if not silent:
                    self.root.after(0, lambda err=str(exc): messagebox.showerror(task_name, err))
            finally:
                if is_poll:
                    self.is_polling = False
                else:
                    self.is_busy = False
                self.root.after(0, self._refresh_quota_banner)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _check_rclone_on_startup(self) -> None:
        ok, info = self.sync_client.check_rclone_available()
        self._append_log(f"[就緒] 偵測到 rclone：{info}" if ok else f"[提醒] {info}")

    def _refresh_quota_banner(self) -> None:
        snap = self.tracker.get_today_snapshot()
        text = (
            f"Drive 專案：{self.config.remote_root()}  ｜  今日上傳：{snap.uploaded_gb:.2f} GB  ｜  "
            f"今日下載：{snap.downloaded_gb:.2f} GB / 軟上限 {snap.soft_cap_gb:.0f} GB（單日上限約 {snap.hard_limit_gb:.0f} GB）"
        )
        color = "#b00020" if snap.is_download_capped else ("#b26a00" if snap.is_download_warning else "#1f4e79")
        self.quota_var.set(text)
        self.quota_label.configure(foreground=color)

    def _persist_toggle_prefs(self) -> None:
        self.config.auto_poll_enabled = bool(self.auto_poll_var.get())
        self.config.auto_download_done_bundle = bool(self.auto_download_var.get())
        self.config.auto_open_colab_after_upload = bool(self.auto_open_colab_var.get())
        self.config.local_final_download_root = self.final_dest_var.get().strip()
        save_config(self.config)

    # ------------------------------------------------------------------
    # Tab 1 Handlers (Steps 1 & 2)
    # ------------------------------------------------------------------
    def _on_browse_source(self) -> None:
        chosen = filedialog.askdirectory(title="選擇要整理的本機照片／MP4 資料夾")
        if chosen:
            self.source_dir_var.set(chosen)
            self.batch_id_var.set(generate_batch_id(Path(chosen).name))
            self.scan_summary_var.set(f"已選擇資料夾：{chosen}（按下「步驟 1：掃描並上傳至雲端」即開始處理）")

    def _on_upload_batch(self) -> None:
        src = self.source_dir_var.get().strip()
        if not src:
            messagebox.showwarning("缺少資料夾", "請先點「瀏覽...」選擇要整理的來源資料夾。")
            return
        self._persist_toggle_prefs()

        def task() -> None:
            manifest = scan_source_folder(Path(src), batch_id=self.batch_id_var.get().strip())
            self.current_manifest = manifest
            gb = manifest.total_bytes / BYTES_PER_GB
            msg = (
                f"掃描完成：照片 {manifest.photo_count} 張、MP4 {manifest.video_count} 支，"
                f"共 {gb:.2f} GB（已排除 Android 垃圾檔 {manifest.excluded_trash_count} 筆）。"
            )
            self.root.after(0, lambda: self.batch_id_var.set(manifest.batch_id))
            self.root.after(0, lambda: self.scan_summary_var.set(msg))
            self.log_async(msg)
            if manifest.total_files == 0:
                raise RuntimeError("找不到支援的照片或 MP4 檔案。")
            rules_path = Path(self.config.rules_config_path)
            self.sync_client.upload_batch(Path(src), manifest, rules_config_path=rules_path)
            self.root.after(0, lambda: self._run_poll_once(silent=True))
            if self.auto_open_colab_var.get():
                self.root.after(0, self._on_open_colab)

        self._run_in_background("步驟 1：掃描並上傳", task)

    def _on_open_colab(self) -> None:
        url = self.config.colab_notebook_url.strip()
        if url:
            webbrowser.open(url)
            self._append_log(f"[步驟 2] 已在瀏覽器開啟 Colab：{url}")

    def _on_toggle_auto_poll(self) -> None:
        self._persist_toggle_prefs()
        if self.auto_poll_var.get():
            self._append_log(f"[自動監控] 已啟用每 {self.config.auto_poll_interval_sec} 秒自動更新進度。")
            self._schedule_auto_poll(initial=True)
        elif self._poll_job_id is not None:
            self.root.after_cancel(self._poll_job_id)
            self._poll_job_id = None

    def _schedule_auto_poll(self, initial: bool = False) -> None:
        if self._poll_job_id is not None:
            self.root.after_cancel(self._poll_job_id)
            self._poll_job_id = None
        if not self.auto_poll_var.get():
            return
        delay_ms = 2000 if initial else max(10, self.config.auto_poll_interval_sec) * 1000
        self._poll_job_id = self.root.after(delay_ms, self._auto_poll_tick)

    def _auto_poll_tick(self) -> None:
        self._poll_job_id = None
        if not self.auto_poll_var.get():
            return
        if not self.is_busy and not self.is_polling:
            self._run_poll_once(silent=True)
        self._schedule_auto_poll(initial=False)

    def _on_refresh_batches(self) -> None:
        self._run_poll_once(silent=False)

    def _run_poll_once(self, silent: bool = False) -> None:
        def task() -> None:
            batches = self.sync_client.list_batches()
            self.root.after(0, lambda b=batches: self._populate_cloud_batches(b))
            if not silent:
                self.log_async(f"已刷新雲端狀態，共 {len(batches)} 個批次。")

            if self.auto_download_var.get():
                cache_root = Path(self.config.local_review_cache_root)
                for b in batches:
                    if not b.has_done_flag or b.batch_id in self.auto_downloaded_batches:
                        continue
                    if (cache_root / b.batch_id / FILE_DONE_FLAG).exists():
                        self.auto_downloaded_batches.add(b.batch_id)
                        continue
                    self.log_async(f"[自動預載] 偵測到 {b.batch_id} 分析完成，自動下載輕量審核縮圖包...")
                    self.sync_client.download_review_bundle(b.batch_id, cache_root)
                    self.auto_downloaded_batches.add(b.batch_id)
                    self.log_async(f"[就緒通知] 批次 {b.batch_id} 審核包已下載完成，可按「進入步驟 3」開始審核！")
                    self.root.after(0, self.root.bell)

        self._run_in_background("刷新雲端進度", task, silent=silent, is_poll=silent)

    def _populate_cloud_batches(self, batches: list[CloudBatchOverview]) -> None:
        selected = self.batch_tree.selection()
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
                    "Y" if b.has_archived_flag else "N",
                ),
            )
        if selected and selected[0] in self.cloud_batches:
            self.batch_tree.selection_set(selected[0])
            self._on_select_cloud_batch()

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
            f"{b.batch_id}｜{b.state}｜{b.processed_count}/{b.total_count} ({pct:.0f}%)｜ETA: {b.eta_text}"
        )

    def _on_enter_step3_review(self) -> None:
        sel = self.batch_tree.selection()
        if not sel:
            messagebox.showwarning("請選擇批次", "請先在列表中點選一個已分析完成（已分析=Y）的批次。")
            return
        batch_id = sel[0]
        cache_root = Path(self.config.local_review_cache_root)
        local_dir = cache_root / batch_id

        # If already cached with DONE.flag & catalog.db, open immediately; otherwise download first
        if (local_dir / FILE_CATALOG_DB).exists() and (local_dir / FILE_DONE_FLAG).exists():
            self._load_review_directory(local_dir, batch_id)
            return

        def task() -> None:
            downloaded = self.sync_client.download_review_bundle(batch_id, cache_root)
            self.root.after(0, lambda d=downloaded, bid=batch_id: self._load_review_directory(d, bid))

        self._run_in_background("載入審核預覽包", task)

    def _on_open_local_review_dir(self) -> None:
        chosen = filedialog.askdirectory(title="選擇含 catalog.db 的審核預覽目錄")
        if not chosen:
            return
        p = Path(chosen)
        if not (p / FILE_CATALOG_DB).exists():
            messagebox.showerror("找不到索引", f"目錄內找不到 {FILE_CATALOG_DB}：{p}")
            return
        self._load_review_directory(p, p.name)

    def _on_choose_fallback_source(self) -> None:
        chosen = filedialog.askdirectory(title="選擇本機原圖資料夾（備援預覽用）")
        if chosen:
            self.local_fallback_source_dir = Path(chosen)
            self._on_media_select()

    # ------------------------------------------------------------------
    # Tab 2 Handlers (Step 3: Review, Smart Single/Dual Preview & Archive)
    # ------------------------------------------------------------------
    def _load_review_directory(self, review_dir: Path, batch_id: str) -> None:
        db_path = review_dir / FILE_CATALOG_DB
        if not db_path.exists():
            messagebox.showwarning("尚未產出索引", f"找不到 {db_path}，請確認 Colab 分析已完成。")
            return

        self.active_review_dir = review_dir
        self.active_review_batch_id = batch_id
        with CatalogDB(db_path) as db:
            ov_json = review_dir / FILE_REVIEW_OVERRIDES
            if ov_json.exists():
                db.import_overrides_json(ov_json)
            self.review_records = db.get_effective_records()

        self.review_by_path = {r["relative_path"]: r for r in self.review_records}
        keep_cnt = sum(1 for r in self.review_records if r["effective_partition"] in ARCHIVE_KEEP_PARTITIONS)
        self.review_banner_var.set(f"步驟 3 審核中：{batch_id}（共 {len(self.review_records)} 筆｜預計歸檔保留 {keep_cnt} 筆）")
        self._set_review_status("審核完成後，請點右側「✅ 步驟 3 完成：執行雲端歸檔至 final_library/」。")
        self.archive_prog_bar["value"] = 0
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

        keep_cnt = sum(1 for r in self.review_records if r["effective_partition"] in ARCHIVE_KEEP_PARTITIONS)
        if self.active_review_batch_id:
            self.review_banner_var.set(
                f"步驟 3 審核中：{self.active_review_batch_id}（共 {len(self.review_records)} 筆｜預計歸檔保留 {keep_cnt} 筆）"
            )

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
            tags = [
                x
                for x in (
                    rec.get("effective_vehicle"),
                    rec.get("place_name"),
                    rec.get("family_issue_reason"),
                    rec.get("scene_tag"),
                )
                if x
            ]
            self.media_tree.insert(
                "",
                tk.END,
                iid=rec["relative_path"],
                values=(
                    rec["orig_name"],
                    "MP4" if rec["media_type"] == "video" else "照片",
                    rec["taken_at"][:19] if rec["taken_at"] else "-",
                    f"{rec['cull_score']:.1f}",
                    " / ".join(tags)[:42],
                    "已調整" if rec["has_override"] else "",
                ),
            )

    def _extract_local_mp4_preview(self, video_path: Path, cache_path: Path) -> Path | None:
        if cache_path.exists():
            return cache_path
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if shutil.which("ffmpeg"):
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-ss", "1.5", "-i", str(video_path), "-frames:v", "1", "-q:v", "4", str(cache_path)],
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                if cache_path.exists():
                    return cache_path
            except Exception:
                pass
        return None

    def _load_thumb_photo(self, rec: dict[str, Any] | None, max_w: int, max_h: int) -> ImageTk.PhotoImage | None:
        if not rec or not self.active_review_dir:
            return None
        candidates: list[Path] = []
        for key in ("compare_thumb_rel", "contact_sheet_rel", "grid_thumb_rel"):
            rel = rec.get(key)
            if rel:
                candidates.append(self.active_review_dir / rel)

        fb_dirs: list[Path] = []
        if self.local_fallback_source_dir:
            fb_dirs.append(self.local_fallback_source_dir)
        src_text = self.source_dir_var.get().strip()
        if src_text:
            fb_dirs.append(Path(src_text))

        if rec.get("media_type") == "photo":
            for d in fb_dirs:
                candidates.append(d / rec["relative_path"])
        elif rec.get("media_type") == "video":
            stem = hashlib.sha1(rec["relative_path"].encode("utf-8")).hexdigest()[:16]
            local_mp4_thumb = self.active_review_dir / "thumbs" / "local_mp4" / f"{stem}.jpg"
            if local_mp4_thumb.exists():
                candidates.append(local_mp4_thumb)
            else:
                for d in fb_dirs:
                    vf = d / rec["relative_path"]
                    if vf.exists():
                        ex = self._extract_local_mp4_preview(vf, local_mp4_thumb)
                        if ex:
                            candidates.append(ex)
                        break

        for p in candidates:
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

        # Decide whether to show single large preview or dual side-by-side comparison
        ref_path = rec.get("best_ref_src") or rec.get("dup_of_path") or ""
        show_dual = bool(ref_path and ref_path != rec["relative_path"] and ref_path in self.review_by_path)

        if show_dual:
            ref_rec = self.review_by_path[ref_path]
            self._photo_ref_top = self._load_thumb_photo(rec, max_w=370, max_h=230)
            self._photo_ref_bottom = self._load_thumb_photo(ref_rec, max_w=370, max_h=230)
            self.sel_img_label.configure(image=self._photo_ref_top or "", text="" if self._photo_ref_top else "（無縮圖）")
            self.best_img_label.configure(image=self._photo_ref_bottom or "", text="" if self._photo_ref_bottom else "（無對照圖）")
            diff = rec["cull_score"] - float(rec.get("best_ref_score") or ref_rec["cull_score"])
            self.best_title_var.set(
                f"對照同組最佳照：{ref_rec['orig_name']}｜分數：{ref_rec['cull_score']:.1f}（差值 {diff:+.1f}）"
            )
            if not self.compare_frame.winfo_ismapped():
                self.compare_frame.pack(fill=tk.BOTH, expand=True, before=self.right_pane.winfo_children()[-1])
        else:
            if self.compare_frame.winfo_ismapped():
                self.compare_frame.pack_forget()
            self._photo_ref_bottom = None
            self._photo_ref_top = self._load_thumb_photo(rec, max_w=400, max_h=430)
            self.sel_img_label.configure(image=self._photo_ref_top or "", text="" if self._photo_ref_top else "（尚無縮圖）")

        kind_note = "（MP4 四格預覽）" if rec["media_type"] == "video" else ""
        self.sel_title_var.set(
            f"目前選取：{rec['orig_name']} {kind_note}\n畫質分：{rec['cull_score']:.1f}｜時間來源：{rec['time_source']}"
        )
        self.detail_info_var.set(
            f"目標資料夾：{rec['effective_folder']}\n"
            f"建議檔名：{rec['effective_filename']}\n"
            f"地點：{rec['place_name'] or '-'}｜愛車：{rec['effective_vehicle'] or '-'} (Tier {rec['vehicle_tier']})\n"
            f"場景：{rec['scene_tag'] or '-'}｜家庭問題：{rec['family_issue_reason'] or '無'}"
        )

    def _on_rename_selected_folder(self) -> None:
        if not self.active_review_dir:
            return
        sel = self.partition_tree.selection()
        if not sel:
            messagebox.showwarning("未選擇資料夾", "請先在左側點選一個資料夾子節點（📁）。")
            return
        part_key, current_folder = self.tree_node_filter.get(sel[0], ("", ""))
        if not current_folder:
            messagebox.showinfo("提示", "請點選資料夾子節點（📁），而非最外層分區。")
            return

        new_name = simpledialog.askstring(
            "整群資料夾改名／合併",
            f"請輸入新的資料夾名稱（輸入既有同名資料夾可直接合併）：\n原名稱：{current_folder}",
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
        self._set_review_status(f"已將「{current_folder}」（{moved_count} 筆）改名／合併為「{new_name.strip()}」，記得按「儲存審核修改」或直接「執行雲端歸檔」。")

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
        self, title: str, prompt: str, existing_folders: list[str], default_value: str
    ) -> str | None:
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.geometry("470x160")
        dlg.transient(self.root)
        dlg.grab_set()

        result: dict[str, str | None] = {"value": None}
        frame = ttk.Frame(dlg, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=prompt, wraplength=440).pack(anchor=tk.W, pady=(0, 8))
        var = tk.StringVar(value=default_value)
        combo = ttk.Combobox(frame, textvariable=var, values=existing_folders, width=56)
        combo.pack(fill=tk.X, pady=(0, 12))
        combo.focus_set()

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X)

        def on_ok() -> None:
            val = var.get().strip()
            if val:
                result["value"] = val
            dlg.destroy()

        ttk.Button(btns, text="確定", style="Primary.TButton", command=on_ok).pack(side=tk.RIGHT, padx=(6, 0))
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
        auto_quarter_opt = "（依各照片拍攝時間自動歸入對應季度）"

        if target_partition == "life_quarter":
            if existing_in_target:
                chosen = self._choose_target_folder_dialog(
                    title="選擇目標資料夾（季度生活紀錄）",
                    prompt="請選擇要移入的既有子資料夾、自動依季度分派，或直接輸入新資料夾名稱：",
                    existing_folders=existing_in_target + [auto_quarter_opt],
                    default_value=existing_in_target[0],
                )
                if not chosen:
                    return
                for rel in selected:
                    folder_map[rel] = (
                        self._quarter_folder_for_record(self.review_by_path.get(rel, {}))
                        if chosen == auto_quarter_opt
                        else chosen
                    )
            else:
                for rel in selected:
                    folder_map[rel] = self._quarter_folder_for_record(self.review_by_path.get(rel, {}))
        elif target_partition in ("event_place", "vehicle_history", "family_issues", "cull_burst"):
            first_rec = self.review_by_path.get(selected[0], {})
            ts = first_rec.get("taken_at") or ""
            ym = ts[:7] if len(ts) >= 7 else "未定日期"
            ymd = ts[:10] if len(ts) >= 10 else "未定日期"
            if existing_in_target:
                default_f = existing_in_target[0]
            elif target_partition == "vehicle_history":
                default_f = f"歷代愛車/{ts[:4] if len(ts) >= 4 else '未定年份'}_自訂車款"
            elif target_partition == "family_issues":
                default_f = f"family_issues/{ym}_人工標記"
            elif target_partition == "cull_burst":
                default_f = f"淘汰預覽/連拍淘汰/{first_rec.get('burst_group_id') or 'manual'}"
            else:
                default_f = f"{ymd}_自訂事件"

            chosen = self._choose_target_folder_dialog(
                title=f"選擇目標資料夾（{PARTITION_LABELS_ZH.get(target_partition, target_partition)}）",
                prompt="請從下拉清單選擇既有子資料夾，或直接輸入新的資料夾名稱：",
                existing_folders=existing_in_target,
                default_value=default_f,
            )
            if not chosen:
                return
            for rel in selected:
                folder_map[rel] = chosen
        else:
            if len(existing_in_target) > 1:
                chosen = self._choose_target_folder_dialog(
                    title="選擇目標資料夾（人工待刪隔離）",
                    prompt="請選擇既有的待刪子資料夾或輸入新名稱：",
                    existing_folders=existing_in_target,
                    default_value=existing_in_target[0],
                )
                if not chosen:
                    return
                for rel in selected:
                    folder_map[rel] = chosen
            else:
                for rel in selected:
                    folder_map[rel] = existing_in_target[0] if existing_in_target else "人工待刪隔離"

        with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
            db.bulk_set_partition(selected, target_partition, folder_map=folder_map)
            db.export_overrides_json(self.active_review_dir / FILE_REVIEW_OVERRIDES)
            self.review_records = db.get_effective_records()

        self.review_by_path = {r["relative_path"]: r for r in self.review_records}
        self._rebuild_partition_tree()
        self._set_review_status(
            f"已將 {len(selected)} 筆移至「{PARTITION_LABELS_ZH.get(target_partition, target_partition)}」。"
        )

    def _on_sync_overrides_to_cloud(self) -> None:
        if not self.active_review_dir or not self.active_review_batch_id:
            messagebox.showwarning("未載入批次", "請先載入一個審核批次。")
            return
        overrides_path = self.active_review_dir / FILE_REVIEW_OVERRIDES
        with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
            db.export_overrides_json(overrides_path)

        bid = self.active_review_batch_id

        def task() -> None:
            self._set_review_status("正在將審核修改同步回 Google Drive...", color="#1f4e79")
            self.root.after(0, lambda: self.archive_prog_bar.configure(value=35))
            self.sync_client.upload_review_overrides(bid, overrides_path)
            self.root.after(0, lambda: self.archive_prog_bar.configure(value=100))
            self._set_review_status(
                f"✓ 已成功儲存並同步 {bid} 的審核修改至雲端！若確認全部滿意，下一步請點「✅ 步驟 3 完成：執行雲端歸檔」。"
            )
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "審核修改已同步",
                    f"批次 {bid} 的審核修改已成功存回雲端！\n\n"
                    "若您已審核完畢，下一步請點右上角「✅ 步驟 3 完成：執行雲端歸檔至 final_library/」，\n"
                    "系統會在 Google Drive 原地整理最終相簿資料夾（免開 Colab GPU、不刪原檔）。",
                ),
            )

        self._run_in_background(
            "儲存並同步審核修改",
            task,
            on_error=lambda err: (
                self.root.after(0, lambda: self.archive_prog_bar.configure(value=0)),
                self._set_review_status(f"✗ 同步失敗：{err}", color="#b00020"),
            ),
        )

    def _on_archive_batch_on_cloud(self) -> None:
        if not self.active_review_dir or not self.active_review_batch_id:
            messagebox.showwarning("未載入批次", "請先載入一個審核批次。")
            return

        bid = self.active_review_batch_id
        review_dir = self.active_review_dir
        keep_cnt = sum(1 for r in self.review_records if r["effective_partition"] in ARCHIVE_KEEP_PARTITIONS)
        excl_cnt = len(self.review_records) - keep_cnt

        ok = messagebox.askyesno(
            "確認執行雲端歸檔（安全複製模式）",
            f"即將在 Google Drive 原地歸檔批次「{bid}」：\n\n"
            f"• 複製保留集至 final_library/：{keep_cnt} 筆（依審核後資料夾與檔名）\n"
            f"• 淘汰／重複／待刪：{excl_cnt} 筆（不複製進 final_library/，安全留在原處）\n"
            f"• 同時產出完整歸檔總表 archive_log.csv\n\n"
            "全程在 Google Drive 伺服器端執行：免開 Colab GPU、不佔您家網路流量、且絕不刪除 incoming/ 原檔。\n"
            "確定開始歸檔嗎？",
        )
        if not ok:
            return

        def on_prog(done: int, total: int, fname: str) -> None:
            pct = (done / total * 100.0) if total else 100.0
            self.root.after(
                0,
                lambda p=pct, d=done, t=total, fn=fname: (
                    self.archive_prog_bar.configure(value=p),
                    self.review_status_var.set(f"雲端原地歸檔中：{d}/{t} ({p:.0f}%) — {fn}"),
                ),
            )

        def task() -> None:
            self._set_review_status(f"正在執行雲端歸檔（0/{keep_cnt}）...", color="#1f4e79")
            res = self.sync_client.archive_batch_on_cloud(bid, review_dir, progress_cb=on_prog)
            self.root.after(0, lambda: self.archive_prog_bar.configure(value=100))
            self._set_review_status(
                f"✓ 雲端歸檔完成！已安全複製 {res['copied']} 筆至 final_library/（未歸檔 {res['excluded']} 筆，失敗 {res['failed']} 筆）。"
            )
            self.root.after(0, lambda: self._run_poll_once(silent=True))

            def prompt_next() -> None:
                go_dl = messagebox.askyesno(
                    "步驟 3：雲端歸檔完成！",
                    f"批次「{bid}」已完成雲端安全歸檔：\n"
                    f"• 成功歸檔至 final_library/：{res['copied']} 筆\n"
                    f"• 留於原處未歸檔：{res['excluded']} 筆\n"
                    f"• 失敗：{res['failed']} 筆\n\n"
                    "要現在切換到「③ 完工分批下載回本機（步驟 4）」檢視最終相簿庫嗎？\n"
                    "（若您還有其他批次要整理，可按「否」繼續處理下一批，全部完工再一次下載。）",
                )
                if go_dl:
                    self.notebook.select(self.tab_download)
                    self._on_refresh_final_library()

            self.root.after(0, prompt_next)

        self._run_in_background(
            "步驟 3：雲端安全歸檔",
            task,
            on_error=lambda err: (
                self.root.after(0, lambda: self.archive_prog_bar.configure(value=0)),
                self._set_review_status(f"✗ 雲端歸檔失敗：{err}", color="#b00020"),
            ),
        )

    # ------------------------------------------------------------------
    # Tab 3 Handlers (Step 4: Final Library Resumable Batch Download)
    # ------------------------------------------------------------------
    def _on_browse_final_dest(self) -> None:
        chosen = filedialog.askdirectory(title="選擇本機最終相簿庫存放資料夾")
        if chosen:
            self.final_dest_var.set(chosen)
            self._persist_toggle_prefs()

    def _on_refresh_final_library(self) -> None:
        def task() -> None:
            count, total_bytes, folders = self.sync_client.get_final_library_stats()
            gb = total_bytes / BYTES_PER_GB

            def update_ui() -> None:
                self.final_stats_var.set(f"雲端 final_library/ 共 {count} 個檔案，總容量 {gb:.2f} GB（{len(folders)} 個頂層資料夾）")
                self.final_folders_list.delete(0, tk.END)
                for fd in folders:
                    self.final_folders_list.insert(tk.END, f"📁 {fd}")

            self.root.after(0, update_ui)

        self._run_in_background("查詢最終相簿庫", task)

    def _on_download_archive_logs(self) -> None:
        dest = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)
        self._persist_toggle_prefs()

        def task() -> None:
            out = self.sync_client.download_archive_logs_only(dest)
            self.root.after(0, lambda: messagebox.showinfo("下載完成", f"歸檔對照表 CSV 已下載至：\n{out}"))

        self._run_in_background("下載歸檔總表", task)

    def _on_download_final_library(self) -> None:
        dest = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)
        self._persist_toggle_prefs()

        snap = self.tracker.get_today_snapshot()
        if snap.is_download_capped:
            messagebox.showwarning(
                "已達今日下載軟上限",
                f"今日已下載 {snap.downloaded_gb:.1f} GB（軟上限 {snap.soft_cap_gb:.0f} GB，Drive 上限約 750 GB）。\n"
                "請明日再按此按鈕，系統會自動斷點續傳。",
            )
            return

        def task() -> None:
            out = self.sync_client.download_final_library(dest, enforce_daily_cap=True)
            self.root.after(
                0,
                lambda: messagebox.showinfo("步驟 4 下載階段完成", f"已將最終相簿庫下載（或安全暫停）至：\n{out}"),
            )

        self._run_in_background("步驟 4：分批下載最終相簿庫", task)


def main() -> None:
    root = tk.Tk()
    PhotoOrganizerWorkbench(root)
    root.mainloop()


if __name__ == "__main__":
    main()
