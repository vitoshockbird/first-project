"""Modern Guided 4-Step Windows Tkinter Workbench for Family Album & MP4 Smart Organizer (v2.2).

Visual & UX craft (pure stdlib tkinter/ttk 'clam' theme, zero heavy GUI deps):
- Cohesive modern palette: cool slate canvas (#F1F5F9), white cards (#FFFFFF), royal blue primary
  (#2563EB), Colab orange (#EA580C), emerald archive (#059669), and dark-slate Activity Timeline (#0F172A).
- Live 4-step pill stepper at the top that highlights the currently active step as you move across tabs.
- Sleek colored progress bars with percentage badges, zebra-striped tables with semantic status tinting,
  icon-labeled color-coded partition buttons, and MP4 audio transcript display in the preview panel.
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
from shared.rules_config import GeoPlace, load_rules, save_rules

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
CLR_TIMELINE_BG = "#0F172A"

PARTITION_ICONS = {
    "life_quarter": "🏡",
    "event_place": "📍",
    "vehicle_history": "🏍",
    "family_issues": "⚠️",
    "cull_burst": "🎞",
    "cull_bad_quality": "🌫",
    "exact_duplicate": "📑",
    "manual_trash": "🗑",
}


def _guess_place_from_folder_name(folder_name: str) -> str:
    leaf = folder_name.strip().rstrip("/").split("/")[-1]
    cleaned = re.sub(r"^(?:19|20)\d{2}(?:[-_]\d{2}(?:[-_]\d{2})?(?:_\d{2}-\d{2})?|[-_]Q[1-4])[-_]?", "", leaf)
    parts = [p for p in cleaned.split("_") if p and p not in ("生活紀錄", "親子出遊", "家庭紀錄")]
    return parts[0] if parts else cleaned


class PhotoOrganizerWorkbench:
    """Modern guided 4-step Tkinter workbench with polished palette, icons, and live stepper."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("📷 家庭相簿與 MP4 智能整理工作台 v2.2")
        self.root.geometry("1300x880")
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

        # Clean white card LabelFrame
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

        # Notebook tabs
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

        # Primary, Success, Colab, Secondary buttons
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
        _btn("Secondary.TButton", "#FFFFFF", CLR_TEXT, "#E2E8F0", border=CLR_BORDER, font=base_font, pad=(10, 5))

        # Color-coded partition quick action buttons
        _btn("PartLife.TButton", "#EFF6FF", "#1D4ED8", "#DBEAFE", border="#93C5FD", pad=(8, 5))
        _btn("PartEvent.TButton", "#F0FDFA", "#0F766E", "#CCFBF1", border="#5EEAD4", pad=(8, 5))
        _btn("PartBike.TButton", "#EEF2FF", "#4338CA", "#E0E7FF", border="#A5B4FC", pad=(8, 5))
        _btn("PartIssue.TButton", "#FFFBEB", "#B45309", "#FEF3C7", border="#FCD34D", pad=(8, 5))
        _btn("PartBurst.TButton", "#F8FAFC", "#475569", "#E2E8F0", border="#CBD5E1", pad=(8, 5))
        _btn("PartTrash.TButton", "#FEF2F2", "#B91C1C", "#FEE2E2", border="#FCA5A5", pad=(8, 5))

        # Modern flat progress bars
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

        # Clean modern Treeview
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
        # Elevated Top Header Bar (Stepper Pills + Quota + Settings)
        top_card = tk.Frame(self.root, bg=CLR_CARD, highlightbackground=CLR_BORDER, highlightthickness=1)
        top_card.pack(fill=tk.X, padx=12, pady=(10, 6))

        top_row = tk.Frame(top_card, bg=CLR_CARD)
        top_row.pack(fill=tk.X, padx=12, pady=(8, 4))

        stepper = tk.Frame(top_row, bg=CLR_CARD)
        stepper.pack(side=tk.LEFT)

        step_names = [
            " ① 上傳照片 ",
            " ② Colab 分析 ",
            " ③ 審核與歸檔 ",
            " ④ 完工下載 ",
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

        self.notebook.add(self.tab_upload, text="  📤 ① 上傳與雲端分析  ")
        self.notebook.add(self.tab_review, text="  🖼 ② 審核微調與雲端歸檔  ")
        self.notebook.add(self.tab_download, text="  ⬇ ③ 完工分批下載回本機  ")

        self._build_tab_upload()
        self._build_tab_review()
        self._build_tab_download()
        self._highlight_step_pill(0)

        # Sleek Dark-Slate Global 4-Line Activity Timeline (always visible across all tabs!)
        tl_card = tk.Frame(self.root, bg=CLR_TIMELINE_BG, highlightbackground="#334155", highlightthickness=1)
        tl_card.pack(fill=tk.X, padx=12, pady=(0, 10))

        tl_head = tk.Frame(tl_card, bg="#1E293B")
        tl_head.pack(fill=tk.X)
        tk.Label(
            tl_head,
            text="  📋 即時動態紀錄（目前執行進度與前序步驟｜滑鼠滾輪可查完整歷程）",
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
        # Tab 0 highlights steps 1 & 2, Tab 1 highlights step 3, Tab 2 highlights step 4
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
    # Tab 1: Step 1 (Upload Queue) + Step 2 (Colab & Live Monitor)
    # ------------------------------------------------------------------
    def _build_tab_upload(self) -> None:
        step1 = ttk.LabelFrame(
            self.tab_upload,
            text="📤 步驟 1：加入照片／MP4 資料夾並上傳至雲端（自動排除 Android .trashed*）",
            style="Card.TLabelframe",
            padding=10,
        )
        step1.pack(fill=tk.X, pady=(0, 10))

        self.auto_open_colab_var = tk.BooleanVar(value=self.config.auto_open_colab_after_upload)

        q_top = ttk.Frame(step1, style="Card.TFrame")
        q_top.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(q_top, text="➕ 加入資料夾...", style="Secondary.TButton", command=self._on_add_folder_to_queue).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(q_top, text="✖ 移除選取", style="Secondary.TButton", command=self._on_remove_queue_item).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(q_top, text="清空", style="Secondary.TButton", command=self._on_clear_queue).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Button(
            q_top,
            text="▶ 步驟 1：掃描並上傳全部至雲端",
            style="Primary.TButton",
            command=self._on_upload_queue,
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Checkbutton(
            q_top,
            text="全部上傳完自動開啟 Colab",
            variable=self.auto_open_colab_var,
            command=self._persist_toggle_prefs,
        ).pack(side=tk.LEFT)

        qcols = ("batch_id", "folder_path", "status")
        self.queue_tree = ttk.Treeview(step1, columns=qcols, show="headings", height=3)
        self.queue_tree.heading("batch_id", text="批次 ID")
        self.queue_tree.heading("folder_path", text="本機來源資料夾")
        self.queue_tree.heading("status", text="排程狀態")
        self.queue_tree.column("batch_id", width=230)
        self.queue_tree.column("folder_path", width=650)
        self.queue_tree.column("status", width=180)
        self.queue_tree.pack(fill=tk.X)

        # Step 2
        step2 = ttk.LabelFrame(
            self.tab_upload,
            text="☁ 步驟 2：啟動 Colab GPU 分析（含 MP4 語音衝突偵測、Photon 地標反查與 3 圖共識）",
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
            text="🟠 步驟 2：開啟 Colab Notebook（選 T4/L4 按 Ctrl+F9）",
            style="Colab.TButton",
            command=self._on_open_colab,
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(top2, text="🔄 立即刷新", style="Secondary.TButton", command=self._on_refresh_batches).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        ttk.Checkbutton(
            top2,
            text=f"每 {self.config.auto_poll_interval_sec} 秒自動監控",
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
        self.batch_tree = ttk.Treeview(step2, columns=cols, show="headings", height=9)
        col_specs = {
            "batch_id": ("批次 ID", 195),
            "state": ("狀態", 100),
            "stage": ("目前階段", 150),
            "progress": ("進度", 78),
            "current_item": ("目前處理項目", 210),
            "eta": ("預估剩餘", 85),
            "ready": ("上傳", 52),
            "done": ("分析", 52),
            "archived": ("歸檔", 52),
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
        self.progress_detail_var = tk.StringVar(value="雙擊或點選已分析完成（分析=✓）的批次進入步驟 3")
        ttk.Label(prog_row, textvariable=self.progress_detail_var, style="Muted.TLabel").pack(side=tk.LEFT, padx=(6, 12))
        ttk.Button(
            prog_row,
            text="👀 進入步驟 3：審核所選批次 ➜",
            style="Success.TButton",
            command=self._on_enter_step3_review,
        ).pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # Tab 2: Step 3 (Review, Smart Rename+Geolearn, Single/Dual Preview & Archive)
    # ------------------------------------------------------------------
    def _build_tab_review(self) -> None:
        header_card = ttk.Frame(self.tab_review, style="Card.TFrame", padding=(10, 8))
        header_card.pack(fill=tk.X, pady=(0, 6))

        self.review_banner_var = tk.StringVar(value="尚未載入審核批次：請先在「① 上傳與雲端分析」選擇已分析批次並按「進入步驟 3」。")
        ttk.Label(header_card, textvariable=self.review_banner_var, style="Banner.TLabel").pack(side=tk.LEFT)

        btns_right = ttk.Frame(header_card, style="Card.TFrame")
        btns_right.pack(side=tk.RIGHT)
        ttk.Button(btns_right, text="☁ 僅暫存雲端", style="Secondary.TButton", command=self._on_sync_overrides_to_cloud).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(
            btns_right,
            text="✅ 步驟 3 完成：確認並執行雲端歸檔（6 執行緒）",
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

        # Left pane
        left_pane = ttk.LabelFrame(paned, text="📂 分區與資料夾", style="Card.TLabelframe", padding=6)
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

        # Middle pane
        mid_pane = ttk.LabelFrame(paned, text="🖼 媒體清單（Ctrl / Shift 多選｜修改自動存檔）", style="Card.TLabelframe", padding=6)
        mcols = ("filename", "type", "taken_at", "score", "tag", "override")
        self.media_tree = ttk.Treeview(mid_pane, columns=mcols, show="headings", selectmode="extended")
        m_specs = {
            "filename": ("方案 A 搜尋檔名", 250),
            "type": ("類型", 46),
            "taken_at": ("拍攝時間", 132),
            "score": ("畫質", 46),
            "tag": ("記憶點 / 地點 / 車款 / 語音", 150),
            "override": ("調整", 48),
        }
        for c, (label, w) in m_specs.items():
            self.media_tree.heading(c, text=label)
            self.media_tree.column(c, width=w, anchor=tk.W)
        self.media_tree.tag_configure("odd", background="#F8FAFC")
        self.media_tree.tag_configure("issue", background="#FFFBEB", foreground="#92400E")
        self.media_tree.pack(fill=tk.BOTH, expand=True)
        self.media_tree.bind("<<TreeviewSelect>>", self._on_media_select)

        action_box = ttk.LabelFrame(mid_pane, text="⚡ 多選一鍵調整分區（目的地有子資料夾時自動彈出選單）", style="Card.TLabelframe", padding=6)
        action_box.pack(fill=tk.X, pady=(6, 0))
        quick_buttons = [
            ("life_quarter", "🏡 季度生活", "PartLife.TButton"),
            ("event_place", "📍 景點事件", "PartEvent.TButton"),
            ("vehicle_history", "🏍 歷代愛車", "PartBike.TButton"),
            ("family_issues", "⚠️ 家庭問題", "PartIssue.TButton"),
            ("cull_burst", "🎞 連拍淘汰", "PartBurst.TButton"),
            ("manual_trash", "🗑 待刪隔離", "PartTrash.TButton"),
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

        # Right pane: Smart Single / Dual Preview + Audio Transcript
        self.right_pane = ttk.LabelFrame(paned, text="🔍 智慧預覽（單張大圖／連拍雙圖對比）", style="Card.TLabelframe", padding=8)

        self.sel_title_var = tk.StringVar(value="點選左側照片或 MP4 檢視預覽")
        ttk.Label(self.right_pane, textvariable=self.sel_title_var, style="Banner.TLabel", wraplength=390).pack(anchor=tk.W)
        self.sel_img_label = tk.Label(
            self.right_pane, text="（尚無預覽）", bg="#F8FAFC", fg="#64748B", relief=tk.FLAT, highlightbackground=CLR_BORDER, highlightthickness=1
        )
        self.sel_img_label.pack(fill=tk.BOTH, expand=True, pady=(4, 6))

        self.compare_frame = ttk.Frame(self.right_pane, style="Card.TFrame")
        self.best_title_var = tk.StringVar(value="")
        ttk.Label(self.compare_frame, textvariable=self.best_title_var, style="Card.TLabel", foreground="#B45309", wraplength=390).pack(
            anchor=tk.W
        )
        self.best_img_label = tk.Label(
            self.compare_frame, text="", bg="#F8FAFC", fg="#64748B", relief=tk.FLAT, highlightbackground=CLR_BORDER, highlightthickness=1
        )
        self.best_img_label.pack(fill=tk.BOTH, expand=True, pady=(3, 6))

        self.detail_info_var = tk.StringVar(value="")
        ttk.Label(self.right_pane, textvariable=self.detail_info_var, style="Muted.TLabel", wraplength=390, justify=tk.LEFT).pack(
            anchor=tk.W
        )
        paned.add(self.right_pane, weight=3)

    # ------------------------------------------------------------------
    # Tab 3: Step 4 (Final Library Resumable Batch Download)
    # ------------------------------------------------------------------
    def _build_tab_download(self) -> None:
        info_frame = ttk.LabelFrame(
            self.tab_download,
            text="⬇ 步驟 4：專案完工後，分批將雲端最終相簿庫（final_library/）下載回本機",
            style="Card.TLabelframe",
            padding=14,
        )
        info_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(
            info_frame,
            text="所有已歸檔的保留照片與 MP4 皆按「方案 A 完整回憶搜尋命名」整理在 Google Drive 的 final_library/。\n"
            "等全部批次整理完工後，再從這裡分批慢慢下載回本機硬碟（內建斷點續傳與單日 750 GB 流量保護）。",
            style="Muted.TLabel",
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 12))

        self.final_stats_var = tk.StringVar(value="請點「查詢雲端最終相簿庫」檢視目前已歸檔的總檔案數與容量。")
        stat_row = ttk.Frame(info_frame, style="Card.TFrame")
        stat_row.pack(fill=tk.X, pady=(0, 10))
        ttk.Button(stat_row, text="🔄 查詢雲端最終相簿庫", style="Secondary.TButton", command=self._on_refresh_final_library).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        ttk.Label(stat_row, textvariable=self.final_stats_var, style="Banner.TLabel").pack(side=tk.LEFT)

        dest_row = ttk.Frame(info_frame, style="Card.TFrame")
        dest_row.pack(fill=tk.X, pady=(0, 14))
        self.final_dest_var = tk.StringVar(value=self.config.local_final_download_root)
        ttk.Label(dest_row, text="本機最終存放資料夾：", style="Card.TLabel", width=18).pack(side=tk.LEFT)
        ttk.Entry(dest_row, textvariable=self.final_dest_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(dest_row, text="選擇資料夾...", style="Secondary.TButton", command=self._on_browse_final_dest).pack(side=tk.LEFT)

        btn_row = ttk.Frame(info_frame, style="Card.TFrame")
        btn_row.pack(fill=tk.X)
        ttk.Button(
            btn_row,
            text="⬇ 步驟 4：分批下載 final_library/ 回本機（斷點續傳）",
            style="Success.TButton",
            command=self._on_download_final_library,
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(
            btn_row,
            text="📄 僅下載歸檔搜尋總表 (archive_log.csv)",
            style="Secondary.TButton",
            command=self._on_download_archive_logs,
        ).pack(side=tk.LEFT)

        folders_frame = ttk.LabelFrame(self.tab_download, text="📁 雲端 final_library/ 目前頂層資料夾清單", style="Card.TLabelframe", padding=10)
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
    # Global Dark-Slate Activity Timeline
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
        elif any(k in message for k in ("完成", "已下載", "已同步")):
            self.add_activity(message, level="ok")
        else:
            self.add_activity(message, level="info")

    # ------------------------------------------------------------------
    # Settings Dialog
    # ------------------------------------------------------------------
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
            ("本機審核快取目錄：", cache_v),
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
            text="📂 開啟本機既有審核快取目錄...",
            style="Secondary.TButton",
            command=lambda: (dlg.destroy(), self._on_open_local_review_dir()),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            util_row,
            text="🖼 指定本機原圖預覽備援...",
            style="Secondary.TButton",
            command=lambda: (dlg.destroy(), self._on_choose_fallback_source()),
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
        self.add_activity(f"偵測到 {info}，工作台就緒。" if ok else info, level="ok" if ok else "err")

    def _refresh_quota_banner(self) -> None:
        snap = self.tracker.get_today_snapshot()
        text = (
            f"☁ Drive 專案：{self.config.remote_root()}    ｜    "
            f"⬆ 今日上傳：{snap.uploaded_gb:.2f} GB    ｜    "
            f"⬇ 今日下載：{snap.downloaded_gb:.2f} GB / 軟上限 {snap.soft_cap_gb:.0f} GB（單日上限約 {snap.hard_limit_gb:.0f} GB）"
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

    # ------------------------------------------------------------------
    # Tab 1 Handlers
    # ------------------------------------------------------------------
    def _refresh_queue_tree(self, statuses: dict[str, str] | None = None) -> None:
        statuses = statuses or {}
        for item in self.queue_tree.get_children():
            self.queue_tree.delete(item)
        for src, bid in self.upload_queue:
            self.queue_tree.insert("", tk.END, iid=bid, values=(bid, str(src), statuses.get(bid, "⏳ 等待上傳")))

    def _on_add_folder_to_queue(self) -> None:
        chosen = filedialog.askdirectory(title="選擇要加入上傳排程的本機照片／MP4 資料夾")
        if not chosen:
            return
        src_path = Path(chosen)
        bid = generate_batch_id(src_path.name)
        self.upload_queue.append((src_path, bid))
        self._refresh_queue_tree()
        self.add_activity(f"已加入上傳排程：{bid}（{src_path}）", level="info")

    def _on_remove_queue_item(self) -> None:
        sel = set(self.queue_tree.selection())
        if not sel:
            return
        self.upload_queue = [(p, b) for p, b in self.upload_queue if b not in sel]
        self._refresh_queue_tree()

    def _on_clear_queue(self) -> None:
        self.upload_queue.clear()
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
                self.add_activity(f"步驟 1（{idx}/{total_q}）掃描並上傳 {bid}...", level="run")

                manifest = scan_source_folder(src_path, batch_id=bid)
                if manifest.total_files == 0:
                    statuses[bid] = "✖ 無支援媒體"
                    self.add_activity(f"資料夾 {src_path} 無支援的照片或 MP4，已略過。", level="err")
                    continue
                gb = manifest.total_bytes / BYTES_PER_GB
                self.add_activity(
                    f"掃描 {bid}：照片 {manifest.photo_count} 張、MP4 {manifest.video_count} 支（{gb:.2f} GB，排除垃圾檔 {manifest.excluded_trash_count} 筆）",
                    level="info",
                )
                self.sync_client.upload_batch(src_path, manifest, rules_config_path=rules_path)
                statuses[bid] = "✓ 上傳完成"
                uploaded_any = True
                self.root.after(0, lambda s=dict(statuses): self._refresh_queue_tree(s))

            if uploaded_any:
                self.upload_queue.clear()
                self.root.after(0, self._refresh_queue_tree)
                self.add_activity(f"步驟 1 全部完成（共 {total_q} 批）！下一步請在 Colab 按 Ctrl+F9 執行分析。", level="ok")
                self.root.after(0, lambda: self._run_poll_once(silent=True))
                if self.auto_open_colab_var.get():
                    self.root.after(0, self._on_open_colab)

        self._run_in_background("步驟 1：排隊掃描並上傳", task)

    def _on_open_colab(self) -> None:
        url = self.config.colab_notebook_url.strip()
        if url:
            webbrowser.open(url)
            self.add_activity("已在瀏覽器開啟 Colab Notebook（請選 T4/L4 GPU 後按 Ctrl+F9）。", level="info")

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
        def task() -> None:
            batches = self.sync_client.list_batches()
            self.root.after(0, lambda b=batches: self._populate_cloud_batches(b))
            if not silent:
                self.add_activity(f"雲端進度已更新，目前共 {len(batches)} 個批次。", level="ok")

            if self.auto_download_var.get():
                cache_root = Path(self.config.local_review_cache_root)
                for b in batches:
                    if not b.has_done_flag or b.batch_id in self.auto_downloaded_batches:
                        continue
                    if (cache_root / b.batch_id / FILE_DONE_FLAG).exists():
                        self.auto_downloaded_batches.add(b.batch_id)
                        continue
                    self.add_activity(f"偵測到 {b.batch_id} 分析完成，自動背景下載輕量縮圖審核包...", level="run")
                    self.sync_client.download_review_bundle(b.batch_id, cache_root)
                    self.auto_downloaded_batches.add(b.batch_id)
                    self.add_activity(f"批次 {b.batch_id} 縮圖審核包已備妥，可直接按「進入步驟 3」審核！", level="ok")
                    self.root.after(0, self.root.bell)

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
        pct = (b.processed_count / b.total_count * 100.0) if b.total_count > 0 else 0.0
        self.progress_bar["value"] = pct
        self.progress_pct_var.set(f"{pct:.0f}%")
        self.progress_detail_var.set(f"{b.batch_id}｜{b.state}｜{b.processed_count}/{b.total_count}｜ETA: {b.eta_text}")

    def _on_enter_step3_review(self) -> None:
        sel = self.batch_tree.selection()
        if not sel:
            messagebox.showwarning("請選擇批次", "請先在列表中點選一個已分析完成（分析=✓）的批次。")
            return
        batch_id = sel[0]
        cache_root = Path(self.config.local_review_cache_root)
        local_dir = cache_root / batch_id

        if (local_dir / FILE_CATALOG_DB).exists() and (local_dir / FILE_DONE_FLAG).exists():
            self._load_review_directory(local_dir, batch_id)
            return

        self.add_activity(f"正在下載 {batch_id} 輕量審核預覽包...", level="run")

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
            self.add_activity(f"已設定本機原圖預覽備援：{chosen}", level="info")
            self._on_media_select()

    # ------------------------------------------------------------------
    # Tab 2 Handlers (Step 3)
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
        self.add_activity(f"已開啟批次 {batch_id} 審核工作台（共 {len(self.review_records)} 筆；修改自動存檔）。", level="ok")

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
            icon = PARTITION_ICONS.get(part_key, "📁")
            label = f"{icon} {PARTITION_LABELS_ZH.get(part_key, part_key)} ({cnt})"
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
                f"🖼 步驟 3 審核：{self.active_review_batch_id}（共 {len(self.review_records)} 筆｜保留歸檔 {keep_cnt} 筆）"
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
            tags_info = [
                x
                for x in (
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
                    "🎬 MP4" if rec["media_type"] == "video" else "📷 照片",
                    rec["taken_at"][:19] if rec["taken_at"] else "-",
                    f"{rec['cull_score']:.0f}",
                    " / ".join(dict.fromkeys(tags_info))[:40],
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
                f"⭐ 對照同組最佳照：{ref_rec['orig_name']}｜分數：{ref_rec['cull_score']:.1f}（差值 {diff:+.1f}）"
            )
            if not self.compare_frame.winfo_ismapped():
                self.compare_frame.pack(fill=tk.BOTH, expand=True, before=self.right_pane.winfo_children()[-1])
        else:
            if self.compare_frame.winfo_ismapped():
                self.compare_frame.pack_forget()
            self._photo_ref_bottom = None
            self._photo_ref_top = self._load_thumb_photo(rec, max_w=410, max_h=410)
            self.sel_img_label.configure(image=self._photo_ref_top or "", text="" if self._photo_ref_top else "（尚無縮圖）")

        kind_note = "🎬 MP4 四格預覽" if rec["media_type"] == "video" else "📷 照片"
        self.sel_title_var.set(
            f"{kind_note}｜{rec['orig_name']}（畫質 {rec['cull_score']:.0f}｜{rec['time_source']}）"
        )
        lines = [
            f"📁 資料夾：{rec['effective_folder']}",
            f"🏷 方案 A 檔名：{rec['effective_filename']}",
            f"📍 地點：{rec['place_name'] or '-'}｜記憶點：{rec.get('subject_tag') or rec.get('scene_tag') or '-'}",
            f"🏍 愛車：{rec['effective_vehicle'] or '-'} (Tier {rec['vehicle_tier']})｜⚠️ 家庭問題：{rec['family_issue_reason'] or '無'}",
        ]
        if rec.get("audio_transcript"):
            lines.append(f"🎤 語音內容：{rec['audio_transcript'][:90]}")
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

        msg = f"已將「{current_folder}」（{moved_count} 筆）改名為「{new_folder}」"
        if sync_place:
            msg += f"，並連動更新全部檔名地點為「{sync_place}」"
        self.add_activity(msg + "（自動存檔完成）。", level="ok")

        if result["learn_gps"] and sync_place:
            med_lat = round(float(median([p[0] for p in gps_points])), 6)
            med_lon = round(float(median([p[1] for p in gps_points])), 6)
            rules_path = Path(self.config.rules_config_path)
            rules = load_rules(rules_path)
            rules.custom_places = [cp for cp in rules.custom_places if cp.name != sync_place]
            rules.custom_places.append(GeoPlace(name=sync_place, lat=med_lat, lon=med_lon, radius_meters=300.0))
            save_rules(rules, rules_path)
            self.add_activity(
                f"已學習新地點「{sync_place}」({med_lat}, {med_lon}, 半徑 300m) 存入 rules_config.json！",
                level="ok",
            )

    @staticmethod
    def _quarter_folder_for_record(rec: dict[str, Any]) -> str:
        ts = rec.get("taken_at") or ""
        if ts:
            try:
                dt = datetime.fromisoformat(ts)
                q = (dt.month - 1) // 3 + 1
                return f"{dt.year}/{dt.year}_Q{q}_生活紀錄"
            except ValueError:
                pass
        return "未定年份_生活紀錄"

    def _choose_target_folder_dialog(
        self, title: str, prompt: str, existing_folders: list[str], default_value: str
    ) -> str | None:
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.geometry("490x165")
        dlg.configure(bg=CLR_CARD)
        dlg.transient(self.root)
        dlg.grab_set()

        result: dict[str, str | None] = {"value": None}
        frame = ttk.Frame(dlg, style="Card.TFrame", padding=14)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=prompt, style="Card.TLabel", wraplength=460).pack(anchor=tk.W, pady=(0, 8))
        var = tk.StringVar(value=default_value)
        combo = ttk.Combobox(frame, textvariable=var, values=existing_folders, width=58)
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
            yr = ts[:4] if len(ts) >= 4 else "未定年份"
            ym = ts[:7] if len(ts) >= 7 else "未定日期"
            ymd = ts[:10] if len(ts) >= 10 else "未定日期"
            if existing_in_target:
                default_f = existing_in_target[0]
            elif target_partition == "vehicle_history":
                default_f = f"歷代愛車/{yr}_自訂車款"
            elif target_partition == "family_issues":
                default_f = f"family_issues/{ym}_人工標記"
            elif target_partition == "cull_burst":
                default_f = f"淘汰預覽/連拍淘汰/{first_rec.get('burst_group_id') or 'manual'}"
            else:
                default_f = f"{yr}/{ymd}_自訂事件"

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
        self.add_activity(
            f"已將 {len(selected)} 筆移至「{PARTITION_LABELS_ZH.get(target_partition, target_partition)}」（自動存檔完成）。",
            level="ok",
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
            self.add_activity(f"正在暫存批次 {bid} 的審核進度至雲端...", level="run")
            self.root.after(0, lambda: (self.archive_prog_bar.configure(value=40), self.archive_pct_var.set("同步中...")))
            self.sync_client.upload_review_overrides(bid, overrides_path)
            self.root.after(0, lambda: (self.archive_prog_bar.configure(value=100), self.archive_pct_var.set("✓ 已暫存")))
            self.add_activity(f"批次 {bid} 審核進度已暫存至雲端（稍後可隨時回來繼續審核或歸檔）。", level="ok")

        self._run_in_background(
            "暫存審核進度至雲端",
            task,
            on_error=lambda _err: self.root.after(0, lambda: (self.archive_prog_bar.configure(value=0), self.archive_pct_var.set("失敗"))),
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
            "確認執行雲端歸檔（6 執行緒安全複製）",
            f"即將在 Google Drive 原地歸檔批次「{bid}」：\n\n"
            f"• 複製保留集至 final_library/：{keep_cnt} 筆（依方案 A 資料夾與檔名）\n"
            f"• 淘汰／重複／待刪：{excl_cnt} 筆（安全留於原處，不複製進最終相簿庫）\n"
            f"• 同步產出含關鍵字的歸檔總表 archive_log.csv\n\n"
            "全程在 Google Drive 伺服器端 6 執行緒高速執行：免開 Colab GPU、不佔家裡頻寬、絕不刪原檔。\n"
            "確定開始歸檔嗎？",
        )
        if not ok:
            return

        def on_prog(done: int, total: int, fname: str) -> None:
            pct = (done / total * 100.0) if total else 100.0
            self.root.after(
                0,
                lambda p=pct, d=done, t=total: (
                    self.archive_prog_bar.configure(value=p),
                    self.archive_pct_var.set(f"{d}/{t} ({p:.0f}%)"),
                ),
            )
            if done == 1 or done == total or done % 5 == 0:
                self.add_activity(f"雲端平行歸檔進度：{done}/{total} ({pct:.0f}%) — {fname}", level="run")

        def task() -> None:
            self.add_activity(f"開始雲端安全歸檔 {bid}（共 {keep_cnt} 筆，6 執行緒平行處理）...", level="run")
            res = self.sync_client.archive_batch_on_cloud(bid, review_dir, progress_cb=on_prog, max_workers=6)
            self.root.after(0, lambda: (self.archive_prog_bar.configure(value=100), self.archive_pct_var.set("✓ 歸檔完成")))
            self.add_activity(
                f"批次 {bid} 雲端歸檔完成！成功 {res['copied']} 筆、未歸檔 {res['excluded']} 筆、失敗 {res['failed']} 筆。",
                level="ok" if res["failed"] == 0 else "err",
            )
            self.root.after(0, lambda: self._run_poll_once(silent=True))

            def prompt_next() -> None:
                go_dl = messagebox.askyesno(
                    "步驟 3：雲端歸檔完成！",
                    f"批次「{bid}」已完成雲端安全歸檔：\n"
                    f"• 成功歸檔至 final_library/：{res['copied']} 筆\n"
                    f"• 留於原處未歸檔：{res['excluded']} 筆\n"
                    f"• 失敗：{res['failed']} 筆\n\n"
                    "要現在切換到「③ 完工分批下載回本機（步驟 4）」檢視最終相簿庫嗎？",
                )
                if go_dl:
                    self.notebook.select(self.tab_download)
                    self._on_refresh_final_library()

            self.root.after(0, prompt_next)

        self._run_in_background(
            "步驟 3：雲端安全歸檔",
            task,
            on_error=lambda _err: self.root.after(0, lambda: (self.archive_prog_bar.configure(value=0), self.archive_pct_var.set("失敗"))),
        )

    # ------------------------------------------------------------------
    # Tab 3 Handlers (Step 4)
    # ------------------------------------------------------------------
    def _on_browse_final_dest(self) -> None:
        chosen = filedialog.askdirectory(title="選擇本機最終相簿庫存放資料夾")
        if chosen:
            self.final_dest_var.set(chosen)
            self._persist_toggle_prefs()

    def _on_refresh_final_library(self) -> None:
        self.add_activity("正在查詢雲端 final_library/ 總檔案數與容量...", level="run")

        def task() -> None:
            count, total_bytes, folders = self.sync_client.get_final_library_stats()
            gb = total_bytes / BYTES_PER_GB

            def update_ui() -> None:
                self.final_stats_var.set(f"雲端 final_library/ 共 {count} 個檔案，總容量 {gb:.2f} GB（{len(folders)} 個頂層資料夾）")
                self.final_folders_list.delete(0, tk.END)
                for fd in folders:
                    self.final_folders_list.insert(tk.END, f"  📁 {fd}")

            self.root.after(0, update_ui)
            self.add_activity(f"雲端 final_library/ 查詢完成：共 {count} 筆（{gb:.2f} GB）。", level="ok")

        self._run_in_background("查詢最終相簿庫", task)

    def _on_download_archive_logs(self) -> None:
        dest = Path(self.final_dest_var.get().strip() or self.config.local_final_download_root)
        self._persist_toggle_prefs()
        self.add_activity(f"正在下載歸檔搜尋總表至 {dest}...", level="run")

        def task() -> None:
            out = self.sync_client.download_archive_logs_only(dest)
            self.add_activity(f"歸檔搜尋總表已下載至：{out}", level="ok")
            self.root.after(0, lambda: messagebox.showinfo("下載完成", f"歸檔總表 CSV 已下載至：\n{out}"))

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

        self.add_activity(f"步驟 4 開始分批下載 final_library/ → {dest}...", level="run")

        def task() -> None:
            out = self.sync_client.download_final_library(dest, enforce_daily_cap=True)
            self.add_activity(f"步驟 4 下載階段完成：{out}", level="ok")
            self.root.after(0, lambda: messagebox.showinfo("步驟 4 下載階段完成", f"最終相簿庫已下載至：\n{out}"))

        self._run_in_background("步驟 4：分批下載最終相簿庫", task)


def main() -> None:
    root = tk.Tk()
    PhotoOrganizerWorkbench(root)
    root.mainloop()


if __name__ == "__main__":
    main()
