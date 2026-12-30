"""Search parsing, rating locks, filter chips, and sorting mixin."""
import html
import io
import json
import logging
import os
import shlex
import sqlite3
import sys
import time
from collections import OrderedDict

from PyQt6.QtCore import (
    QEvent, QPoint, QSize, QStringListModel, Qt, QThreadPool, QTimer, QUrl,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QAction, QColor, QDesktopServices, QIcon, QImage, QKeySequence, QPixmap,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QCompleter, QDialog, QFileDialog,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListView, QMainWindow, QMenu,
    QMessageBox, QProgressBar, QPushButton, QRadioButton, QSlider, QSplitter,
    QStackedWidget, QTextEdit, QToolButton, QVBoxLayout, QWidget,
)

from pixkura.core.paths import ICON_ICO
from pixkura.core.config import (
    ALL_MEDIA_EXT, AppConfig, CONFIG_FILE,
)
from pixkura.core.i18n import (
    TRANSLATIONS, get_language, init_language_from_config,
    register_language_listener, set_language, tr, unregister_language_listener,
)
from pixkura.core.utils import (
    add_indicator, format_size, get_file_ctime, load_media_thumbnail,
    make_thumbnail_rgb, overlay_avatar_on_grid, safe_single_shot,
    show_in_file_manager,
)
from pixkura.data.database import (
    DatabaseSetup, get_all_characters, get_all_search_suggestions,
    get_all_series, get_file_tags, is_file_favorite, set_files_favorite,
    toggle_file_favorite,
)
from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog
from pixkura.ui.dialogs.corrupt_file import CorruptFileDialog
from pixkura.ui.dialogs.dataset_exporter import DatasetExporterDialog
from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog
from pixkura.ui.dialogs.duplicate_finder import DuplicateFinderDialog
from pixkura.ui.dialogs.relocate_library import RelocateLibraryDialog
from pixkura.ui.models.thumbnail_model import ThumbnailListModel
from pixkura.ui.style_sheet import DARK_STYLESHEET
from pixkura.ui.widgets.common import FlowLayout, LoadingOverlay
from pixkura.ui.widgets.quick_inspector import QuickInspectorPanel
from pixkura.ui.widgets.virtual_grid import ThumbnailItemDelegate, VirtualGridView
from pixkura.workers import (
    ApiFetcherWorker, BackgroundThumbnailPreloader, BooruNameUpdateWorker,
    DatabaseOptimizerWorker, FolderCacheScanner, ImageLoaderWorker,
    PixivDownloaderWorker, StreamScanner, ThumbnailGeneratorWorker,
    close_all_thread_local_conns,
)

import pixkura.ui.main_window as _mw


