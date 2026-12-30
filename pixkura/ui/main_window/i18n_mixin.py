"""Live EN/TH localization and UI retranslation mixin."""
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


class MainWindowI18nMixin:
    @staticmethod
    def _sort_combo_labels(folders=True):
        return [
            tr("main.sort_name_az"), tr("main.sort_name_za"),
            tr("main.sort_count_desc") if folders else tr("main.sort_size_desc"),
            tr("main.sort_count_asc") if folders else tr("main.sort_size_asc"),
            tr("main.sort_mtime_desc"), tr("main.sort_mtime_asc"),
            tr("main.sort_ctime_desc"), tr("main.sort_ctime_asc"),
            tr("main.sort_random"),
        ]

    def _sync_lang_controls(self):
        cur = get_language()
        if hasattr(self, "btn_lang"):
            self.btn_lang.setText(tr("common.lang_btn_th") if cur == "th" else tr("common.lang_btn_en"))
            self.btn_lang.setToolTip(tr("common.lang_btn_tooltip"))
        if hasattr(self, "act_lang_en"):
            self.act_lang_en.setChecked(cur == "en")
        if hasattr(self, "act_lang_th"):
            self.act_lang_th.setChecked(cur == "th")

    def toggle_language(self):
        nxt = "th" if get_language() == "en" else "en"
        self.switch_language(nxt)

    def switch_language(self, lang: str, persist: bool = True):
        norm = set_language(lang, notify=True)
        self.config["language"] = norm
        if persist and "unittest" not in sys.modules:
            self.save_config()

    def _on_language_changed(self, _lang: str):
        if getattr(self, "_is_closing", False):
            return
        self.retranslate_ui()

    def retranslate_ui(self):
        """Updates all persistent Main Window labels, combos, chips, tooltips, and child panels live."""
        self.btn_back.setText(tr("main.btn_back"))
        self.path_input.setPlaceholderText(tr("main.path_placeholder"))
        self.btn_browse.setText(tr("main.btn_browse"))
        self.btn_browse.setToolTip(tr("main.btn_browse_tip"))
        self.btn_download.setText(tr("main.btn_download"))
        self.btn_download.setToolTip(tr("main.btn_download_tip"))
        self.btn_ai_tag.setText(tr("main.btn_ai_tag"))
        self.btn_ai_tag.setToolTip(tr("main.btn_ai_tag_tip"))
        self.btn_dashboard.setText(tr("main.btn_dashboard"))
        self.btn_dashboard.setToolTip(tr("main.btn_dashboard_tip"))
        self.btn_tools.setText(tr("main.btn_tools"))
        self.btn_tools.setToolTip(tr("main.btn_tools_tip"))

        is_folders = self.rb_folders.isChecked()
        self.btn_rescan.setText(tr("main.act_rescan_folders") if is_folders else tr("main.act_rescan_files"))
        self.btn_update.setText(tr("main.act_update_names"))
        self.btn_randomize_covers.setText(tr("main.act_randomize_covers"))
        self.btn_duplicates.setText(tr("main.act_duplicates"))
        self.btn_duplicates.setToolTip(tr("main.act_duplicates_tip"))
        self.btn_corrupt_check.setText(tr("main.act_corrupt_check"))
        self.btn_corrupt_check.setToolTip(tr("main.act_corrupt_check_tip"))
        self.btn_export_dataset.setText(tr("main.act_export_dataset"))
        self.btn_export_dataset.setToolTip(tr("main.act_export_dataset_tip"))
        self.act_optimize_db.setText(tr("main.act_optimize_db"))
        self.act_relocate_library.setText(tr("main.act_relocate_library"))
        self.lang_menu.setTitle(tr("common.lang_menu"))
        self.act_lang_en.setText(tr("common.lang_en"))
        self.act_lang_th.setText(tr("common.lang_th"))
        self._sync_lang_controls()

        self.rb_folders.setText(tr("main.rb_folders"))
        self.rb_all.setText(tr("main.rb_all"))
        self.rb_photos.setText(tr("main.rb_photos"))
        self.rb_anim.setText(tr("main.rb_anim"))
        self.btn_favorites.setText(tr("main.btn_favorites"))
        self.btn_favorites.setToolTip(tr("main.btn_favorites_tip"))
        self.btn_sfw_lock.setText(tr("main.btn_sfw_only") if self.btn_sfw_lock.isChecked() else tr("main.btn_sfw"))
        self.btn_sfw_lock.setToolTip(tr("main.btn_sfw_tip"))
        self.btn_nsfw_lock.setText(tr("main.btn_nsfw_only") if self.btn_nsfw_lock.isChecked() else tr("main.btn_nsfw"))
        self.btn_nsfw_lock.setToolTip(tr("main.btn_nsfw_tip"))
        self.btn_select_mode.setText(tr("main.btn_selecting") if self.btn_select_mode.isChecked() else tr("main.btn_select"))
        self.btn_select_mode.setToolTip(tr("main.btn_select_tip"))
        self.btn_inspector.setText(tr("main.btn_info"))
        self.btn_inspector.setToolTip(tr("main.btn_info_tip"))

        self.lbl_search.setText(tr("main.lbl_search"))
        self.search_input.setPlaceholderText(tr("main.search_placeholder"))
        self.btn_search_go.setText(tr("main.btn_go"))
        self.btn_search_clear.setText(tr("main.btn_clear"))
        self.btn_search_help.setText(tr("main.btn_help"))
        self.btn_search_help.setToolTip(tr("main.btn_help_tip"))
        self.lbl_sort.setText(tr("main.lbl_sort"))
        self.lbl_safety.setText(tr("main.lbl_safety"))
        self.lbl_size.setText(tr("main.lbl_size"))
        self.lbl_character.setText(tr("main.lbl_character"))

        # Signal-blocked combo text updates preserving selected index & userData
        self.sort_combo.blockSignals(True)
        for i, lbl in enumerate(self._sort_combo_labels(folders=is_folders)):
            if i < self.sort_combo.count():
                self.sort_combo.setItemText(i, lbl)
        self.sort_combo.blockSignals(False)

        rating_keys = ("main.rating_all", "main.rating_sfw", "main.rating_nsfw", "main.rating_sensitive", "main.rating_questionable", "main.rating_explicit")
        self.rating_filter.blockSignals(True)
        for i, rk in enumerate(rating_keys):
            if i < self.rating_filter.count():
                self.rating_filter.setItemText(i, tr(rk))
        self.rating_filter.blockSignals(False)

        size_keys = ("main.size_all", "main.size_small", "main.size_medium", "main.size_large", "main.size_huge")
        self.size_filter.blockSignals(True)
        for i, sk in enumerate(size_keys):
            if i < self.size_filter.count():
                self.size_filter.setItemText(i, tr(sk))
        self.size_filter.blockSignals(False)

        self.date_field_combo.blockSignals(True)
        if self.date_field_combo.count() >= 2:
            self.date_field_combo.setItemText(0, tr("main.date_field_mtime"))
            self.date_field_combo.setItemText(1, tr("main.date_field_ctime"))
        self.date_field_combo.setToolTip(tr("main.date_field_tip"))
        self.date_field_combo.blockSignals(False)

        date_keys = ("main.date_all", "main.date_today", "main.date_7d", "main.date_30d", "main.date_year")
        self.date_filter.blockSignals(True)
        for i, dk in enumerate(date_keys):
            if i < self.date_filter.count():
                self.date_filter.setItemText(i, tr(dk))
        self.date_filter.blockSignals(False)

        self.char_filter.blockSignals(True)
        if self.char_filter.count() > 0:
            was_all = self.char_filter.currentIndex() == 0
            self.char_filter.setItemText(0, tr("main.all_characters"))
            if was_all and self.char_filter.isEditable():
                self.char_filter.setEditText(tr("main.all_characters"))
        if self.char_filter.lineEdit():
            self.char_filter.lineEdit().setPlaceholderText(tr("main.char_placeholder"))
        self.char_filter.blockSignals(False)

        self.btn_sel_all.setText(tr("main.sel_all"))
        self.btn_sel_invert.setText(tr("main.sel_invert"))
        self.btn_sel_clear.setText(tr("main.sel_clear"))
        self.btn_sel_fav.setText(tr("main.sel_fav"))
        self.btn_sel_fav.setToolTip(tr("main.sel_fav_tip"))
        self.btn_sel_copy.setText(tr("main.sel_copy"))
        self.btn_sel_copy.setToolTip(tr("main.sel_copy_tip"))
        self.btn_sel_export.setText(tr("main.sel_export"))
        self.btn_sel_export.setToolTip(tr("main.sel_export_tip"))
        self._update_selection_bar()

        self.lbl_zoom_icon.setToolTip(tr("main.zoom_tip"))
        self.thumb_zoom_slider.setToolTip(tr("main.zoom_slider_tip"))

        self.update_active_filter_chips()
        for mdl in (self.folders_model, self.files_model, self.detail_model):
            mdl.clear_tooltip_cache()
        if hasattr(self, "loading_overlay") and hasattr(self.loading_overlay, "retranslate_ui"):
            self.loading_overlay.retranslate_ui()
        if hasattr(self, "inspector_panel") and hasattr(self.inspector_panel, "retranslate_ui"):
            self.inspector_panel.retranslate_ui()
        self.status_bar.showMessage(tr("common.ready"), 2500)
