"""Lightbox metadata sidebar, favorites, custom tags & actions mixin."""
import html
import logging
import os
import re
import subprocess
import sys
from collections import OrderedDict

from PIL import Image
try:
    import cv2
except ImportError:
    cv2 = None

from PyQt6.QtCore import (
    QEvent, QObject, QPoint, QPointF, QRectF, QRunnable, QSize, Qt,
    QThreadPool, QTimer, QUrl, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import (
    QBrush, QColor, QDesktopServices, QFont, QIcon, QImage, QKeySequence,
    QMouseEvent, QMovie, QPainter, QPen, QPixmap, QShortcut, QTransform,
    QWheelEvent,
)
from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
from PyQt6.QtMultimediaWidgets import QVideoWidget
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QPushButton, QScrollArea, QSizePolicy, QSlider, QStackedWidget,
    QVBoxLayout, QWidget,
)

from pixkura.core.config import (
    ALL_MEDIA_EXT, DB_FILE, EXT_GIF, EXT_IMG, EXT_VID, EXT_ZIP,
    MAX_UGOIRA_FRAME_BYTES, MAX_UGOIRA_FRAMES, MAX_UGOIRA_TOTAL_BYTES,
    load_app_config, update_app_config,
)
from pixkura.core.i18n import (
    register_language_listener, tr, unregister_language_listener,
)
from pixkura.core.utils import (
    format_size, load_media_thumbnail, make_thumbnail_rgb, safe_single_shot,
    show_in_file_manager,
)
from pixkura.data.database import (
    add_custom_file_tag, get_file_tags, is_file_favorite, remove_file_tag,
    toggle_file_favorite,
)
from pixkura.ui.lightbox.canvas import (
    VideoDisplayWidget, ZoomableImageLabel, _LightboxImagePreloader,
    _PreloadSignals, extract_pixiv_illust_id, format_time_ms,
)
from pixkura.ui.widgets.common import FlowLayout, MinimizableDialog


