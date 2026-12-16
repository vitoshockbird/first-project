"""Minimalist Single-Page Workbench for Family Album & Google Photos Organizer (v3.2 Minimal UI).

Design Principles:
- Single-page 3-card layout (no tab-switching clutter; optional spot-check tucked in a popup).
- Zero emoji clutter and short, crisp 3-6 character button labels.
- High-contrast instant Live Status Banner at the top ('待命' / '執行中' / '已完成' / '需注意') with
  immediate button-state feedback ('上傳中...', '下載中...', '核對中...') and live progress bar.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any
import webbrowser

from PIL import Image, ImageOps, ImageTk

from colab.stages.preview_planner import reapply_roster_and_rebuild_plan
from local.batch_builder import generate_batch_id, scan_source_folder
from local.config import DEFAULT_STATE_DIR, LocalConfig, load_config, save_config
from local.hardlink_builder import rebuild_people_highlight_hardlinks
from local.safety_audit import audit_old_source_safe_to_delete
from local.sync_rclone import CloudBatchOverview, RcloneSyncClient
from local.transfer_tracker import TransferTracker
from shared.catalog_db import CatalogDB
from shared.constants import (
    ALL_PARTITIONS,
    BYTES_PER_GB,
    FILE_CATALOG_DB,
    FILE_DONE_FLAG,
    FILE_FACE_DISCOVERY,
    FILE_FACE_ROSTER,
    FILE_REVIEW_OVERRIDES,
    FILE_VEHICLE_DISCOVERY,
    FILE_VEHICLE_ROSTER,
    PARTITION_LABELS_ZH,
    PRIMARY_KEEP_PARTITIONS,
    TRASH_BIN_PARTITIONS,
)
from shared.rules_config import GeoPlace, PersonProfile, load_rules, save_rules
from shared.schemas import FaceClusterInfo, VehicleClusterInfo, read_json, write_json_atomic

# Clean Modern Slate Palette
CLR_BG = "#F1F5F9"
CLR_CARD = "#FFFFFF"
CLR_BORDER = "#CBD5E1"
CLR_TEXT = "#0F172A"
CLR_MUTED = "#64748B"
CLR_PRIMARY = "#2563EB"
CLR_PRIMARY_HOVER = "#1D4ED8"
CLR_SUCCESS = "#059669"
CLR_SUCCESS_HOVER = "#047857"
CLR_ACCENT = "#D97706"
CLR_ACCENT_HOVER = "#B45309"
CLR_ERROR = "#DC2626"
CLR_LOG_BG = "#0F172A"

STATE_LABELS_ZH = {
    "archived": "已完成歸檔",
    "completed": "分析完成",
    "running": "雲端分析中",
    "ready_for_colab": "等待雲端分析",
    "queued": "排隊中",
    "uploading": "上傳中",
    "pending_gpu": "等待 GPU",
    "failed": "執行失敗",
}


def _guess_place_from_folder_name(folder_name: str) -> str:
    leaf = folder_name.strip().rstrip("/").split("/")[-1]
    cleaned = re.sub(r"^(?:19|20)\d{2}(?:[-_]\d{2}(?:[-_]\d{2})?(?:_\d{2}-\d{2})?|[-_]Q[1-4])[-_]?", "", leaf)
    parts = [p for p in cleaned.split("_") if p and p not in ("生活紀錄", "日常紀錄", "親子出遊", "家庭紀錄")]
    return parts[0] if parts else cleaned


class PhotoOrganizerWorkbench:
    """Ultra-clean single-screen workbench with instant visual state feedback."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("家庭相簿與雲端相簿自動整理工作台")
        self.root.geometry("1180x780")
        self.root.minsize(980, 680)
        self.root.configure(bg=CLR_BG)

        self.config: LocalConfig = load_config()
        self.tracker = TransferTracker(
            ledger_path=DEFAULT_STATE_DIR / "transfer_ledger.json",
            warn_gb=self.config.daily_download_warn_gb,
            soft_cap_gb=self.config.daily_download_soft_cap_gb,
        )
        self.sync_client = RcloneSyncClient(self.config, self.tracker, log_cb=self._on_rclone_log)

        self.selected_local_folder: Path | None = None
        self.cloud_batches: dict[str, CloudBatchOverview] = {}
        self.auto_downloaded_batches: set[str] = set()
        self.notified_finished_batches: set[str] = set()
        self.is_busy = False
        self.is_polling = False
        self._poll_job_id: str | None = None
        self._task_started_at: float | None = None
        self._base_run_headline: str = ""
        self._heartbeat_job_id: str | None = None

        # Optional spot-check state (opened on-demand in a clean popup window)
        self.active_review_dir: Path | None = None
        self.active_review_batch_id: str = ""
        self.local_fallback_source_dir: Path | None = None
        self.review_records: list[dict[str, Any]] = []
        self.review_by_path: dict[str, dict[str, Any]] = {}
        self.tree_node_filter: dict[str, tuple[str, str]] = {}
        self._spot_win: tk.Toplevel | None = None
        self._photo_ref_top: ImageTk.PhotoImage | None = None
        self._photo_ref_bottom: ImageTk.PhotoImage | None = None
        self._roster_thumb_refs: list[ImageTk.PhotoImage] = []

        self._configure_styles()
        self._build_ui()
        self._refresh_quota_text()
        self._check_rclone_on_startup()
        self._schedule_auto_poll(initial=True)

    # ------------------------------------------------------------------
    # Styles
    # ------------------------------------------------------------------
    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        base_font = ("Microsoft JhengHei UI", 9)
        bold_font = ("Microsoft JhengHei UI", 9, "bold")
        sec_title_font = ("Microsoft JhengHei UI", 10, "bold")

        style.configure(".", font=base_font, background=CLR_BG, foreground=CLR_TEXT)
        style.configure("TFrame", background=CLR_BG)
        style.configure("Card.TFrame", background=CLR_CARD)
        style.configure("TLabel", background=CLR_BG, foreground=CLR_TEXT)
        style.configure("Card.TLabel", background=CLR_CARD, foreground=CLR_TEXT)
        style.configure("Muted.TLabel", background=CLR_CARD, foreground=CLR_MUTED)
        style.configure("Section.TLabel", background=CLR_CARD, foreground=CLR_TEXT, font=sec_title_font)

        def _btn(name: str, bg: str, fg: str, hover: str, border: str = "", font=bold_font, pad=(14, 6)) -> None:
            style.configure(
                name,
                background=bg,
                foreground=fg,
                font=font,
                padding=pad,
                borderwidth=1 if border else 0,
                bordercolor=border or bg,
                focusthickness=0,
            )
            style.map(
                name,
                background=[("active", hover), ("pressed", hover), ("disabled", "#CBD5E1")],
                foreground=[("disabled", "#64748B")],
            )

        _btn("Primary.TButton", CLR_PRIMARY, "#FFFFFF", CLR_PRIMARY_HOVER)
        _btn("Success.TButton", CLR_SUCCESS, "#FFFFFF", CLR_SUCCESS_HOVER)
        _btn("Accent.TButton", CLR_ACCENT, "#FFFFFF", CLR_ACCENT_HOVER)
        _btn("Outline.TButton", "#FFFFFF", CLR_TEXT, "#F1F5F9", border=CLR_BORDER, font=base_font, pad=(12, 5))

        style.configure(
            "Live.Horizontal.TProgressbar",
            troughcolor="#E2E8F0",
            background=CLR_PRIMARY,
            bordercolor="#E2E8F0",
            lightcolor=CLR_PRIMARY,
            darkcolor=CLR_PRIMARY,
            thickness=8,
        )
        style.configure(
            "Done.Horizontal.TProgressbar",
            troughcolor="#E2E8F0",
            background=CLR_SUCCESS,
            bordercolor="#E2E8F0",
            lightcolor=CLR_SUCCESS,
            darkcolor=CLR_SUCCESS,
            thickness=8,
        )

        style.configure(
            "Treeview",
            background=CLR_CARD,
            fieldbackground=CLR_CARD,
            foreground=CLR_TEXT,
            rowheight=28,
            borderwidth=1,
            bordercolor=CLR_BORDER,
        )
        style.configure(
            "Treeview.Heading",
            background="#F8FAFC",
            foreground="#334155",
            font=bold_font,
            padding=(8, 6),
            relief="flat",
        )
        style.map(
            "Treeview",
            background=[("selected", "#DBEAFE")],
            foreground=[("selected", "#1E3A8A")],
        )

    # ------------------------------------------------------------------
    # Single-Page Minimalist Layout
    # ------------------------------------------------------------------
    def _make_card(self, parent: tk.Misc, pad_x: int = 14, pad_y: int = 12) -> tk.Frame:
        outer = tk.Frame(parent, bg=CLR_CARD, highlightbackground=CLR_BORDER, highlightthickness=1)
        inner = tk.Frame(outer, bg=CLR_CARD, padx=pad_x, pady=pad_y)
        inner.pack(fill=tk.BOTH, expand=True)
        outer._inner = inner  # type: ignore[attr-defined]
        return outer

    def _build_ui(self) -> None:
        # 0. TOP LIVE STATUS BANNER (Immediate visual feedback on every click!)
        status_card = self._make_card(self.root, pad_x=16, pad_y=12)
        status_card.pack(fill=tk.X, padx=14, pady=(12, 8))
        sc = status_card._inner  # type: ignore[attr-defined]

        top_row = tk.Frame(sc, bg=CLR_CARD)
        top_row.pack(fill=tk.X)

        left_status = tk.Frame(top_row, bg=CLR_CARD)
        left_status.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.status_badge = tk.Label(
            left_status,
            text=" 待命 ",
            font=("Microsoft JhengHei UI", 10, "bold"),
            bg="#E2E8F0",
            fg="#334155",
            padx=10,
            pady=3,
        )
        self.status_badge.pack(side=tk.LEFT, padx=(0, 12))

        self.status_headline_var = tk.StringVar(value="系統已就緒，請選擇照片來源開始處理")
        self.status_headline_lbl = tk.Label(
            left_status,
            textvariable=self.status_headline_var,
            font=("Microsoft JhengHei UI", 11, "bold"),
            bg=CLR_CARD,
            fg=CLR_TEXT,
            anchor=tk.W,
        )
        self.status_headline_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        right_tools = tk.Frame(top_row, bg=CLR_CARD)
        right_tools.pack(side=tk.RIGHT)
        ttk.Button(right_tools, text="成員與愛車點名", style="Outline.TButton", command=self._open_roster_dialog).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(right_tools, text="進階抽查", style="Outline.TButton", command=self._on_open_spot_check).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(right_tools, text="系統設定", style="Outline.TButton", command=self._open_settings_dialog).pack(
            side=tk.LEFT
        )

        self.live_prog_bar = ttk.Progressbar(
            sc, mode="determinate", maximum=100, style="Live.Horizontal.TProgressbar"
        )
        self.live_prog_bar.pack(fill=tk.X, pady=(10, 4))

        sub_row = tk.Frame(sc, bg=CLR_CARD)
        sub_row.pack(fill=tk.X)
        self.status_sub_var = tk.StringVar(value="全自動歸檔模式已啟用（跑完雲端分析會直接整理好供下載，免逐張審核）")
        tk.Label(sub_row, textvariable=self.status_sub_var, font=("Microsoft JhengHei UI", 8), bg=CLR_CARD, fg=CLR_MUTED).pack(
            side=tk.LEFT
        )
        self.quota_var = tk.StringVar(value="")
        self.quota_label = tk.Label(
            sub_row, textvariable=self.quota_var, font=("Microsoft JhengHei UI", 8), bg=CLR_CARD, fg=CLR_MUTED
        )
        self.quota_label.pack(side=tk.RIGHT)

        # 1. CARD 1: DUAL-TRACK SOURCE INPUT (Left: Local Folder | Right: Google Photos Range)
        row1 = tk.Frame(self.root, bg=CLR_BG)
        row1.pack(fill=tk.X, padx=14, pady=(0, 8))
        row1.columnconfigure(0, weight=1)
        row1.columnconfigure(1, weight=1)

        # 1A. Local Folder
        c1a = self._make_card(row1)
        c1a.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        in1a = c1a._inner  # type: ignore[attr-defined]
        ttk.Label(in1a, text="1A. 本機資料夾上傳", style="Section.TLabel").pack(anchor=tk.W, pady=(0, 8))

        r1a = tk.Frame(in1a, bg=CLR_CARD)
        r1a.pack(fill=tk.X)
        self.local_folder_var = tk.StringVar(value="")
        ent_loc = ttk.Entry(r1a, textvariable=self.local_folder_var)
        ent_loc.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(r1a, text="選擇資料夾", style="Outline.TButton", command=self._on_pick_local_folder).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self.btn_upload = ttk.Button(r1a, text="開始上傳", style="Primary.TButton", command=self._on_start_upload)
        self.btn_upload.pack(side=tk.LEFT)
        ttk.Label(in1a, text="自動掃描照片與影片（JPG / HEIC / MP4 / MOV），排除垃圾暫存檔", style="Muted.TLabel").pack(
            anchor=tk.W, pady=(6, 0)
        )

        # 1B. Google Photos Cloud Range
        c1b = self._make_card(row1)
        c1b.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        in1b = c1b._inner  # type: ignore[attr-defined]

        h1b = tk.Frame(in1b, bg=CLR_CARD)
        h1b.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(h1b, text="1B. Google 雲端相簿區間處理", style="Section.TLabel").pack(side=tk.LEFT)
        ttk.Label(h1b, text="原雲端相簿保持不動", style="Muted.TLabel").pack(side=tk.RIGHT)

        r1b = tk.Frame(in1b, bg=CLR_CARD)
        r1b.pack(fill=tk.X)
        ttk.Label(r1b, text="起訖年月：", style="Card.TLabel").pack(side=tk.LEFT)
        self.takeout_start_var = tk.StringVar(value="2026-01")
        ttk.Entry(r1b, textvariable=self.takeout_start_var, width=10).pack(side=tk.LEFT, padx=(4, 6))
        ttk.Label(r1b, text="至", style="Card.TLabel").pack(side=tk.LEFT)
        self.takeout_end_var = tk.StringVar(value="2026-09")
        ttk.Entry(r1b, textvariable=self.takeout_end_var, width=10).pack(side=tk.LEFT, padx=(6, 10))

        self.btn_takeout = ttk.Button(
            r1b, text="送出區間任務", style="Primary.TButton", command=self._on_trigger_google_takeout_range
        )
        self.btn_takeout.pack(side=tk.RIGHT)
        self.btn_check_takeout = ttk.Button(
            r1b, text="檢查匯出包", style="Outline.TButton", command=self._on_check_cloud_takeout
        )
        self.btn_check_takeout.pack(side=tk.RIGHT, padx=(0, 6))

        self.takeout_info_var = tk.StringVar(value="讀取雲端 Takeout 匯出包，在雲端硬碟產出分類副本供下載")
        ttk.Label(in1b, textvariable=self.takeout_info_var, style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 0))

        # 2. CARD 2: CLOUD PROGRESS TABLE
        c2 = self._make_card(self.root)
        c2.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 8))
        in2 = c2._inner  # type: ignore[attr-defined]

        h2 = tk.Frame(in2, bg=CLR_CARD)
        h2.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(h2, text="2. 雲端自動分類進度", style="Section.TLabel").pack(side=tk.LEFT)
        ttk.Label(h2, text="（每 30 秒背景靜默更新；雙擊已完成批次可開啟抽查）", style="Muted.TLabel").pack(
            side=tk.LEFT, padx=(8, 0)
        )

        self.btn_refresh = ttk.Button(h2, text="重新整理", style="Outline.TButton", command=self._on_refresh_batches)
        self.btn_refresh.pack(side=tk.RIGHT)
        ttk.Button(h2, text="開啟雲端分析", style="Accent.TButton", command=self._on_open_colab).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

        cols = ("batch_id", "state_zh", "stage", "progress", "eta")
        self.batch_tree = ttk.Treeview(in2, columns=cols, show="headings", height=7)
        col_specs = {
            "batch_id": ("批次名稱", 280),
            "state_zh": ("目前狀態", 140),
            "stage": ("執行階段", 200),
            "progress": ("處理進度", 140),
            "eta": ("預估剩餘時間", 120),
        }
        for c, (label, w) in col_specs.items():
            self.batch_tree.heading(c, text=label)
            self.batch_tree.column(c, width=w, anchor=tk.W)
        self.batch_tree.tag_configure("done_row", background="#ECFDF5", foreground="#065F46")
        self.batch_tree.tag_configure("run_row", background="#EFF6FF", foreground="#1E40AF")
        self.batch_tree.tag_configure("err_row", background="#FEF2F2", foreground="#991B1B")
        self.batch_tree.tag_configure("odd_row", background="#F8FAFC")
        self.batch_tree.pack(fill=tk.BOTH, expand=True)
        self.batch_tree.bind("<<TreeviewSelect>>", self._on_select_cloud_batch)
        self.batch_tree.bind("<Double-1>", lambda _e: self._on_open_spot_check())

        # 3. CARD 3: LOCAL DOWNLOAD & PRE-DELETE SAFETY AUDIT
        c3 = self._make_card(self.root)
        c3.pack(fill=tk.X, padx=14, pady=(0, 8))
        in3 = c3._inner  # type: ignore[attr-defined]

        h3 = tk.Frame(in3, bg=CLR_CARD)
        h3.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(h3, text="3. 下載回本機與刪舊檔對帳", style="Section.TLabel").pack(side=tk.LEFT)
        self.final_stats_var = tk.StringVar(value="自動排除 100% 重複檔；出遊完整保留於活動夾，日常照按成員單一歸位不重複")
        ttk.Label(h3, textvariable=self.final_stats_var, style="Muted.TLabel").pack(side=tk.RIGHT)

        dl_row = tk.Frame(in3, bg=CLR_CARD)
        dl_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(dl_row, text="本機總相簿位置：", style="Card.TLabel", width=16).pack(side=tk.LEFT)
        self.final_dest_var = tk.StringVar(value=self.config.local_final_download_root)
        ttk.Entry(dl_row, textvariable=self.final_dest_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(dl_row, text="變更路徑", style="Outline.TButton", command=self._on_browse_final_dest).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self.btn_download = ttk.Button(
            dl_row, text="下載至本機", style="Success.TButton", command=self._on_download_final_library
        )
        self.btn_download.pack(side=tk.LEFT)

        au_row = tk.Frame(in3, bg=CLR_CARD)
        au_row.pack(fill=tk.X)
        ttk.Label(au_row, text="欲刪除舊資料夾：", style="Card.TLabel", width=16).pack(side=tk.LEFT)
        self.old_src_audit_var = tk.StringVar(value="")
        ttk.Entry(au_row, textvariable=self.old_src_audit_var, width=36).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(au_row, text="選擇舊檔", style="Outline.TButton", command=self._on_browse_old_source_audit).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self.btn_audit = ttk.Button(
            au_row, text="刪舊檔對帳", style="Outline.TButton", command=self._on_run_pre_delete_safety_audit
        )
        self.btn_audit.pack(side=tk.LEFT, padx=(0, 12))

        self.audit_result_var = tk.StringVar(value="對帳狀態：尚未檢查")
        self.audit_result_lbl = tk.Label(
            au_row,
            textvariable=self.audit_result_var,
            font=("Microsoft JhengHei UI", 9, "bold"),
            bg=CLR_CARD,
            fg=CLR_MUTED,
            anchor=tk.W,
        )
        self.audit_result_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # 4. COMPACT 3-LINE LOG FOOTER
        log_box = tk.Frame(self.root, bg=CLR_LOG_BG, highlightbackground="#334155", highlightthickness=1)
        log_box.pack(fill=tk.X, padx=14, pady=(0, 12))
        self.activity_text = tk.Text(
            log_box,
            height=3,
            state=tk.DISABLED,
            wrap=tk.WORD,
            font=("Microsoft JhengHei UI", 8),
            bg=CLR_LOG_BG,
            fg="#E2E8F0",
            relief=tk.FLAT,
            padx=8,
            pady=4,
        )
        self.activity_text.pack(fill=tk.X)
        self.activity_text.tag_configure("ts", foreground="#94A3B8")
        self.activity_text.tag_configure("ok", foreground="#34D399")
        self.activity_text.tag_configure("run", foreground="#38BDF8")
        self.activity_text.tag_configure("err", foreground="#FB7185")
        self.activity_text.tag_configure("info", foreground="#CBD5E1")

    # ------------------------------------------------------------------
    # Instant Live Status Feedback Engine + 1s Elapsed Heartbeat
    # ------------------------------------------------------------------
    def _format_elapsed_prefix(self) -> str:
        if self._task_started_at is None:
            return ""
        sec = max(0, int(time.monotonic() - self._task_started_at))
        m, s = divmod(sec, 60)
        return f"[{m:02d}:{s:02d}] "

    def _tick_heartbeat(self) -> None:
        self._heartbeat_job_id = None
        if not self.is_busy or self._task_started_at is None:
            return
        if self._base_run_headline:
            self.status_headline_var.set(f"{self._format_elapsed_prefix()}{self._base_run_headline}")
        self._heartbeat_job_id = self.root.after(1000, self._tick_heartbeat)

    def set_live_status(self, mode: str, headline: str, progress_pct: float | None = None) -> None:
        """Immediately update top status badge, headline (with live elapsed clock), and progress bar."""
        styles = {
            "idle": (" 待命 ", "#E2E8F0", "#334155", "Live.Horizontal.TProgressbar"),
            "run": (" 執行中 ", CLR_PRIMARY, "#FFFFFF", "Live.Horizontal.TProgressbar"),
            "done": (" 已完成 ", CLR_SUCCESS, "#FFFFFF", "Done.Horizontal.TProgressbar"),
            "err": (" 需注意 ", CLR_ERROR, "#FFFFFF", "Live.Horizontal.TProgressbar"),
        }
        badge_txt, bg_col, fg_col, bar_style = styles.get(mode, styles["idle"])

        def _apply() -> None:
            self.status_badge.configure(text=badge_txt, bg=bg_col, fg=fg_col)
            if mode == "run" and self.is_busy:
                self._base_run_headline = headline
                if self._task_started_at is None:
                    self._task_started_at = time.monotonic()
                self.status_headline_var.set(f"{self._format_elapsed_prefix()}{headline}")
                if self._heartbeat_job_id is None:
                    self._heartbeat_job_id = self.root.after(1000, self._tick_heartbeat)
            else:
                self._base_run_headline = ""
                if self._heartbeat_job_id is not None:
                    self.root.after_cancel(self._heartbeat_job_id)
                    self._heartbeat_job_id = None
                self.status_headline_var.set(headline)

            self.live_prog_bar.configure(style=bar_style)
            if progress_pct is None:
                if mode == "run":
                    self.live_prog_bar.configure(mode="indeterminate")
                    self.live_prog_bar.start(14)
                else:
                    self.live_prog_bar.stop()
                    self.live_prog_bar.configure(mode="determinate", value=100 if mode == "done" else 0)
            else:
                self.live_prog_bar.stop()
                self.live_prog_bar.configure(mode="determinate", value=max(0.0, min(100.0, progress_pct)))

        if threading.current_thread() is threading.main_thread():
            _apply()
        else:
            self.root.after(0, _apply)

    def _set_button_busy(self, btn: ttk.Button | None, busy: bool, idle_text: str, busy_text: str) -> None:
        if btn is None:
            return

        def _upd() -> None:
            btn.configure(text=busy_text if busy else idle_text, state=tk.DISABLED if busy else tk.NORMAL)

        if threading.current_thread() is threading.main_thread():
            _upd()
        else:
            self.root.after(0, _upd)

    def add_activity(self, message: str, level: str = "info") -> None:
        ts = datetime.now().strftime("%H:%M:%S")

        def _insert() -> None:
            self.activity_text.configure(state=tk.NORMAL)
            self.activity_text.insert(tk.END, f"[{ts}] ", ("ts",))
            self.activity_text.insert(tk.END, f"{message}\n", (level,))
            self.activity_text.see(tk.END)
            self.activity_text.configure(state=tk.DISABLED)

        self.root.after(0, _insert)

    @staticmethod
    def _parse_rclone_oneline_stats(line: str) -> tuple[float | None, str]:
        """Parse rclone `--stats-one-line` into `(pct, clean_chinese_summary)`."""
        m_pct = re.search(r"(\d+)%", line)
        pct = float(m_pct.group(1)) if m_pct else None
        raw = line.split("Transferred:", 1)[-1].strip() if "Transferred:" in line else line.strip()
        # Extract xfr#done/total when present
        m_xfr = re.search(r"xfr#(\d+)/(\d+)", raw)
        file_part = f"已完成 {m_xfr.group(1)}/{m_xfr.group(2)} 檔｜" if m_xfr else ""
        cleaned = re.sub(r"\s*\(xfr#[^)]*\)", "", raw)
        cleaned = cleaned.replace("ETA -", "計算剩餘時間中").replace("ETA ", "剩餘 ")
        return pct, f"雲端傳輸中（{file_part}{cleaned}）"

    def _on_rclone_log(self, message: str) -> None:
        if message.startswith("$ "):
            return
        if ("Transferred:" in message or "ETA" in message) and "%" in message:
            pct, friendly = self._parse_rclone_oneline_stats(message)
            self.set_live_status("run", friendly, progress_pct=pct)
            return
        if any(k in message for k in ("[錯誤]", "[歸檔失敗]", "[逾時]", "[警告]")):
            self.add_activity(message, level="err")
        elif any(k in message for k in ("完成", "已下載", "已同步", "已送出")):
            self.add_activity(message, level="ok")
        else:
            self.add_activity(message, level="info")

    # ------------------------------------------------------------------
    # Background Runner & Startup Auth Check
    # ------------------------------------------------------------------
    def _run_in_background(
        self,
        task_name: str,
        fn,
        silent: bool = False,
        is_poll: bool = False,
        btn: ttk.Button | None = None,
        idle_text: str = "",
        busy_text: str = "",
    ) -> bool:
        if is_poll:
            if self.is_polling or self.is_busy:
                return False
            self.is_polling = True
        else:
            if self.is_busy:
                if not silent:
                    self.set_live_status("run", f"目前正在執行其他任務，請稍候（剛點擊：{task_name}）")
                return False
            self.is_busy = True
            self._task_started_at = time.monotonic()
            if btn is not None:
                self._set_button_busy(btn, True, idle_text, busy_text)
            if not silent:
                self.set_live_status("run", f"正在執行：{task_name}...", progress_pct=None)

        def worker() -> None:
            try:
                fn()
            except Exception as exc:
                self.add_activity(f"{task_name}失敗：{exc}", level="err")
                if not silent:
                    self._task_started_at = None
                    self.set_live_status("err", f"{task_name}失敗：{exc}", progress_pct=0)
                    self.root.after(0, lambda err=str(exc): messagebox.showerror(task_name, err))
            finally:
                if is_poll:
                    self.is_polling = False
                else:
                    self.is_busy = False
                    self._task_started_at = None
                    if btn is not None:
                        self._set_button_busy(btn, False, idle_text, busy_text)
                self.root.after(0, self._refresh_quota_text)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _check_rclone_on_startup(self) -> None:
        ok, info = self.sync_client.check_rclone_available()
        if not ok:
            self.set_live_status("err", info, progress_pct=0)
            self.add_activity(info, level="err")
            return
        self.add_activity(f"已連接 {info}，正在驗證 Google Drive 授權...", level="info")

        def _verify_token() -> None:
            auth_ok, reason = self.sync_client.check_remote_auth()
            if not auth_ok and reason == "token_expired":
                self.set_live_status("err", "Google Drive 授權已過期，請完成瀏覽器重新登入", progress_pct=0)
                self.root.after(0, self._prompt_expired_oauth)
            elif auth_ok:
                self.add_activity(f"Google Drive ({self.config.rclone_remote}:) 連線正常。", level="ok")

        threading.Thread(target=_verify_token, daemon=True).start()

    def _prompt_expired_oauth(self) -> None:
        do_now = messagebox.askyesno(
            "Google Drive 授權更新",
            f"rclone 遠端「{self.config.rclone_remote}:」登入憑證已過期。\n要現在開啟瀏覽器重新點選帳號授權嗎？",
        )
        if do_now:
            self._on_reconnect_gdrive_oauth()

    def _on_reconnect_gdrive_oauth(self) -> None:
        def task() -> None:
            self.set_live_status("run", "請在開啟的瀏覽器點選 Google 帳號完成授權...", progress_pct=None)
            ok, msg = self.sync_client.reconnect_remote_oauth()
            if ok:
                self.set_live_status("done", "Google Drive 重新授權完成，正在同步清單", progress_pct=100)
                self.root.after(0, lambda: self._run_poll_once(silent=False))
            else:
                self.set_live_status("err", msg, progress_pct=0)

        self._run_in_background("重新授權 Google Drive", task)

    def _refresh_quota_text(self) -> None:
        snap = self.tracker.get_today_snapshot()
        text = f"雲端：{self.config.remote_root()}  ｜  今日上傳 {snap.uploaded_gb:.1f} GB  ｜  今日下載 {snap.downloaded_gb:.1f} / {snap.soft_cap_gb:.0f} GB"
        color = CLR_ERROR if snap.is_download_capped else (CLR_ACCENT if snap.is_download_warning else CLR_MUTED)
        self.quota_var.set(text)
        self.quota_label.configure(fg=color)

    # ------------------------------------------------------------------
    # Card 1 Handlers: Local Folder Upload & Google Photos Range Trigger
    # ------------------------------------------------------------------
    def _on_pick_local_folder(self) -> None:
        chosen = filedialog.askdirectory(title="選擇要上傳整理的本機照片／影片資料夾")
        if not chosen:
            return
        self.local_folder_var.set(chosen)
        if not self.old_src_audit_var.get().strip():
            self.old_src_audit_var.set(chosen)
        self.set_live_status("idle", f"已選擇本機資料夾：{chosen}（請點「開始上傳」）", progress_pct=0)

    def _on_start_upload(self) -> None:
        raw_dir = self.local_folder_var.get().strip()
        if not raw_dir:
            self._on_pick_local_folder()
            raw_dir = self.local_folder_var.get().strip()
            if not raw_dir:
                return
        src_path = Path(raw_dir)
        if not src_path.exists():
            messagebox.showerror("路徑不存在", f"找不到資料夾：{src_path}")
            return

        bid = generate_batch_id(src_path.name)
        rules_path = Path(self.config.rules_config_path)

        def task() -> None:
            self.set_live_status("run", f"正在掃描資料夾：{src_path.name} ...", progress_pct=10)
            manifest = scan_source_folder(src_path, batch_id=bid)
            if manifest.total_files == 0:
                raise RuntimeError(f"資料夾內沒有支援的照片或影片：{src_path}")

            gb = manifest.total_bytes / BYTES_PER_GB
            self.set_live_status(
                "run",
                f"正在上傳 {bid}（照片 {manifest.photo_count} 張、影片 {manifest.video_count} 支，共 {gb:.2f} GB）...",
                progress_pct=25,
            )
            self.sync_client.upload_batch(src_path, manifest, rules_config_path=rules_path)
            self.set_live_status(
                "done",
                f"上傳完成：{bid}（共 {manifest.total_files} 檔）。請點「開啟雲端分析」啟動處理",
                progress_pct=100,
            )
            self.root.after(0, lambda: self._run_poll_once(silent=True))
            if self.config.auto_open_colab_after_upload:
                self.root.after(0, self._on_open_colab)

        self._run_in_background(
            "上傳本機資料夾",
            task,
            btn=self.btn_upload,
            idle_text="開始上傳",
            busy_text="上傳中...",
        )

    def _on_check_cloud_takeout(self) -> None:
        def task() -> None:
            found = self.sync_client.list_cloud_takeout_sources()
            if found:
                msg = f"已偵測到 {len(found)} 個雲端匯出項目（例：{found[0]}）"
                self.root.after(0, lambda m=msg: self.takeout_info_var.set(m))
                self.set_live_status("done", msg, progress_pct=100)
            else:
                msg = "尚未在雲端 Takeout/ 或 cloud_inbox/ 發現匯出壓縮包"
                self.root.after(0, lambda m=msg: self.takeout_info_var.set(m))
                self.set_live_status("idle", msg, progress_pct=0)

        self._run_in_background(
            "檢查雲端匯出包",
            task,
            btn=self.btn_check_takeout,
            idle_text="檢查匯出包",
            busy_text="查詢中...",
        )

    def _on_trigger_google_takeout_range(self) -> None:
        d_start = self.takeout_start_var.get().strip()
        d_end = self.takeout_end_var.get().strip()
        rules_path = Path(self.config.rules_config_path)

        def task() -> None:
            bid = self.sync_client.trigger_google_takeout_range(
                date_start=d_start,
                date_end=d_end,
                rules_config_path=rules_path,
            )
            self.set_live_status(
                "done",
                f"已送出雲端相簿區間任務（{d_start or '起點'} 至 {d_end or '終點'}），請點「開啟雲端分析」",
                progress_pct=100,
            )
            self.add_activity(f"雲端區間任務已建立：{bid}（原 Google 相簿不受影響）", level="ok")

        self._run_in_background(
            "送出雲端區間任務",
            task,
            btn=self.btn_takeout,
            idle_text="送出區間任務",
            busy_text="送出中...",
        )

    # ------------------------------------------------------------------
    # Card 2 Handlers: Colab Launch & Silent Polling
    # ------------------------------------------------------------------
    def _on_open_colab(self) -> None:
        url = self.config.colab_notebook_url.strip()
        if url:
            webbrowser.open(url)
            self.set_live_status("run", "已開啟瀏覽器 Colab 頁面，請在網頁按 Ctrl+F9 執行（跑完自動歸檔）", progress_pct=35)
            self.add_activity("已於瀏覽器開啟 Colab 分析頁面。", level="info")

    def _schedule_auto_poll(self, initial: bool = False) -> None:
        if self._poll_job_id is not None:
            self.root.after_cancel(self._poll_job_id)
            self._poll_job_id = None
        if not self.config.auto_poll_enabled:
            return
        delay_ms = 1800 if initial else max(15, self.config.auto_poll_interval_sec) * 1000
        self._poll_job_id = self.root.after(delay_ms, self._auto_poll_tick)

    def _auto_poll_tick(self) -> None:
        self._poll_job_id = None
        if not self.config.auto_poll_enabled:
            return
        if not self.is_busy and not self.is_polling:
            self._run_poll_once(silent=True)
        self._schedule_auto_poll(initial=False)

    def _on_refresh_batches(self) -> None:
        self._run_poll_once(silent=False)

    def _run_poll_once(self, silent: bool = False) -> None:
        was_first_poll = len(self.cloud_batches) == 0

        def task() -> None:
            batches = self.sync_client.list_batches()
            self.root.after(0, lambda b=batches: self._populate_cloud_batches(b))

            cache_root = Path(self.config.local_review_cache_root)
            newly_finished: list[str] = []
            need_light_bundle: list[str] = []
            running_batch: CloudBatchOverview | None = None

            for b in batches:
                if b.state == "running" and running_batch is None:
                    running_batch = b
                if was_first_poll and (b.has_done_flag or b.has_archived_flag):
                    self.notified_finished_batches.add(b.batch_id)

                if self.config.auto_download_done_bundle and b.has_done_flag and b.batch_id not in self.auto_downloaded_batches:
                    if (cache_root / b.batch_id / FILE_DONE_FLAG).exists() and (
                        cache_root / b.batch_id / FILE_CATALOG_DB
                    ).exists():
                        self.auto_downloaded_batches.add(b.batch_id)
                    else:
                        need_light_bundle.append(b.batch_id)

                if (b.has_archived_flag or b.has_done_flag) and b.batch_id not in self.notified_finished_batches:
                    self.notified_finished_batches.add(b.batch_id)
                    newly_finished.append(b.batch_id)

            # 1. Update status banner IMMEDIATELY so UI never stalls while syncing metadata!
            if running_batch is not None:
                pct = (
                    (running_batch.processed_count / running_batch.total_count * 100.0)
                    if running_batch.total_count > 0
                    else None
                )
                eta_hint = f"｜剩餘 {running_batch.eta_text}" if running_batch.eta_text and running_batch.eta_text != "-" else ""
                self.set_live_status(
                    "run",
                    f"雲端分析執行中：{running_batch.batch_id}（{running_batch.current_stage}｜{running_batch.processed_count}/{running_batch.total_count}{eta_hint}）",
                    progress_pct=pct,
                )
            elif newly_finished:
                self.root.after(0, self.root.bell)
                joined = "、".join(newly_finished)
                self.set_live_status("done", f"雲端分類已完成：{joined}，可直接點下方「下載至本機」", progress_pct=100)
                self.add_activity(f"完工通知：批次 {joined} 已完成雲端分類歸檔！", level="ok")
            elif batches and batches[0].state == "pending_gpu":
                b0 = batches[0]
                self.set_live_status(
                    "err",
                    f"暫停於等待 GPU：{b0.batch_id}（人臉與定位已完成！請確認 Colab 連接 GPU 後按「全部執行」接力完成）",
                    progress_pct=65,
                )
            elif batches and batches[0].state == "failed":
                b0 = batches[0]
                self.set_live_status("err", f"雲端批次失敗：{b0.batch_id}（{b0.notes or '請查看 Colab 輸出'}）", progress_pct=0)
            elif not silent:
                self.set_live_status("done", f"雲端狀態更新完成（目前共 {len(batches)} 個批次）", progress_pct=100)

            # 2. Fetch lightweight metadata & avatar rosters (~2s; skips hundreds of grid thumbs during auto-poll!)
            for bid in need_light_bundle:
                if self.is_busy and silent:
                    break
                try:
                    self.sync_client.download_light_metadata_bundle(bid, cache_root)
                    self.auto_downloaded_batches.add(bid)
                except Exception:
                    pass

        self._run_in_background(
            "更新雲端進度",
            task,
            silent=silent,
            is_poll=silent,
            btn=None if silent else self.btn_refresh,
            idle_text="重新整理",
            busy_text="讀取中...",
        )

    def _populate_cloud_batches(self, batches: list[CloudBatchOverview]) -> None:
        selected = self.batch_tree.selection()
        self.cloud_batches = {b.batch_id: b for b in batches}
        for item in self.batch_tree.get_children():
            self.batch_tree.delete(item)
        for idx, b in enumerate(batches):
            prog = f"{b.processed_count} / {b.total_count}" if b.total_count else ("已完成" if b.has_done_flag else "-")
            state_zh = STATE_LABELS_ZH.get(b.state, b.state)
            if b.state in ("completed", "archived"):
                tag = ("done_row",)
            elif b.state == "running":
                tag = ("run_row",)
            elif b.state == "failed":
                tag = ("err_row",)
            else:
                tag = ("odd_row",) if idx % 2 else ()
            self.batch_tree.insert(
                "",
                tk.END,
                iid=b.batch_id,
                tags=tag,
                values=(
                    b.batch_id,
                    state_zh,
                    b.current_stage if b.current_stage != "-" else "全部完成" if b.has_done_flag else "-",
                    prog,
                    b.eta_text,
                ),
            )
        if selected and selected[0] in self.cloud_batches:
            self.batch_tree.selection_set(selected[0])

    def _on_select_cloud_batch(self, _event=None) -> None:
        sel = self.batch_tree.selection()
        if not sel or self.is_busy:
            return
        b = self.cloud_batches.get(sel[0])
        if not b:
            return
        state_zh = STATE_LABELS_ZH.get(b.state, b.state)
        if b.state in ("archived", "completed"):
            self.set_live_status("done", f"已選取批次 {b.batch_id}（{state_zh}，可直接點下方「下載至本機」）", progress_pct=100)
        elif b.state == "running":
            pct = (b.processed_count / b.total_count * 100.0) if b.total_count > 0 else None
            self.set_live_status("run", f"批次 {b.batch_id} {state_zh}（剩餘時間：{b.eta_text}）", progress_pct=pct)

    # ------------------------------------------------------------------
    # Card 3 Handlers: Local Download + NTFS Hardlinks + Pre-Delete Audit
    # ------------------------------------------------------------------
    def _on_browse_final_dest(self) -> None:
        chosen = filedialog.askdirectory(title="選擇本機總相簿庫存放資料夾")
        if chosen:
            self.final_dest_var.set(chosen)
            self.config.local_final_download_root = chosen
            save_config(self.config)
            self.set_live_status("idle", f"本機總相簿路徑已設為：{chosen}", progress_pct=0)

    def _on_browse_old_source_audit(self) -> None:
        chosen = filedialog.askdirectory(title="選擇準備刪除的本機舊相片資料夾")
        if chosen:
            self.old_src_audit_var.set(chosen)

    def _on_download_final_library(self) -> None:
        dest = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)
        self.config.local_final_download_root = str(dest)
        save_config(self.config)

        snap = self.tracker.get_today_snapshot()
        if snap.is_download_capped:
            self.set_live_status("err", f"已達今日下載保護上限（{snap.downloaded_gb:.1f} GB），請明日續傳", progress_pct=0)
            return

        def task() -> None:
            self.set_live_status("run", f"正在準備下載雲端分類相簿至：{dest} ...", progress_pct=5)
            out = self.sync_client.download_final_library(dest, enforce_daily_cap=True)
            self.set_live_status("run", "正在套用成員名冊、愛車歸檔與零重複單一歸位...", progress_pct=90)
            rules = load_rules(Path(self.config.rules_config_path))
            hl_stats = rebuild_people_highlight_hardlinks(
                out,
                rules=rules,
                review_cache_root=Path(self.config.local_review_cache_root),
                refresh_geocoding=True,
                progress_cb=lambda msg: self.set_live_status("run", msg, progress_pct=94),
            )
            hl_stats.pop("_total_links", None)
            hl_stats.pop("_total_routed", None)
            member_summary = "、".join(f"{k} {v} 筆" for k, v in hl_stats.items()) or "尚未設定成員名冊"
            done_msg = f"下載完成：{out}（成員辨識歸位：{member_summary}）"
            self.set_live_status("done", done_msg, progress_pct=100)
            self.add_activity(done_msg, level="ok")

        self._run_in_background(
            "下載分類相簿至本機",
            task,
            btn=self.btn_download,
            idle_text="下載至本機",
            busy_text="下載中...",
        )

    def _on_run_pre_delete_safety_audit(self) -> None:
        old_str = self.old_src_audit_var.get().strip()
        if not old_str:
            self._on_browse_old_source_audit()
            old_str = self.old_src_audit_var.get().strip()
            if not old_str:
                return
        old_dir = Path(old_str)
        new_lib = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)

        def task() -> None:
            def _on_audit_prog(done_i: int, tot_i: int, msg: str) -> None:
                pct = (done_i / tot_i * 100.0) if tot_i > 0 else 50.0
                self.set_live_status("run", msg, progress_pct=pct)

            self.set_live_status("run", f"正在建立新相簿庫 SHA-256 索引並核對：{old_dir.name} ...", progress_pct=5)
            rep = audit_old_source_safe_to_delete(old_dir, new_lib, progress_cb=_on_audit_prog)
            saved_mb = rep.reclaimed_duplicate_bytes / (1024 * 1024)
            if rep.is_safe_to_delete:
                short_ok = f"通過：共 {rep.total_source_files} 檔全數落地（含重複 {saved_mb:.1f} MB），舊檔可安心刪除"
                self.root.after(
                    0, lambda m=short_ok: (self.audit_result_var.set(m), self.audit_result_lbl.configure(fg=CLR_SUCCESS))
                )
                self.set_live_status("done", f"安全對帳通過：{old_dir} 內所有獨特照片與影片皆已存在於新總庫", progress_pct=100)
                self.add_activity(short_ok, level="ok")
            else:
                miss_cnt = len(rep.missing_relative_paths)
                short_err = f"未通過：尚有 {miss_cnt} 個檔案未在新相簿庫找到，請勿刪除舊檔"
                self.root.after(
                    0, lambda m=short_err: (self.audit_result_var.set(m), self.audit_result_lbl.configure(fg=CLR_ERROR))
                )
                self.set_live_status("err", short_err, progress_pct=0)
                self.add_activity(short_err, level="err")

        self._run_in_background(
            "刪舊檔安全對帳",
            task,
            btn=self.btn_audit,
            idle_text="刪舊檔對帳",
            busy_text="核對中...",
        )

    # ------------------------------------------------------------------
    # Roster Dialog: '成員與愛車點名' (Clean, Zero Emoji Clutter)
    # ------------------------------------------------------------------
    def _collect_discovered_clusters(self) -> tuple[list[FaceClusterInfo], list[VehicleClusterInfo], list[Path]]:
        search_dirs: list[Path] = []
        if self.active_review_dir and self.active_review_dir.exists():
            search_dirs.append(self.active_review_dir)
        global_cache = DEFAULT_STATE_DIR / "global_roster_cache"
        if global_cache.exists():
            search_dirs.append(global_cache)
        review_root = Path(self.config.local_review_cache_root)
        if review_root.exists():
            for sub in sorted(review_root.iterdir(), reverse=True):
                if sub.is_dir() and sub not in search_dirs:
                    search_dirs.append(sub)

        face_by_id: dict[str, FaceClusterInfo] = {}
        veh_by_id: dict[str, VehicleClusterInfo] = {}
        for d in search_dirs:
            fp = d / FILE_FACE_DISCOVERY
            if fp.exists():
                try:
                    for raw in read_json(fp):
                        if isinstance(raw, dict) and raw.get("cluster_id"):
                            fc = FaceClusterInfo.from_dict(raw)
                            if (
                                fc.cluster_id not in face_by_id
                                or fc.occurrence_count > face_by_id[fc.cluster_id].occurrence_count
                            ):
                                face_by_id[fc.cluster_id] = fc
                except Exception:
                    pass
            vp = d / FILE_VEHICLE_DISCOVERY
            if vp.exists():
                try:
                    for raw in read_json(vp):
                        if isinstance(raw, dict) and raw.get("cluster_id"):
                            vc = VehicleClusterInfo.from_dict(raw)
                            if vc.cluster_id not in veh_by_id:
                                veh_by_id[vc.cluster_id] = vc
                except Exception:
                    pass

        rules = load_rules(Path(self.config.rules_config_path))
        for prof in rules.people_roster:
            for cid in prof.cluster_ids:
                if cid in face_by_id:
                    face_by_id[cid].assigned_name = prof.name
                    face_by_id[cid].include_in_highlights = prof.include_in_highlights

        faces_sorted = sorted(face_by_id.values(), key=lambda c: (-c.occurrence_count, c.cluster_id))
        vehs_sorted = sorted(veh_by_id.values(), key=lambda c: (-c.occurrence_count, c.cluster_id))
        return faces_sorted, vehs_sorted, search_dirs

    def _load_avatar_image(self, rel_thumbs: list[str], search_dirs: list[Path], size: int = 84) -> ImageTk.PhotoImage | None:
        for rel in rel_thumbs:
            for base in search_dirs:
                p = base / rel
                if p.exists() and p.is_file():
                    try:
                        with Image.open(p) as im:
                            rgb = ImageOps.exif_transpose(im).convert("RGB")
                            rgb.thumbnail((size, size), Image.Resampling.LANCZOS)
                            return ImageTk.PhotoImage(rgb)
                    except Exception:
                        continue
        return None

    def _open_roster_dialog(self) -> None:
        faces, vehicles, search_dirs = self._collect_discovered_clusters()

        dlg = tk.Toplevel(self.root)
        dlg.title("成員與二輪愛車點名設定")
        dlg.geometry("820x640")
        dlg.configure(bg=CLR_BG)
        dlg.transient(self.root)
        dlg.grab_set()

        self._roster_thumb_refs = []

        head = self._make_card(dlg, pad_x=14, pad_y=10)
        head.pack(fill=tk.X, padx=12, pady=(12, 6))
        hin = head._inner  # type: ignore[attr-defined]
        ttk.Label(
            hin,
            text="勾選要納入集錦的家庭成員並輸入稱呼（如：女兒、老婆）；同一人不同時期若分成兩群，填相同名字即自動合併。",
            style="Card.TLabel",
        ).pack(side=tk.LEFT)
        ttk.Button(
            hin,
            text="同步雲端探勘",
            style="Outline.TButton",
            command=lambda: self._sync_cloud_rosters_into_dialog(dlg),
        ).pack(side=tk.RIGHT)

        canvas_wrap = tk.Frame(dlg, bg=CLR_BG)
        canvas_wrap.pack(fill=tk.BOTH, expand=True, padx=12, pady=4)
        canvas = tk.Canvas(canvas_wrap, bg=CLR_BG, highlightthickness=0)
        vscroll = ttk.Scrollbar(canvas_wrap, orient=tk.VERTICAL, command=canvas.yview)
        scroll_inner = tk.Frame(canvas, bg=CLR_BG)
        scroll_inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=scroll_inner, anchor=tk.NW, width=775)
        canvas.configure(yscrollcommand=vscroll.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vscroll.pack(side=tk.RIGHT, fill=tk.Y)

        face_inputs: list[tuple[FaceClusterInfo, tk.BooleanVar, tk.StringVar]] = []
        veh_inputs: list[tuple[VehicleClusterInfo, tk.BooleanVar, tk.StringVar]] = []

        # Faces section
        f_card = self._make_card(scroll_inner)
        f_card.pack(fill=tk.X, pady=(0, 8))
        fin = f_card._inner  # type: ignore[attr-defined]
        ttk.Label(fin, text=f"常見人臉分群（共 {len(faces)} 組）", style="Section.TLabel").pack(anchor=tk.W, pady=(0, 6))

        if not faces:
            ttk.Label(
                fin,
                text="目前尚無已下載的人臉分群資料。請先執行完第一批雲端分析，或點右上角「同步雲端探勘」。",
                style="Muted.TLabel",
            ).pack(anchor=tk.W, pady=4)
        else:
            for fc in faces:
                row = tk.Frame(fin, bg=CLR_CARD, highlightbackground=CLR_BORDER, highlightthickness=1, padx=8, pady=6)
                row.pack(fill=tk.X, pady=3)
                avatar = self._load_avatar_image(fc.sample_thumbs, search_dirs, size=76)
                if avatar:
                    self._roster_thumb_refs.append(avatar)
                    tk.Label(row, image=avatar, bg="#F8FAFC").pack(side=tk.LEFT, padx=(0, 12))
                else:
                    tk.Label(row, text="人臉預覽", width=9, height=3, bg="#F1F5F9", fg=CLR_MUTED).pack(
                        side=tk.LEFT, padx=(0, 12)
                    )

                col = tk.Frame(row, bg=CLR_CARD)
                col.pack(side=tk.LEFT, fill=tk.X, expand=True)
                hint = f"  ｜  雲端相簿標籤：{fc.google_people_hint}" if fc.google_people_hint else ""
                ttk.Label(col, text=f"{fc.cluster_id}（出現 {fc.occurrence_count} 次{hint}）", style="Section.TLabel").pack(
                    anchor=tk.W
                )

                crow = tk.Frame(col, bg=CLR_CARD)
                crow.pack(fill=tk.X, pady=(4, 0))
                inc_v = tk.BooleanVar(value=bool(fc.include_in_highlights or fc.assigned_name))
                name_v = tk.StringVar(value=fc.assigned_name or fc.google_people_hint or "")
                ttk.Checkbutton(crow, text="納入人物集錦", variable=inc_v).pack(side=tk.LEFT, padx=(0, 12))
                ttk.Label(crow, text="稱呼：", style="Card.TLabel").pack(side=tk.LEFT)
                ttk.Entry(crow, textvariable=name_v, width=22).pack(side=tk.LEFT, padx=(4, 0))
                name_v.trace_add("write", lambda *_a, iv=inc_v, nv=name_v: iv.set(True) if nv.get().strip() else None)
                face_inputs.append((fc, inc_v, name_v))

        # Two-wheelers section
        v_card = self._make_card(scroll_inner)
        v_card.pack(fill=tk.X, pady=(0, 8))
        vin = v_card._inner  # type: ignore[attr-defined]
        ttk.Label(vin, text=f"二輪機車分群（共 {len(vehicles)} 組）", style="Section.TLabel").pack(anchor=tk.W, pady=(0, 6))
        if not vehicles:
            ttk.Label(vin, text="目前無待確認的二輪機車群集（有寫資料夾車名者已自動歸檔）。", style="Muted.TLabel").pack(
                anchor=tk.W, pady=4
            )
        else:
            for vc in vehicles:
                row = tk.Frame(vin, bg=CLR_CARD, highlightbackground=CLR_BORDER, highlightthickness=1, padx=8, pady=6)
                row.pack(fill=tk.X, pady=3)
                v_img = self._load_avatar_image(vc.sample_thumbs, search_dirs, size=84)
                if v_img:
                    self._roster_thumb_refs.append(v_img)
                    tk.Label(row, image=v_img, bg="#F8FAFC").pack(side=tk.LEFT, padx=(0, 12))
                col = tk.Frame(row, bg=CLR_CARD)
                col.pack(side=tk.LEFT, fill=tk.X, expand=True)
                ttk.Label(
                    col,
                    text=f"{vc.cluster_id}（共 {vc.occurrence_count} 張｜跨 {vc.distinct_days} 天｜{vc.date_span}）",
                    style="Section.TLabel",
                ).pack(anchor=tk.W)
                crow = tk.Frame(col, bg=CLR_CARD)
                crow.pack(fill=tk.X, pady=(4, 0))
                own_v = tk.BooleanVar(value=vc.confirmed_own_bike)
                bn_v = tk.StringVar(value=vc.inferred_name)
                ttk.Checkbutton(crow, text="我的二輪愛車", variable=own_v).pack(side=tk.LEFT, padx=(0, 12))
                ttk.Label(crow, text="車款名稱：", style="Card.TLabel").pack(side=tk.LEFT)
                ttk.Entry(crow, textvariable=bn_v, width=24).pack(side=tk.LEFT, padx=(4, 0))
                veh_inputs.append((vc, own_v, bn_v))

        foot = tk.Frame(dlg, bg=CLR_BG, padx=12, pady=10)
        foot.pack(fill=tk.X)

        def on_save() -> None:
            rules_path = Path(self.config.rules_config_path)
            rules = load_rules(rules_path)
            grouped_people: dict[str, PersonProfile] = {}
            shown_cids = {fc.cluster_id for fc, _, _ in face_inputs}
            for old_p in rules.people_roster:
                rem_cids = [c for c in old_p.cluster_ids if c not in shown_cids]
                if rem_cids:
                    grouped_people[old_p.name] = PersonProfile(
                        name=old_p.name,
                        cluster_ids=rem_cids,
                        google_people_aliases=list(old_p.google_people_aliases),
                        include_in_highlights=old_p.include_in_highlights,
                        prototype_embeddings=list(old_p.prototype_embeddings),
                    )
            for fc, inc_var, name_var in face_inputs:
                pname = name_var.get().strip()
                if not pname:
                    continue
                prof = grouped_people.get(pname)
                if prof is None:
                    prof = PersonProfile(name=pname, include_in_highlights=bool(inc_var.get()))
                    grouped_people[pname] = prof
                else:
                    prof.include_in_highlights = prof.include_in_highlights or bool(inc_var.get())
                if fc.cluster_id not in prof.cluster_ids:
                    prof.cluster_ids.append(fc.cluster_id)
                if fc.google_people_hint and fc.google_people_hint not in prof.google_people_aliases:
                    prof.google_people_aliases.append(fc.google_people_hint)
                if fc.centroid_embedding:
                    prof.prototype_embeddings.append(fc.centroid_embedding)

            rules.people_roster = list(grouped_people.values())
            save_rules(rules, rules_path)

            DEFAULT_STATE_DIR.mkdir(parents=True, exist_ok=True)
            face_roster_path = DEFAULT_STATE_DIR / FILE_FACE_ROSTER
            write_json_atomic(face_roster_path, {"people_roster": [p.__dict__ for p in rules.people_roster]})

            veh_override_dict: dict[str, dict[str, Any]] = {}
            veh_plan_map: dict[str, tuple[str, bool]] = {}
            for vc, own_var, bname_var in veh_inputs:
                bname = bname_var.get().strip()
                is_own = bool(own_var.get())
                veh_override_dict[vc.cluster_id] = {"name": bname, "confirmed_own_bike": is_own}
                veh_plan_map[vc.cluster_id] = (bname, is_own)
            veh_roster_path = DEFAULT_STATE_DIR / FILE_VEHICLE_ROSTER
            if veh_override_dict:
                write_json_atomic(veh_roster_path, veh_override_dict)

            if self.active_review_dir and (self.active_review_dir / FILE_CATALOG_DB).exists():
                with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
                    items = db.list_all_items()
                    reapply_roster_and_rebuild_plan(
                        items=items,
                        working_dir=self.active_review_dir,
                        rules=rules,
                        batch_id=self.active_review_batch_id,
                        vehicle_cluster_overrides=veh_plan_map,
                    )
                    db.upsert_items(items)
                    self.review_records = db.get_effective_records()
                self.review_by_path = {r["relative_path"]: r for r in self.review_records}

            dlg.destroy()

            # Run local library sync + cloud roster upload in background thread so UI never freezes!
            local_lib = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)

            def _sync_roster_bg() -> None:
                hl_note = ""
                if local_lib.exists():
                    self.set_live_status("run", "正在套用最新成員與愛車名冊至本機相簿...", progress_pct=40)
                    try:
                        hl_stats = rebuild_people_highlight_hardlinks(
                            local_lib,
                            rules=rules,
                            review_cache_root=Path(self.config.local_review_cache_root),
                            refresh_geocoding=True,
                            progress_cb=lambda msg: self.set_live_status("run", msg, progress_pct=65),
                        )
                        hl_stats.pop("_total_links", None)
                        hl_stats.pop("_total_routed", None)
                        if hl_stats:
                            m_txt = "、".join(f"{k} {v} 筆" for k, v in hl_stats.items())
                            hl_note = f"｜本機相簿已同步單一歸位（{m_txt}）"
                    except Exception as exc:
                        self.add_activity(f"同步本機相簿歸位失敗：{exc}", level="err")

                self.set_live_status("run", "正在將成員與愛車點名設定同步至雲端...", progress_pct=85)
                self.sync_client.upload_rosters_and_rules(
                    rules_path,
                    face_roster_path=face_roster_path,
                    vehicle_roster_path=veh_roster_path if veh_override_dict else None,
                )
                done_txt = f"已儲存並同步點名設定（共 {len(rules.people_roster)} 位家庭成員）{hl_note}"
                self.set_live_status("done", done_txt, progress_pct=100)
                self.add_activity(done_txt, level="ok")

            self._run_in_background("儲存並同步點名設定", _sync_roster_bg)

        ttk.Button(foot, text="儲存設定", style="Success.TButton", command=on_save).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(foot, text="關閉", style="Outline.TButton", command=dlg.destroy).pack(side=tk.RIGHT)

    def _sync_cloud_rosters_into_dialog(self, dlg: tk.Toplevel) -> None:
        dlg.destroy()

        def task() -> None:
            self.sync_client.download_global_discovery_rosters(DEFAULT_STATE_DIR)
            self.set_live_status("done", "已同步最新雲端探勘人臉清單", progress_pct=100)
            self.root.after(0, self._open_roster_dialog)

        self._run_in_background("同步雲端人臉清單", task)

    # ------------------------------------------------------------------
    # Optional On-Demand Spot-Check Window ('進階抽查' — hidden from main UI!)
    # ------------------------------------------------------------------
    def _on_open_spot_check(self) -> None:
        sel = self.batch_tree.selection()
        batch_id = sel[0] if sel else ""
        cache_root = Path(self.config.local_review_cache_root)

        if not batch_id and cache_root.exists():
            cached = sorted([d.name for d in cache_root.iterdir() if (d / FILE_CATALOG_DB).exists()], reverse=True)
            if cached:
                batch_id = cached[0]

        if not batch_id:
            messagebox.showinfo("提示", "請先在雲端進度列表點選一個已完成分析的批次。")
            return

        local_dir = cache_root / batch_id
        has_db = (local_dir / FILE_CATALOG_DB).exists()
        has_grid_thumbs = (local_dir / "thumbs" / "grid").exists() and any((local_dir / "thumbs" / "grid").iterdir())

        def task() -> None:
            target_dir = local_dir
            if not has_db or (batch_id in self.cloud_batches and not has_grid_thumbs):
                self.set_live_status("run", f"正在下載批次 {batch_id} 抽查縮圖包...", progress_pct=15)
                target_dir = self.sync_client.download_review_bundle(batch_id, cache_root)
            self.set_live_status("run", f"正在讀取批次 {batch_id} 資料庫...", progress_pct=90)
            self._load_review_directory(target_dir, batch_id)
            self.set_live_status("done", f"已開啟進階抽查：{batch_id}（共 {len(self.review_records)} 筆）", progress_pct=100)
            self.root.after(0, self._show_spot_check_window)

        self._run_in_background("開啟進階抽查", task)

    def _load_review_directory(self, review_dir: Path, batch_id: str) -> None:
        """Load batch catalog into memory (also exercised by GUI smoke test)."""
        db_path = review_dir / FILE_CATALOG_DB
        if not db_path.exists():
            return
        self.active_review_dir = review_dir
        self.active_review_batch_id = batch_id
        with CatalogDB(db_path) as db:
            ov_json = review_dir / FILE_REVIEW_OVERRIDES
            if ov_json.exists():
                db.import_overrides_json(ov_json)
            self.review_records = db.get_effective_records()
        self.review_by_path = {r["relative_path"]: r for r in self.review_records}

    def _show_spot_check_window(self) -> None:
        if self._spot_win is not None and self._spot_win.winfo_exists():
            self._spot_win.destroy()

        win = tk.Toplevel(self.root)
        self._spot_win = win
        win.title(f"進階抽查與微調 — {self.active_review_batch_id}")
        win.geometry("1120x680")
        win.configure(bg=CLR_BG)

        top = self._make_card(win, pad_x=12, pad_y=8)
        top.pack(fill=tk.X, padx=10, pady=(10, 6))
        tin = top._inner  # type: ignore[attr-defined]
        keep_cnt = sum(1 for r in self.review_records if r["effective_partition"] in PRIMARY_KEEP_PARTITIONS)
        trash_cnt = sum(1 for r in self.review_records if r["effective_partition"] in TRASH_BIN_PARTITIONS)
        dup_cnt = sum(1 for r in self.review_records if r["effective_partition"] == "exact_duplicate")
        ttk.Label(
            tin,
            text=f"批次：{self.active_review_batch_id}  ｜  正式收錄 {keep_cnt} 筆  ｜  待清理回收桶 {trash_cnt} 筆  ｜  完全重複不下載 {dup_cnt} 筆",
            style="Section.TLabel",
        ).pack(side=tk.LEFT)
        ttk.Button(
            tin,
            text="同步微調至雲端歸檔",
            style="Success.TButton",
            command=self._on_rearchive_active_batch,
        ).pack(side=tk.RIGHT)

        paned = ttk.PanedWindow(win, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        left_f = tk.Frame(paned, bg=CLR_CARD, padx=6, pady=6)
        self.partition_tree = ttk.Treeview(left_f, show="tree", selectmode="browse")
        self.partition_tree.pack(fill=tk.BOTH, expand=True)
        paned.add(left_f, weight=2)

        mid_f = tk.Frame(paned, bg=CLR_CARD, padx=6, pady=6)
        mcols = ("filename", "type", "taken_at", "score", "tag")
        self.media_tree = ttk.Treeview(mid_f, columns=mcols, show="headings", selectmode="extended")
        for c, (lbl, w) in {
            "filename": ("歸檔檔名", 240),
            "type": ("類型", 54),
            "taken_at": ("拍攝時間", 132),
            "score": ("畫質", 44),
            "tag": ("成員 / 地點 / 車款", 160),
        }.items():
            self.media_tree.heading(c, text=lbl)
            self.media_tree.column(c, width=w, anchor=tk.W)
        self.media_tree.pack(fill=tk.BOTH, expand=True)
        paned.add(mid_f, weight=4)

        right_f = tk.Frame(paned, bg=CLR_CARD, padx=8, pady=8)
        self.sel_img_label = tk.Label(right_f, text="點選清單檢視縮圖", bg="#F8FAFC", fg=CLR_MUTED)
        self.sel_img_label.pack(fill=tk.BOTH, expand=True)
        self.detail_info_var = tk.StringVar(value="")
        ttk.Label(right_f, textvariable=self.detail_info_var, style="Muted.TLabel", wraplength=320, justify=tk.LEFT).pack(
            anchor=tk.W, pady=(6, 0)
        )
        paned.add(right_f, weight=3)

        # Populate tree
        self.tree_node_filter.clear()
        by_pf: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        totals: dict[str, int] = defaultdict(int)
        for rec in self.review_records:
            p = rec["effective_partition"] or "life_quarter"
            f = rec["effective_folder"] or "(未指定)"
            totals[p] += 1
            by_pf[p][f] += 1
        for pk in ALL_PARTITIONS:
            cnt = totals.get(pk, 0)
            if cnt == 0:
                continue
            pid = f"P::{pk}"
            self.partition_tree.insert("", tk.END, iid=pid, text=f"{PARTITION_LABELS_ZH.get(pk, pk)} ({cnt})", open=True)
            self.tree_node_filter[pid] = (pk, "")
            for fn, fcnt in sorted(by_pf[pk].items()):
                fid = f"F::{pk}::{fn}"
                self.partition_tree.insert(pid, tk.END, iid=fid, text=f"{fn} ({fcnt})")
                self.tree_node_filter[fid] = (pk, fn)

        def on_tree_sel(_e=None) -> None:
            s = self.partition_tree.selection()
            if not s:
                return
            pk, fn = self.tree_node_filter.get(s[0], ("", ""))
            rows = [
                r for r in self.review_records if r["effective_partition"] == pk and (not fn or r["effective_folder"] == fn)
            ]
            for it in self.media_tree.get_children():
                self.media_tree.delete(it)
            for r in rows:
                pnames = "、".join(r.get("person_names") or [])
                tags = " / ".join(x for x in (pnames, r.get("effective_vehicle"), r.get("place_name")) if x)
                self.media_tree.insert(
                    "",
                    tk.END,
                    iid=r["relative_path"],
                    values=(
                        r["effective_filename"],
                        "影片" if r["media_type"] == "video" else "照片",
                        (r["taken_at"] or "-")[:19],
                        f"{r['cull_score']:.0f}",
                        tags[:38],
                    ),
                )

        def on_media_sel(_e=None) -> None:
            s = self.media_tree.selection()
            if not s or not self.active_review_dir:
                return
            rec = self.review_by_path.get(s[0])
            if not rec:
                return
            img_obj = None
            for key in ("compare_thumb_rel", "contact_sheet_rel", "grid_thumb_rel"):
                rel = rec.get(key)
                if rel and (self.active_review_dir / rel).exists():
                    try:
                        with Image.open(self.active_review_dir / rel) as im:
                            c = ImageOps.exif_transpose(im).convert("RGB")
                            c.thumbnail((340, 340), Image.Resampling.LANCZOS)
                            img_obj = ImageTk.PhotoImage(c)
                            break
                    except Exception:
                        pass
            self._photo_ref_top = img_obj
            self.sel_img_label.configure(image=img_obj or "", text="" if img_obj else "無縮圖")
            self.detail_info_var.set(f"目錄：{rec['effective_folder']}\n檔名：{rec['effective_filename']}")

        self.partition_tree.bind("<<TreeviewSelect>>", on_tree_sel)
        self.media_tree.bind("<<TreeviewSelect>>", on_media_sel)

    def _on_rearchive_active_batch(self) -> None:
        if not self.active_review_dir or not self.active_review_batch_id:
            return
        bid = self.active_review_batch_id
        rdir = self.active_review_dir

        def task() -> None:
            res = self.sync_client.archive_batch_on_cloud(bid, rdir, max_workers=6)
            self.set_live_status("done", f"已同步更新雲端歸檔：{bid}（共 {res['copied']} 筆）", progress_pct=100)

        self._run_in_background("更新雲端歸檔", task)

    # ------------------------------------------------------------------
    # Settings Dialog (Clean & Compact)
    # ------------------------------------------------------------------
    def _open_settings_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("系統設定")
        dlg.geometry("540x300")
        dlg.configure(bg=CLR_CARD)
        dlg.transient(self.root)
        dlg.grab_set()

        f = tk.Frame(dlg, bg=CLR_CARD, padx=18, pady=16)
        f.pack(fill=tk.BOTH, expand=True)

        remote_v = tk.StringVar(value=self.config.rclone_remote)
        drive_v = tk.StringVar(value=self.config.drive_project_root)
        colab_v = tk.StringVar(value=self.config.colab_notebook_url)
        auto_colab_v = tk.BooleanVar(value=self.config.auto_open_colab_after_upload)

        for idx, (lbl, var) in enumerate(
            [
                ("rclone 遠端名稱：", remote_v),
                ("雲端專案路徑：", drive_v),
                ("Colab 筆記本網址：", colab_v),
            ]
        ):
            ttk.Label(f, text=lbl, style="Card.TLabel").grid(row=idx, column=0, sticky=tk.W, pady=6, padx=(0, 8))
            ttk.Entry(f, textvariable=var, width=48).grid(row=idx, column=1, sticky=tk.EW, pady=6)
        f.columnconfigure(1, weight=1)

        ttk.Checkbutton(f, text="本機上傳完成後自動開啟 Colab 網頁", variable=auto_colab_v).grid(
            row=3, column=0, columnspan=2, sticky=tk.W, pady=(8, 12)
        )

        util_row = tk.Frame(f, bg=CLR_CARD)
        util_row.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(4, 12))
        ttk.Button(
            util_row,
            text="重新授權 Google Drive",
            style="Outline.TButton",
            command=lambda: (dlg.destroy(), self._on_reconnect_gdrive_oauth()),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            util_row,
            text="釋放所選批次雲端暫存",
            style="Outline.TButton",
            command=lambda: (dlg.destroy(), self._on_cleanup_selected_cloud_batch()),
        ).pack(side=tk.LEFT)

        btn_row = tk.Frame(f, bg=CLR_CARD)
        btn_row.grid(row=5, column=0, columnspan=2, sticky=tk.E)

        def on_save() -> None:
            self.config.rclone_remote = remote_v.get().strip() or "gdrive"
            self.config.drive_project_root = drive_v.get().strip().strip("/") or "ColabProjects/PhotoOrganizer"
            self.config.colab_notebook_url = colab_v.get().strip()
            self.config.auto_open_colab_after_upload = bool(auto_colab_v.get())
            save_config(self.config)
            self._refresh_quota_text()
            self.set_live_status("done", "系統設定已儲存", progress_pct=100)
            dlg.destroy()

        ttk.Button(btn_row, text="儲存", style="Primary.TButton", command=on_save).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(btn_row, text="取消", style="Outline.TButton", command=dlg.destroy).pack(side=tk.RIGHT)

    def _on_cleanup_selected_cloud_batch(self) -> None:
        sel = self.batch_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "請先在進度表格點選一個已下載並驗證完成的批次。")
            return
        bid = sel[0]
        if not messagebox.askyesno("釋放雲端暫存", f"確定要清除雲端 incoming/{bid} 原始暫存檔嗎？\n（全域去重紀錄與成員設定會保留）"):
            return
        self._run_in_background(
            f"清除雲端暫存 {bid}",
            lambda: (
                self.sync_client.cleanup_cloud_batch_staging(bid),
                self.set_live_status("done", f"已釋放批次 {bid} 雲端暫存空間", progress_pct=100),
            ),
        )


def main() -> None:
    root = tk.Tk()
    PhotoOrganizerWorkbench(root)
    root.update_idletasks()
    root.deiconify()
    if os.name == "nt":
        try:
            import ctypes

            hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
            ctypes.windll.user32.ShowWindow(hwnd, 5)
            ctypes.windll.user32.ShowWindow(hwnd, 9)
            ctypes.windll.user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
    root.lift()
    root.attributes("-topmost", True)
    root.after(400, lambda: root.attributes("-topmost", False))
    root.mainloop()


if __name__ == "__main__":
    main()
