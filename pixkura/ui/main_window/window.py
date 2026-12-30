"""Main PixKura gallery window assembling all feature mixins."""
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
from pixkura.ui.main_window.dialogs_mixin import MainWindowDialogsMixin
from pixkura.ui.main_window.filter_mixin import MainWindowFilterMixin
from pixkura.ui.main_window.gallery_mixin import MainWindowGalleryMixin
from pixkura.ui.main_window.i18n_mixin import MainWindowI18nMixin
from pixkura.ui.main_window.selection_mixin import MainWindowSelectionMixin


class PixivManagerApp(
    MainWindowI18nMixin,
    MainWindowFilterMixin,
    MainWindowGalleryMixin,
    MainWindowSelectionMixin,
    MainWindowDialogsMixin,
    QMainWindow,
):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(AppConfig.WINDOW_TITLE)
        self.resize(1120, 800)
        
        icon_path = ICON_ICO
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        
        self.db_setup = DatabaseSetup()
        self.main_db_conn = sqlite3.connect(_mw.DB_FILE, check_same_thread=False)
        self.setStyleSheet(DARK_STYLESHEET)
        
        cpu_cnt = os.cpu_count() or 4
        self.bg_pool = QThreadPool(); self.bg_pool.setMaxThreadCount(min(6, max(4, cpu_cnt)))
        self.fg_pool = QThreadPool(); self.fg_pool.setMaxThreadCount(min(4, max(2, cpu_cnt // 2)))
        self.api_pool = QThreadPool(); self.api_pool.setMaxThreadCount(1)
        self.scan_pool = QThreadPool(); self.scan_pool.setMaxThreadCount(2)
        
        self.current_folder = ""; self.config = {}
        self.folder_queue = []; self.file_queue = []
        self._priority_cover_inflight = set()
        self._folder_scan_completed = False
        self._is_optimizing_db = False
        self._is_closing = False
        self.name_update_worker = None
        self._name_update_workers = []
        self.scan_worker = None; self.total_tasks = 0; self.finished_tasks = 0
        self.folder_item_map = {}; self.last_filter_mode = 'ALL'
        self.force_thumbnail_update = False
        self.quick_randomize_covers = False
        self.current_view_mode = 'folders'
        self.bg_preloader = None
        
        # --- Lazy Load & Smooth Buffer (LRU Cache) Infrastructure ---
        self.file_item_map = {}
        self.detail_item_map = {}
        self.all_scanned_files = [] 
        self.scroll_timer = QTimer(); self.scroll_timer.setSingleShot(True)
        self.scroll_timer.timeout.connect(self.load_visible_thumbnails)
        
        # Folder lazy load timer (ultra-low debounce for instant smoothness)
        self.folder_scroll_timer = QTimer(); self.folder_scroll_timer.setSingleShot(True)
        self.folder_scroll_timer.timeout.connect(self.load_visible_folder_icons)

        # Detail view lazy load timer
        self.detail_scroll_timer = QTimer(); self.detail_scroll_timer.setSingleShot(True)
        self.detail_scroll_timer.timeout.connect(self.load_visible_detail_thumbnails)
        
        # LRU Cache stores ordered loaded items to keep scrolling buttery smooth while capping RAM
        self.folder_icon_lru = OrderedDict()
        self.file_icon_lru = OrderedDict()
        self.detail_icon_lru = OrderedDict()
        self.MAX_FOLDER_CACHE = 600  # ~135 MB RAM max for decoded folder covers
        self.MAX_FILE_CACHE = 400    # ~90 MB RAM max for decoded file thumbnails
        self.MAX_DETAIL_CACHE = 300  # ~65 MB RAM max for artist detail view thumbnails
        
        self.default_file_icon = QIcon()
        pix_file = QPixmap(180, 180); pix_file.fill(QColor(40, 40, 40))
        self.default_file_icon.addPixmap(pix_file)
        # ----------------------------------------------------

        # --- Generation ID Control ---
        self.scan_gen_id = 0
        self.total_to_generate = 0
        self.generated_count = 0

        self.scan_timer = QTimer(); self.scan_timer.setInterval(50); self.scan_timer.timeout.connect(self.process_loading_queue)
        self.thumb_size = 180
        self.zoom_save_timer = QTimer(self); self.zoom_save_timer.setSingleShot(True)
        self.zoom_save_timer.timeout.connect(self._persist_thumb_size)
        self.sort_save_timer = QTimer(self); self.sort_save_timer.setSingleShot(True)
        self.sort_save_timer.timeout.connect(self._persist_sort_mode)
        self._session_load_timer = QTimer(self); self._session_load_timer.setSingleShot(True)
        self._session_load_timer.timeout.connect(self.refresh_view)

        # UI Setup
        central = QWidget(); self.setCentralWidget(central); main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 10, 10, 8)
        main_layout.setSpacing(8)

        # Row 1: Path + Core Workflows + Consolidated Tools Dropdown
        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)
        self.btn_back = QPushButton(tr("main.btn_back")); self.btn_back.setObjectName("btn_back"); self.btn_back.setFixedWidth(82); self.btn_back.clicked.connect(self.go_back); self.btn_back.setVisible(False); top_bar.addWidget(self.btn_back)
        self.path_input = QLineEdit(); self.path_input.setReadOnly(True); self.path_input.setPlaceholderText(tr("main.path_placeholder")); top_bar.addWidget(self.path_input)
        self.btn_browse = QPushButton(tr("main.btn_browse")); self.btn_browse.setToolTip(tr("main.btn_browse_tip")); self.btn_browse.clicked.connect(self.browse_folder); top_bar.addWidget(self.btn_browse)
        self.btn_download = QPushButton(tr("main.btn_download")); self.btn_download.setObjectName("btn_download"); self.btn_download.setToolTip(tr("main.btn_download_tip")); self.btn_download.clicked.connect(self.open_download_tool); top_bar.addWidget(self.btn_download)
        self.btn_ai_tag = QPushButton(tr("main.btn_ai_tag")); self.btn_ai_tag.setObjectName("btn_ai_tag"); self.btn_ai_tag.setToolTip(tr("main.btn_ai_tag_tip")); self.btn_ai_tag.clicked.connect(lambda: self.open_ai_tag_dialog()); top_bar.addWidget(self.btn_ai_tag)
        self.btn_dashboard = QPushButton(tr("main.btn_dashboard")); self.btn_dashboard.setObjectName("btn_dashboard"); self.btn_dashboard.setToolTip(tr("main.btn_dashboard_tip")); self.btn_dashboard.clicked.connect(self.open_dashboard_dialog); top_bar.addWidget(self.btn_dashboard)

        # Tools Dropdown Menu (Consolidates maintenance & utility tools to keep toolbar uncluttered)
        self.btn_tools = QToolButton()
        self.btn_tools.setObjectName("btn_tools")
        self.btn_tools.setText(tr("main.btn_tools"))
        self.btn_tools.setToolTip(tr("main.btn_tools_tip"))
        self.btn_tools.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.tools_menu = QMenu(self)

        self.btn_rescan = QAction(tr("main.act_rescan_folders"), self)
        self.btn_rescan.triggered.connect(self.force_rescan_files)
        self.tools_menu.addAction(self.btn_rescan)

        self.btn_update = QAction(tr("main.act_update_names"), self)
        self.btn_update.triggered.connect(self.start_name_update)
        self.tools_menu.addAction(self.btn_update)

        self.btn_randomize_covers = QAction(tr("main.act_randomize_covers"), self)
        self.btn_randomize_covers.triggered.connect(self.randomize_folder_covers)
        self.tools_menu.addAction(self.btn_randomize_covers)

        self.tools_menu.addSeparator()

        self.btn_duplicates = QAction(tr("main.act_duplicates"), self)
        self.btn_duplicates.setToolTip(tr("main.act_duplicates_tip"))
        self.btn_duplicates.triggered.connect(self.open_duplicate_finder_dialog)
        self.tools_menu.addAction(self.btn_duplicates)

        self.btn_corrupt_check = QAction(tr("main.act_corrupt_check"), self)
        self.btn_corrupt_check.setToolTip(tr("main.act_corrupt_check_tip"))
        self.btn_corrupt_check.triggered.connect(self.open_corrupt_checker_dialog)
        self.tools_menu.addAction(self.btn_corrupt_check)

        self.btn_export_dataset = QAction(tr("main.act_export_dataset"), self)
        self.btn_export_dataset.setToolTip(tr("main.act_export_dataset_tip"))
        self.btn_export_dataset.triggered.connect(self.open_dataset_exporter_dialog)
        self.tools_menu.addAction(self.btn_export_dataset)

        self.tools_menu.addSeparator()

        self.act_optimize_db = QAction(tr("main.act_optimize_db"), self)
        self.act_optimize_db.triggered.connect(self.optimize_database)
        self.tools_menu.addAction(self.act_optimize_db)

        self.act_relocate_library = QAction(tr("main.act_relocate_library"), self)
        self.act_relocate_library.triggered.connect(self.open_relocate_library_dialog)
        self.tools_menu.addAction(self.act_relocate_library)

        self.tools_menu.addSeparator()

        self.lang_menu = self.tools_menu.addMenu(tr("common.lang_menu"))
        self.act_lang_en = QAction(tr("common.lang_en"), self)
        self.act_lang_en.setCheckable(True)
        self.act_lang_en.triggered.connect(lambda: self.switch_language("en"))
        self.lang_menu.addAction(self.act_lang_en)

        self.act_lang_th = QAction(tr("common.lang_th"), self)
        self.act_lang_th.setCheckable(True)
        self.act_lang_th.triggered.connect(lambda: self.switch_language("th"))
        self.lang_menu.addAction(self.act_lang_th)

        self.btn_tools.setMenu(self.tools_menu)
        top_bar.addWidget(self.btn_tools)

        self.btn_lang = QPushButton(tr("common.lang_btn_th") if get_language() == "th" else tr("common.lang_btn_en"))
        self.btn_lang.setObjectName("btn_lang")
        self.btn_lang.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_lang.setToolTip(tr("common.lang_btn_tooltip"))
        self.btn_lang.clicked.connect(self.toggle_language)
        top_bar.addWidget(self.btn_lang)
        main_layout.addLayout(top_bar)

        # Row 2: View Mode Radios + Quick Toggles (Favorites, SFW Lock, Quick Inspector)
        control_bar = QHBoxLayout()
        control_bar.setSpacing(10)
        view_group = QButtonGroup(self)
        self.rb_folders = QRadioButton(tr("main.rb_folders")); self.rb_all = QRadioButton(tr("main.rb_all")); self.rb_photos = QRadioButton(tr("main.rb_photos")); self.rb_anim = QRadioButton(tr("main.rb_anim"))
        self.rb_folders.setChecked(True)
        for rb in [self.rb_folders, self.rb_all, self.rb_photos, self.rb_anim]:
            view_group.addButton(rb); rb.toggled.connect(self.refresh_view); control_bar.addWidget(rb)
        self.rb_folders.clicked.connect(self._on_rb_folders_clicked)

        line = QFrame(); line.setFrameShape(QFrame.Shape.VLine); line.setFrameShadow(QFrame.Shadow.Sunken); control_bar.addWidget(line)

        self.btn_favorites = QPushButton(tr("main.btn_favorites"))
        self.btn_favorites.setToolTip(tr("main.btn_favorites_tip"))
        self.btn_favorites.clicked.connect(lambda: self.apply_search_query_from_help("is:fav"))
        control_bar.addWidget(self.btn_favorites)

        self.btn_sfw_lock = QPushButton(tr("main.btn_sfw"))
        self.btn_sfw_lock.setObjectName("btn_sfw_lock")
        self.btn_sfw_lock.setCheckable(True)
        self.btn_sfw_lock.setToolTip(tr("main.btn_sfw_tip"))
        self.btn_sfw_lock.toggled.connect(self.toggle_sfw_lock)
        control_bar.addWidget(self.btn_sfw_lock)

        self.btn_nsfw_lock = QPushButton(tr("main.btn_nsfw"))
        self.btn_nsfw_lock.setObjectName("btn_nsfw_lock")
        self.btn_nsfw_lock.setCheckable(True)
        self.btn_nsfw_lock.setToolTip(tr("main.btn_nsfw_tip"))
        self.btn_nsfw_lock.toggled.connect(self.toggle_nsfw_lock)
        control_bar.addWidget(self.btn_nsfw_lock)

        self.btn_select_mode = QPushButton(tr("main.btn_select"))
        self.btn_select_mode.setObjectName("btn_select_mode")
        self.btn_select_mode.setCheckable(True)
        self.btn_select_mode.setVisible(False)
        self.btn_select_mode.setToolTip(tr("main.btn_select_tip"))
        self.btn_select_mode.toggled.connect(self.toggle_select_mode)
        control_bar.addWidget(self.btn_select_mode)

        control_bar.addStretch()

        self.btn_inspector = QPushButton(tr("main.btn_info"))
        self.btn_inspector.setObjectName("btn_inspector")
        self.btn_inspector.setCheckable(True)
        self.btn_inspector.setToolTip(tr("main.btn_info_tip"))
        self.btn_inspector.toggled.connect(self.toggle_inspector_panel)
        control_bar.addWidget(self.btn_inspector)
        main_layout.addLayout(control_bar)
        
        # Unified Search & Filter Card Panel
        self.filter_panel = QFrame()
        self.filter_panel.setStyleSheet("""
            QFrame {
                background-color: #16161a;
                border: 1px solid #2d2d34;
                border-radius: 8px;
                padding: 4px;
            }
            QLabel {
                background: transparent;
                border: none;
                font-weight: bold;
                color: #9ca3af;
            }
        """)
        panel_layout = QVBoxLayout(self.filter_panel)
        panel_layout.setContentsMargins(12, 12, 12, 12)
        panel_layout.setSpacing(10)

        # Row 1: Search keyword input and buttons
        row1 = QHBoxLayout()
        self.lbl_search = QLabel(tr("main.lbl_search"))
        row1.addWidget(self.lbl_search)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(tr("main.search_placeholder"))
        self.search_input.returnPressed.connect(self.perform_search)

        # Dynamic Auto-complete & Suggestions
        self.search_completer = QCompleter([], self)
        self.search_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.search_completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.search_completer.setMaxVisibleItems(10)
        
        popup = self.search_completer.popup()
        popup.setStyleSheet("""
            QListView {
                background-color: #1a1a24;
                color: #f3f4f6;
                border: 1px solid #3b82f6;
                border-radius: 6px;
                padding: 4px;
                selection-background-color: #3b82f6;
                selection-color: #ffffff;
            }
            QListView::item {
                padding: 6px 10px;
                border-radius: 4px;
                min-height: 22px;
            }
            QListView::item:hover {
                background-color: #252538;
            }
        """)
        self.search_input.setCompleter(self.search_completer)
        row1.addWidget(self.search_input)

        self.btn_search_go = QPushButton(tr("main.btn_go"))
        self.btn_search_go.clicked.connect(self.perform_search)
        row1.addWidget(self.btn_search_go)

        self.btn_search_clear = QPushButton(tr("main.btn_clear"))
        self.btn_search_clear.clicked.connect(self.clear_search)
        row1.addWidget(self.btn_search_clear)

        self.btn_search_help = QPushButton(tr("main.btn_help"))
        self.btn_search_help.setToolTip(tr("main.btn_help_tip"))
        self.btn_search_help.setStyleSheet("QPushButton { color: #60a5fa; font-weight: bold; }")
        self.btn_search_help.clicked.connect(self.show_search_help_dialog)
        row1.addWidget(self.btn_search_help)
        panel_layout.addLayout(row1)

        # Row 2: Sort, Size, and Date Modified dropdowns
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(12)

        self.lbl_sort = QLabel(tr("main.lbl_sort"))
        row2.addWidget(self.lbl_sort)
        self.sort_combo = QComboBox()
        self.sort_combo.addItems(self._sort_combo_labels(folders=True))
        self.sort_combo.currentIndexChanged.connect(self._on_sort_combo_changed)
        row2.addWidget(self.sort_combo)

        self.advanced_filter_widget = QWidget()
        self.advanced_filter_widget.setStyleSheet("background: transparent; border: none;")
        adv_layout = QHBoxLayout(self.advanced_filter_widget)
        adv_layout.setContentsMargins(0, 0, 0, 0)
        adv_layout.setSpacing(12)

        self.lbl_safety = QLabel(tr("main.lbl_safety"))
        adv_layout.addWidget(self.lbl_safety)
        self.rating_filter = QComboBox()
        self.rating_filter.addItem(tr("main.rating_all"), "ALL")
        self.rating_filter.addItem(tr("main.rating_sfw"), "SFW")
        self.rating_filter.addItem(tr("main.rating_nsfw"), "NSFW")
        self.rating_filter.addItem(tr("main.rating_sensitive"), "SENSITIVE")
        self.rating_filter.addItem(tr("main.rating_questionable"), "QUESTIONABLE")
        self.rating_filter.addItem(tr("main.rating_explicit"), "EXPLICIT")
        self.rating_filter.setMinimumWidth(180)
        self.rating_filter.currentIndexChanged.connect(self.perform_search)
        adv_layout.addWidget(self.rating_filter)

        self.lbl_size = QLabel(tr("main.lbl_size"))
        adv_layout.addWidget(self.lbl_size)
        self.size_filter = QComboBox()
        self.size_filter.addItems([
            tr("main.size_all"), tr("main.size_small"), tr("main.size_medium"),
            tr("main.size_large"), tr("main.size_huge")
        ])
        self.size_filter.currentIndexChanged.connect(self.perform_search)
        adv_layout.addWidget(self.size_filter)

        self.date_field_combo = QComboBox()
        self.date_field_combo.addItem(tr("main.date_field_mtime"), "mtime")
        self.date_field_combo.addItem(tr("main.date_field_ctime"), "ctime")
        self.date_field_combo.setToolTip(tr("main.date_field_tip"))
        self.date_field_combo.currentIndexChanged.connect(self.perform_search)
        adv_layout.addWidget(self.date_field_combo)
        self.date_filter = QComboBox()
        self.date_filter.addItems([
            tr("main.date_all"), tr("main.date_today"), tr("main.date_7d"),
            tr("main.date_30d"), tr("main.date_year")
        ])
        self.date_filter.currentIndexChanged.connect(self.perform_search)
        adv_layout.addWidget(self.date_filter)

        self.lbl_character = QLabel(tr("main.lbl_character"))
        adv_layout.addWidget(self.lbl_character)
        self.char_filter = QComboBox()
        self.char_filter.setEditable(True)
        self.char_filter.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.char_filter.addItem(tr("main.all_characters"), "__ALL__")
        self.char_filter.setMinimumWidth(190)
        self.char_filter.setMaximumWidth(270)

        char_view = self.char_filter.view()
        char_view.setTextElideMode(Qt.TextElideMode.ElideNone)
        char_view.setUniformItemSizes(True)
        char_view.setMinimumWidth(380)
        char_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        char_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        char_comp = self.char_filter.completer()
        if char_comp:
            char_comp.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            char_comp.setFilterMode(Qt.MatchFlag.MatchContains)
            char_comp.setMaxVisibleItems(12)
            if char_comp.popup():
                char_comp.popup().setTextElideMode(Qt.TextElideMode.ElideNone)
                char_comp.popup().setUniformItemSizes(True)
                char_comp.popup().setMinimumWidth(380)
                char_comp.popup().setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                char_comp.popup().setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        if self.char_filter.lineEdit():
            self.char_filter.lineEdit().setPlaceholderText(tr("main.char_placeholder"))
            self.char_filter.lineEdit().returnPressed.connect(self.perform_search)
        self.char_filter.currentIndexChanged.connect(self.perform_search)
        adv_layout.addWidget(self.char_filter)

        row2.addWidget(self.advanced_filter_widget)
        row2.addStretch()
        panel_layout.addLayout(row2)

        # Row 3: Active Filter Chips Bar (auto-hidden when 0 filters active)
        self.filter_chips_bar = QWidget()
        self.filter_chips_bar.setStyleSheet("background: transparent; border: none;")
        self.filter_chips_layout = FlowLayout(self.filter_chips_bar, margin=0, h_spacing=6, v_spacing=4)
        self.filter_chips_bar.setVisible(False)
        panel_layout.addWidget(self.filter_chips_bar)

        main_layout.addWidget(self.filter_panel)

        # Contextual Multi-Select Action Bar (shown when Select Mode is on or files are selected)
        self.selection_bar = QFrame()
        self.selection_bar.setObjectName("selection_bar")
        self.selection_bar.setVisible(False)
        sel_layout = QHBoxLayout(self.selection_bar)
        sel_layout.setContentsMargins(12, 6, 12, 6)
        sel_layout.setSpacing(8)

        self.lbl_selection_count = QLabel(tr("main.sel_count", count=0))
        sel_layout.addWidget(self.lbl_selection_count)

        self.btn_sel_all = QPushButton(tr("main.sel_all"))
        self.btn_sel_all.clicked.connect(self.select_all_current_view)
        sel_layout.addWidget(self.btn_sel_all)

        self.btn_sel_invert = QPushButton(tr("main.sel_invert"))
        self.btn_sel_invert.clicked.connect(self.invert_selection_current_view)
        sel_layout.addWidget(self.btn_sel_invert)

        self.btn_sel_clear = QPushButton(tr("main.sel_clear"))
        self.btn_sel_clear.clicked.connect(self.clear_selection_current_view)
        sel_layout.addWidget(self.btn_sel_clear)

        sel_layout.addStretch()

        self.btn_sel_fav = QPushButton(tr("main.sel_fav"))
        self.btn_sel_fav.setToolTip(tr("main.sel_fav_tip"))
        self.btn_sel_fav.clicked.connect(lambda: self.batch_favorite_selected())
        sel_layout.addWidget(self.btn_sel_fav)

        self.btn_sel_copy = QPushButton(tr("main.sel_copy"))
        self.btn_sel_copy.setObjectName("btn_sel_copy")
        self.btn_sel_copy.setToolTip(tr("main.sel_copy_tip"))
        self.btn_sel_copy.clicked.connect(lambda: self.copy_selected_files_to_folder())
        sel_layout.addWidget(self.btn_sel_copy)

        self.btn_sel_export = QPushButton(tr("main.sel_export"))
        self.btn_sel_export.setObjectName("btn_sel_export")
        self.btn_sel_export.setToolTip(tr("main.sel_export_tip"))
        self.btn_sel_export.clicked.connect(lambda: self.export_selected_dataset())
        sel_layout.addWidget(self.btn_sel_export)

        main_layout.addWidget(self.selection_bar)

        # Gallery + Collapsible Right-Side Quick Inspector Drawer
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)

        self.stacked_widget = QStackedWidget()
        self.loading_overlay = LoadingOverlay(self.stacked_widget)
        
        self.page_folders = QWidget(); l1 = QVBoxLayout(self.page_folders); l1.setContentsMargins(0,0,0,0)
        self.list_folders = VirtualGridView(thumb_size=self.thumb_size); self.setup_list(self.list_folders)
        self.folders_model = ThumbnailListModel()
        self.list_folders.setModel(self.folders_model)
        self.list_folders.clicked.connect(lambda idx: self.update_inspector_from_view(self.list_folders, idx))
        self.list_folders.doubleClicked.connect(self.handle_main_click)
        self.list_folders.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_folders.customContextMenuRequested.connect(self.show_folder_context_menu)
        l1.addWidget(self.list_folders); self.stacked_widget.addWidget(self.page_folders)
        self.list_folders.verticalScrollBar().valueChanged.connect(lambda: self.folder_scroll_timer.start(15))
        
        self.page_files = QWidget(); l2 = QVBoxLayout(self.page_files); l2.setContentsMargins(0,0,0,0)
        self.list_files = VirtualGridView(thumb_size=self.thumb_size); self.setup_list(self.list_files)
        self.list_files.set_multi_select_enabled(True)
        self.files_model = ThumbnailListModel()
        self.list_files.setModel(self.files_model)
        self.list_files.selection_changed.connect(self._update_selection_bar)
        self.list_files.clicked.connect(lambda idx: self.update_inspector_from_view(self.list_files, idx))
        self.list_files.doubleClicked.connect(self.handle_main_click)
        self.list_files.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_files.customContextMenuRequested.connect(self.show_file_context_menu)
        l2.addWidget(self.list_files); self.stacked_widget.addWidget(self.page_files)
        self.list_files.verticalScrollBar().valueChanged.connect(lambda: self.scroll_timer.start(25))
        
        self.page_detail = QWidget(); l3 = QVBoxLayout(self.page_detail); l3.setContentsMargins(0,0,0,0)
        self.list_detail = VirtualGridView(thumb_size=self.thumb_size); self.setup_list(self.list_detail)
        self.list_detail.set_multi_select_enabled(True)
        self.detail_model = ThumbnailListModel()
        self.list_detail.setModel(self.detail_model)
        self.list_detail.selection_changed.connect(self._update_selection_bar)
        self.list_detail.clicked.connect(lambda idx: self.update_inspector_from_view(self.list_detail, idx))
        self.list_detail.doubleClicked.connect(self.open_image_external)
        self.list_detail.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_detail.customContextMenuRequested.connect(self.show_file_context_menu)
        l3.addWidget(self.list_detail); self.stacked_widget.addWidget(self.page_detail)
        self.list_detail.verticalScrollBar().valueChanged.connect(lambda: self.detail_scroll_timer.start(20))

        self.inspector_panel = QuickInspectorPanel(self, db_file=_mw.DB_FILE)
        self.inspector_panel.setVisible(False)
        self.inspector_panel.close_requested.connect(lambda: self.btn_inspector.setChecked(False))
        self.inspector_panel.tag_clicked.connect(self.apply_search_query_from_help)
        self.inspector_panel.open_lightbox_requested.connect(self.open_lightbox_for_path)
        self.inspector_panel.favorite_toggled.connect(self.on_inspector_favorite_toggled)
        self.inspector_panel.scan_folder_requested.connect(lambda fp, name: self.open_ai_tag_dialog(fp, name))

        self.main_splitter.addWidget(self.stacked_widget)
        self.main_splitter.addWidget(self.inspector_panel)
        self.main_splitter.setStretchFactor(0, 1)
        self.main_splitter.setStretchFactor(1, 0)
        main_layout.addWidget(self.main_splitter, 1)

        # Status Bar + Compact Thumbnail Zoom Control
        self.status_bar = self.statusBar()
        self.progress_bar = QProgressBar(); self.progress_bar.setFixedWidth(200); self.progress_bar.setVisible(False)
        self.status_bar.addPermanentWidget(self.progress_bar)

        zoom_box = QWidget()
        zoom_box.setFixedWidth(182)
        zoom_box.setStyleSheet("background: transparent;")
        zl = QHBoxLayout(zoom_box)
        zl.setContentsMargins(4, 0, 4, 0)
        zl.setSpacing(6)
        self.lbl_zoom_icon = QLabel("🔍")
        self.lbl_zoom_icon.setFixedWidth(18)
        self.lbl_zoom_icon.setToolTip(tr("main.zoom_tip"))
        self.lbl_zoom_icon.setStyleSheet("background: transparent; color: #9ca3af;")
        self.thumb_zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self.thumb_zoom_slider.setObjectName("thumb_zoom_slider")
        self.thumb_zoom_slider.setRange(120, 320)
        self.thumb_zoom_slider.setSingleStep(10)
        self.thumb_zoom_slider.setPageStep(20)
        self.thumb_zoom_slider.setValue(self.thumb_size)
        self.thumb_zoom_slider.setFixedWidth(105)
        self.thumb_zoom_slider.setToolTip(tr("main.zoom_slider_tip"))
        self.thumb_zoom_slider.valueChanged.connect(self.apply_thumbnail_zoom)
        self.lbl_zoom_size = QLabel(f"{self.thumb_size}px")
        self.lbl_zoom_size.setFixedWidth(40)
        self.lbl_zoom_size.setStyleSheet("background: transparent; color: #9ca3af; font-size: 11px;")
        zl.addWidget(self.lbl_zoom_icon)
        zl.addWidget(self.thumb_zoom_slider)
        zl.addWidget(self.lbl_zoom_size)
        self.status_bar.addPermanentWidget(zoom_box)
        self.status_bar.showMessage(tr("common.ready"))
        self.default_folder_icon = QIcon(); pix = QPixmap(180, 180); pix.fill(QColor(80, 80, 80)); self.default_folder_icon.addPixmap(pix)
        
        self.setAcceptDrops(True)

        # Keyboard Shortcuts
        QShortcut(QKeySequence("F5"), self, self.force_rescan_files)
        QShortcut(QKeySequence("Ctrl+F"), self, lambda: self.search_input.setFocus())
        QShortcut(QKeySequence("Ctrl+I"), self, lambda: self.btn_inspector.setChecked(not self.btn_inspector.isChecked()))
        QShortcut(QKeySequence("Backspace"), self, self.go_back)
        QShortcut(QKeySequence("Escape"), self, self.handle_escape_shortcut)

        self.load_config()
        register_language_listener(self._on_language_changed)
        self._sync_lang_controls()
        saved_sort = 0
        try:
            saved_sort = int(self.config.get("sort_mode", 0) or 0)
        except Exception:
            saved_sort = 0
        saved_sort = max(0, min(self.sort_combo.count() - 1, saved_sort))
        self.sort_combo.blockSignals(True)
        self.sort_combo.setCurrentIndex(saved_sort)
        self.sort_combo.blockSignals(False)
        self.load_last_session()
        saved_thumb = int(self.config.get("thumb_size", 180) or 180)
        saved_thumb = max(120, min(320, saved_thumb))
        self.thumb_zoom_slider.blockSignals(True)
        self.thumb_zoom_slider.setValue(saved_thumb)
        self.thumb_zoom_slider.blockSignals(False)
        self.apply_thumbnail_zoom(saved_thumb, persist=False)
        self.refresh_character_filters()

    def dragEnterEvent(self, event):
        if getattr(self, "_is_optimizing_db", False):
            event.ignore()
            return
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        if getattr(self, "_is_optimizing_db", False):
            event.ignore()
            return
        urls = event.mimeData().urls()
        if urls:
            path = urls[0].toLocalFile()
            if os.path.isdir(path):
                self.current_folder = path
                self.path_input.setText(path)
                self.config['last_folder'] = path
                self.save_config()
                self.folders_model.update_data([])
                self.folder_item_map.clear()
                self.current_view_mode = None
                self.refresh_view()

    def handle_escape_shortcut(self):
        if getattr(self, "_is_optimizing_db", False):
            return
        active_view = self._get_active_file_view()
        if active_view is not None and active_view.selected_count() > 0:
            active_view.clear_selection()
            return
        if hasattr(self, "btn_select_mode") and self.btn_select_mode.isChecked():
            self.btn_select_mode.setChecked(False)
            return
        self.stop_all()

    def stop_all(self):
        self.reset_and_kill_all()
        if not getattr(self, "_is_closing", False) and hasattr(self, 'stacked_widget'):
            cur = self.stacked_widget.currentWidget()
            if cur == self.page_folders:
                self.folder_scroll_timer.start(25)
            elif cur == self.page_files:
                self.scroll_timer.start(25)
            elif cur == self.page_detail:
                self.detail_scroll_timer.start(25)

    def load_config(self):
        try:
            self.config = _mw.load_app_config()
            if "unittest" not in sys.modules:
                init_language_from_config(self.config)
        except Exception as e:
            logging.error(f"Config load error: {e}")
            self.config = {}

    def save_config(self):
        # Persist ONLY app-owned keys as a delta so a stale startup snapshot never reverts
        # credentials / settings saved meanwhile by Download / AI Tagger / Lightbox dialogs.
        try:
            delta = {k: self.config[k] for k in ("last_folder", "thumb_size", "sort_mode", "language") if k in self.config}
            self.config = _mw.update_app_config(delta)
        except Exception as e:
            logging.error(f"Config save error: {e}")

    def browse_folder(self):
        f = QFileDialog.getExistingDirectory(self, tr("main.select_folder_dialog"))
        if f:
            self.current_folder = f
            self.path_input.setText(f)
            self.config['last_folder'] = f
            self.save_config()
            self.folders_model.update_data([])
            self.folder_item_map.clear()
            self.current_view_mode = None
            self.refresh_view()

    def load_last_session(self):
        f = self.config.get('last_folder')
        if f and os.path.exists(f):
            self.current_folder = f
            self.path_input.setText(f)
            self.folders_model.update_data([])
            self.folder_item_map.clear()
            self.current_view_mode = None
            self._session_load_timer.start(100)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'stacked_widget'):
            if self.stacked_widget.currentWidget() == self.page_folders:
                self.folder_scroll_timer.start(15)
            elif self.stacked_widget.currentWidget() == self.page_files:
                self.scroll_timer.start(25)
            elif self.stacked_widget.currentWidget() == self.page_detail:
                self.detail_scroll_timer.start(20)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.WindowStateChange:
            if hasattr(self, 'stacked_widget'):
                if self.stacked_widget.currentWidget() == self.page_folders:
                    self.folder_scroll_timer.start(15)
                elif self.stacked_widget.currentWidget() == self.page_files:
                    self.scroll_timer.start(25)
                elif self.stacked_widget.currentWidget() == self.page_detail:
                    self.detail_scroll_timer.start(20)
            if not self.isMinimized():
                for w in QApplication.topLevelWidgets():
                    if isinstance(w, QDialog) and w.isVisible() and w.isMinimized():
                        w.showNormal()
                        w.raise_()
                        w.activateWindow()
            elif self.isMinimized():
                for w in QApplication.topLevelWidgets():
                    if isinstance(w, QDialog) and w.isVisible() and not w.isMinimized():
                        w.showMinimized()

    def closeEvent(self, e): 
        if getattr(self, "_is_optimizing_db", False):
            QMessageBox.warning(
                self, tr("main.close_opt_title"),
                tr("main.close_opt_body")
            )
            e.ignore()
            return

        self._is_closing = True
        unregister_language_listener(self._on_language_changed)
        if hasattr(self, '_session_load_timer') and self._session_load_timer.isActive():
            self._session_load_timer.stop()

        # Flush any pending thumbnail zoom / sort mode save before exit
        if hasattr(self, 'zoom_save_timer') and self.zoom_save_timer.isActive():
            self.zoom_save_timer.stop()
            self._persist_thumb_size()
        if hasattr(self, 'sort_save_timer') and self.sort_save_timer.isActive():
            self.sort_save_timer.stop()
            self._persist_sort_mode()

        # 1. Hide window & accept close event immediately so UI vanishes in 0ms without freezing
        self.hide()
        e.accept()

        # 2. Stop background workers and interrupt any in-flight SQLite queries (<1ms)
        in_test = "unittest" in sys.modules
        self.reset_and_kill_all()
        if in_test:
            for _pool in (self.bg_pool, self.fg_pool, self.scan_pool, self.api_pool):
                _pool.waitForDone(2000)
        close_all_thread_local_conns(shutting_down=not in_test)

        # 3. Non-blocking PASSIVE WAL checkpoint (avoids multi-second exclusive lock wait on 5.8GB DB)
        try:
            self.main_db_conn.execute("PRAGMA busy_timeout = 100")
            self.main_db_conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            pass
        try:
            self.main_db_conn.close()
        except Exception:
            pass
        if not in_test:
            QTimer.singleShot(30, lambda: os._exit(0))
