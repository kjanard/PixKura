import os
import re
import random
import logging
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QRadioButton, QLabel,
    QLineEdit, QComboBox, QPushButton, QProgressBar, QTextEdit,
    QMessageBox, QFileDialog, QFrame, QTabWidget, QWidget, QButtonGroup
)
from PyQt6.QtCore import Qt, QTimer, QThreadPool
from PyQt6.QtGui import QIcon
from components import MinimizableDialog
from config import load_app_config, update_app_config


_SHARED_DOWNLOAD_POOL = None


def _get_shared_download_pool():
    global _SHARED_DOWNLOAD_POOL
    if _SHARED_DOWNLOAD_POOL is None:
        _SHARED_DOWNLOAD_POOL = QThreadPool()
        _SHARED_DOWNLOAD_POOL.setMaxThreadCount(1)
    return _SHARED_DOWNLOAD_POOL


def parse_batch_download_targets(raw_text: str, default_mode: str = "ILLUST"):
    """
    Parse a multi-line / comma-separated list of Pixiv URLs or numeric IDs into an
    ordered, deduplicated list of (mode, target_id) tuples.

    Supported formats per token/line:
      - https://www.pixiv.net/artworks/12345678        -> ('ILLUST', '12345678')
      - https://www.pixiv.net/en/users/987654          -> ('ARTIST', '987654')
      - https://www.pixiv.net/users/987654/bookmarks   -> ('BOOKMARK', '987654')
      - artist:987654 / illust:12345678 / bookmark:123 -> explicit mode
      - 12345678                                       -> (default_mode, '12345678')
    Lines starting with '#' are ignored as comments.
    """
    if not raw_text:
        return []
    fallback = default_mode if default_mode in ("ILLUST", "ARTIST", "BOOKMARK") else "ILLUST"
    results = []
    seen = set()

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Strip inline '# comment' before tokenizing so numbers inside comments are never queued
        line = re.sub(r"\s+#.*$", "", line).strip()
        if not line:
            continue
        for token in re.split(r"[\s,]+", line):
            tok = token.strip()
            if not tok or tok.startswith("#"):
                continue
            mode = None
            target_id = None

            low = tok.lower()
            m_bm = re.search(r"users/(\d+)", tok, re.IGNORECASE) if ("users/" in low and "bookmark" in low) else None
            m_il = re.search(r"(?:artworks/|illust_id=)(\d+)", tok, re.IGNORECASE)
            m_ar = re.search(r"(?:users/|member(?:_illust)?\.php\?(?:.*&)?id=)(\d+)", tok, re.IGNORECASE)
            if low.startswith("artist:"):
                m = re.search(r"(\d+)", tok)
                if m:
                    mode, target_id = "ARTIST", m.group(1)
            elif low.startswith("illust:") or low.startswith("artwork:"):
                m = re.search(r"(\d+)", tok)
                if m:
                    mode, target_id = "ILLUST", m.group(1)
            elif low.startswith("bookmark:") or low.startswith("bookmarks:"):
                m = re.search(r"(\d+)", tok)
                if m:
                    mode, target_id = "BOOKMARK", m.group(1)
            elif m_bm:
                mode, target_id = "BOOKMARK", m_bm.group(1)
            elif m_il:
                mode, target_id = "ILLUST", m_il.group(1)
            elif m_ar:
                mode, target_id = "ARTIST", m_ar.group(1)
            elif tok.isdigit():
                mode, target_id = fallback, tok
            else:
                digits = re.findall(r"\d+", tok)
                if digits:
                    mode, target_id = fallback, digits[0]

            if mode and target_id:
                key = (mode, target_id)
                if key not in seen:
                    seen.add(key)
                    results.append(key)

    return results


