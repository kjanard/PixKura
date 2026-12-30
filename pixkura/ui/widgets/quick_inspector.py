"""Collapsible right-side Quick Inspector metadata panel."""
import base64
import hashlib
import os
import re
import secrets
import sqlite3
from urllib.parse import parse_qs, urlparse

import requests
from PyQt6.QtCore import (
    QEvent, QModelIndex, QPoint, QRect, QRectF, QSize, Qt, QThread,
    QThreadPool, QTimer, QUrl, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import (
    QBrush, QColor, QDesktopServices, QIcon, QImage, QPainter, QPainterPath,
    QPen, QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractItemView, QAbstractScrollArea, QApplication, QButtonGroup,
    QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QGroupBox,
    QHBoxLayout, QLabel, QLayout, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QProgressBar, QPushButton, QRadioButton, QScrollArea,
    QSizePolicy, QSlider, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QTextEdit, QToolTip, QVBoxLayout, QWidget,
)

from pixkura.core.config import AppConfig, DB_FILE
from pixkura.core.i18n import tr
from pixkura.core.utils import (
    format_size, format_timestamp, get_file_ctime, safe_single_shot,
    show_in_file_manager,
)
from pixkura.ui.widgets.common import FlowLayout

class QuickInspectorPanel(QFrame):
    """Collapsible right-side inspector drawer showing artwork/folder preview, metadata, and clickable tag chips."""
    tag_clicked = pyqtSignal(str)
    open_lightbox_requested = pyqtSignal(str)
    favorite_toggled = pyqtSignal(str)
    scan_folder_requested = pyqtSignal(str, str)
    close_requested = pyqtSignal()

    def __init__(self, parent=None, db_file=DB_FILE):
        super().__init__(parent)
        self.setObjectName("QuickInspectorPanel")
        self.db_file = db_file
        self.current_mode = None  # 'file' | 'folder' | None
        self.current_path = None
        self.current_artist_name = None
        self._last_folder_args = None
        self.setMinimumWidth(270)
        self.setMaximumWidth(420)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        self.lbl_hdr = QLabel(tr("insp.header"))
        self.lbl_hdr.setStyleSheet("font-size: 13px; font-weight: bold; color: #93c5fd; background: transparent; border: none;")
        hdr.addWidget(self.lbl_hdr)
        hdr.addStretch()
        self.btn_close = QPushButton("✕")
        self.btn_close.setFixedSize(24, 24)
        self.btn_close.setToolTip(tr("insp.close_tip"))
        self.btn_close.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #9ca3af; font-weight: bold; padding: 0px; }"
            "QPushButton:hover { color: #ffffff; background: #2d2d38; border-radius: 4px; }"
        )
        self.btn_close.clicked.connect(self.close_requested.emit)
        hdr.addWidget(self.btn_close)
        root.addLayout(hdr)

        # Scrollable content
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        content = QWidget()
        content.setStyleSheet("background: transparent;")
        self.body_layout = QVBoxLayout(content)
        self.body_layout.setContentsMargins(0, 0, 4, 0)
        self.body_layout.setSpacing(10)

        # Preview image box
        self.lbl_preview = QLabel(tr("insp.empty_preview"))
        self.lbl_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_preview.setFixedHeight(192)
        self.lbl_preview.setStyleSheet(
            "QLabel { background-color: #0e0e13; border: 1px solid #262630; border-radius: 8px; color: #6b7280; padding: 6px; }"
        )
        self.body_layout.addWidget(self.lbl_preview)

        # Title & Meta
        self.lbl_title = QLabel(tr("insp.empty_title"))
        self.lbl_title.setWordWrap(True)
        self.lbl_title.setStyleSheet("font-size: 13px; font-weight: bold; color: #f3f4f6; background: transparent;")
        self.body_layout.addWidget(self.lbl_title)

        self.lbl_rating = QLabel("")
        self.lbl_rating.setVisible(False)
        self.body_layout.addWidget(self.lbl_rating)

        self.lbl_meta = QLabel("")
        self.lbl_meta.setWordWrap(True)
        self.lbl_meta.setStyleSheet("font-size: 12px; color: #9ca3af; background: transparent;")
        self.body_layout.addWidget(self.lbl_meta)

        # Quick action buttons
        act_row = QHBoxLayout()
        act_row.setSpacing(6)
        self.btn_fav = QPushButton(tr("insp.btn_fav"))
        self.btn_fav.setStyleSheet("padding: 5px 8px; font-size: 12px;")
        self.btn_fav.clicked.connect(self._on_fav_clicked)
        act_row.addWidget(self.btn_fav)

        self.btn_primary = QPushButton(tr("insp.btn_lightbox"))
        self.btn_primary.setStyleSheet("padding: 5px 8px; font-size: 12px;")
        self.btn_primary.clicked.connect(self._on_primary_clicked)
        act_row.addWidget(self.btn_primary)

        self.btn_explorer = QPushButton(tr("insp.btn_folder"))
        self.btn_explorer.setStyleSheet("padding: 5px 8px; font-size: 12px;")
        self.btn_explorer.clicked.connect(self._on_explorer_clicked)
        act_row.addWidget(self.btn_explorer)
        self.body_layout.addLayout(act_row)

        # Tags section
        self.tags_container = QWidget()
        self.tags_container.setStyleSheet("background: transparent;")
        self.tags_outer_layout = QVBoxLayout(self.tags_container)
        self.tags_outer_layout.setContentsMargins(0, 4, 0, 0)
        self.tags_outer_layout.setSpacing(8)
        self.body_layout.addWidget(self.tags_container)

        self.body_layout.addStretch()
        scroll.setWidget(content)
        root.addWidget(scroll)

        self.clear_inspection()

    def _clear_tags_container(self):
        while self.tags_outer_layout.count():
            item = self.tags_outer_layout.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _add_tag_group(self, heading, tags_list, prefix, bg_hex, border_hex, text_hex, max_items=24):
        if not tags_list:
            return
        group_widget = QWidget()
        group_widget.setStyleSheet("background: transparent;")
        gl = QVBoxLayout(group_widget)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(5)

        lbl = QLabel(heading)
        lbl.setStyleSheet("font-size: 11px; font-weight: bold; color: #9ca3af; background: transparent;")
        gl.addWidget(lbl)

        chips_host = QWidget()
        chips_host.setStyleSheet("background: transparent;")
        fl = FlowLayout(chips_host, margin=0, h_spacing=5, v_spacing=5)
        chip_css = (
            f"QPushButton {{ background-color: {bg_hex}; border: 1px solid {border_hex}; "
            f"border-radius: 10px; padding: 2px 8px; color: {text_hex}; font-size: 11px; font-weight: 600; }}"
            f"QPushButton:hover {{ border: 1px solid #ffffff; color: #ffffff; }}"
        )
        for t in tags_list[:max_items]:
            tag_name = t[0] if isinstance(t, (tuple, list)) else str(t)
            if not tag_name or tag_name == "__none__":
                continue
            btn = QPushButton(tag_name.replace("_", " "))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(tr("insp.chip_tip", query=f"{prefix}{tag_name}"))
            btn.setStyleSheet(chip_css)
            query = f"{prefix}{tag_name}"
            btn.clicked.connect(lambda _checked=False, q=query: self.tag_clicked.emit(q))
            fl.addWidget(btn)
        if len(tags_list) > max_items:
            more = QLabel(tr("insp.more", count=len(tags_list) - max_items))
            more.setStyleSheet("font-size: 11px; color: #6b7280; padding: 2px 4px;")
            fl.addWidget(more)

        gl.addWidget(chips_host)
        self.tags_outer_layout.addWidget(group_widget)

    def retranslate_ui(self):
        self.lbl_hdr.setText(tr("insp.header"))
        self.btn_close.setToolTip(tr("insp.close_tip"))
        if self.current_mode == "file" and self.current_path:
            self.inspect_file(self.current_path, icon=getattr(self, "_last_icon", None), db_file=self.db_file)
        elif self.current_mode == "folder" and self._last_folder_args:
            self.inspect_folder(*self._last_folder_args)
        else:
            self.clear_inspection()

    def clear_inspection(self):
        self.current_mode = None
        self.current_path = None
        self.current_artist_name = None
        self._last_icon = None
        self._last_folder_args = None
        self.lbl_preview.setPixmap(QPixmap())
        self.lbl_preview.setText(tr("insp.empty_preview"))
        self.lbl_title.setText(tr("insp.empty_title"))
        self.lbl_rating.setVisible(False)
        self.lbl_meta.setText(tr("insp.empty_meta"))
        self.btn_fav.setVisible(False)
        self.btn_primary.setVisible(False)
        self.btn_explorer.setVisible(False)
        self._clear_tags_container()

    def _set_preview_pixmap(self, pix):
        if pix and not pix.isNull():
            scaled = pix.scaled(
                238, 180,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.lbl_preview.setText("")
            self.lbl_preview.setPixmap(scaled)
        else:
            self.lbl_preview.setPixmap(QPixmap())
            self.lbl_preview.setText(tr("insp.no_preview"))

    def inspect_file(self, file_path, icon=None, db_file=None):
        from pixkura.data.database import get_file_tags

        self.current_mode = "file"
        self.current_path = file_path
        self.current_artist_name = None
        self._last_icon = icon
        self._last_folder_args = None
        active_db = db_file or self.db_file

        fname = os.path.basename(file_path) if file_path else ""
        self.lbl_title.setText(fname or tr("insp.unknown_file"))

        # Preview: try cached thumbnail from icon first, or load file thumbnail safely
        pix = None
        if icon is not None and not icon.isNull():
            pix = icon.pixmap(240, 240)
        if (pix is None or pix.isNull()) and file_path and os.path.exists(file_path):
            p = QPixmap(file_path)
            if not p.isNull():
                pix = p
        self._set_preview_pixmap(pix)

        # File stats
        meta_parts = []
        date_parts = []
        if file_path and os.path.exists(file_path):
            try:
                st = os.stat(file_path)
                meta_parts.append(f"📦 {format_size(st.st_size)}")
                m_str = format_timestamp(st.st_mtime)
                c_str = format_timestamp(get_file_ctime(st))
                if m_str:
                    date_parts.append(tr("insp.modified", ts=m_str))
                if c_str:
                    date_parts.append(tr("insp.created", ts=c_str))
            except Exception:
                pass
            ext = os.path.splitext(file_path)[1].lower()
            if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"):
                try:
                    from PIL import Image
                    with Image.open(file_path) as im:
                        meta_parts.append(f"📐 {im.width}×{im.height}")
                except Exception:
                    pass
            parent_name = os.path.basename(os.path.dirname(file_path))
            if parent_name:
                meta_parts.append(f"📁 {parent_name}")
        meta_lines = []
        if meta_parts:
            meta_lines.append("  •  ".join(meta_parts))
        if date_parts:
            meta_lines.extend(date_parts)
        self.lbl_meta.setText("\n".join(meta_lines) if meta_lines else (file_path or ""))

        # Tags & Rating from DB
        tags = get_file_tags(active_db, file_path) if file_path else {}
        has_rating = any(cat in (5, 9) for _, cat, _ in (tags or {}).get("all", []))
        rating = (tags or {}).get("rating") if has_rating else None
        is_fav = bool((tags or {}).get("is_favorite"))

        if rating:
            r_low = str(rating).lower()
            if r_low == "general":
                self.lbl_rating.setText(tr("insp.rating_general"))
                self.lbl_rating.setStyleSheet(
                    "background: #064e3b; color: #a7f3d0; border: 1px solid #10b981; border-radius: 6px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
            elif r_low == "sensitive":
                self.lbl_rating.setText(tr("insp.rating_sensitive"))
                self.lbl_rating.setStyleSheet(
                    "background: #78350f; color: #fde68a; border: 1px solid #f59e0b; border-radius: 6px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
            else:
                self.lbl_rating.setText(tr("insp.rating_nsfw", rating=r_low.title()))
                self.lbl_rating.setStyleSheet(
                    "background: #7f1d1d; color: #fecaca; border: 1px solid #ef4444; border-radius: 6px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
            self.lbl_rating.setVisible(True)
        else:
            self.lbl_rating.setVisible(False)

        self.btn_fav.setVisible(True)
        self.btn_fav.setText(tr("insp.btn_favorited") if is_fav else tr("insp.btn_fav"))
        self.btn_primary.setVisible(True)
        self.btn_primary.setText(tr("insp.btn_lightbox"))
        self.btn_explorer.setVisible(True)
        self.btn_explorer.setText(tr("insp.btn_folder"))

        self._clear_tags_container()
        chars = (tags or {}).get("characters") or []
        series = (tags or {}).get("series") or []
        custom = (tags or {}).get("custom") or []
        general = (tags or {}).get("general") or []

        self._add_tag_group(tr("insp.grp_chars"), chars, "char:", "#312e81", "#6366f1", "#e0e7ff", max_items=12)
        self._add_tag_group(tr("insp.grp_series"), series, "series:", "#064e3b", "#10b981", "#d1fae5", max_items=8)
        self._add_tag_group(tr("insp.grp_custom"), custom, "tag:", "#78350f", "#f59e0b", "#fef3c7", max_items=12)
        self._add_tag_group(tr("insp.grp_general"), general, "tag:", "#1f2937", "#4b5563", "#e5e7eb", max_items=24)

        if not (chars or series or custom or general):
            empty = QLabel(tr("insp.no_tags"))
            empty.setStyleSheet("font-size: 12px; color: #6b7280; padding: 4px 0px;")
            self.tags_outer_layout.addWidget(empty)

    def inspect_folder(self, folder_path, artist_id, display_name, file_count=0, icon=None, mtime=0.0, ctime=0.0):
        self.current_mode = "folder"
        self.current_path = folder_path
        self.current_artist_name = display_name or str(artist_id)
        self._last_folder_args = (folder_path, artist_id, display_name, file_count, icon, mtime, ctime)

        self.lbl_title.setText(self.current_artist_name)
        self.lbl_rating.setVisible(False)
        if (not mtime or not ctime) and folder_path and os.path.isdir(folder_path):
            try:
                st = os.stat(folder_path)
                if not mtime:
                    mtime = st.st_mtime
                if not ctime:
                    ctime = get_file_ctime(st)
            except Exception:
                pass
        meta_lines = [tr("insp.folder_meta", aid=artist_id, count=file_count)]
        m_str = format_timestamp(mtime)
        c_str = format_timestamp(ctime)
        if m_str:
            meta_lines.append(tr("insp.modified", ts=m_str))
        if c_str:
            meta_lines.append(tr("insp.created", ts=c_str))
        self.lbl_meta.setText("\n".join(meta_lines))

        pix = icon.pixmap(240, 240) if (icon is not None and not icon.isNull()) else None
        self._set_preview_pixmap(pix)

        self.btn_fav.setVisible(False)
        self.btn_primary.setVisible(True)
        self.btn_primary.setText(tr("insp.btn_ai_scan"))
        self.btn_explorer.setVisible(True)
        self.btn_explorer.setText(tr("insp.btn_explorer"))

        self._clear_tags_container()
        self._add_tag_group(
            tr("insp.grp_quick_filter"),
            [str(artist_id)],
            "artist:",
            "#1e3a8a",
            "#3b82f6",
            "#dbeafe",
            max_items=1,
        )

    def _on_fav_clicked(self):
        if self.current_mode == "file" and self.current_path:
            self.favorite_toggled.emit(self.current_path)

    def _on_primary_clicked(self):
        if self.current_mode == "file" and self.current_path:
            self.open_lightbox_requested.emit(self.current_path)
        elif self.current_mode == "folder" and self.current_path:
            self.scan_folder_requested.emit(self.current_path, self.current_artist_name or "")

    def _on_explorer_clicked(self):
        if self.current_path and os.path.exists(self.current_path):
            show_in_file_manager(self.current_path)
