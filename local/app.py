"""Modern Guided Dual-Track Workbench for Family Album & Google Photos Smart Organizer (v3.1).

Key v3.1 Capabilities:
- Dual-Track Input: Branch A (Local folders) + Branch B (Google Photos Takeout date-range cloud copy,
  leaving original Google Photos 100% untouched).
- Visual '常見人臉與二輪愛車點名簿': inspect AI-discovered frequent face avatars & 2-wheeler clusters,
  check which family members to track, type their names (e.g. 女兒 / 老婆 / 自己), and apply in < 1s.
- Auto-Pilot Cloud Archiving + Completion Notification: zero mandatory item-by-item manual review.
- One-Click Local Download + Automatic Windows NTFS Hardlink `00_人物成長集錦/` generation (0 extra bytes)
  + Pre-Delete SHA-256 100% Safety Audit before deleting old messy local folders.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import threading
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
from shared.rules_config import GeoPlace, OrganizerRules, PersonProfile, load_rules, save_rules
from shared.schemas import FaceClusterInfo, VehicleClusterInfo, read_json, write_json_atomic

# Modern Light Slate + Indigo + Emerald Palette
CLR_BG = "#F1F5F9"
CLR_CARD = "#FFFFFF"
CLR_BORDER = "#CBD5E1"
CLR_TEXT = "#0F172A"
CLR_MUTED = "#475569"
CLR_PRIMARY = "#2563EB"
CLR_PRIMARY_HOVER = "#1D4ED8"
CLR_SUCCESS = "#059669"
CLR_SUCCESS_HOVER = "#047857"
CLR_COLAB = "#EA580C"
CLR_COLAB_HOVER = "#C2410C"
CLR_PURPLE = "#7C3AED"
CLR_PURPLE_HOVER = "#6D28D9"
CLR_TIMELINE_BG = "#0F172A"

PARTITION_ICONS = {
    "event_place": "📍",
    "life_quarter": "🏡",
    "vehicle_history": "🏍",
    "screenshot_doc": "📱",
    "family_issues": "⚠️",
    "near_duplicate": "🗜",
    "cull_burst": "🎞",
    "cull_bad_quality": "🌫",
    "trash_screenshot": "🧾",
    "live_companion": "🫧",
    "manual_trash": "🗑",
    "exact_duplicate": "🚫",
}


def _guess_place_from_folder_name(folder_name: str) -> str:
    leaf = folder_name.strip().rstrip("/").split("/")[-1]
    cleaned = re.sub(r"^(?:19|20)\d{2}(?:[-_]\d{2}(?:[-_]\d{2})?(?:_\d{2}-\d{2})?|[-_]Q[1-4])[-_]?", "", leaf)
    parts = [p for p in cleaned.split("_") if p and p not in ("生活紀錄", "日常紀錄", "親子出遊", "家庭紀錄")]
    return parts[0] if parts else cleaned


class PhotoOrganizerWorkbench:
    """Modern v3.1 Dual-Track Auto-Pilot Tkinter Workbench."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("📷 家庭相簿與 Google 雲端相簿雙軌全自動整理工作台 v3.1")
        self.root.geometry("1340x910")
        self.root.configure(bg=CLR_BG)

        self.config: LocalConfig = load_config()
        self.tracker = TransferTracker(
            ledger_path=DEFAULT_STATE_DIR / "transfer_ledger.json",
            warn_gb=self.config.daily_download_warn_gb,
            soft_cap_gb=self.config.daily_download_soft_cap_gb,
        )
        self.sync_client = RcloneSyncClient(self.config, self.tracker, log_cb=self._on_rclone_log)

        self.upload_queue: list[tuple[Path, str]] = []
        self.cloud_batches: dict[str, CloudBatchOverview] = {}
        self.auto_downloaded_batches: set[str] = set()
        self.notified_finished_batches: set[str] = set()
        self.is_busy = False
        self.is_polling = False
        self._poll_job_id: str | None = None

        # Review state
        self.active_review_dir: Path | None = None
        self.active_review_batch_id: str = ""
        self.local_fallback_source_dir: Path | None = None
        self.review_records: list[dict[str, Any]] = []
        self.review_by_path: dict[str, dict[str, Any]] = {}
        self.tree_node_filter: dict[str, tuple[str, str]] = {}
        self._photo_ref_top: ImageTk.PhotoImage | None = None
        self._photo_ref_bottom: ImageTk.PhotoImage | None = None
        self._roster_thumb_refs: list[ImageTk.PhotoImage] = []
        self.step_pills: list[tk.Label] = []

        self._configure_styles()
        self._build_ui()
        self._refresh_quota_banner()
        self._check_rclone_on_startup()
        self._schedule_auto_poll(initial=True)

    # ------------------------------------------------------------------
    # Modern Theme & Styles ('clam' customized)
    # ------------------------------------------------------------------
    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        base_font = ("Microsoft JhengHei UI", 9)
        bold_font = ("Microsoft JhengHei UI", 9, "bold")
        title_font = ("Microsoft JhengHei UI", 10, "bold")

        style.configure(".", font=base_font, background=CLR_BG, foreground=CLR_TEXT)
        style.configure("TFrame", background=CLR_BG)
        style.configure("Card.TFrame", background=CLR_CARD)
        style.configure("TLabel", background=CLR_BG, foreground=CLR_TEXT)
        style.configure("Card.TLabel", background=CLR_CARD, foreground=CLR_TEXT)
        style.configure("Muted.TLabel", background=CLR_CARD, foreground=CLR_MUTED)
        style.configure("Banner.TLabel", background=CLR_CARD, foreground="#1E3A8A", font=title_font)

        style.configure("TCheckbutton", background=CLR_CARD, foreground=CLR_TEXT, font=base_font)
        style.map("TCheckbutton", background=[("active", CLR_CARD)])

        style.configure(
            "Card.TLabelframe",
            background=CLR_CARD,
            bordercolor=CLR_BORDER,
            borderwidth=1,
            relief="solid",
        )
        style.configure(
            "Card.TLabelframe.Label",
            background=CLR_CARD,
            foreground="#1E3A8A",
            font=title_font,
            padding=(6, 2),
        )

        style.configure("TNotebook", background=CLR_BG, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background="#E2E8F0",
            foreground="#334155",
            font=bold_font,
            padding=(16, 8),
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", CLR_CARD), ("active", "#CBD5E1")],
            foreground=[("selected", CLR_PRIMARY)],
        )

        def _btn(name: str, bg: str, fg: str, hover: str, border: str = "", font=bold_font, pad=(12, 6)) -> None:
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
        _btn("Colab.TButton", CLR_COLAB, "#FFFFFF", CLR_COLAB_HOVER)
        _btn("Purple.TButton", CLR_PURPLE, "#FFFFFF", CLR_PURPLE_HOVER)
        _btn("Secondary.TButton", "#FFFFFF", CLR_TEXT, "#E2E8F0", border=CLR_BORDER, font=base_font, pad=(10, 5))

        _btn("PartLife.TButton", "#EFF6FF", "#1D4ED8", "#DBEAFE", border="#93C5FD", pad=(8, 5))
        _btn("PartEvent.TButton", "#F0FDFA", "#0F766E", "#CCFBF1", border="#5EEAD4", pad=(8, 5))
        _btn("PartBike.TButton", "#EEF2FF", "#4338CA", "#E0E7FF", border="#A5B4FC", pad=(8, 5))
        _btn("PartScreen.TButton", "#F5F3FF", "#6D28D9", "#EDE9FE", border="#C4B5FD", pad=(8, 5))
        _btn("PartIssue.TButton", "#FFFBEB", "#B45309", "#FEF3C7", border="#FCD34D", pad=(8, 5))
        _btn("PartTrash.TButton", "#FEF2F2", "#B91C1C", "#FEE2E2", border="#FCA5A5", pad=(8, 5))

        style.configure(
            "Blue.Horizontal.TProgressbar",
            troughcolor="#E2E8F0",
            background=CLR_PRIMARY,
            bordercolor="#E2E8F0",
            lightcolor=CLR_PRIMARY,
            darkcolor=CLR_PRIMARY,
            thickness=14,
        )
        style.configure(
            "Green.Horizontal.TProgressbar",
            troughcolor="#E2E8F0",
            background=CLR_SUCCESS,
            bordercolor="#E2E8F0",
            lightcolor=CLR_SUCCESS,
            darkcolor=CLR_SUCCESS,
            thickness=14,
        )

        style.configure(
            "Treeview",
            background=CLR_CARD,
            fieldbackground=CLR_CARD,
            foreground=CLR_TEXT,
            rowheight=27,
            borderwidth=1,
            bordercolor=CLR_BORDER,
        )
        style.configure(
            "Treeview.Heading",
            background="#EEF2F7",
            foreground="#1E293B",
            font=bold_font,
            padding=(6, 6),
            relief="flat",
        )
        style.map(
            "Treeview",
            background=[("selected", "#DBEAFE")],
            foreground=[("selected", "#1E3A8A")],
        )

    # ------------------------------------------------------------------
    # Main Window Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        top_card = tk.Frame(self.root, bg=CLR_CARD, highlightbackground=CLR_BORDER, highlightthickness=1)
        top_card.pack(fill=tk.X, padx=12, pady=(10, 6))

        top_row = tk.Frame(top_card, bg=CLR_CARD)
        top_row.pack(fill=tk.X, padx=12, pady=(8, 4))

        stepper = tk.Frame(top_row, bg=CLR_CARD)
        stepper.pack(side=tk.LEFT)

        step_names = [
            " ① 雙支線來源接入 ",
            " ② 雲端全自動分類 ",
            " ③ 點名與抽查(選用) ",
            " ④ 載回本地與刪舊檔 ",
        ]
        self.step_pills = []
        for idx, text in enumerate(step_names):
            lbl = tk.Label(
                stepper,
                text=text,
                font=("Microsoft JhengHei UI", 9, "bold"),
                padx=10,
                pady=4,
                bg="#E2E8F0",
                fg="#475569",
            )
            lbl.pack(side=tk.LEFT)
            self.step_pills.append(lbl)
            if idx < len(step_names) - 1:
                tk.Label(stepper, text=" ➜ ", bg=CLR_CARD, fg="#94A3B8", font=("Microsoft JhengHei UI", 9, "bold")).pack(
                    side=tk.LEFT
                )

        ttk.Button(top_row, text="⚙ 連線與進階設定", style="Secondary.TButton", command=self._open_settings_dialog).pack(
            side=tk.RIGHT
        )
        ttk.Button(
            top_row,
            text="👨‍👩‍👧 常見人臉與二輪愛車點名簿",
            style="Purple.TButton",
            command=self._open_roster_dialog,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        self.quota_var = tk.StringVar(value="")
        self.quota_label = tk.Label(
            top_card,
            textvariable=self.quota_var,
            bg=CLR_CARD,
            fg="#1D4ED8",
            font=("Microsoft JhengHei UI", 9),
            anchor=tk.W,
        )
        self.quota_label.pack(fill=tk.X, padx=14, pady=(0, 7))

        # 3 Sequential Tabs
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=12, pady=(2, 6))
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self.tab_upload = ttk.Frame(self.notebook, padding=10)
        self.tab_review = ttk.Frame(self.notebook, padding=10)
        self.tab_download = ttk.Frame(self.notebook, padding=10)

        self.notebook.add(self.tab_upload, text="  📤 ① 雙支線接入與雲端全自動分析  ")
        self.notebook.add(self.tab_review, text="  🖼 ② 抽樣健檢與點名微調（選用）  ")
        self.notebook.add(self.tab_download, text="  ⬇ ③ 載回本地清爽總庫 ＆ 安全刪舊檔  ")

        self._build_tab_upload()
        self._build_tab_review()
        self._build_tab_download()
        self._highlight_step_pill(0)

        # Global Dark-Slate Activity Timeline
        tl_card = tk.Frame(self.root, bg=CLR_TIMELINE_BG, highlightbackground="#334155", highlightthickness=1)
        tl_card.pack(fill=tk.X, padx=12, pady=(0, 10))

        tl_head = tk.Frame(tl_card, bg="#1E293B")
        tl_head.pack(fill=tk.X)
        tk.Label(
            tl_head,
            text="  📋 即時動態紀錄（全自動雲端進度、完工通知與對帳紀錄｜滑鼠滾輪可查完整歷程）",
            bg="#1E293B",
            fg="#CBD5E1",
            font=("Microsoft JhengHei UI", 8, "bold"),
            pady=3,
        ).pack(side=tk.LEFT)

        tl_body = tk.Frame(tl_card, bg=CLR_TIMELINE_BG)
        tl_body.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)
        self.activity_text = tk.Text(
            tl_body,
            height=4,
            state=tk.DISABLED,
            wrap=tk.WORD,
            font=("Microsoft JhengHei UI", 9),
            bg=CLR_TIMELINE_BG,
            fg="#E2E8F0",
            relief=tk.FLAT,
            borderwidth=0,
            insertbackground="#FFFFFF",
        )
        sb = ttk.Scrollbar(tl_body, orient=tk.VERTICAL, command=self.activity_text.yview)
        self.activity_text.configure(yscrollcommand=sb.set)
        self.activity_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        self.activity_text.tag_configure("ts", foreground="#94A3B8")
        self.activity_text.tag_configure("ok", foreground="#34D399")
        self.activity_text.tag_configure("run", foreground="#38BDF8")
        self.activity_text.tag_configure("err", foreground="#FB7185")
        self.activity_text.tag_configure("info", foreground="#E2E8F0")

    def _highlight_step_pill(self, active_tab_idx: int) -> None:
        active_indices = {0: {0, 1}, 1: {2}, 2: {3}}.get(active_tab_idx, {0})
        for idx, lbl in enumerate(self.step_pills):
            if idx in active_indices:
                lbl.configure(bg=CLR_PRIMARY, fg="#FFFFFF")
            elif idx < min(active_indices):
                lbl.configure(bg="#D1FAE5", fg="#065F46")
            else:
                lbl.configure(bg="#E2E8F0", fg="#64748B")

    def _on_tab_changed(self, _event=None) -> None:
        self._highlight_step_pill(self.notebook.index(self.notebook.select()))

    # ------------------------------------------------------------------
    # Tab 1: Dual-Track Sources (Branch A Local + Branch B Google Photos) & Live Monitor
    # ------------------------------------------------------------------
    def _build_tab_upload(self) -> None:
        sources_row = ttk.Frame(self.tab_upload)
        sources_row.pack(fill=tk.X, pady=(0, 8))

        # Branch A: Local Folders
        branch_a = ttk.LabelFrame(
            sources_row,
            text="💻 支線 A：本機舊照片／影片資料夾上傳（支援 JPG/HEIC/MP4/MOV）",
            style="Card.TLabelframe",
            padding=8,
        )
        branch_a.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 6))

        self.auto_open_colab_var = tk.BooleanVar(value=self.config.auto_open_colab_after_upload)
        rules_now = load_rules(Path(self.config.rules_config_path))
        self.auto_archive_var = tk.BooleanVar(value=rules_now.auto_archive_on_cloud)

        qa_top = ttk.Frame(branch_a, style="Card.TFrame")
        qa_top.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(qa_top, text="➕ 加入資料夾...", style="Secondary.TButton", command=self._on_add_folder_to_queue).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(qa_top, text="✖ 移除", style="Secondary.TButton", command=self._on_remove_queue_item).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(
            qa_top,
            text="▶ 掃描並上傳至雲端",
            style="Primary.TButton",
            command=self._on_upload_queue,
        ).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Checkbutton(
            qa_top,
            text="上傳完開 Colab",
            variable=self.auto_open_colab_var,
            command=self._persist_toggle_prefs,
        ).pack(side=tk.LEFT)

        qcols = ("batch_id", "folder_path", "status")
        self.queue_tree = ttk.Treeview(branch_a, columns=qcols, show="headings", height=3)
        self.queue_tree.heading("batch_id", text="批次 ID")
        self.queue_tree.heading("folder_path", text="本機來源資料夾")
        self.queue_tree.heading("status", text="狀態")
        self.queue_tree.column("batch_id", width=165)
        self.queue_tree.column("folder_path", width=330)
        self.queue_tree.column("status", width=110)
        self.queue_tree.pack(fill=tk.X)

        # Branch B: Google Photos Cloud Inbox / Takeout Date-Range Trigger
        branch_b = ttk.LabelFrame(
            sources_row,
            text="☁ 支線 B：Google 雲端相簿按區間分類副本（原雲端相簿唯讀不變動！）",
            style="Card.TLabelframe",
            padding=8,
        )
        branch_b.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(6, 0))

        ttk.Label(
            branch_b,
            text="將 Google Takeout 匯出至雲端硬碟（MyDrive/Takeout 或 cloud_inbox/），指定區間即可在雲端產出分類副本：",
            style="Muted.TLabel",
            wraplength=520,
        ).pack(anchor=tk.W, pady=(0, 6))

        range_row = ttk.Frame(branch_b, style="Card.TFrame")
        range_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(range_row, text="起始年月/日：", style="Card.TLabel").pack(side=tk.LEFT)
        self.takeout_start_var = tk.StringVar(value="2026-01")
        ttk.Entry(range_row, textvariable=self.takeout_start_var, width=11).pack(side=tk.LEFT, padx=(2, 10))
        ttk.Label(range_row, text="結束年月/日：", style="Card.TLabel").pack(side=tk.LEFT)
        self.takeout_end_var = tk.StringVar(value="2026-09")
        ttk.Entry(range_row, textvariable=self.takeout_end_var, width=11).pack(side=tk.LEFT, padx=(2, 10))
        ttk.Button(
            range_row,
            text="🔍 檢查雲端匯出包",
            style="Secondary.TButton",
            command=self._on_check_cloud_takeout,
        ).pack(side=tk.LEFT)

        trig_row = ttk.Frame(branch_b, style="Card.TFrame")
        trig_row.pack(fill=tk.X)
        ttk.Button(
            trig_row,
            text="☁ 觸發此區間雲端相簿自動分類",
            style="Colab.TButton",
            command=self._on_trigger_google_takeout_range,
        ).pack(side=tk.LEFT, padx=(0, 8))
        self.takeout_info_var = tk.StringVar(value="（尚未查詢雲端匯出包，留空起訖代表處理全部未歸檔照片）")
        ttk.Label(trig_row, textvariable=self.takeout_info_var, style="Muted.TLabel").pack(side=tk.LEFT)

        # Step 2: Cloud Monitor
        step2 = ttk.LabelFrame(
            self.tab_upload,
            text="🚀 步驟 2：Colab 7B 高精度全自動分析與歸檔（人臉探勘、二輪愛車外觀聚類、截圖 5 分類、垃圾桶分流）",
            style="Card.TLabelframe",
            padding=10,
        )
        step2.pack(fill=tk.BOTH, expand=True)

        self.auto_poll_var = tk.BooleanVar(value=self.config.auto_poll_enabled)
        self.auto_download_var = tk.BooleanVar(value=self.config.auto_download_done_bundle)

        top2 = ttk.Frame(step2, style="Card.TFrame")
        top2.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(
            top2,
            text="🟠 開啟 Colab 一鍵執行（Ctrl+F9 背景跑完自動關 GPU）",
            style="Colab.TButton",
            command=self._on_open_colab,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(top2, text="🔄 立即刷新", style="Secondary.TButton", command=self._on_refresh_batches).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        ttk.Checkbutton(
            top2,
            text="全自動直通雲端歸檔（免逐批手動按歸檔）",
            variable=self.auto_archive_var,
            command=self._on_toggle_auto_archive_rule,
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Checkbutton(
            top2,
            text=f"每 {self.config.auto_poll_interval_sec} 秒監控完工通知",
            variable=self.auto_poll_var,
            command=self._on_toggle_auto_poll,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            top2,
            text="完工自動同步人臉點名與預覽包",
            variable=self.auto_download_var,
            command=self._persist_toggle_prefs,
        ).pack(side=tk.LEFT)

        cols = ("batch_id", "state", "stage", "progress", "current_item", "eta", "ready", "done", "archived")
        self.batch_tree = ttk.Treeview(step2, columns=cols, show="headings", height=9)
        col_specs = {
            "batch_id": ("批次 ID", 210),
            "state": ("狀態", 100),
            "stage": ("目前階段", 155),
            "progress": ("進度", 80),
            "current_item": ("目前處理項目", 220),
            "eta": ("預估剩餘", 85),
            "ready": ("待命", 50),
            "done": ("分析", 50),
            "archived": ("已歸檔", 58),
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
        self.batch_tree.bind("<Double-1>", lambda _e: self._on_enter_step3_review())

        prog_row = ttk.Frame(step2, style="Card.TFrame")
        prog_row.pack(fill=tk.X, pady=(10, 0))
        self.progress_bar = ttk.Progressbar(prog_row, mode="determinate", maximum=100, style="Blue.Horizontal.TProgressbar")
        self.progress_bar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.progress_pct_var = tk.StringVar(value="0%")
        ttk.Label(prog_row, textvariable=self.progress_pct_var, style="Banner.TLabel", width=5).pack(side=tk.LEFT)
        self.progress_detail_var = tk.StringVar(value="「已歸檔=✓」代表雲端已自動分好資料夾，可直接至分頁 ③ 下載回本機！")
        ttk.Label(prog_row, textvariable=self.progress_detail_var, style="Muted.TLabel").pack(side=tk.LEFT, padx=(6, 12))
        ttk.Button(
            prog_row,
            text="⬇ 直接前往下載回本機 ➜",
            style="Success.TButton",
            command=lambda: self.notebook.select(self.tab_download),
        ).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(
            prog_row,
            text="👀 抽樣檢視此批次",
            style="Secondary.TButton",
            command=self._on_enter_step3_review,
        ).pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # Tab 2: Optional Spot-Check Review & Folder Rename
    # ------------------------------------------------------------------
    def _build_tab_review(self) -> None:
        header_card = ttk.Frame(self.tab_review, style="Card.TFrame", padding=(10, 8))
        header_card.pack(fill=tk.X, pady=(0, 6))

        self.review_banner_var = tk.StringVar(
            value="（全自動模式下免逐張檢查！若想幫常見人臉命名或抽看回收桶，請載入任一批次或點右上角『常見人臉點名簿』）"
        )
        ttk.Label(header_card, textvariable=self.review_banner_var, style="Banner.TLabel").pack(side=tk.LEFT)

        btns_right = ttk.Frame(header_card, style="Card.TFrame")
        btns_right.pack(side=tk.RIGHT)
        ttk.Button(
            btns_right,
            text="👨‍👩‍👧 點名簿（秒級更新檔名）",
            style="Purple.TButton",
            command=self._open_roster_dialog,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns_right, text="☁ 僅暫存雲端", style="Secondary.TButton", command=self._on_sync_overrides_to_cloud).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(
            btns_right,
            text="✅ 重新套用微調至雲端 final_library/",
            style="Success.TButton",
            command=self._on_archive_batch_on_cloud,
        ).pack(side=tk.LEFT)

        bar_row = ttk.Frame(self.tab_review)
        bar_row.pack(fill=tk.X, pady=(0, 6))
        self.archive_prog_bar = ttk.Progressbar(
            bar_row, mode="determinate", maximum=100, style="Green.Horizontal.TProgressbar"
        )
        self.archive_prog_bar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.archive_pct_var = tk.StringVar(value="就緒")
        ttk.Label(bar_row, textvariable=self.archive_pct_var, font=("Microsoft JhengHei UI", 9, "bold"), foreground=CLR_SUCCESS).pack(
            side=tk.LEFT
        )

        paned = ttk.PanedWindow(self.tab_review, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True)

        left_pane = ttk.LabelFrame(paned, text="📂 v3.1 分區與資料夾結構預覽", style="Card.TLabelframe", padding=6)
        self.partition_tree = ttk.Treeview(left_pane, show="tree", selectmode="browse")
        self.partition_tree.pack(fill=tk.BOTH, expand=True)
        self.partition_tree.bind("<<TreeviewSelect>>", self._on_partition_tree_select)
        ttk.Button(
            left_pane,
            text="✏ 整群資料夾改名／合併／學習地點...",
            style="Primary.TButton",
            command=self._on_rename_selected_folder,
        ).pack(fill=tk.X, pady=(6, 0))
        paned.add(left_pane, weight=2)

        mid_pane = ttk.LabelFrame(paned, text="🖼 媒體清單（支援照片與 MP4/MOV｜修改自動存檔）", style="Card.TLabelframe", padding=6)
        mcols = ("filename", "type", "taken_at", "score", "tag", "override")
        self.media_tree = ttk.Treeview(mid_pane, columns=mcols, show="headings", selectmode="extended")
        m_specs = {
            "filename": ("智慧搜尋檔名", 250),
            "type": ("類型", 48),
            "taken_at": ("拍攝時間", 132),
            "score": ("畫質", 44),
            "tag": ("成員 / 地點 / 二輪愛車 / 摘要", 165),
            "override": ("微調", 44),
        }
        for c, (label, w) in m_specs.items():
            self.media_tree.heading(c, text=label)
            self.media_tree.column(c, width=w, anchor=tk.W)
        self.media_tree.tag_configure("odd", background="#F8FAFC")
        self.media_tree.tag_configure("issue", background="#FFFBEB", foreground="#92400E")
        self.media_tree.pack(fill=tk.BOTH, expand=True)
        self.media_tree.bind("<<TreeviewSelect>>", self._on_media_select)

        action_box = ttk.LabelFrame(mid_pane, text="⚡ 選用人工微調分區", style="Card.TLabelframe", padding=6)
        action_box.pack(fill=tk.X, pady=(6, 0))
        quick_buttons = [
            ("event_place", "📍 重要活動", "PartEvent.TButton"),
            ("life_quarter", "🏡 居家日常", "PartLife.TButton"),
            ("vehicle_history", "🏍 二輪愛車", "PartBike.TButton"),
            ("screenshot_doc", "📱 資訊截圖", "PartScreen.TButton"),
            ("family_issues", "⚠️ 家庭特別", "PartIssue.TButton"),
            ("manual_trash", "🗑 移入回收桶", "PartTrash.TButton"),
        ]
        for idx, (part_key, label, btn_style) in enumerate(quick_buttons):
            r, c = divmod(idx, 3)
            ttk.Button(
                action_box,
                text=label,
                style=btn_style,
                command=lambda pk=part_key: self._on_bulk_move_partition(pk),
            ).grid(row=r, column=c, sticky=tk.EW, padx=3, pady=3)
            action_box.columnconfigure(c, weight=1)
        paned.add(mid_pane, weight=4)

        self.right_pane = ttk.LabelFrame(paned, text="🔍 智慧預覽（單張大圖／連拍雙圖對比）", style="Card.TLabelframe", padding=8)
        self.sel_title_var = tk.StringVar(value="點選左側照片或影片檢視預覽")
        ttk.Label(self.right_pane, textvariable=self.sel_title_var, style="Banner.TLabel", wraplength=390).pack(anchor=tk.W)
        self.sel_img_label = tk.Label(
            self.right_pane,
            text="（尚無預覽）",
            bg="#F8FAFC",
            fg="#64748B",
            relief=tk.FLAT,
            highlightbackground=CLR_BORDER,
            highlightthickness=1,
        )
        self.sel_img_label.pack(fill=tk.BOTH, expand=True, pady=(4, 6))

        self.compare_frame = ttk.Frame(self.right_pane, style="Card.TFrame")
        self.best_title_var = tk.StringVar(value="")
        ttk.Label(self.compare_frame, textvariable=self.best_title_var, style="Card.TLabel", foreground="#B45309", wraplength=390).pack(
            anchor=tk.W
        )
        self.best_img_label = tk.Label(
            self.compare_frame,
            text="",
            bg="#F8FAFC",
            fg="#64748B",
            relief=tk.FLAT,
            highlightbackground=CLR_BORDER,
            highlightthickness=1,
        )
        self.best_img_label.pack(fill=tk.BOTH, expand=True, pady=(3, 6))

        self.detail_info_var = tk.StringVar(value="")
        ttk.Label(self.right_pane, textvariable=self.detail_info_var, style="Muted.TLabel", wraplength=390, justify=tk.LEFT).pack(
            anchor=tk.W
        )
        paned.add(self.right_pane, weight=3)

    # ------------------------------------------------------------------
    # Tab 3: Local Download + Hardlink Builder + Pre-Delete Safety Audit
    # ------------------------------------------------------------------
    def _build_tab_download(self) -> None:
        info_frame = ttk.LabelFrame(
            self.tab_download,
            text="⬇ 步驟 4A：一鍵將分類好的相簿庫載回本機（自動略過 100% 重複檔 ＋ 自動建立『00_人物成長集錦』硬連結）",
            style="Card.TLabelframe",
            padding=12,
        )
        info_frame.pack(fill=tk.X, pady=(0, 8))

        self.final_stats_var = tk.StringVar(value="請點「查詢雲端分類相簿庫」檢視目前已完成的總檔案數與容量。")
        stat_row = ttk.Frame(info_frame, style="Card.TFrame")
        stat_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(stat_row, text="🔄 查詢雲端分類相簿庫", style="Secondary.TButton", command=self._on_refresh_final_library).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        ttk.Label(stat_row, textvariable=self.final_stats_var, style="Banner.TLabel").pack(side=tk.LEFT)

        dest_row = ttk.Frame(info_frame, style="Card.TFrame")
        dest_row.pack(fill=tk.X, pady=(0, 10))
        self.final_dest_var = tk.StringVar(value=self.config.local_final_download_root)
        ttk.Label(dest_row, text="本機清爽總相簿路徑：", style="Card.TLabel", width=20).pack(side=tk.LEFT)
        ttk.Entry(dest_row, textvariable=self.final_dest_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(dest_row, text="選擇資料夾...", style="Secondary.TButton", command=self._on_browse_final_dest).pack(side=tk.LEFT)

        btn_row = ttk.Frame(info_frame, style="Card.TFrame")
        btn_row.pack(fill=tk.X)
        ttk.Button(
            btn_row,
            text="⬇ 下載分類相簿庫回本機 ＋ 自動鋪設人物集錦硬連結",
            style="Success.TButton",
            command=self._on_download_final_library,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(
            btn_row,
            text="🔗 僅重新整理本機『00_人物成長集錦』硬連結",
            style="Purple.TButton",
            command=self._on_rebuild_local_hardlinks_only,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(
            btn_row,
            text="📄 僅下載 CSV 總表",
            style="Secondary.TButton",
            command=self._on_download_archive_logs,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(
            btn_row,
            text="🧹 釋放所選批次雲端 incoming 暫存",
            style="Secondary.TButton",
            command=self._on_cleanup_selected_cloud_batch,
        ).pack(side=tk.LEFT)

        # Safety Audit Panel before deleting old local folders!
        audit_frame = ttk.LabelFrame(
            self.tab_download,
            text="🟢 步驟 4B：刪本機舊檔前「100% SHA-256 覆蓋安全對帳檢查」（確認舊資料夾每一筆獨特照片/影片皆已安全落地）",
            style="Card.TLabelframe",
            padding=12,
        )
        audit_frame.pack(fill=tk.X, pady=(0, 8))

        arow = ttk.Frame(audit_frame, style="Card.TFrame")
        arow.pack(fill=tk.X, pady=(0, 6))
        self.old_src_audit_var = tk.StringVar(value="")
        ttk.Label(arow, text="欲刪除的本機舊資料夾：", style="Card.TLabel", width=22).pack(side=tk.LEFT)
        ttk.Entry(arow, textvariable=self.old_src_audit_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(arow, text="選擇舊資料夾...", style="Secondary.TButton", command=self._on_browse_old_source_audit).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(
            arow,
            text="🛡 執行 100% 安全可刪對帳檢查",
            style="Primary.TButton",
            command=self._on_run_pre_delete_safety_audit,
        ).pack(side=tk.LEFT)

        self.audit_result_var = tk.StringVar(
            value="提示：下載完成後，點此選擇您準備刪除的舊備份資料夾，系統會逐檔比對 SHA-256 指紋，亮綠燈後即可 100% 安心刪除舊檔！"
        )
        self.audit_result_lbl = tk.Label(
            audit_frame,
            textvariable=self.audit_result_var,
            bg=CLR_CARD,
            fg=CLR_MUTED,
            font=("Microsoft JhengHei UI", 9, "bold"),
            anchor=tk.W,
            justify=tk.LEFT,
        )
        self.audit_result_lbl.pack(fill=tk.X)

        folders_frame = ttk.LabelFrame(
            self.tab_download,
            text="📁 雲端 final_library/ 目前頂層分類結構（01_活動 / 02_日常 / 03_愛車 / 04_截圖 / 05_特別 / 99_回收桶）",
            style="Card.TLabelframe",
            padding=10,
        )
        folders_frame.pack(fill=tk.BOTH, expand=True)
        self.final_folders_list = tk.Listbox(
            folders_frame,
            font=("Microsoft JhengHei UI", 10),
            bg="#F8FAFC",
            fg=CLR_TEXT,
            relief=tk.FLAT,
            highlightbackground=CLR_BORDER,
            highlightthickness=1,
        )
        self.final_folders_list.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # Visual '常見人臉與二輪愛車點名簿' Dialog
    # ------------------------------------------------------------------
    def _collect_discovered_clusters(self) -> tuple[list[FaceClusterInfo], list[VehicleClusterInfo], list[Path]]:
        """Gather discovered face & 2-wheeler clusters from global cache + all downloaded review caches."""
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
                            if fc.cluster_id not in face_by_id or fc.occurrence_count > face_by_id[fc.cluster_id].occurrence_count:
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

        # Pre-fill from existing rules.people_roster
        rules = load_rules(Path(self.config.rules_config_path))
        for prof in rules.people_roster:
            for cid in prof.cluster_ids:
                if cid in face_by_id:
                    face_by_id[cid].assigned_name = prof.name
                    face_by_id[cid].include_in_highlights = prof.include_in_highlights

        faces_sorted = sorted(face_by_id.values(), key=lambda c: (-c.occurrence_count, c.cluster_id))
        vehs_sorted = sorted(veh_by_id.values(), key=lambda c: (-c.occurrence_count, c.cluster_id))
        return faces_sorted, vehs_sorted, search_dirs

    def _load_avatar_image(self, rel_thumbs: list[str], search_dirs: list[Path], size: int = 92) -> ImageTk.PhotoImage | None:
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
        """Open interactive visual roster for naming discovered family faces & two-wheeler clusters."""
        faces, vehicles, search_dirs = self._collect_discovered_clusters()

        dlg = tk.Toplevel(self.root)
        dlg.title("👨‍👩‍👧 常見人臉與二輪愛車點名簿（勾選要納入集錦的家庭成員並填寫稱呼）")
        dlg.geometry("880x680")
        dlg.configure(bg=CLR_BG)
        dlg.transient(self.root)
        dlg.grab_set()

        self._roster_thumb_refs = []

        top_bar = ttk.Frame(dlg, style="Card.TFrame", padding=12)
        top_bar.pack(fill=tk.X, padx=10, pady=(10, 6))
        ttk.Label(
            top_bar,
            text="💡 AI 已自動從相簿抓出高頻率出現的面孔與二輪機車！\n"
            "• 請勾選要追蹤的家人並填寫稱呼（例如：女兒、老婆、自己、阿公）；若嬰兒與幼童時期分成兩群，兩群都填「女兒」即自動合併！\n"
            "• 路人或不需單獨建集錦的親友直接留空不勾選即可。",
            style="Card.TLabel",
            justify=tk.LEFT,
        ).pack(side=tk.LEFT)
        ttk.Button(
            top_bar,
            text="☁ 從雲端拉取最新探勘人臉",
            style="Secondary.TButton",
            command=lambda: self._sync_cloud_rosters_into_dialog(dlg),
        ).pack(side=tk.RIGHT)

        canvas_frame = ttk.Frame(dlg)
        canvas_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        canvas = tk.Canvas(canvas_frame, bg=CLR_BG, highlightthickness=0)
        vscroll = ttk.Scrollbar(canvas_frame, orient=tk.VERTICAL, command=canvas.yview)
        scroll_inner = ttk.Frame(canvas)
        scroll_inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=scroll_inner, anchor=tk.NW, width=835)
        canvas.configure(yscrollcommand=vscroll.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vscroll.pack(side=tk.RIGHT, fill=tk.Y)

        face_inputs: list[tuple[FaceClusterInfo, tk.BooleanVar, tk.StringVar]] = []
        veh_inputs: list[tuple[VehicleClusterInfo, tk.BooleanVar, tk.StringVar]] = []

        # Section A: Frequent Faces
        sec_f = ttk.LabelFrame(scroll_inner, text=f"👧 探索到的常見人臉群集（共 {len(faces)} 群）", style="Card.TLabelframe", padding=10)
        sec_f.pack(fill=tk.X, pady=(0, 10))
        if not faces:
            ttk.Label(
                sec_f,
                text="目前尚無已下載的人臉探勘群集。請先跑完第一批 Colab v3.1 分析，或點右上角「從雲端拉取最新探勘人臉」。\n"
                "（即使第一批測試檔只有部分家人也沒關係，後續批次發現新家人會自動增量補進來！）",
                style="Muted.TLabel",
            ).pack(anchor=tk.W, pady=6)
        else:
            for fc in faces:
                row_f = tk.Frame(sec_f, bg=CLR_CARD, highlightbackground=CLR_BORDER, highlightthickness=1, padx=8, pady=6)
                row_f.pack(fill=tk.X, pady=4)

                avatar = self._load_avatar_image(fc.sample_thumbs, search_dirs, size=86)
                if avatar:
                    self._roster_thumb_refs.append(avatar)
                    tk.Label(row_f, image=avatar, bg="#F8FAFC").pack(side=tk.LEFT, padx=(0, 12))
                else:
                    tk.Label(row_f, text="🙂\n大頭貼", width=10, height=4, bg="#F1F5F9", fg="#64748B").pack(
                        side=tk.LEFT, padx=(0, 12)
                    )

                meta_col = ttk.Frame(row_f, style="Card.TFrame")
                meta_col.pack(side=tk.LEFT, fill=tk.X, expand=True)
                hint_txt = f"｜Google相簿標籤提示：{fc.google_people_hint}" if fc.google_people_hint else ""
                span_txt = f"｜出現期間：{fc.first_seen_date} ~ {fc.last_seen_date}" if fc.first_seen_date else ""
                ttk.Label(
                    meta_col,
                    text=f"{fc.cluster_id}  （出現 {fc.occurrence_count} 次{hint_txt}{span_txt}）",
                    style="Banner.TLabel",
                ).pack(anchor=tk.W)

                ctrl_row = ttk.Frame(meta_col, style="Card.TFrame")
                ctrl_row.pack(fill=tk.X, pady=(6, 0))
                default_name = fc.assigned_name or fc.google_people_hint or ""
                inc_var = tk.BooleanVar(value=bool(fc.include_in_highlights or fc.assigned_name))
                name_var = tk.StringVar(value=default_name)

                ttk.Checkbutton(ctrl_row, text="納入分類與 00_人物成長集錦", variable=inc_var).pack(side=tk.LEFT, padx=(0, 12))
                ttk.Label(ctrl_row, text="成員稱呼：", style="Card.TLabel").pack(side=tk.LEFT)
                ent = ttk.Entry(ctrl_row, textvariable=name_var, width=22)
                ent.pack(side=tk.LEFT, padx=(4, 8))
                # Auto-check box when user types a name
                name_var.trace_add("write", lambda *_a, iv=inc_var, nv=name_var: iv.set(True) if nv.get().strip() else None)

                face_inputs.append((fc, inc_var, name_var))

        # Section B: Discovered Two-Wheelers
        sec_v = ttk.LabelFrame(
            scroll_inner,
            text=f"🏍 探索到的二輪機車（速克達／檔車）群集（共 {len(vehicles)} 群）",
            style="Card.TLabelframe",
            padding=10,
        )
        sec_v.pack(fill=tk.X, pady=(0, 10))
        if not vehicles:
            ttk.Label(
                sec_v,
                text="目前無待確認的二輪愛車群集（若資料夾已寫車款名，系統已直接自動認出歸檔）。",
                style="Muted.TLabel",
            ).pack(anchor=tk.W, pady=4)
        else:
            for vc in vehicles:
                row_v = tk.Frame(sec_v, bg=CLR_CARD, highlightbackground=CLR_BORDER, highlightthickness=1, padx=8, pady=6)
                row_v.pack(fill=tk.X, pady=4)
                v_img = self._load_avatar_image(vc.sample_thumbs, search_dirs, size=96)
                if v_img:
                    self._roster_thumb_refs.append(v_img)
                    tk.Label(row_v, image=v_img, bg="#F8FAFC").pack(side=tk.LEFT, padx=(0, 12))

                v_col = ttk.Frame(row_v, style="Card.TFrame")
                v_col.pack(side=tk.LEFT, fill=tk.X, expand=True)
                ttk.Label(
                    v_col,
                    text=f"{vc.cluster_id}  （共 {vc.occurrence_count} 張｜跨 {vc.distinct_days} 天｜期間：{vc.date_span}）",
                    style="Banner.TLabel",
                ).pack(anchor=tk.W)
                vc_row = ttk.Frame(v_col, style="Card.TFrame")
                vc_row.pack(fill=tk.X, pady=(6, 0))
                own_var = tk.BooleanVar(value=vc.confirmed_own_bike)
                bname_var = tk.StringVar(value=vc.inferred_name)
                ttk.Checkbutton(vc_row, text="確為我的二輪愛車", variable=own_var).pack(side=tk.LEFT, padx=(0, 12))
                ttk.Label(vc_row, text="車款名稱：", style="Card.TLabel").pack(side=tk.LEFT)
                ttk.Entry(vc_row, textvariable=bname_var, width=26).pack(side=tk.LEFT, padx=(4, 0))
                veh_inputs.append((vc, own_var, bname_var))

        footer = ttk.Frame(dlg, style="Card.TFrame", padding=10)
        footer.pack(fill=tk.X, padx=10, pady=(0, 10))

        def on_save_roster() -> None:
            rules_path = Path(self.config.rules_config_path)
            rules = load_rules(rules_path)

            # Merge clusters sharing the same member name (supports cross-age multi-cluster merging!)
            grouped_people: dict[str, PersonProfile] = {}
            # Preserve previously configured members not shown in current view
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
            write_json_atomic(face_roster_path, {"people_roster": [p.to_dict() if hasattr(p, "to_dict") else p.__dict__ for p in rules.people_roster]})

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

            # Instantly update active loaded batch (< 0.2s, zero GPU needed!)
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
                self._rebuild_partition_tree()

            dlg.destroy()
            self.add_activity(
                f"已儲存點名簿（共設定 {len(rules.people_roster)} 位家庭成員），正在背景同步至雲端模型庫...",
                level="ok",
            )
            self._run_in_background(
                "同步點名簿至雲端",
                lambda: self.sync_client.upload_rosters_and_rules(
                    rules_path,
                    face_roster_path=face_roster_path,
                    vehicle_roster_path=veh_roster_path if veh_override_dict else None,
                ),
                silent=True,
            )

        ttk.Button(footer, text="💾 儲存點名並立即套用", style="Success.TButton", command=on_save_roster).pack(
            side=tk.RIGHT, padx=(8, 0)
        )
        ttk.Button(footer, text="關閉", style="Secondary.TButton", command=dlg.destroy).pack(side=tk.RIGHT)

    def _sync_cloud_rosters_into_dialog(self, dlg: tk.Toplevel) -> None:
        dlg.destroy()

        def task() -> None:
            self.add_activity("正在從雲端拉取最新人臉與愛車探勘清單...", level="run")
            self.sync_client.download_global_discovery_rosters(DEFAULT_STATE_DIR)
            self.add_activity("已同步最新雲端探勘人臉，重新開啟點名簿。", level="ok")
            self.root.after(0, self._open_roster_dialog)

        self._run_in_background("拉取雲端人臉探勘清單", task)

    # ------------------------------------------------------------------
    # Global Activity Timeline & Settings
    # ------------------------------------------------------------------
    def add_activity(self, message: str, level: str = "info") -> None:
        icons = {"ok": "✓", "run": "⏳", "err": "✗", "info": "•"}
        icon = icons.get(level, "•")
        ts = datetime.now().strftime("%H:%M:%S")

        def _insert() -> None:
            self.activity_text.configure(state=tk.NORMAL)
            self.activity_text.insert(tk.END, f"[{ts}] ", ("ts",))
            self.activity_text.insert(tk.END, f"{icon} {message}\n", (level,))
            self.activity_text.see(tk.END)
            self.activity_text.configure(state=tk.DISABLED)

        self.root.after(0, _insert)

    def _on_rclone_log(self, message: str) -> None:
        if message.startswith("$ "):
            return
        if any(k in message for k in ("[錯誤]", "[歸檔失敗]", "[逾時]", "[警告]")):
            self.add_activity(message, level="err")
        elif any(k in message for k in ("完成", "已下載", "已同步", "已送出")):
            self.add_activity(message, level="ok")
        else:
            self.add_activity(message, level="info")

    def _open_settings_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("⚙ 連線與進階設定")
        dlg.geometry("580x320")
        dlg.configure(bg=CLR_CARD)
        dlg.transient(self.root)
        dlg.grab_set()

        f = ttk.Frame(dlg, style="Card.TFrame", padding=16)
        f.pack(fill=tk.BOTH, expand=True)

        remote_v = tk.StringVar(value=self.config.rclone_remote)
        drive_v = tk.StringVar(value=self.config.drive_project_root)
        cache_v = tk.StringVar(value=self.config.local_review_cache_root)
        colab_v = tk.StringVar(value=self.config.colab_notebook_url)

        rows = [
            ("rclone Remote：", remote_v),
            ("Drive 專案目錄：", drive_v),
            ("本機預覽快取目錄：", cache_v),
            ("Colab Notebook 網址：", colab_v),
        ]
        for idx, (lbl, var) in enumerate(rows):
            ttk.Label(f, text=lbl, style="Card.TLabel").grid(row=idx, column=0, sticky=tk.W, pady=6, padx=(0, 8))
            ttk.Entry(f, textvariable=var, width=54).grid(row=idx, column=1, sticky=tk.EW, pady=6)
        f.columnconfigure(1, weight=1)

        util_row = ttk.Frame(f, style="Card.TFrame")
        util_row.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(12, 8))
        ttk.Button(
            util_row,
            text="📂 開啟本機既有預覽快取目錄...",
            style="Secondary.TButton",
            command=lambda: (dlg.destroy(), self._on_open_local_review_dir()),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            util_row,
            text="🖼 指定本機原圖預覽備援...",
            style="Secondary.TButton",
            command=lambda: (dlg.destroy(), self._on_choose_fallback_source()),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            util_row,
            text="🔑 重新授權 Google Drive",
            style="Colab.TButton",
            command=lambda: (dlg.destroy(), self._on_reconnect_gdrive_oauth()),
        ).pack(side=tk.LEFT)

        btn_row = ttk.Frame(f, style="Card.TFrame")
        btn_row.grid(row=5, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))

        def on_save() -> None:
            self.config.rclone_remote = remote_v.get().strip() or "gdrive"
            self.config.drive_project_root = drive_v.get().strip().strip("/") or "ColabProjects/PhotoOrganizer"
            self.config.local_review_cache_root = cache_v.get().strip()
            self.config.colab_notebook_url = colab_v.get().strip()
            save_config(self.config)
            self.add_activity(f"已更新連線設定：{self.config.remote_root()}", level="ok")
            self._refresh_quota_banner()
            dlg.destroy()

        ttk.Button(btn_row, text="儲存設定", style="Primary.TButton", command=on_save).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(btn_row, text="取消", style="Secondary.TButton", command=dlg.destroy).pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # Background Runner & Quota
    # ------------------------------------------------------------------
    def _run_in_background(self, task_name: str, fn, silent: bool = False, is_poll: bool = False, on_error=None) -> bool:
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
                self.add_activity(f"{task_name} 失敗：{exc}", level="err")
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
        self.add_activity(f"偵測到 {info}，正在檢查雲端連線授權..." if ok else info, level="ok" if ok else "err")
        if ok:
            def _verify_token() -> None:
                auth_ok, reason = self.sync_client.check_remote_auth()
                if not auth_ok and reason == "token_expired":
                    self.add_activity(
                        "⚠️ Google Drive 授權憑證已過期（invalid_grant）！請在跳出視窗點擊「確定」開啟瀏覽器一鍵重新授權。",
                        level="err",
                    )
                    self.root.after(0, self._prompt_expired_oauth)
                elif auth_ok:
                    self.add_activity(f"Google Drive ({self.config.rclone_remote}:) 連線授權正常！", level="ok")

            threading.Thread(target=_verify_token, daemon=True).start()

    def _prompt_expired_oauth(self) -> None:
        do_now = messagebox.askyesno(
            "Google Drive 授權已過期（每 7 天定期更新）",
            f"偵測到 rclone 遠端「{self.config.rclone_remote}:」的 Google 登入授權已過期，導致無法讀取或上傳雲端批次。\n\n"
            "要現在自動開啟瀏覽器，花 5 秒鐘點選 Google 帳號完成重新授權嗎？",
        )
        if do_now:
            self._on_reconnect_gdrive_oauth()

    def _on_reconnect_gdrive_oauth(self) -> None:
        def task() -> None:
            ok, msg = self.sync_client.reconnect_remote_oauth()
            if ok:
                self.root.after(0, lambda: self._run_poll_once(silent=False))
                self.root.after(0, lambda: messagebox.showinfo("Google Drive 授權成功", "已重新連通 Google Drive，雲端批次清單已自動刷新！"))
            else:
                self.add_activity(msg, level="err")

        self._run_in_background("重新授權 Google Drive", task)

    def _refresh_quota_banner(self) -> None:
        snap = self.tracker.get_today_snapshot()
        text = (
            f"☁ Drive 專案：{self.config.remote_root()}    ｜    "
            f"⬆ 今日上傳：{snap.uploaded_gb:.2f} GB    ｜    "
            f"⬇ 今日下載：{snap.downloaded_gb:.2f} GB / 軟上限 {snap.soft_cap_gb:.0f} GB（單日保護上限 {snap.hard_limit_gb:.0f} GB）"
        )
        color = "#DC2626" if snap.is_download_capped else ("#D97706" if snap.is_download_warning else "#1D4ED8")
        self.quota_var.set(text)
        self.quota_label.configure(fg=color)

    def _persist_toggle_prefs(self) -> None:
        self.config.auto_poll_enabled = bool(self.auto_poll_var.get())
        self.config.auto_download_done_bundle = bool(self.auto_download_var.get())
        self.config.auto_open_colab_after_upload = bool(self.auto_open_colab_var.get())
        self.config.local_final_download_root = self.final_dest_var.get().strip()
        save_config(self.config)

    def _on_toggle_auto_archive_rule(self) -> None:
        rules_path = Path(self.config.rules_config_path)
        rules = load_rules(rules_path)
        rules.auto_archive_on_cloud = bool(self.auto_archive_var.get())
        save_rules(rules, rules_path)
        mode_str = "全自動直通雲端歸檔" if rules.auto_archive_on_cloud else "分析後暫停等待人工審核"
        self.add_activity(f"已切換模式為：{mode_str}", level="info")

    # ------------------------------------------------------------------
    # Tab 1 Handlers (Branch A + Branch B + Cloud Monitor)
    # ------------------------------------------------------------------
    def _refresh_queue_tree(self, statuses: dict[str, str] | None = None) -> None:
        statuses = statuses or {}
        for item in self.queue_tree.get_children():
            self.queue_tree.delete(item)
        for src, bid in self.upload_queue:
            self.queue_tree.insert("", tk.END, iid=bid, values=(bid, str(src), statuses.get(bid, "⏳ 等待上傳")))

    def _on_add_folder_to_queue(self) -> None:
        chosen = filedialog.askdirectory(title="選擇要加入上傳排程的本機照片／影片資料夾")
        if not chosen:
            return
        src_path = Path(chosen)
        bid = generate_batch_id(src_path.name)
        self.upload_queue.append((src_path, bid))
        # Pre-fill safety audit old folder path for convenience later!
        if not self.old_src_audit_var.get().strip():
            self.old_src_audit_var.set(str(src_path))
        self._refresh_queue_tree()
        self.add_activity(f"已加入支線 A 排程：{bid}（{src_path}）", level="info")

    def _on_remove_queue_item(self) -> None:
        sel = set(self.queue_tree.selection())
        if not sel:
            return
        self.upload_queue = [(p, b) for p, b in self.upload_queue if b not in sel]
        self._refresh_queue_tree()

    def _on_upload_queue(self) -> None:
        if not self.upload_queue:
            self._on_add_folder_to_queue()
            if not self.upload_queue:
                return
        self._persist_toggle_prefs()
        queue_copy = list(self.upload_queue)
        rules_path = Path(self.config.rules_config_path)

        def task() -> None:
            statuses: dict[str, str] = {bid: "⏳ 等待中" for _, bid in queue_copy}
            total_q = len(queue_copy)
            uploaded_any = False
            for idx, (src_path, bid) in enumerate(queue_copy, start=1):
                statuses[bid] = f"⏳ 上傳中 ({idx}/{total_q})"
                self.root.after(0, lambda s=dict(statuses): self._refresh_queue_tree(s))
                self.add_activity(f"支線 A（{idx}/{total_q}）掃描並上傳 {bid}...", level="run")

                manifest = scan_source_folder(src_path, batch_id=bid)
                if manifest.total_files == 0:
                    statuses[bid] = "✖ 無支援媒體"
                    self.add_activity(f"資料夾 {src_path} 無支援的照片或影片，已略過。", level="err")
                    continue
                gb = manifest.total_bytes / BYTES_PER_GB
                self.add_activity(
                    f"掃描 {bid}：照片 {manifest.photo_count} 張、影片 {manifest.video_count} 支（{gb:.2f} GB，排除垃圾檔 {manifest.excluded_trash_count} 筆）",
                    level="info",
                )
                self.sync_client.upload_batch(src_path, manifest, rules_config_path=rules_path)
                statuses[bid] = "✓ 上傳完成"
                uploaded_any = True
                self.root.after(0, lambda s=dict(statuses): self._refresh_queue_tree(s))

            if uploaded_any:
                self.upload_queue.clear()
                self.root.after(0, self._refresh_queue_tree)
                self.add_activity(f"支線 A 上傳完成（共 {total_q} 批）！請確認 Colab 執行中以自動完成分類歸檔。", level="ok")
                self.root.after(0, lambda: self._run_poll_once(silent=True))
                if self.auto_open_colab_var.get():
                    self.root.after(0, self._on_open_colab)

        self._run_in_background("支線 A：排隊掃描並上傳", task)

    def _on_check_cloud_takeout(self) -> None:
        def task() -> None:
            self.add_activity("正在檢查雲端硬碟 Takeout/ 與 cloud_inbox/ 匯出包...", level="run")
            found = self.sync_client.list_cloud_takeout_sources()
            if found:
                msg = f"偵測到 {len(found)} 個雲端匯出項目（例：{found[0]}）"
                self.root.after(0, lambda m=msg: self.takeout_info_var.set(m))
                self.add_activity(msg, level="ok")
            else:
                msg = "尚未在 MyDrive/Takeout 或 cloud_inbox/ 發現匯出包（可先至 Google Takeout 選『新增至雲端硬碟』）"
                self.root.after(0, lambda m=msg: self.takeout_info_var.set(m))
                self.add_activity(msg, level="info")

        self._run_in_background("檢查雲端相簿匯出包", task)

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
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "已送出 Google 相簿區間分類任務",
                    f"已建立雲端相簿區間任務：{bid}\n"
                    f"處理區間：{d_start or '不限'} ～ {d_end or '不限'}\n\n"
                    "• 原本的 Google 雲端相簿完全不會被改動！\n"
                    "• 請開啟 Colab（按 Ctrl+F9），完成後本工作台會跳出通知供您載回本機。",
                ),
            )
            if self.auto_open_colab_var.get():
                self.root.after(0, self._on_open_colab)

        self._run_in_background("支線 B：送出雲端相簿區間分類任務", task)

    def _on_open_colab(self) -> None:
        url = self.config.colab_notebook_url.strip()
        if url:
            webbrowser.open(url)
            self.add_activity("已在瀏覽器開啟 Colab Notebook（選 T4/L4 GPU 後按 Ctrl+F9 即可背景跑完）。", level="info")

    def _on_toggle_auto_poll(self) -> None:
        self._persist_toggle_prefs()
        if self.auto_poll_var.get():
            self.add_activity(f"已啟用每 {self.config.auto_poll_interval_sec} 秒自動監控雲端進度。", level="info")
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
        self.add_activity("正在刷新雲端批次狀態...", level="run")
        self._run_poll_once(silent=False)

    def _run_poll_once(self, silent: bool = False) -> None:
        was_first_poll = len(self.cloud_batches) == 0

        def task() -> None:
            batches = self.sync_client.list_batches()
            self.root.after(0, lambda b=batches: self._populate_cloud_batches(b))
            if not silent:
                self.add_activity(f"雲端進度已更新，目前共 {len(batches)} 個批次。", level="ok")

            cache_root = Path(self.config.local_review_cache_root)
            newly_finished: list[str] = []
            for b in batches:
                if was_first_poll and (b.has_done_flag or b.has_archived_flag):
                    self.notified_finished_batches.add(b.batch_id)

                if self.auto_download_var.get() and b.has_done_flag and b.batch_id not in self.auto_downloaded_batches:
                    if (cache_root / b.batch_id / FILE_DONE_FLAG).exists():
                        self.auto_downloaded_batches.add(b.batch_id)
                    else:
                        self.add_activity(f"偵測到 {b.batch_id} 分析完成，自動同步人臉點名與輕量預覽包...", level="run")
                        self.sync_client.download_review_bundle(b.batch_id, cache_root)
                        self.auto_downloaded_batches.add(b.batch_id)

                if (b.has_archived_flag or b.has_done_flag) and b.batch_id not in self.notified_finished_batches:
                    self.notified_finished_batches.add(b.batch_id)
                    newly_finished.append(b.batch_id)

            if newly_finished:
                self.root.after(0, self.root.bell)
                joined_ids = "、".join(newly_finished)
                self.add_activity(
                    f"🎉 完工通知：批次 {joined_ids} 已在雲端分類完成！可點『常見人臉點名簿』確認成員或直接下載回本機！",
                    level="ok",
                )

        self._run_in_background("刷新雲端進度", task, silent=silent, is_poll=silent)

    def _populate_cloud_batches(self, batches: list[CloudBatchOverview]) -> None:
        selected = self.batch_tree.selection()
        self.cloud_batches = {b.batch_id: b for b in batches}
        for item in self.batch_tree.get_children():
            self.batch_tree.delete(item)
        for idx, b in enumerate(batches):
            prog = f"{b.processed_count}/{b.total_count}" if b.total_count else "-"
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
                    b.state,
                    b.current_stage,
                    prog,
                    b.current_item,
                    b.eta_text,
                    "✓" if b.has_ready_flag else "-",
                    "✓" if b.has_done_flag else "-",
                    "✓" if b.has_archived_flag else "-",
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
        pct = (b.processed_count / b.total_count * 100.0) if b.total_count > 0 else (100.0 if b.has_done_flag else 0.0)
        self.progress_bar["value"] = pct
        self.progress_pct_var.set(f"{pct:.0f}%")
        self.progress_detail_var.set(f"{b.batch_id}｜{b.state}｜{b.processed_count}/{b.total_count}｜ETA: {b.eta_text}")

    def _on_enter_step3_review(self) -> None:
        sel = self.batch_tree.selection()
        if not sel:
            messagebox.showwarning("請選擇批次", "請先在列表中點選一個已完成（分析=✓）的批次。")
            return
        batch_id = sel[0]
        cache_root = Path(self.config.local_review_cache_root)
        local_dir = cache_root / batch_id

        if (local_dir / FILE_CATALOG_DB).exists() and (local_dir / FILE_DONE_FLAG).exists():
            self._load_review_directory(local_dir, batch_id)
            return

        self.add_activity(f"正在下載 {batch_id} 輕量預覽與人臉點名包...", level="run")

        def task() -> None:
            downloaded = self.sync_client.download_review_bundle(batch_id, cache_root)
            self.root.after(0, lambda d=downloaded, bid=batch_id: self._load_review_directory(d, bid))

        self._run_in_background("載入預覽包", task)

    def _on_open_local_review_dir(self) -> None:
        chosen = filedialog.askdirectory(title="選擇含 catalog.db 的預覽快取目錄")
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
            self.add_activity(f"已設定本機原圖預覽備援：{chosen}", level="info")
            self._on_media_select()

    # ------------------------------------------------------------------
    # Tab 2 Handlers (Spot-Check & Optional Overrides)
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
        self.archive_prog_bar["value"] = 0
        self.archive_pct_var.set("就緒")
        self._rebuild_partition_tree()
        self.notebook.select(self.tab_review)
        self.add_activity(f"已開啟批次 {batch_id} 抽樣預覽（共 {len(self.review_records)} 筆）。", level="ok")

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
            if cnt == 0 and part_key not in ("event_place", "life_quarter", "vehicle_history", "screenshot_doc", "cull_burst"):
                continue
            icon = PARTITION_ICONS.get(part_key, "📁")
            label = f"{icon} {PARTITION_LABELS_ZH.get(part_key, part_key)} ({cnt})"
            p_iid = f"PART::{part_key}"
            self.partition_tree.insert("", tk.END, iid=p_iid, text=label, open=(cnt > 0))
            self.tree_node_filter[p_iid] = (part_key, "")

            for folder_name, f_cnt in sorted(by_part_folder.get(part_key, {}).items()):
                f_iid = f"FOLDER::{part_key}::{folder_name}"
                self.partition_tree.insert(p_iid, tk.END, iid=f_iid, text=f"📁 {folder_name} ({f_cnt})")
                self.tree_node_filter[f_iid] = (part_key, folder_name)

        keep_cnt = sum(1 for r in self.review_records if r["effective_partition"] in PRIMARY_KEEP_PARTITIONS)
        trash_cnt = sum(1 for r in self.review_records if r["effective_partition"] in TRASH_BIN_PARTITIONS)
        dup_cnt = sum(1 for r in self.review_records if r["effective_partition"] == "exact_duplicate")
        if self.active_review_batch_id:
            self.review_banner_var.set(
                f"🖼 批次：{self.active_review_batch_id}（正式收錄 {keep_cnt} 筆｜99_回收桶 {trash_cnt} 筆｜100%重複不下載 {dup_cnt} 筆）"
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
        for idx, rec in enumerate(records):
            pnames = "、".join(rec.get("person_names") or [])
            tags_info = [
                x
                for x in (
                    pnames,
                    rec.get("effective_vehicle"),
                    rec.get("place_name"),
                    rec.get("subject_tag") or rec.get("scene_tag"),
                    rec.get("family_issue_reason"),
                )
                if x
            ]
            row_tag = ("issue",) if rec.get("effective_partition") == "family_issues" else (("odd",) if idx % 2 else ())
            self.media_tree.insert(
                "",
                tk.END,
                iid=rec["relative_path"],
                tags=row_tag,
                values=(
                    rec["effective_filename"],
                    "🎬 影片" if rec["media_type"] == "video" else "📷 照片",
                    rec["taken_at"][:19] if rec["taken_at"] else "-",
                    f"{rec['cull_score']:.0f}",
                    " / ".join(dict.fromkeys(tags_info))[:44],
                    "✓" if rec["has_override"] else "",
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

        fb_dirs: list[Path] = [self.local_fallback_source_dir] if self.local_fallback_source_dir else []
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

        ref_path = rec.get("best_ref_src") or rec.get("dup_of_path") or ""
        show_dual = bool(ref_path and ref_path != rec["relative_path"] and ref_path in self.review_by_path)

        if show_dual:
            ref_rec = self.review_by_path[ref_path]
            self._photo_ref_top = self._load_thumb_photo(rec, max_w=380, max_h=215)
            self._photo_ref_bottom = self._load_thumb_photo(ref_rec, max_w=380, max_h=215)
            self.sel_img_label.configure(image=self._photo_ref_top or "", text="" if self._photo_ref_top else "（無縮圖）")
            self.best_img_label.configure(image=self._photo_ref_bottom or "", text="" if self._photo_ref_bottom else "（無對照圖）")
            diff = rec["cull_score"] - float(rec.get("best_ref_score") or ref_rec["cull_score"])
            self.best_title_var.set(
                f"⭐ 對照同組最佳保留照：{ref_rec['orig_name']}｜分數：{ref_rec['cull_score']:.1f}（差值 {diff:+.1f}）"
            )
            if not self.compare_frame.winfo_ismapped():
                self.compare_frame.pack(fill=tk.BOTH, expand=True, before=self.right_pane.winfo_children()[-1])
        else:
            if self.compare_frame.winfo_ismapped():
                self.compare_frame.pack_forget()
            self._photo_ref_bottom = None
            self._photo_ref_top = self._load_thumb_photo(rec, max_w=410, max_h=410)
            self.sel_img_label.configure(image=self._photo_ref_top or "", text="" if self._photo_ref_top else "（尚無縮圖）")

        kind_note = "🎬 影片四格預覽" if rec["media_type"] == "video" else "📷 照片"
        self.sel_title_var.set(
            f"{kind_note}｜{rec['orig_name']}（畫質 {rec['cull_score']:.0f}｜來源：{rec['time_source']}）"
        )
        pnames = "、".join(rec.get("person_names") or []) or "-"
        lines = [
            f"📁 歸檔目錄：{rec['effective_folder']}",
            f"🏷 搜尋檔名：{rec['effective_filename']}",
            f"👨‍👩‍👧 辨識成員：{pnames}｜📍 地點：{rec['place_name'] or '-'}",
            f"🏍 二輪愛車：{rec['effective_vehicle'] or '-'} (Tier {rec['vehicle_tier']})｜📝 主題：{rec.get('subject_tag') or '-'}",
        ]
        if rec.get("audio_transcript"):
            lines.append(f"🎤 影片語音：{rec['audio_transcript'][:90]}")
        self.detail_info_var.set("\n".join(lines))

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

        group_recs = [
            r for r in self.review_records if r["effective_partition"] == part_key and r["effective_folder"] == current_folder
        ]
        gps_points = [(r["lat"], r["lon"]) for r in group_recs if r.get("lat") is not None and r.get("lon") is not None]

        dlg = tk.Toplevel(self.root)
        dlg.title("✏ 整群資料夾改名／連動改檔名／學習新地點")
        dlg.geometry("560x265")
        dlg.configure(bg=CLR_CARD)
        dlg.transient(self.root)
        dlg.grab_set()

        frame = ttk.Frame(dlg, style="Card.TFrame", padding=16)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=f"目前資料夾（共 {len(group_recs)} 筆，輸入既有同名可直接合併）：", style="Card.TLabel").pack(anchor=tk.W)
        folder_var = tk.StringVar(value=current_folder)
        folder_entry = ttk.Entry(frame, textvariable=folder_var, width=64)
        folder_entry.pack(fill=tk.X, pady=(6, 10))
        folder_entry.focus_set()

        sync_place_var = tk.BooleanVar(value=True)
        place_tag_var = tk.StringVar(value=_guess_place_from_folder_name(current_folder))

        def on_folder_typed(*_args) -> None:
            guessed = _guess_place_from_folder_name(folder_var.get())
            if guessed:
                place_tag_var.set(guessed)

        folder_var.trace_add("write", on_folder_typed)

        row_sync = ttk.Frame(frame, style="Card.TFrame")
        row_sync.pack(fill=tk.X, pady=(0, 8))
        ttk.Checkbutton(row_sync, text="同步更新這群檔名中的地點標籤為：", variable=sync_place_var).pack(side=tk.LEFT)
        ttk.Entry(row_sync, textvariable=place_tag_var, width=22).pack(side=tk.LEFT, padx=(4, 0))

        learn_gps_var = tk.BooleanVar(value=False)
        gps_text = (
            f"📍 同時記住此群組 GPS（{len(gps_points)} 筆定位）為上述地點（存入 rules_config.json，下次自動辨識！）"
            if gps_points
            else "（此群組無 GPS 座標，無法學習新地點）"
        )
        gps_chk = ttk.Checkbutton(frame, text=gps_text, variable=learn_gps_var)
        if not gps_points:
            gps_chk.configure(state=tk.DISABLED)
        gps_chk.pack(anchor=tk.W, pady=(0, 14))

        result: dict[str, Any] = {"ok": False}

        def on_confirm() -> None:
            result["ok"] = True
            result["new_folder"] = folder_var.get().strip()
            result["sync_place"] = place_tag_var.get().strip() if sync_place_var.get() else ""
            result["learn_gps"] = bool(learn_gps_var.get() and gps_points)
            dlg.destroy()

        btns = ttk.Frame(frame, style="Card.TFrame")
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="確定套用（自動存檔）", style="Primary.TButton", command=on_confirm).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(btns, text="取消", style="Secondary.TButton", command=dlg.destroy).pack(side=tk.RIGHT)
        dlg.bind("<Return>", lambda _e: on_confirm())
        self.root.wait_window(dlg)

        if not result["ok"] or not result["new_folder"]:
            return

        new_folder = result["new_folder"]
        sync_place = result["sync_place"]

        with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
            moved_count = db.rename_effective_folder(
                part_key, current_folder, new_folder, sync_place_in_filenames=sync_place
            )
            db.export_overrides_json(self.active_review_dir / FILE_REVIEW_OVERRIDES)
            self.review_records = db.get_effective_records()

        self.review_by_path = {r["relative_path"]: r for r in self.review_records}
        self._rebuild_partition_tree()
        self.add_activity(f"已將「{current_folder}」（{moved_count} 筆）改名為「{new_folder}」。", level="ok")

        if result["learn_gps"] and sync_place:
            med_lat = round(float(median([p[0] for p in gps_points])), 6)
            med_lon = round(float(median([p[1] for p in gps_points])), 6)
            rules_path = Path(self.config.rules_config_path)
            rules = load_rules(rules_path)
            rules.custom_places = [cp for cp in rules.custom_places if cp.name != sync_place]
            rules.custom_places.append(GeoPlace(name=sync_place, lat=med_lat, lon=med_lon, radius_meters=300.0))
            save_rules(rules, rules_path)
            self.add_activity(f"已學習新地點「{sync_place}」存入 rules_config.json！", level="ok")

    @staticmethod
    def _monthly_folder_for_record(rec: dict[str, Any]) -> str:
        ts = rec.get("taken_at") or ""
        if ts:
            try:
                dt = datetime.fromisoformat(ts)
                return f"02_居家與日常紀錄/{dt.year}/{dt.strftime('%Y-%m')}_日常紀錄"
            except ValueError:
                pass
        return "02_居家與日常紀錄/未定年份_日常紀錄"

    def _choose_target_folder_dialog(
        self, title: str, prompt: str, existing_folders: list[str], default_value: str
    ) -> str | None:
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.geometry("510x170")
        dlg.configure(bg=CLR_CARD)
        dlg.transient(self.root)
        dlg.grab_set()

        result: dict[str, str | None] = {"value": None}
        frame = ttk.Frame(dlg, style="Card.TFrame", padding=14)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=prompt, style="Card.TLabel", wraplength=480).pack(anchor=tk.W, pady=(0, 8))
        var = tk.StringVar(value=default_value)
        combo = ttk.Combobox(frame, textvariable=var, values=existing_folders, width=60)
        combo.pack(fill=tk.X, pady=(0, 12))
        combo.focus_set()

        btns = ttk.Frame(frame, style="Card.TFrame")
        btns.pack(fill=tk.X)

        def on_ok() -> None:
            val = var.get().strip()
            if val:
                result["value"] = val
            dlg.destroy()

        ttk.Button(btns, text="確定", style="Primary.TButton", command=on_ok).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btns, text="取消", style="Secondary.TButton", command=dlg.destroy).pack(side=tk.RIGHT)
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
        auto_month_opt = "（依各照片拍攝年月自動歸入對應日常紀錄）"

        if target_partition == "life_quarter":
            if existing_in_target:
                chosen = self._choose_target_folder_dialog(
                    title="選擇目標資料夾（居家與日常紀錄）",
                    prompt="請選擇既有日常子資料夾、自動依年月分派，或輸入新資料夾：",
                    existing_folders=existing_in_target + [auto_month_opt],
                    default_value=existing_in_target[0],
                )
                if not chosen:
                    return
                for rel in selected:
                    folder_map[rel] = (
                        self._monthly_folder_for_record(self.review_by_path.get(rel, {}))
                        if chosen == auto_month_opt
                        else chosen
                    )
            else:
                for rel in selected:
                    folder_map[rel] = self._monthly_folder_for_record(self.review_by_path.get(rel, {}))
        elif target_partition in ("event_place", "vehicle_history", "screenshot_doc", "family_issues"):
            first_rec = self.review_by_path.get(selected[0], {})
            ts = first_rec.get("taken_at") or ""
            yr = ts[:4] if len(ts) >= 4 else "未定年份"
            ym = ts[:7] if len(ts) >= 7 else "未定日期"
            ymd = ts[:10] if len(ts) >= 10 else "未定日期"
            if existing_in_target:
                default_f = existing_in_target[0]
            elif target_partition == "vehicle_history":
                default_f = f"03_歷代愛車紀錄/{yr}_自訂二輪車款"
            elif target_partition == "screenshot_doc":
                default_f = "04_資訊截圖與單據/05_其他資訊截圖"
            elif target_partition == "family_issues":
                default_f = f"05_家庭特別紀錄/{ym}_人工標記"
            else:
                default_f = f"01_重要活動與旅遊/{yr}/{ymd}_自訂活動"

            chosen = self._choose_target_folder_dialog(
                title=f"選擇目標資料夾（{PARTITION_LABELS_ZH.get(target_partition, target_partition)}）",
                prompt="請選擇既有子資料夾或直接輸入新名稱：",
                existing_folders=existing_in_target,
                default_value=default_f,
            )
            if not chosen:
                return
            for rel in selected:
                folder_map[rel] = chosen
        else:
            for rel in selected:
                folder_map[rel] = "99_待清理回收桶/06_人工待刪隔離"

        with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
            db.bulk_set_partition(selected, target_partition, folder_map=folder_map)
            db.export_overrides_json(self.active_review_dir / FILE_REVIEW_OVERRIDES)
            self.review_records = db.get_effective_records()

        self.review_by_path = {r["relative_path"]: r for r in self.review_records}
        self._rebuild_partition_tree()
        self.add_activity(
            f"已將 {len(selected)} 筆移至「{PARTITION_LABELS_ZH.get(target_partition, target_partition)}」。",
            level="ok",
        )

    def _on_sync_overrides_to_cloud(self) -> None:
        if not self.active_review_dir or not self.active_review_batch_id:
            messagebox.showwarning("未載入批次", "請先載入一個批次。")
            return
        overrides_path = self.active_review_dir / FILE_REVIEW_OVERRIDES
        with CatalogDB(self.active_review_dir / FILE_CATALOG_DB) as db:
            db.export_overrides_json(overrides_path)
        bid = self.active_review_batch_id

        def task() -> None:
            self.add_activity(f"正在暫存批次 {bid} 的微調設定至雲端...", level="run")
            self.root.after(0, lambda: (self.archive_prog_bar.configure(value=40), self.archive_pct_var.set("同步中...")))
            self.sync_client.upload_review_overrides(bid, overrides_path)
            self.root.after(0, lambda: (self.archive_prog_bar.configure(value=100), self.archive_pct_var.set("✓ 已暫存")))

        self._run_in_background("暫存微調至雲端", task)

    def _on_archive_batch_on_cloud(self) -> None:
        if not self.active_review_dir or not self.active_review_batch_id:
            messagebox.showwarning("未載入批次", "請先載入一個批次。")
            return

        bid = self.active_review_batch_id
        review_dir = self.active_review_dir

        def on_prog(done: int, total: int, fname: str) -> None:
            pct = (done / total * 100.0) if total else 100.0
            self.root.after(
                0,
                lambda p=pct, d=done, t=total: (
                    self.archive_prog_bar.configure(value=p),
                    self.archive_pct_var.set(f"{d}/{t} ({p:.0f}%)"),
                ),
            )

        def task() -> None:
            self.add_activity(f"開始同步更新雲端歸檔 {bid}...", level="run")
            res = self.sync_client.archive_batch_on_cloud(bid, review_dir, progress_cb=on_prog, max_workers=6)
            self.root.after(0, lambda: (self.archive_prog_bar.configure(value=100), self.archive_pct_var.set("✓ 歸檔完成")))
            self.add_activity(
                f"批次 {bid} 雲端歸檔更新完成：歸檔 {res['copied']} 筆、略過重複 {res['excluded']} 筆。",
                level="ok",
            )
            self.root.after(0, lambda: self.notebook.select(self.tab_download))

        self._run_in_background("更新雲端歸檔", task)

    # ------------------------------------------------------------------
    # Tab 3 Handlers (Download + NTFS Hardlinks + Pre-Delete Safety Audit + Cloud Cleanup)
    # ------------------------------------------------------------------
    def _on_browse_final_dest(self) -> None:
        chosen = filedialog.askdirectory(title="選擇本機清爽總相簿庫存放資料夾")
        if chosen:
            self.final_dest_var.set(chosen)
            self._persist_toggle_prefs()

    def _on_browse_old_source_audit(self) -> None:
        chosen = filedialog.askdirectory(title="選擇準備刪除的本機舊相片備份資料夾")
        if chosen:
            self.old_src_audit_var.set(chosen)

    def _on_refresh_final_library(self) -> None:
        self.add_activity("正在查詢雲端 final_library/ 總檔案數與容量...", level="run")

        def task() -> None:
            count, total_bytes, folders = self.sync_client.get_final_library_stats()
            gb = total_bytes / BYTES_PER_GB

            def update_ui() -> None:
                self.final_stats_var.set(f"雲端分類完成相簿庫共 {count} 個檔案（{gb:.2f} GB，100% 重複檔已剔除）")
                self.final_folders_list.delete(0, tk.END)
                for fd in folders:
                    self.final_folders_list.insert(tk.END, f"  📁 {fd}")

            self.root.after(0, update_ui)
            self.add_activity(f"雲端分類相簿庫查詢完成：共 {count} 筆（{gb:.2f} GB）。", level="ok")

        self._run_in_background("查詢雲端相簿庫", task)

    def _on_download_archive_logs(self) -> None:
        dest = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)
        self._persist_toggle_prefs()

        def task() -> None:
            out = self.sync_client.download_archive_logs_only(dest)
            self.root.after(0, lambda: messagebox.showinfo("下載完成", f"歸檔總表 CSV 已下載至：\n{out}"))

        self._run_in_background("下載歸檔總表", task)

    def _on_download_final_library(self) -> None:
        dest = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)
        self._persist_toggle_prefs()

        snap = self.tracker.get_today_snapshot()
        if snap.is_download_capped:
            messagebox.showwarning(
                "已達今日下載軟上限",
                f"今日已下載 {snap.downloaded_gb:.1f} GB（軟上限 {snap.soft_cap_gb:.0f} GB）。\n明日再按即可自動斷點續傳。",
            )
            return

        def task() -> None:
            out = self.sync_client.download_final_library(dest, enforce_daily_cap=True)
            rules = load_rules(Path(self.config.rules_config_path))
            hl_stats = rebuild_people_highlight_hardlinks(out, rules=rules)
            total_hl = hl_stats.pop("_total_links", 0)
            member_summary = "、".join(f"{k}({v}張)" for k, v in hl_stats.items()) or "尚未指定成員名冊"
            self.add_activity(
                f"下載與硬連結建置完成！00_人物成長集錦共連結 {total_hl} 筆（{member_summary}，0 額外空間）。",
                level="ok",
            )
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "下載與人物集錦建置完成！",
                    f"分類相簿庫已下載至：\n{out}\n\n"
                    f"🔗 00_人物成長集錦（NTFS 硬連結，0 額外空間）：\n"
                    f"共建立 {total_hl} 筆連結（{member_summary}）\n\n"
                    "👉 若準備刪除本機舊資料夾，請使用下方「步驟 4B 安全對帳檢查」確認綠燈後即可安心刪除！",
                ),
            )

        self._run_in_background("下載分類相簿庫並建立硬連結", task)

    def _on_rebuild_local_hardlinks_only(self) -> None:
        dest = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)

        def task() -> None:
            rules = load_rules(Path(self.config.rules_config_path))
            hl_stats = rebuild_people_highlight_hardlinks(dest, rules=rules)
            total_hl = hl_stats.pop("_total_links", 0)
            member_summary = "、".join(f"{k}({v}筆)" for k, v in hl_stats.items()) or "無"
            self.add_activity(f"已重建 00_人物成長集錦 硬連結：共 {total_hl} 筆（{member_summary}）。", level="ok")
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "人物集錦硬連結已更新",
                    f"目標相簿庫：{dest}\n共建立 {total_hl} 筆硬連結（{member_summary}），硬碟額外佔用 0 MB！",
                ),
            )

        self._run_in_background("重建人物集錦硬連結", task)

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
            self.add_activity(f"正在逐檔核對 SHA-256：{old_dir} vs {new_lib} ...", level="run")
            rep = audit_old_source_safe_to_delete(old_dir, new_lib)
            saved_mb = rep.reclaimed_duplicate_bytes / (1024 * 1024)
            if rep.is_safe_to_delete:
                msg = (
                    f"🟢 100% 安全對帳通過！舊資料夾共 {rep.total_source_files} 個媒體檔"
                    f"（含 {rep.duplicate_files_in_source} 個重複副本，約 {saved_mb:.1f} MB），"
                    f"全部 {rep.verified_hashes_in_library} 個獨特內容皆已完好存在於新總相簿庫，舊資料夾可安心刪除！"
                )
                self.root.after(0, lambda m=msg: (self.audit_result_var.set(m), self.audit_result_lbl.configure(fg="#059669")))
                self.add_activity(msg, level="ok")
            else:
                sample_miss = "、".join(rep.missing_relative_paths[:3])
                msg = (
                    f"🔴 尚未完全落地（請勿刪除舊檔！）：尚有 {len(rep.missing_relative_paths)} 個檔案未在新相簿庫找到"
                    f"（例：{sample_miss}）。請確認該批次已歸檔並完成下載。"
                )
                self.root.after(0, lambda m=msg: (self.audit_result_var.set(m), self.audit_result_lbl.configure(fg="#DC2626")))
                self.add_activity(msg, level="err")

        self._run_in_background("刪舊檔前 SHA-256 對帳檢查", task)

    def _on_cleanup_selected_cloud_batch(self) -> None:
        sel = self.batch_tree.selection()
        if not sel:
            messagebox.showinfo("請選擇批次", "請先在分頁 ① 批次列表點選一個已下載並驗證完成的批次。")
            return
        bid = sel[0]
        ok = messagebox.askyesno(
            "釋放雲端批次暫存空間",
            f"確定要清除雲端 incoming/{bid} 的原始上傳／解壓暫存檔嗎？\n\n"
            "• 建議先確認該批次已下載回本機總相簿庫。\n"
            "• 全域去重指紋庫 (global_seen.db) 與人物點名簿會完整保留！",
        )
        if not ok:
            return
        self._run_in_background(
            f"清除雲端暫存 {bid}",
            lambda: self.sync_client.cleanup_cloud_batch_staging(bid),
        )


def main() -> None:
    root = tk.Tk()
    PhotoOrganizerWorkbench(root)
    root.mainloop()


if __name__ == "__main__":
    main()