class MainWindowFilterMixin:
    def toggle_sfw_lock(self, checked):
        if checked:
            if hasattr(self, 'btn_nsfw_lock') and self.btn_nsfw_lock.isChecked():
                self.btn_nsfw_lock.blockSignals(True)
                self.btn_nsfw_lock.setChecked(False)
                self.btn_nsfw_lock.setText(tr("main.btn_nsfw"))
                self.btn_nsfw_lock.blockSignals(False)
            self.btn_sfw_lock.setText(tr("main.btn_sfw_only"))
            idx = self.rating_filter.findData("SFW")
            self.rating_filter.blockSignals(True)
            if idx >= 0:
                self.rating_filter.setCurrentIndex(idx)
            self.rating_filter.setEnabled(False)
            self.rating_filter.blockSignals(False)
            self.status_bar.showMessage(tr("main.status_sfw_on"), 3500)
        else:
            self.btn_sfw_lock.setText(tr("main.btn_sfw"))
            self.rating_filter.blockSignals(True)
            self.rating_filter.setEnabled(True)
            if self.rating_filter.currentData() == "SFW":
                self.rating_filter.setCurrentIndex(0)
            self.rating_filter.blockSignals(False)
            self.status_bar.showMessage(tr("main.status_sfw_off"), 2500)

        self.update_active_filter_chips()
        if checked and self.rb_folders.isChecked() and self.current_folder:
            self.rb_all.setChecked(True)
        elif self.current_folder:
            self.perform_search()

    def toggle_nsfw_lock(self, checked):
        if checked:
            if hasattr(self, 'btn_sfw_lock') and self.btn_sfw_lock.isChecked():
                self.btn_sfw_lock.blockSignals(True)
                self.btn_sfw_lock.setChecked(False)
                self.btn_sfw_lock.setText(tr("main.btn_sfw"))
                self.btn_sfw_lock.blockSignals(False)
            self.btn_nsfw_lock.setText(tr("main.btn_nsfw_only"))
            idx = self.rating_filter.findData("NSFW")
            self.rating_filter.blockSignals(True)
            if idx >= 0:
                self.rating_filter.setCurrentIndex(idx)
            self.rating_filter.setEnabled(False)
            self.rating_filter.blockSignals(False)
            self.status_bar.showMessage(tr("main.status_nsfw_on"), 3500)
        else:
            self.btn_nsfw_lock.setText(tr("main.btn_nsfw"))
            self.rating_filter.blockSignals(True)
            self.rating_filter.setEnabled(True)
            if self.rating_filter.currentData() == "NSFW":
                self.rating_filter.setCurrentIndex(0)
            self.rating_filter.blockSignals(False)
            self.status_bar.showMessage(tr("main.status_nsfw_off"), 2500)

        self.update_active_filter_chips()
        if checked and self.rb_folders.isChecked() and self.current_folder:
            self.rb_all.setChecked(True)
        elif self.current_folder:
            self.perform_search()

    def _split_search_tokens(self, raw_text):
        text = (raw_text or "").strip()
        if not text:
            return []
        try:
            return shlex.split(text)
        except ValueError:
            return text.split()

    def _remove_search_token(self, token_index):
        tokens = self._split_search_tokens(self.search_input.text())
        if 0 <= token_index < len(tokens):
            tokens.pop(token_index)
            rebuilt = " ".join(f'"{t}"' if " " in t else t for t in tokens)
            self.search_input.setText(rebuilt)
            self.perform_search()

    def _clear_rating_chip(self):
        if hasattr(self, 'btn_sfw_lock') and self.btn_sfw_lock.isChecked():
            self.btn_sfw_lock.setChecked(False)
            return
        if hasattr(self, 'btn_nsfw_lock') and self.btn_nsfw_lock.isChecked():
            self.btn_nsfw_lock.setChecked(False)
            return
        self.rating_filter.setCurrentIndex(0)

    def update_active_filter_chips(self):
        if not hasattr(self, 'filter_chips_layout'):
            return
        self.filter_chips_layout.clear_widgets()
        chips_added = 0

        def _make_chip(label, callback, chip_style="true"):
            nonlocal chips_added
            btn = QPushButton(f"{label}  ×", self.filter_chips_bar)
            btn.setProperty("filterChip", chip_style)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if chip_style == "sfw":
                btn.setStyleSheet(
                    "QPushButton { background-color: #064e3b; border: 1px solid #10b981; border-radius: 11px; "
                    "padding: 3px 10px; color: #d1fae5; font-size: 12px; font-weight: 600; }"
                    "QPushButton:hover { background-color: #7f1d1d; border: 1px solid #f87171; color: #ffffff; }"
                )
            elif chip_style == "nsfw":
                btn.setStyleSheet(
                    "QPushButton { background-color: #7f1d1d; border: 1px solid #ef4444; border-radius: 11px; "
                    "padding: 3px 10px; color: #fee2e2; font-size: 12px; font-weight: 600; }"
                    "QPushButton:hover { background-color: #991b1b; border: 1px solid #fca5a5; color: #ffffff; }"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { background-color: #1e293b; border: 1px solid #3b82f6; border-radius: 11px; "
                    "padding: 3px 10px; color: #dbeafe; font-size: 12px; font-weight: 600; }"
                    "QPushButton:hover { background-color: #7f1d1d; border: 1px solid #f87171; color: #ffffff; }"
                )
            btn.adjustSize()
            btn.clicked.connect(callback)
            self.filter_chips_layout.addWidget(btn)
            chips_added += 1

        # 1. Search query tokens
        tokens = self._split_search_tokens(self.search_input.text())
        for idx, tok in enumerate(tokens):
            low = tok.lower()
            if low == "is:fav":
                disp = tr("main.chip_favorites")
            elif low.startswith("char:"):
                disp = f"👤 {tok}"
            elif low.startswith("series:"):
                disp = f"🎬 {tok}"
            elif low.startswith("artist:"):
                disp = f"🎨 {tok}"
            elif low.startswith("-"):
                disp = f"🚫 {tok}"
            else:
                disp = f"🔎 {tok}"
            _make_chip(disp, lambda _c=False, i=idx: self._remove_search_token(i))

        # 2. Rating / SFW / NSFW Lock
        active_rating = self.rating_filter.currentData() if hasattr(self, 'rating_filter') else 'ALL'
        if active_rating and active_rating != 'ALL':
            is_sfw = active_rating == 'SFW'
            is_nsfw = active_rating in ('NSFW', 'QUESTIONABLE', 'EXPLICIT')
            if is_sfw and self.btn_sfw_lock.isChecked():
                r_label = tr("main.chip_sfw")
            elif active_rating == 'NSFW' and hasattr(self, 'btn_nsfw_lock') and self.btn_nsfw_lock.isChecked():
                r_label = tr("main.chip_nsfw")
            else:
                r_label = self.rating_filter.currentText()
            style_key = "sfw" if is_sfw else ("nsfw" if is_nsfw else "true")
            _make_chip(r_label, self._clear_rating_chip, chip_style=style_key)

        # 3. Character dropdown
        if hasattr(self, 'char_filter') and self.char_filter.currentIndex() > 0:
            _make_chip(f"👤 {self.char_filter.currentText()}", lambda _c=False: self.char_filter.setCurrentIndex(0))

        # 4. Size dropdown
        if hasattr(self, 'size_filter') and self.size_filter.currentIndex() > 0:
            _make_chip(f"📦 {self.size_filter.currentText()}", lambda _c=False: self.size_filter.setCurrentIndex(0))

        # 5. Date dropdown
        if hasattr(self, 'date_filter') and self.date_filter.currentIndex() > 0:
            df_label = tr("main.chip_created") if (hasattr(self, 'date_field_combo') and self.date_field_combo.currentData() == 'ctime') else tr("main.chip_modified")
            _make_chip(f"📅 {df_label}: {self.date_filter.currentText()}", lambda _c=False: self.date_filter.setCurrentIndex(0))

        if chips_added >= 2:
            btn_all = QPushButton(tr("main.chip_clear_all"), self.filter_chips_bar)
            btn_all.setProperty("filterChip", "clear")
            btn_all.setStyleSheet(
                "QPushButton { background-color: transparent; border: 1px solid #4b5563; border-radius: 11px; "
                "padding: 3px 10px; color: #9ca3af; font-size: 11px; font-weight: 600; }"
                "QPushButton:hover { background-color: #374151; border: 1px solid #9ca3af; color: #ffffff; }"
            )
            btn_all.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_all.adjustSize()
            btn_all.clicked.connect(self.clear_search)
            self.filter_chips_layout.addWidget(btn_all)

        self.filter_chips_bar.setVisible(chips_added > 0)
        if chips_added > 0:
            self.filter_chips_layout.activate()
            self.filter_chips_bar.updateGeometry()

    def show_search_help_dialog(self):
        from pixkura.ui.dialogs.search_help import SearchHelpDialog
        dlg = SearchHelpDialog(self, on_apply_query=self.apply_search_query_from_help)
        dlg.exec()

    def apply_search_query_from_help(self, query_text):
        self.search_input.setText(query_text)
        if self.rb_folders.isChecked():
            self.rb_all.setChecked(True)
        else:
            self.perform_search()

    def perform_search(self):
        raw_text = self.search_input.text().strip()
        from pixkura.data.query_parser import parse_search_query
        parsed_q = parse_search_query(raw_text)

        if hasattr(self, 'stacked_widget') and self.stacked_widget.currentWidget() == self.page_detail:
            self.btn_back.setVisible(False)
            self.path_input.setText(self.current_folder)
            if hasattr(self, 'list_detail'):
                self.list_detail.clear_selection()
            self.stacked_widget.setCurrentWidget(self.page_folders if self.rb_folders.isChecked() else self.page_files)
            self._sync_selection_ui_for_current_page()

        active_rating = 'ALL'
        if hasattr(self, 'rating_filter'):
            active_rating = self.rating_filter.currentData() or 'ALL'
        if hasattr(self, 'btn_sfw_lock') and self.btn_sfw_lock.isChecked():
            active_rating = 'SFW'
            parsed_q.rating = 'SFW'
        elif hasattr(self, 'btn_nsfw_lock') and self.btn_nsfw_lock.isChecked():
            active_rating = 'NSFW'
            parsed_q.rating = 'NSFW'
        elif parsed_q.rating and parsed_q.rating != 'ALL':
            active_rating = parsed_q.rating

        self.update_active_filter_chips()
        if not self.current_folder:
            return

        if self.rb_folders.isChecked():
            has_tag_search = (
                parsed_q.has_tag_or_rating_filter(active_rating=None)
                or bool(parsed_q.file_types)
                or parsed_q.min_size is not None
                or parsed_q.max_size is not None
            )
            if has_tag_search:
                self.rb_all.setChecked(True)
                return

            kw = raw_text.lower()
            all_items = list(self.folder_item_map.values())
            if kw:
                filtered = [item for item in all_items if kw in item.get('name', '').lower() or kw in str(item.get('id', '').lower())]
            else:
                filtered = all_items
            self.folders_model.update_data(filtered)
            self.apply_sort(self.sort_combo.currentIndex())
            self.status_bar.showMessage(f"Found {len(filtered)} folders.")
            self.folder_scroll_timer.start(50)
        else:
            size_idx = self.size_filter.currentIndex()
            min_size, max_size = None, None
            if size_idx == 1:
                max_size = 2 * 1024 * 1024
            elif size_idx == 2:
                min_size = 2 * 1024 * 1024
                max_size = 10 * 1024 * 1024
            elif size_idx == 3:
                min_size = 10 * 1024 * 1024
                max_size = 50 * 1024 * 1024
            elif size_idx == 4:
                min_size = 50 * 1024 * 1024

            if parsed_q.min_size is not None:
                min_size = parsed_q.min_size
            if parsed_q.max_size is not None:
                max_size = parsed_q.max_size

            date_idx = self.date_filter.currentIndex()
            min_mtime = None
            if date_idx == 1:
                min_mtime = time.time() - 24 * 60 * 60
            elif date_idx == 2:
                min_mtime = time.time() - 7 * 24 * 60 * 60
            elif date_idx == 3:
                min_mtime = time.time() - 30 * 24 * 60 * 60
            elif date_idx == 4:
                min_mtime = time.time() - 365 * 24 * 60 * 60

            mode = 'ALL'
            if self.rb_photos.isChecked(): mode = 'PHOTO'
            elif self.rb_anim.isChecked(): mode = 'ANIMATE'
            self.last_filter_mode = mode
            date_field = self.date_field_combo.currentData() if hasattr(self, 'date_field_combo') else 'mtime'
            char_filter_val = self._get_selected_character_filter()

            self.reset_and_kill_all()
            self.start_scan_all_files(self.current_folder, use_cache=True, filter_mode=mode,
                                      min_size=min_size, max_size=max_size, min_mtime=min_mtime,
                                      search_keyword=None,
                                      tag_filter=char_filter_val,
                                      parsed_query=parsed_q,
                                      rating_filter=active_rating,
                                      date_field=date_field)

    def _get_selected_character_filter(self):
        if not hasattr(self, 'char_filter'):
            return None
        char_filter_val = self.char_filter.currentData()
        if char_filter_val and char_filter_val != "__ALL__":
            return char_filter_val
        raw_txt = self.char_filter.currentText().strip()
        if not raw_txt or raw_txt in (
            tr("main.all_characters"),
            TRANSLATIONS["en"]["main.all_characters"],
            TRANSLATIONS["th"]["main.all_characters"],
        ):
            return None
        match_idx = self.char_filter.findText(raw_txt, Qt.MatchFlag.MatchFixedString)
        if match_idx >= 0 and self.char_filter.itemData(match_idx):
            return self.char_filter.itemData(match_idx)
        if '(' in raw_txt and raw_txt.endswith(')'):
            # Format: "Display Name (tag_name)" -> tag_name may itself contain parentheses
            inner = raw_txt[raw_txt.find('(') + 1 : -1].strip()
            return inner if inner else raw_txt.lower().replace(' ', '_')
        return raw_txt.lower().replace(' ', '_')

    def _refresh_tooltips_and_inspector(self):
        if hasattr(self, 'files_model'):
            self.files_model.clear_tooltip_cache()
        if hasattr(self, 'detail_model'):
            self.detail_model.clear_tooltip_cache()
        if (
            hasattr(self, 'inspector_panel')
            and self.inspector_panel.isVisible()
            and self.inspector_panel.current_mode == 'file'
            and self.inspector_panel.current_path
        ):
            fp = self.inspector_panel.current_path
            it = self.detail_item_map.get(fp) or self.file_item_map.get(fp)
            self.inspector_panel.inspect_file(fp, icon=(it.get('icon') if it else None), db_file=_mw.DB_FILE)

    def clear_search(self):
        # Block combo signals while resetting filters so perform_search() only fires ONCE
        widgets = [self.size_filter, self.date_filter]
        if hasattr(self, 'char_filter'):
            widgets.append(self.char_filter)
        if hasattr(self, 'rating_filter'):
            widgets.append(self.rating_filter)
        for w in widgets:
            w.blockSignals(True)
        try:
            self.search_input.clear()
            self.size_filter.setCurrentIndex(0)
            self.date_filter.setCurrentIndex(0)
            if hasattr(self, 'char_filter'):
                self.char_filter.setCurrentIndex(0)
                if self.char_filter.isEditable():
                    self.char_filter.setEditText(tr("main.all_characters"))
            if hasattr(self, 'rating_filter'):
                if hasattr(self, 'btn_sfw_lock') and self.btn_sfw_lock.isChecked():
                    idx_sfw = self.rating_filter.findData("SFW")
                    if idx_sfw >= 0:
                        self.rating_filter.setCurrentIndex(idx_sfw)
                elif hasattr(self, 'btn_nsfw_lock') and self.btn_nsfw_lock.isChecked():
                    idx_nsfw = self.rating_filter.findData("NSFW")
                    if idx_nsfw >= 0:
                        self.rating_filter.setCurrentIndex(idx_nsfw)
                else:
                    self.rating_filter.setCurrentIndex(0)
        finally:
            for w in widgets:
                w.blockSignals(False)
        self.perform_search()

    def refresh_character_filters(self):
        if hasattr(self, 'char_filter'):
            current_data = self.char_filter.currentData()
            self.char_filter.blockSignals(True)
            self.char_filter.clear()
            self.char_filter.addItem(tr("main.all_characters"), "__ALL__")
            chars = get_all_characters(_mw.DB_FILE, min_count=1)
            for c in chars:
                display_name = c.replace('_', ' ').title()
                self.char_filter.addItem(f"{display_name} ({c})", c)
            
            self.char_filter.view().setTextElideMode(Qt.TextElideMode.ElideNone)
            self.char_filter.view().setUniformItemSizes(True)
            self.char_filter.view().setMinimumWidth(380)
            self.char_filter.view().setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.char_filter.view().setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

            char_comp = self.char_filter.completer()
            if char_comp and char_comp.popup():
                char_comp.popup().setTextElideMode(Qt.TextElideMode.ElideNone)
                char_comp.popup().setUniformItemSizes(True)
                char_comp.popup().setMinimumWidth(380)
                char_comp.popup().setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                char_comp.popup().setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

            idx = self.char_filter.findData(current_data)
            if idx >= 0:
                self.char_filter.setCurrentIndex(idx)
            else:
                self.char_filter.setCurrentIndex(0)
            self.char_filter.blockSignals(False)

        if hasattr(self, 'search_completer'):
            suggestions = get_all_search_suggestions(_mw.DB_FILE)
            model = QStringListModel(suggestions, self.search_completer)
            self.search_completer.setModel(model)

    def apply_sort(self, index):
        if index < 0: return
        if self.stacked_widget.currentWidget() == self.page_folders: model = self.folders_model
        elif self.stacked_widget.currentWidget() == self.page_files: model = self.files_model
        else: model = self.detail_model

        model.sort(index)
        
        if self.stacked_widget.currentWidget() == self.page_folders:
            self.folder_scroll_timer.start(10)
        elif self.stacked_widget.currentWidget() == self.page_files:
            self.scroll_timer.start(10)
        elif self.stacked_widget.currentWidget() == self.page_detail:
            self.detail_scroll_timer.start(10)

    def _persist_sort_mode(self):
        if "unittest" in sys.modules:
            return
        idx = self.sort_combo.currentIndex() if hasattr(self, 'sort_combo') else 0
        if idx >= 0:
            self.config["sort_mode"] = idx
            self.save_config()

    def _on_sort_combo_changed(self, index):
        self.apply_sort(index)
        if index >= 0 and hasattr(self, 'sort_save_timer'):
            self.sort_save_timer.start(300)