class PixivDownloadDialog(MinimizableDialog):
    def __init__(self, parent=None, default_dir=""):
        super().__init__(parent)
        self.setWindowTitle("⬇️ Pixiv Download Manager (Safe Mode)")
        self.resize(720, 680)

        icon_path = os.path.join(os.path.dirname(__file__), "icon.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))

        self.parent_app = parent
        if (
            parent is not None
            and getattr(parent, "current_folder", "")
            and default_dir
            and os.path.normcase(os.path.normpath(default_dir))
            == os.path.normcase(os.path.normpath(parent.current_folder))
        ):
            self.output_dir = parent.current_folder
        else:
            self.output_dir = default_dir
        self.worker = None
        self._confirming_close = False

        # Session tracking so partial/cancelled/safety-stopped downloads still sync to the library
        self._session_downloaded_count = 0
        self._session_affected_artists = set()
        self._library_needs_refresh = False

        # Batch Queue state
        self.batch_queue = []
        self.batch_index = 0
        self.batch_succeeded = 0
        self.batch_failed = 0
        self.batch_cancelled = False
        self.batch_safety_aborted = False
        self.batch_abort_message = ""
        self._batch_cookie = None
        self._batch_max_limit = None
        self._batch_timer = QTimer(self)
        self._batch_timer.setSingleShot(True)
        self._batch_timer.timeout.connect(self._start_next_batch_item)

        self.setStyleSheet("""
            QDialog {
                background-color: #111218;
                color: #e5e7eb;
            }
            QTabWidget::pane {
                border: 1px solid #282a36;
                border-radius: 8px;
                background-color: #161822;
                padding: 8px;
            }
            QTabBar::tab {
                background-color: #1a1c27;
                color: #9ca3af;
                border: 1px solid #282a36;
                border-bottom: none;
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
                padding: 7px 16px;
                margin-right: 4px;
                font-weight: 600;
            }
            QTabBar::tab:selected {
                background-color: #1e293b;
                color: #93c5fd;
                border-color: #3b82f6;
            }
            QTabBar::tab:hover:!selected {
                color: #f3f4f6;
                background-color: #202332;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # --- Modern Header Banner ---
        header_card = QFrame()
        header_card.setStyleSheet("""
            QFrame {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #181f36, stop:1 #131622);
                border: 1px solid #2b3554;
                border-radius: 10px;
            }
            QLabel {
                background: transparent;
                border: none;
            }
        """)
        hl = QVBoxLayout(header_card)
        hl.setContentsMargins(14, 10, 14, 10)
        hl.setSpacing(4)

        top_hdr = QHBoxLayout()
        lbl_title = QLabel("⬇️ Pixiv Download Manager")
        lbl_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #93c5fd;")
        top_hdr.addWidget(lbl_title)
        top_hdr.addStretch()
        lbl_badge = QLabel("🛡️ Safe Mode • Instant 0ms Auto-Tag")
        lbl_badge.setStyleSheet(
            "background-color: #064e3b; color: #a7f3d0; border: 1px solid #10b981; "
            "border-radius: 10px; padding: 3px 10px; font-size: 11px; font-weight: bold;"
        )
        top_hdr.addWidget(lbl_badge)
        hl.addLayout(top_hdr)

        lbl_sub = QLabel(
            "ดาวน์โหลดผลงานเดี่ยว ทั้งศิลปิน บุ๊กมาร์ก หรือคิวหลายลิงก์ พร้อมเก็บแคชและติดแท็กเข้าคลังอัตโนมัติ (0ms)"
        )
        lbl_sub.setWordWrap(True)
        lbl_sub.setStyleSheet("font-size: 12px; color: #9ca3af;")
        hl.addWidget(lbl_sub)
        layout.addWidget(header_card)

        # --- 2-Tab Mode Switcher: Single vs Batch Queue ---
        self.tabs = QTabWidget()

        # Tab 1: Single Download
        tab_single = QWidget()
        tab_single.setStyleSheet("background: transparent;")
        s_layout = QVBoxLayout(tab_single)
        s_layout.setContentsMargins(8, 8, 8, 6)
        s_layout.setSpacing(9)

        type_layout = QHBoxLayout()
        type_layout.setSpacing(14)
        self.mode_group = QButtonGroup(self)
        self.rb_illust = QRadioButton("🖼️ Artwork (Illust ID)")
        self.rb_artist = QRadioButton("🎨 Artist (Artist ID)")
        self.rb_bookmark = QRadioButton("🔖 Bookmark (User ID)")
        self.rb_illust.setChecked(True)
        for rb in (self.rb_illust, self.rb_artist, self.rb_bookmark):
            self.mode_group.addButton(rb)
            type_layout.addWidget(rb)
        type_layout.addStretch()
        s_layout.addLayout(type_layout)

        # Target ID
        id_layout = QHBoxLayout()
        self.id_label = QLabel("Target ID:")
        self.id_label.setFixedWidth(145)
        id_layout.addWidget(self.id_label)
        self.id_input = QLineEdit()
        self.id_input.setPlaceholderText("Enter numeric ID or Pixiv URL (e.g. 11029485)")
        id_layout.addWidget(self.id_input)
        s_layout.addLayout(id_layout)

        # Bookmark Type + Page Range (compact combined card feel)
        rest_layout = QHBoxLayout()
        self.rest_label = QLabel("Bookmark Type:")
        self.rest_label.setFixedWidth(145)
        rest_layout.addWidget(self.rest_label)
        self.rest_combo = QComboBox()
        self.rest_combo.addItems(["Public Bookmarks", "Private Bookmarks"])
        self.rest_combo.setEnabled(False)
        rest_layout.addWidget(self.rest_combo, 1)

        self.range_label = QLabel("Pages:")
        self.range_label.setStyleSheet("margin-left: 10px;")
        rest_layout.addWidget(self.range_label)
        self.start_page_input = QLineEdit()
        self.start_page_input.setPlaceholderText("Start")
        self.start_page_input.setFixedWidth(72)
        self.start_page_input.setEnabled(False)
        self.end_page_input = QLineEdit()
        self.end_page_input.setPlaceholderText("End")
        self.end_page_input.setFixedWidth(72)
        self.end_page_input.setEnabled(False)
        rest_layout.addWidget(self.start_page_input)
        rest_layout.addWidget(QLabel("–"))
        rest_layout.addWidget(self.end_page_input)
        s_layout.addLayout(rest_layout)

        # Max Limit
        limit_layout = QHBoxLayout()
        self.limit_label = QLabel("Max Limit:")
        self.limit_label.setFixedWidth(145)
        limit_layout.addWidget(self.limit_label)
        self.limit_input = QLineEdit()
        self.limit_input.setPlaceholderText("Max works to download (e.g. 500) — leave empty for unlimited")
        limit_layout.addWidget(self.limit_input)
        s_layout.addLayout(limit_layout)

        self.tabs.addTab(tab_single, "📥 Single Download")

        # Tab 2: Batch Queue
        tab_batch = QWidget()
        tab_batch.setStyleSheet("background: transparent;")
        b_layout = QVBoxLayout(tab_batch)
        b_layout.setContentsMargins(8, 6, 8, 6)
        b_layout.setSpacing(6)

        b_top = QHBoxLayout()
        lbl_q_hint = QLabel("วางลิงก์ Pixiv หรือเลข ID ทีละบรรทัด (แยก Artwork / Artist ให้อัตโนมัติ):")
        lbl_q_hint.setStyleSheet("font-size: 12px; color: #d1d5db;")
        b_top.addWidget(lbl_q_hint)
        b_top.addStretch()

        lbl_def = QLabel("เลข ID เปล่า =")
        lbl_def.setStyleSheet("font-size: 11px; color: #9ca3af;")
        b_top.addWidget(lbl_def)
        self.queue_default_mode_combo = QComboBox()
        self.queue_default_mode_combo.addItem("Artwork", "ILLUST")
        self.queue_default_mode_combo.addItem("Artist", "ARTIST")
        self.queue_default_mode_combo.setMinimumWidth(95)
        self.queue_default_mode_combo.currentIndexChanged.connect(self._refresh_queue_badge)
        b_top.addWidget(self.queue_default_mode_combo)
        b_layout.addLayout(b_top)

        self.queue_input = QTextEdit()
        self.queue_input.setPlaceholderText(
            "ตัวอย่าง:\n"
            "https://www.pixiv.net/artworks/110294850\n"
            "https://www.pixiv.net/en/users/100502107\n"
            "artist:1234567\n"
            "118899001"
        )
        self.queue_input.setFixedHeight(92)
        self.queue_input.setStyleSheet(
            "QTextEdit { background-color: #10121a; border: 1px solid #2d3244; border-radius: 6px; "
            "color: #f3f4f6; font-family: Consolas; font-size: 12px; padding: 6px; }"
            "QTextEdit:focus { border: 1px solid #3b82f6; }"
        )
        self.queue_input.textChanged.connect(self._refresh_queue_badge)
        b_layout.addWidget(self.queue_input)

        b_foot = QHBoxLayout()
        b_foot.setSpacing(8)
        self.lbl_queue_count = QLabel("📋 คิวว่าง (0 รายการ)")
        self.lbl_queue_count.setStyleSheet("font-size: 11px; color: #93c5fd; font-weight: bold;")
        b_foot.addWidget(self.lbl_queue_count, 1)

        lbl_q_lim = QLabel("Max/Target:")
        lbl_q_lim.setStyleSheet("font-size: 11px; color: #9ca3af;")
        b_foot.addWidget(lbl_q_lim)
        self.queue_limit_input = QLineEdit()
        self.queue_limit_input.setPlaceholderText("All")
        self.queue_limit_input.setFixedWidth(68)
        self.queue_limit_input.setToolTip("จำกัดจำนวนผลงานสูงสุดต่อ 1 ศิลปิน/บุ๊กมาร์กในคิว (เว้นว่าง = ไม่จำกัด)")
        b_foot.addWidget(self.queue_limit_input)

        self.btn_clear_queue = QPushButton("🗑️ Clear")
        self.btn_clear_queue.setStyleSheet("padding: 4px 10px; font-size: 11px;")
        self.btn_clear_queue.clicked.connect(self.queue_input.clear)
        b_foot.addWidget(self.btn_clear_queue)
        b_layout.addLayout(b_foot)

        self.tabs.addTab(tab_batch, "📋 Batch Queue (หลายลิงก์)")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self.tabs)

        # --- Shared Settings Card (Cookie + Output Folder) ---
        shared_card = QFrame()
        shared_card.setStyleSheet("""
            QFrame {
                background-color: #161822;
                border: 1px solid #282a36;
                border-radius: 8px;
            }
            QLabel {
                background: transparent;
                border: none;
            }
        """)
        sh_layout = QVBoxLayout(shared_card)
        sh_layout.setContentsMargins(12, 10, 12, 10)
        sh_layout.setSpacing(8)

        cookie_layout = QHBoxLayout()
        self.cookie_label = QLabel("🔑 PHPSESSID Cookie:")
        self.cookie_label.setFixedWidth(145)
        self.cookie_label.setToolTip("Encrypted locally via Windows DPAPI — required for R-18 & Private Bookmarks")
        cookie_layout.addWidget(self.cookie_label)
        self.cookie_input = QLineEdit()
        self.cookie_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.cookie_input.setPlaceholderText("Paste PHPSESSID (DPAPI Protected — for R-18 / Private Bookmarks)")
        self.cookie_input.setEnabled(True)
        cookie_layout.addWidget(self.cookie_input)
        self.btn_toggle_cookie = QPushButton("👁️")
        self.btn_toggle_cookie.setCheckable(True)
        self.btn_toggle_cookie.setFixedWidth(42)
        self.btn_toggle_cookie.setStyleSheet("padding: 5px 6px;")
        self.btn_toggle_cookie.setToolTip("Show / Hide Cookie")
        self.btn_toggle_cookie.toggled.connect(
            lambda checked: self.cookie_input.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )
        cookie_layout.addWidget(self.btn_toggle_cookie)
        sh_layout.addLayout(cookie_layout)

        dir_layout = QHBoxLayout()
        lbl_dir = QLabel("📁 Output Folder:")
        lbl_dir.setFixedWidth(145)
        dir_layout.addWidget(lbl_dir)
        self.dir_input = QLineEdit(self.output_dir)
        self.dir_input.setReadOnly(True)
        self.dir_input.setPlaceholderText("Select destination folder...")
        dir_layout.addWidget(self.dir_input)
        self.btn_browse_dir = QPushButton("📂 Browse")
        self.btn_browse_dir.clicked.connect(self.browse_output_dir)
        dir_layout.addWidget(self.btn_browse_dir)
        sh_layout.addLayout(dir_layout)

        layout.addWidget(shared_card)

        # --- Live Progress & Console Log ---
        prog_hdr = QHBoxLayout()
        self.status_label = QLabel("Status: Idle")
        self.status_label.setStyleSheet("font-size: 12px; font-weight: bold; color: #d1d5db;")
        prog_hdr.addWidget(self.status_label)
        prog_hdr.addStretch()
        self.lbl_safe_note = QLabel("🛡️ Auto-Abort on 429 / 403 / 401")
        self.lbl_safe_note.setStyleSheet("font-size: 11px; color: #64748b;")
        prog_hdr.addWidget(self.lbl_safe_note)
        layout.addLayout(prog_hdr)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(18)
        layout.addWidget(self.progress_bar)

        self.log_area = QTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.document().setMaximumBlockCount(2000)
        self.log_area.setStyleSheet(
            "QTextEdit { background-color: #0e1017; color: #a7f3d0; border: 1px solid #262936; "
            "border-radius: 8px; font-family: Consolas, monospace; font-size: 11px; padding: 8px; }"
        )
        layout.addWidget(self.log_area, 1)

        # --- Action Buttons ---
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(10)
        self.btn_start = QPushButton("🚀 Start Download")
        self.btn_start.setStyleSheet(
            "QPushButton { background-color: #2563eb; border: 1px solid #3b82f6; color: #ffffff; font-weight: bold; padding: 8px 18px; }"
            "QPushButton:hover { background-color: #3b82f6; }"
            "QPushButton:disabled { background-color: #1e293b; border-color: #334155; color: #64748b; }"
        )
        self.btn_start.clicked.connect(self.start_download)
        btn_layout.addWidget(self.btn_start, 2)

        self.btn_cancel = QPushButton("🛑 Cancel")
        self.btn_cancel.setStyleSheet(
            "QPushButton { background-color: #b91c1c; border: 1px solid #ef4444; color: #ffffff; font-weight: bold; padding: 8px 16px; }"
            "QPushButton:hover { background-color: #dc2626; }"
            "QPushButton:disabled { background-color: #1a1a20; border-color: #2d2d34; color: #4b5563; }"
        )
        self.btn_cancel.clicked.connect(self.cancel_download)
        self.btn_cancel.setEnabled(False)
        btn_layout.addWidget(self.btn_cancel, 1)

        self.btn_close = QPushButton("ปิด")
        self.btn_close.clicked.connect(self.close)
        btn_layout.addWidget(self.btn_close)
        layout.addLayout(btn_layout)

        # Load saved cookie if available
        self.load_saved_cookie()

        # Signals
        self.rb_illust.toggled.connect(self.update_ui_state)
        self.rb_artist.toggled.connect(self.update_ui_state)
        self.rb_bookmark.toggled.connect(self.update_ui_state)
        self.update_ui_state()
        self._refresh_queue_badge()
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def _on_tab_changed(self, idx):
        if idx == 1:
            self.btn_start.setText("🚀 Start Batch Queue")
        else:
            self.btn_start.setText("🚀 Start Download")

    def _refresh_queue_badge(self):
        default_mode = self.queue_default_mode_combo.currentData() or "ILLUST"
        items = parse_batch_download_targets(self.queue_input.toPlainText(), default_mode=default_mode)
        if not items:
            self.lbl_queue_count.setStyleSheet("font-size: 11px; color: #93c5fd; font-weight: bold;")
            self.lbl_queue_count.setText("📋 คิวว่าง (0 รายการ)")
        else:
            n_art = sum(1 for m, _ in items if m == "ARTIST")
            n_ill = sum(1 for m, _ in items if m == "ILLUST")
            n_bm = sum(1 for m, _ in items if m == "BOOKMARK")
            parts = []
            if n_ill:
                parts.append(f"Artwork {n_ill}")
            if n_art:
                parts.append(f"Artist {n_art}")
            if n_bm:
                parts.append(f"Bookmark {n_bm}")
            if len(items) > 20:
                short_parts = []
                if n_ill:
                    short_parts.append(f"Art {n_ill}")
                if n_art:
                    short_parts.append(f"User {n_art}")
                if n_bm:
                    short_parts.append(f"BM {n_bm}")
                self.lbl_queue_count.setStyleSheet("font-size: 11px; color: #fbbf24; font-weight: bold;")
                self.lbl_queue_count.setText(
                    f"⚠️ {len(items)} รายการ ({' | '.join(short_parts)}) • พักอัตโนมัติทุก 10 คิว"
                )
                self.lbl_queue_count.setToolTip(
                    f"ทั้งหมด {len(items)} รายการ ({' | '.join(parts)}) — Safe Mode จะพักอัตโนมัติ 15–25 วินาทีทุก 10 รายการ"
                )
            else:
                self.lbl_queue_count.setStyleSheet("font-size: 11px; color: #93c5fd; font-weight: bold;")
                self.lbl_queue_count.setText(f"📋 พร้อมดาวน์โหลด {len(items)} รายการ ({' | '.join(parts)})")
                self.lbl_queue_count.setToolTip("")

    @staticmethod
    def _is_safety_abort_message(message: str) -> bool:
        msg = (message or "").lower()
        return any(
            tok in msg
            for tok in (
                "safety_abort",
                "http 429",
                "http 403",
                "http 401",
                "rate limit",
                "too many requests",
                "forbidden",
                "unauthorized",
            )
        )

    def load_saved_cookie(self):
        try:
            cfg = load_app_config()
            saved_cookie = cfg.get("pixiv_cookie", "")
            if saved_cookie:
                self.cookie_input.setText(saved_cookie)
        except Exception as e:
            logging.error(f"Error loading saved cookie: {e}")

    def save_cookie_to_config(self, cookie):
        try:
            update_app_config({"pixiv_cookie": cookie if cookie else ""})
        except Exception as e:
            logging.error(f"Error saving cookie: {e}")

    def set_inputs_enabled(self, enabled: bool):
        self.tabs.setEnabled(enabled)
        self.rb_illust.setEnabled(enabled)
        self.rb_artist.setEnabled(enabled)
        self.rb_bookmark.setEnabled(enabled)
        self.id_input.setEnabled(enabled)
        self.cookie_input.setEnabled(enabled)
        self.limit_input.setEnabled(enabled)
        self.btn_browse_dir.setEnabled(enabled)
        self.queue_input.setEnabled(enabled)
        self.queue_default_mode_combo.setEnabled(enabled)
        self.queue_limit_input.setEnabled(enabled)
        self.btn_clear_queue.setEnabled(enabled)
        if enabled:
            self.update_ui_state()
        else:
            self.rest_combo.setEnabled(False)
            self.start_page_input.setEnabled(False)
            self.end_page_input.setEnabled(False)

    def update_ui_state(self):
        is_bookmark = self.rb_bookmark.isChecked()
        self.cookie_input.setEnabled(True)
        self.rest_combo.setEnabled(is_bookmark)
        self.start_page_input.setEnabled(is_bookmark)
        self.end_page_input.setEnabled(is_bookmark)
        if is_bookmark:
            self.id_label.setText("Pixiv User ID:")
            self.id_input.setPlaceholderText("Enter your numeric Pixiv User ID")
        else:
            self.id_label.setText("Target ID:")
            self.id_input.setPlaceholderText("Enter numeric ID or Pixiv URL (e.g. 105365468)")

    def browse_output_dir(self):
        dir_path = QFileDialog.getExistingDirectory(self, "Select Output Directory", self.output_dir)
        if dir_path:
            if (
                self.parent_app is not None
                and getattr(self.parent_app, "current_folder", "")
                and os.path.normcase(os.path.normpath(dir_path))
                == os.path.normcase(os.path.normpath(self.parent_app.current_folder))
            ):
                dir_path = self.parent_app.current_folder
            self.output_dir = dir_path
            self.dir_input.setText(dir_path)

    def _get_cleaned_cookie(self):
        cookie = self.cookie_input.text().strip()
        if cookie:
            if cookie.lower().startswith("phpsessid="):
                cookie = cookie.split("=", 1)[1].strip()
            cookie = cookie.strip("; \"'")
            self.save_cookie_to_config(cookie)
            return cookie
        self.save_cookie_to_config("")
        return None

    def _get_pool(self):
        return _get_shared_download_pool()

    def start_download(self):
        if self.worker is not None or self._batch_timer.isActive():
            return
        if not self.output_dir:
            QMessageBox.warning(self, "Validation Error", "Please select an output folder first.")
            return

        is_batch_tab = (self.tabs.currentIndex() == 1)
        limit_text = (self.queue_limit_input.text() if is_batch_tab else self.limit_input.text()).strip()
        max_limit = None
        if limit_text:
            if limit_text.isdigit() and int(limit_text) > 0:
                max_limit = int(limit_text)
            else:
                QMessageBox.warning(self, "Validation Error", "Please enter a valid positive number (> 0) for max download limit.")
                return

        # Batch Queue tab
        if is_batch_tab:
            self._start_batch_queue(max_limit=max_limit)
            return

        from workers import PixivDownloaderWorker
        raw_id = self.id_input.text().strip()

        target_id = None
        m_bm = re.search(r'users/(\d+)', raw_id, re.IGNORECASE) if ("users/" in raw_id.lower() and "bookmark" in raw_id.lower()) else None
        m_il = re.search(r'(?:artworks/|illust_id=)(\d+)', raw_id, re.IGNORECASE)
        m_ar = re.search(r'(?:users/|member(?:_illust)?\.php\?(?:.*&)?id=)(\d+)', raw_id, re.IGNORECASE)
        if m_bm:
            target_id = m_bm.group(1)
            self.rb_bookmark.setChecked(True)
        elif m_il:
            target_id = m_il.group(1)
            self.rb_illust.setChecked(True)
        elif m_ar:
            target_id = m_ar.group(1)
            if not self.rb_bookmark.isChecked():
                self.rb_artist.setChecked(True)
        elif raw_id.isdigit():
            target_id = raw_id
        else:
            digits = re.findall(r'\d+', raw_id)
            if digits:
                target_id = digits[0]

        if not target_id or not target_id.isdigit():
            QMessageBox.warning(self, "Validation Error", "Please enter a valid numeric Pixiv ID or Pixiv URL.")
            return

        self.id_input.setText(target_id)

        mode = 'ILLUST'
        if self.rb_artist.isChecked():
            mode = 'ARTIST'
        elif self.rb_bookmark.isChecked():
            mode = 'BOOKMARK'

        cookie = self._get_cleaned_cookie()

        bookmark_rest = 'hide' if (mode == 'BOOKMARK' and self.rest_combo.currentIndex() == 1) else 'show'
        if mode == 'BOOKMARK' and bookmark_rest == 'hide' and not cookie:
            QMessageBox.warning(
                self, "Cookie Required",
                "Private Bookmarks require your PHPSESSID cookie to access.\n\nPlease paste your PHPSESSID cookie before starting."
            )
            return

        start_page = None
        end_page = None
        if mode == 'BOOKMARK':
            sp_text = self.start_page_input.text().strip()
            ep_text = self.end_page_input.text().strip()
            if sp_text:
                if sp_text.isdigit() and int(sp_text) > 0:
                    start_page = int(sp_text)
                else:
                    QMessageBox.warning(self, "Validation Error", "Start Page must be a valid positive number.")
                    return
            if ep_text:
                if ep_text.isdigit() and int(ep_text) > 0:
                    end_page = int(ep_text)
                else:
                    QMessageBox.warning(self, "Validation Error", "End Page must be a valid positive number.")
                    return
                if start_page and end_page < start_page:
                    QMessageBox.warning(self, "Validation Error", "End Page cannot be smaller than Start Page.")
                    return

        self.batch_queue = []
        self.batch_index = 0
        self.batch_safety_aborted = False
        self.batch_abort_message = ""
        self.log_area.clear()
        self.progress_bar.setValue(0)
        self.set_inputs_enabled(False)
        self.btn_start.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.status_label.setStyleSheet("font-size: 12px; font-weight: bold; color: #d1d5db;")
        self.status_label.setText("Status: Downloading...")

        self.worker = PixivDownloaderWorker(
            mode, target_id, self.output_dir,
            cookie=cookie, bookmark_rest=bookmark_rest,
            max_limit=max_limit, start_page=start_page, end_page=end_page
        )
        self.worker.signals.log.connect(self.add_log)
        self.worker.signals.progress.connect(self.update_progress)
        self.worker.signals.file_saved.connect(self._on_file_saved)
        self.worker.signals.finished.connect(self.download_finished)
        self._get_pool().start(self.worker)

    def _start_batch_queue(self, max_limit=None):
        default_mode = self.queue_default_mode_combo.currentData() or "ILLUST"
        targets = parse_batch_download_targets(self.queue_input.toPlainText(), default_mode=default_mode)
        if not targets:
            QMessageBox.warning(self, "Empty Queue", "กรุณาวางลิงก์ Pixiv หรือเลข ID อย่างน้อย 1 รายการในช่อง Batch Queue")
            return

        self._batch_cookie = self._get_cleaned_cookie()
        self._batch_max_limit = max_limit
        self.batch_queue = list(targets)
        self.batch_index = 0
        self.batch_succeeded = 0
        self.batch_failed = 0
        self.batch_cancelled = False
        self.batch_safety_aborted = False
        self.batch_abort_message = ""

        self.log_area.clear()
        self.progress_bar.setValue(0)
        self.set_inputs_enabled(False)
        self.btn_start.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.status_label.setStyleSheet("font-size: 12px; font-weight: bold; color: #d1d5db;")
        self.add_log(f"📋 เริ่ม Batch Queue ทั้งหมด {len(self.batch_queue)} รายการ (Safe Mode Sequential + Auto-Abort)")
        self._start_next_batch_item()

    def _start_next_batch_item(self):
        from workers import PixivDownloaderWorker
        if self.batch_cancelled or self.batch_index >= len(self.batch_queue):
            self._finish_batch_queue()
            return

        mode, target_id = self.batch_queue[self.batch_index]
        total_q = len(self.batch_queue)
        self.add_log(f"\n━━━ [{self.batch_index + 1}/{total_q}] {mode}: {target_id} ━━━")
        self.status_label.setText(f"Status: Queue [{self.batch_index + 1}/{total_q}] — {mode} {target_id}...")
        self.progress_bar.setValue(0)

        self.worker = PixivDownloaderWorker(
            mode, target_id, self.output_dir,
            cookie=self._batch_cookie, bookmark_rest="show",
            max_limit=self._batch_max_limit
        )
        self.worker.signals.log.connect(self.add_log)
        self.worker.signals.progress.connect(self.update_progress)
        self.worker.signals.file_saved.connect(self._on_file_saved)
        self.worker.signals.finished.connect(self.download_finished)
        self._get_pool().start(self.worker)

    def _on_file_saved(self, filepath, artist_id, artist_name):
        self._session_downloaded_count += 1
        if artist_id:
            self._session_affected_artists.add(str(artist_id))
        self._library_needs_refresh = True

    def _disconnect_worker(self):
        if self.worker:
            try: self.worker.signals.log.disconnect(self.add_log)
            except Exception: pass
            try: self.worker.signals.progress.disconnect(self.update_progress)
            except Exception: pass
            try: self.worker.signals.file_saved.disconnect(self._on_file_saved)
            except Exception: pass
            try: self.worker.signals.finished.disconnect(self.download_finished)
            except Exception: pass
        self.worker = None

    def _refresh_parent_library(self):
        if not self.parent_app:
            return
        affected = set(self._session_affected_artists)
        self._session_affected_artists.clear()
        self._library_needs_refresh = False
        try:
            if hasattr(self.parent_app, "sync_after_download"):
                self.parent_app.sync_after_download(
                    affected_artist_ids=affected,
                    output_dir=self.output_dir,
                )
            else:
                self.parent_app.current_view_mode = None
                self.parent_app.folders_model.update_data([])
                self.parent_app.folder_item_map.clear()
                self.parent_app.refresh_view()
        except Exception as e:
            logging.error(f"Error refreshing parent app: {e}")

    def _finish_batch_queue(self):
        total_q = len(self.batch_queue)
        self._batch_timer.stop()
        self._disconnect_worker()
        self.batch_queue = []
        self.set_inputs_enabled(True)
        self.btn_start.setEnabled(True)
        self.btn_cancel.setEnabled(False)

        if self.batch_safety_aborted:
            self.status_label.setStyleSheet("font-size: 12px; font-weight: bold; color: #f87171;")
            self.status_label.setText(
                f"Status: 🛡️ Safety Stop ({self.batch_succeeded}/{total_q} completed — Account Protected)"
            )
            QMessageBox.critical(
                self,
                "🛡️ Safe Mode Emergency Stop",
                f"หยุดคิวดาวน์โหลดทันทีเพื่อป้องกันบัญชี Pixiv ของคุณ!\n\n"
                f"สาเหตุ: {self.batch_abort_message}\n\n"
                f"สำเร็จก่อนหยุด: {self.batch_succeeded}/{total_q} รายการ\n"
                f"คำแนะนำ: พักอย่างน้อย 15–30 นาที หรือตรวจสอบ PHPSESSID Cookie ก่อนลองใหม่"
            )
        elif self.batch_cancelled:
            self.status_label.setText(f"Status: Batch Cancelled ({self.batch_succeeded}/{total_q} completed)")
            QMessageBox.information(
                self, "Batch Cancelled",
                f"หยุดคิวดาวน์โหลดแล้ว (สำเร็จ {self.batch_succeeded}/{total_q} รายการ)"
            )
        else:
            self.status_label.setText(f"Status: Batch Finished ({self.batch_succeeded}/{total_q} succeeded)")
            self.progress_bar.setValue(self.progress_bar.maximum())
            QMessageBox.information(
                self, "Batch Complete",
                f"ดาวน์โหลด Batch Queue เสร็จสิ้น!\n\n✅ สำเร็จ: {self.batch_succeeded}\n❌ ล้มเหลว: {self.batch_failed}"
            )
        if self.batch_succeeded > 0 or self._library_needs_refresh:
            self._refresh_parent_library()

    def cancel_download(self):
        self.batch_cancelled = True
        was_waiting_timer = self._batch_timer.isActive()
        self._batch_timer.stop()
        if self.worker:
            try:
                self.worker.stop()
            except Exception:
                pass
            self.add_log("🛑 Cancel requested by user. Cleaning up and stopping...")
            self.btn_cancel.setEnabled(False)
            self.status_label.setText("Status: Stopping...")
        elif was_waiting_timer or self.batch_queue:
            self.add_log("🛑 Cancel requested during Safe Mode cooldown. Stopping batch queue...")
            self._finish_batch_queue()

    def add_log(self, text):
        self.log_area.append(text)
        self.log_area.ensureCursorVisible()

    def update_progress(self, current, total):
        self.progress_bar.setMaximum(max(1, total))
        self.progress_bar.setValue(current)
        if self.batch_queue:
            self.status_label.setText(
                f"Status: Queue [{self.batch_index + 1}/{len(self.batch_queue)}] — {current}/{total}..."
            )
        else:
            self.status_label.setText(f"Status: Downloading {current}/{total}...")

    def download_finished(self, success, message):
        self._disconnect_worker()

        # Batch Queue continuation
        if self.batch_queue:
            if success:
                self.batch_succeeded += 1
            else:
                self.batch_failed += 1
                if self._is_safety_abort_message(message):
                    self.batch_safety_aborted = True
                    self.batch_abort_message = message or "Safety circuit breaker triggered"
                    self.batch_cancelled = True
                    self.add_log(
                        "🚨 [SAFE MODE EMERGENCY STOP] หยุดคิวที่เหลือทั้งหมดทันทีเพื่อป้องกันบัญชี Pixiv โดนแบน!"
                    )
                elif "cancelled" in (message or "").lower():
                    self.batch_cancelled = True
            self.batch_index += 1
            if self.batch_cancelled or self.batch_safety_aborted or self.batch_index >= len(self.batch_queue):
                self._finish_batch_queue()
            else:
                if self.batch_index % 10 == 0:
                    cooldown_sec = random.uniform(15.0, 25.0)
                    self.add_log(
                        f"☕ [Batch Safe Break] พัก {cooldown_sec:.1f}s (ครบทุก 10 รายการ) ก่อนเริ่มรายการถัดไป..."
                    )
                else:
                    cooldown_sec = random.uniform(3.5, 6.5)
                    self.add_log(
                        f"⏳ Safe Mode Cooldown ({cooldown_sec:.1f}s) ก่อนเริ่มรายการถัดไป..."
                    )
                self._batch_timer.start(int(cooldown_sec * 1000))
            return

        # Single Download finish
        self.set_inputs_enabled(True)
        self.btn_start.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        if getattr(self, "_confirming_close", False):
            if self._library_needs_refresh:
                self._refresh_parent_library()
            return
        if success:
            self.status_label.setText("Status: Finished Successfully")
            self.progress_bar.setValue(self.progress_bar.maximum())
            QMessageBox.information(self, "Success", "Download completed successfully!")
            self._refresh_parent_library()
        else:
            is_safety_abort = self._is_safety_abort_message(message)
            is_cancelled = "cancelled" in (message or "").lower()
            if is_safety_abort:
                self.status_label.setStyleSheet("font-size: 12px; font-weight: bold; color: #f87171;")
                self.status_label.setText("Status: 🛡️ Safety Stop (Account Protected)")
                QMessageBox.critical(
                    self,
                    "🛡️ Safe Mode Emergency Stop",
                    f"ระบบหยุดดาวน์โหลดทันทีเพื่อป้องกันบัญชี Pixiv ของคุณ!\n\n"
                    f"สาเหตุ: {message}\n\n"
                    f"คำแนะนำ: พักอย่างน้อย 15–30 นาที หรือตรวจสอบ PHPSESSID Cookie ก่อนลองใหม่"
                )
            elif is_cancelled:
                self.status_label.setText("Status: Cancelled")
                QMessageBox.information(self, "Download Cancelled", message)
            else:
                self.status_label.setText("Status: Failed/Stopped")
                QMessageBox.critical(self, "Error", f"Download failed: {message}")
            if self._library_needs_refresh:
                self._refresh_parent_library()

    def closeEvent(self, event):
        if self.worker or self._batch_timer.isActive():
            was_timer_active = self._batch_timer.isActive()
            remaining_ms = self._batch_timer.remainingTime() if was_timer_active else -1
            if was_timer_active:
                self._batch_timer.stop()
            self._confirming_close = True
            try:
                reply = QMessageBox.question(
                    self, "Exit Confirmation",
                    "A download is currently running. Do you want to stop it and exit?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                )
            finally:
                self._confirming_close = False
            if reply == QMessageBox.StandardButton.Yes:
                self.batch_cancelled = True
                self._batch_timer.stop()
                if self.worker:
                    try:
                        self.worker.stop()
                    except Exception:
                        pass
                self._disconnect_worker()
                if self._library_needs_refresh:
                    self._refresh_parent_library()
                super().closeEvent(event)
            else:
                if was_timer_active and remaining_ms > 0 and not self.batch_cancelled:
                    self._batch_timer.start(remaining_ms)
                event.ignore()
        else:
            if self._library_needs_refresh:
                self._refresh_parent_library()
            super().closeEvent(event)