class LightboxSidebarMixin:
    def setup_sidebar(self):
        sidebar_layout = QVBoxLayout(self.sidebar_frame)
        sidebar_layout.setContentsMargins(16, 16, 16, 16)
        sidebar_layout.setSpacing(10)

        self.lbl_sidebar_title = QLabel(tr("lb.sidebar_title"))
        self.lbl_sidebar_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #60a5fa;")
        sidebar_layout.addWidget(self.lbl_sidebar_title)

        self.lbl_rating_badge = QLabel(tr("lb.rating_unknown"))
        self.lbl_rating_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_rating_badge.setStyleSheet("""
            background-color: #1f2937;
            color: #9ca3af;
            border-radius: 6px;
            padding: 6px;
            font-size: 13px;
            font-weight: bold;
        """)
        sidebar_layout.addWidget(self.lbl_rating_badge)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content_w = QWidget()
        self.content_layout = QVBoxLayout(content_w)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(6)

        self.lbl_filesize = QLabel(tr("lb.filesize_init"))
        self.lbl_filesize.setStyleSheet("color: #d1d5db; font-size: 12px;")
        self.content_layout.addWidget(self.lbl_filesize)

        self.hdr_chars = QLabel(tr("lb.hdr_chars"))
        self.hdr_chars.setProperty("class", "section-hdr")
        self.content_layout.addWidget(self.hdr_chars)
        self.chars_chips_widget = QWidget()
        self.chars_chips_layout = FlowLayout(self.chars_chips_widget, margin=0, h_spacing=5, v_spacing=5)
        self.content_layout.addWidget(self.chars_chips_widget)
        self.lbl_chars = QLabel(tr("common.none"))
        self.lbl_chars.setWordWrap(True)
        self.lbl_chars.setStyleSheet("color: #6b7280; font-size: 12px;")
        self.content_layout.addWidget(self.lbl_chars)

        self.hdr_series = QLabel(tr("lb.hdr_series"))
        self.hdr_series.setProperty("class", "section-hdr")
        self.content_layout.addWidget(self.hdr_series)
        self.series_chips_widget = QWidget()
        self.series_chips_layout = FlowLayout(self.series_chips_widget, margin=0, h_spacing=5, v_spacing=5)
        self.content_layout.addWidget(self.series_chips_widget)
        self.lbl_series = QLabel(tr("common.none"))
        self.lbl_series.setWordWrap(True)
        self.lbl_series.setStyleSheet("color: #6b7280; font-size: 12px;")
        self.content_layout.addWidget(self.lbl_series)

        self.hdr_custom = QLabel(tr("lb.hdr_custom"))
        self.hdr_custom.setProperty("class", "section-hdr")
        self.content_layout.addWidget(self.hdr_custom)
        self.custom_chips_widget = QWidget()
        self.custom_chips_layout = FlowLayout(self.custom_chips_widget, margin=0, h_spacing=5, v_spacing=5)
        self.content_layout.addWidget(self.custom_chips_widget)
        self.lbl_custom_tags = QLabel(tr("lb.none_ital"))
        self.lbl_custom_tags.setWordWrap(True)
        self.lbl_custom_tags.setStyleSheet("color: #6b7280; font-size: 12px;")
        self.content_layout.addWidget(self.lbl_custom_tags)

        self.hdr_tags = QLabel(tr("lb.hdr_tags"))
        self.hdr_tags.setProperty("class", "section-hdr")
        self.content_layout.addWidget(self.hdr_tags)
        self.general_chips_widget = QWidget()
        self.general_chips_layout = FlowLayout(self.general_chips_widget, margin=0, h_spacing=4, v_spacing=4)
        self.content_layout.addWidget(self.general_chips_widget)
        self.lbl_tags = QLabel(tr("common.none"))
        self.lbl_tags.setWordWrap(True)
        self.lbl_tags.setStyleSheet("color: #6b7280; font-size: 11px;")
        self.content_layout.addWidget(self.lbl_tags)

        self.content_layout.addStretch()
        scroll.setWidget(content_w)
        sidebar_layout.addWidget(scroll, 1)

        # Add Custom Tag Input Row
        custom_tag_row = QHBoxLayout()
        custom_tag_row.setSpacing(6)
        self.input_custom_tag = QLineEdit()
        self.input_custom_tag.setPlaceholderText(tr("lb.custom_tag_ph"))
        self.input_custom_tag.setStyleSheet("""
            QLineEdit {
                background-color: #1e1e2a;
                color: #f3f4f6;
                border: 1px solid #323244;
                border-radius: 6px;
                padding: 5px 8px;
                font-size: 12px;
            }
            QLineEdit:focus { border-color: #3b82f6; }
        """)
        self.input_custom_tag.returnPressed.connect(self.on_add_custom_tag)
        self.btn_add_tag = QPushButton(tr("lb.btn_add"))
        self.btn_add_tag.setProperty("class", "action-btn")
        self.btn_add_tag.clicked.connect(self.on_add_custom_tag)
        custom_tag_row.addWidget(self.input_custom_tag, 1)
        custom_tag_row.addWidget(self.btn_add_tag)
        sidebar_layout.addLayout(custom_tag_row)

        # Action Buttons
        self.btn_copy_tags = QPushButton(tr("lb.btn_copy_tags"))
        self.btn_copy_tags.setProperty("class", "action-btn")
        self.btn_copy_tags.clicked.connect(self.copy_tags)
        sidebar_layout.addWidget(self.btn_copy_tags)

        self.btn_explorer = QPushButton(tr("lb.btn_explorer"))
        self.btn_explorer.setProperty("class", "action-btn")
        self.btn_explorer.clicked.connect(self.open_explorer)
        sidebar_layout.addWidget(self.btn_explorer)

    def toggle_sidebar(self):
        self.sidebar_frame.setVisible(not self.sidebar_frame.isVisible())
        QTimer.singleShot(0, self._reposition_floating_nav)

    def toggle_current_favorite(self):
        """Toggles favorite status for the currently displayed file."""
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        path = self.file_paths[self.current_idx]
        is_fav = toggle_file_favorite(self.db_file, path)
        self._update_favorite_button_ui(is_fav)
        self.img_view.show_hud(tr("lb.hud_fav_on") if is_fav else tr("lb.hud_fav_off"))

    def _update_favorite_button_ui(self, is_fav: bool):
        if not hasattr(self, 'btn_favorite') or not self.btn_favorite:
            return
        if is_fav:
            self.btn_favorite.setText(tr("lb.btn_fav_on"))
            self.btn_favorite.setStyleSheet("""
                background-color: #b45309;
                color: #fef3c7;
                border: 1px solid #f59e0b;
                border-radius: 6px;
                padding: 5px 10px;
                font-weight: bold;
                font-size: 12px;
            """)
        else:
            self.btn_favorite.setText(tr("lb.btn_fav_off"))
            self.btn_favorite.setStyleSheet("")

    def on_add_custom_tag(self):
        """Adds a custom user tag to the current file and refreshes metadata."""
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        raw_tag = self.input_custom_tag.text().strip()
        if not raw_tag:
            return
        path = self.file_paths[self.current_idx]
        if add_custom_file_tag(self.db_file, path, raw_tag):
            self.input_custom_tag.clear()
            self.load_metadata(path)
            self.img_view.show_hud(tr("lb.hud_tag_add", tag=raw_tag))

    def on_remove_custom_tag(self, tag_name: str):
        """Removes a custom tag from the current file and refreshes metadata."""
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        path = self.file_paths[self.current_idx]
        if remove_file_tag(self.db_file, path, tag_name):
            self.load_metadata(path)
            self.img_view.show_hud(tr("lb.hud_tag_del", tag=tag_name))

    def _emit_tag_search(self, query: str):
        """Emits tag search query back to main window and closes Lightbox smoothly."""
        self.tag_search_requested.emit(query)
        self.accept()

    def _populate_tag_chips(self, host_widget, flow_layout, fallback_label, items, prefix, bg_hex, border_hex, text_hex, removable=False, max_items=35):
        flow_layout.clear_widgets()
        valid = [it for it in (items or []) if it and str(it[0]) != "__none__"]
        if not valid:
            host_widget.setVisible(False)
            fallback_label.setVisible(True)
            return

        host_widget.setVisible(True)
        fallback_label.setVisible(False)
        chip_css = (
            f"QPushButton {{ background-color: {bg_hex}; border: 1px solid {border_hex}; "
            f"border-radius: 10px; padding: 2px 8px; color: {text_hex}; font-size: 11px; font-weight: 600; }}"
            f"QPushButton:hover {{ border: 1px solid #ffffff; color: #ffffff; }}"
        )
        del_css = (
            "QPushButton { background-color: #78350f; border: 1px solid #f59e0b; border-left: none; "
            "border-top-right-radius: 10px; border-bottom-right-radius: 10px; padding: 2px 6px; "
            "color: #fde68a; font-size: 11px; font-weight: bold; }"
            "QPushButton:hover { background-color: #dc2626; border-color: #ef4444; color: #ffffff; }"
        )

        for entry in valid[:max_items]:
            tag_name = str(entry[0])
            conf = entry[1] if len(entry) > 1 else None
            disp = tag_name.replace("_", " ")
            if prefix in ("char:", "series:"):
                disp = disp.title()
            tip = tr("lb.chip_tip", query=f"{prefix}{tag_name}")
            if isinstance(conf, (int, float)) and not removable:
                tip += f" ({int(conf * 100)}%)"

            if removable:
                pair = QWidget(host_widget)
                pl = QHBoxLayout(pair)
                pl.setContentsMargins(0, 0, 0, 0)
                pl.setSpacing(0)
                btn_tag = QPushButton(f"#{disp}", pair)
                btn_tag.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_tag.setToolTip(tip)
                btn_tag.setStyleSheet(
                    f"QPushButton {{ background-color: {bg_hex}; border: 1px solid {border_hex}; "
                    f"border-top-left-radius: 10px; border-bottom-left-radius: 10px; padding: 2px 7px; "
                    f"color: {text_hex}; font-size: 11px; font-weight: 600; }}"
                    f"QPushButton:hover {{ border: 1px solid #ffffff; color: #ffffff; }}"
                )
                btn_tag.clicked.connect(lambda _c=False, q=f"{prefix}{tag_name}": self._emit_tag_search(q))
                btn_del = QPushButton("×", pair)
                btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_del.setToolTip(tr("lb.del_chip_tip", tag=tag_name))
                btn_del.setStyleSheet(del_css)
                btn_del.clicked.connect(lambda _c=False, t=tag_name: self.on_remove_custom_tag(t))
                pl.addWidget(btn_tag)
                pl.addWidget(btn_del)
                pair.adjustSize()
                flow_layout.addWidget(pair)
            else:
                btn = QPushButton(disp, host_widget)
                btn.setAutoDefault(False)
                btn.setDefault(False)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.setToolTip(tip)
                btn.setStyleSheet(chip_css)
                btn.adjustSize()
                btn.clicked.connect(lambda _c=False, q=f"{prefix}{tag_name}": self._emit_tag_search(q))
                flow_layout.addWidget(btn)

        flow_layout.activate()
        host_widget.updateGeometry()

    def load_metadata(self, path):
        """Fetches AI tags, character, series, favorite, and custom tag metadata from SQLite database."""
        tags_info = get_file_tags(self.db_file, path)
        is_fav = bool(tags_info.get('is_favorite')) if tags_info else is_file_favorite(self.db_file, path)
        self._update_favorite_button_ui(is_fav)

        custom_list = tags_info.get('custom', []) if tags_info else []
        if hasattr(self, 'lbl_custom_tags'):
            if custom_list:
                self.lbl_custom_tags.setText(", ".join([f"<b>#{html.escape(str(c[0]))}</b>" for c in custom_list]))
            else:
                self.lbl_custom_tags.setText(tr("lb.none_ital"))
        if hasattr(self, 'custom_chips_layout'):
            self._populate_tag_chips(
                self.custom_chips_widget, self.custom_chips_layout, self.lbl_custom_tags,
                custom_list, "tag:", "#78350f", "#f59e0b", "#fef3c7", removable=True, max_items=20
            )

        if not tags_info or not tags_info.get('all'):
            self.lbl_rating_badge.setText(tr("lb.rating_not_scanned"))
            self.lbl_rating_badge.setStyleSheet("background-color: #1f2937; color: #9ca3af; border-radius: 6px; padding: 6px; font-weight: bold;")
            self.lbl_chars.setText(tr("lb.none_ai"))
            self.lbl_series.setText(tr("lb.none_ital"))
            self.lbl_tags.setText(tr("lb.none_ital"))
            if hasattr(self, 'chars_chips_layout'):
                self._populate_tag_chips(self.chars_chips_widget, self.chars_chips_layout, self.lbl_chars, [], "char:", "#312e81", "#6366f1", "#e0e7ff")
                self._populate_tag_chips(self.series_chips_widget, self.series_chips_layout, self.lbl_series, [], "series:", "#064e3b", "#10b981", "#d1fae5")
                self._populate_tag_chips(self.general_chips_widget, self.general_chips_layout, self.lbl_tags, [], "tag:", "#1f2937", "#4b5563", "#e5e7eb")
            self.current_tags = [c[0] for c in custom_list]
            return

        has_rating = bool(tags_info) and any(cat in (5, 9) for _, cat, _ in tags_info.get('all', []))
        if not has_rating:
            self.lbl_rating_badge.setText(tr("lb.rating_not_scanned"))
            self.lbl_rating_badge.setStyleSheet("background-color: #1f2937; color: #9ca3af; border-radius: 6px; padding: 6px; font-weight: bold;")
        else:
            rating = tags_info.get('rating', 'unknown')
            if rating == 'general':
                self.lbl_rating_badge.setText(tr("lb.rating_general"))
                self.lbl_rating_badge.setStyleSheet("background-color: #064e3b; color: #34d399; border-radius: 6px; padding: 6px; font-weight: bold;")
            elif rating in ('sensitive', 'ecchi'):
                self.lbl_rating_badge.setText(tr("lb.rating_sensitive"))
                self.lbl_rating_badge.setStyleSheet("background-color: #78350f; color: #fbbf24; border-radius: 6px; padding: 6px; font-weight: bold;")
            elif rating in ('questionable', 'explicit', 'r18'):
                self.lbl_rating_badge.setText(tr("lb.rating_explicit"))
                self.lbl_rating_badge.setStyleSheet("background-color: #7f1d1d; color: #f87171; border-radius: 6px; padding: 6px; font-weight: bold;")
            else:
                self.lbl_rating_badge.setText(tr("lb.rating_fmt", rating=html.escape(str(rating).upper())))
                self.lbl_rating_badge.setStyleSheet("background-color: #1f2937; color: #9ca3af; border-radius: 6px; padding: 6px; font-weight: bold;")

        chars = tags_info.get('characters', [])
        if chars:
            c_lines = [f"• <b>{html.escape(c[0].replace('_', ' ').title())}</b> ({int(c[1]*100)}%)" for c in chars]
            self.lbl_chars.setText("<br>".join(c_lines))
        else:
            self.lbl_chars.setText(tr("lb.none_detected"))
        if hasattr(self, 'chars_chips_layout'):
            self._populate_tag_chips(
                self.chars_chips_widget, self.chars_chips_layout, self.lbl_chars,
                chars, "char:", "#312e81", "#6366f1", "#e0e7ff", max_items=16
            )

        series = tags_info.get('series', [])
        if series:
            s_lines = [f"• <b>{html.escape(s[0].replace('_', ' ').title())}</b> ({int(s[1]*100)}%)" for s in series]
            self.lbl_series.setText("<br>".join(s_lines))
        else:
            self.lbl_series.setText(tr("lb.none_detected"))
        if hasattr(self, 'series_chips_layout'):
            self._populate_tag_chips(
                self.series_chips_widget, self.series_chips_layout, self.lbl_series,
                series, "series:", "#064e3b", "#10b981", "#d1fae5", max_items=10
            )

        custom_names = {str(c[0]) for c in custom_list}
        gen = [g for g in tags_info.get('general', []) if str(g[0]) not in custom_names]
        if gen:
            gen_names = [f"{html.escape(str(g[0]))} ({int(g[1]*100)}%)" for g in gen[:40]]
            self.lbl_tags.setText(", ".join(gen_names))
        else:
            self.lbl_tags.setText(tr("lb.none_ital"))
        if hasattr(self, 'general_chips_layout'):
            self._populate_tag_chips(
                self.general_chips_widget, self.general_chips_layout, self.lbl_tags,
                gen, "tag:", "#1f2937", "#4b5563", "#e5e7eb", max_items=35
            )

        self.current_tags = [t[0] for t in tags_info.get('all', []) if t[0] not in ('__none__', 'favorite')]

    def copy_tags(self):
        """Copies all AI tags to system clipboard."""
        if hasattr(self, 'current_tags') and self.current_tags:
            tag_str = ", ".join(self.current_tags)
            QApplication.clipboard().setText(tag_str)
            self.btn_copy_tags.setText(tr("lb.btn_copied"))
            safe_single_shot(1500, self.btn_copy_tags, lambda: self.btn_copy_tags.setText(tr("lb.btn_copy_tags")))

    def open_explorer(self):
        """Selects current file in Windows File Explorer or native file manager."""
        if self.file_paths and 0 <= self.current_idx < len(self.file_paths):
            p = self.file_paths[self.current_idx]
            if show_in_file_manager(p):
                if hasattr(self, 'btn_explorer') and self.btn_explorer:
                    self.btn_explorer.setText(tr("lb.btn_opening"))
                    safe_single_shot(1200, self.btn_explorer, lambda: self.btn_explorer.setText(tr("lb.btn_explorer")))

    def open_on_pixiv(self):
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        illust_id = extract_pixiv_illust_id(self.file_paths[self.current_idx])
        if illust_id:
            url = f"https://www.pixiv.net/artworks/{illust_id}"
            QDesktopServices.openUrl(QUrl(url))
            self.img_view.show_hud(tr("lb.hud_pixiv", id=illust_id))
