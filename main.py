import io
import sys
import os
import html
# --- Suppress C-level library warnings (libpng, OpenCV, Qt font/imageio) ---
os.environ["OPENCV_LOG_LEVEL"] = "OFF"
os.environ["QT_LOGGING_RULES"] = (
    "qt.text.font.db=false;qt.text.font.db.debug=false;qt.text.font.db.warning=false;"
    "qt.gui.imageio=false;qt.gui.imageio.warning=false;qt.gui.icc=false;qt.gui.icc.warning=false;*.debug=false"
)

if __name__ == "__main__" and not any(flag in sys.argv for flag in ("--console", "-c", "--debug")):
    try:
        # Redirect C-runtime file descriptor 2 (stderr) to os.devnull to silence libpng/C warnings in GUI mode
        _c_devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(_c_devnull, 2)
        os.close(_c_devnull)
    except Exception:
        pass
# --------------------------------------------------------------------------

import sqlite3
from collections import OrderedDict

# --- SQLite High-Performance Tuning (Global Patch) ---
_orig_sqlite_connect = sqlite3.connect
def _optimized_sqlite_connect(*args, **kwargs):
    conn = _orig_sqlite_connect(*args, **kwargs)
    try:
        conn.execute('PRAGMA synchronous = NORMAL;')
        conn.execute('PRAGMA mmap_size = 134217728;')  # 128 MB
        conn.execute('PRAGMA temp_store = MEMORY;')
        conn.execute('PRAGMA cache_size = -4000;')     # 4 MB per connection
    except Exception:
        pass
    return conn
sqlite3.connect = _optimized_sqlite_connect
# -----------------------------------------------------

import logging
logging.basicConfig(level=logging.ERROR, filename=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'error.log'),
                    format='%(asctime)s - %(levelname)s - %(message)s')

def _global_excepthook(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logging.critical("Unhandled exception:", exc_info=(exc_type, exc_value, exc_traceback))
    import traceback
    print("Unhandled Exception:\n" + "".join(traceback.format_exception(exc_type, exc_value, exc_traceback)), file=sys.stdout)

sys.excepthook = _global_excepthook

import json
import shlex
import time
from PyQt6.QtWidgets import (QApplication, QMainWindow, QListView, QVBoxLayout, QWidget, QPushButton, QProgressBar, 
                             QFileDialog, QHBoxLayout, QLineEdit, QStackedWidget, QComboBox, QMessageBox, QRadioButton, QButtonGroup, QFrame, QDialog, QLabel, QTextEdit, QMenu, QCompleter, QToolButton, QSplitter, QSlider)
from PyQt6.QtCore import QSize, Qt, pyqtSlot, QUrl, QTimer, QThreadPool, QPoint, QStringListModel, QEvent
from style_sheet import DARK_STYLESHEET
from PyQt6.QtGui import QIcon, QPixmap, QImage, QDesktopServices, QColor, QAction, QShortcut, QKeySequence

from config import DB_FILE, CONFIG_FILE, ALL_MEDIA_EXT, AppConfig, load_app_config, update_app_config
from i18n import (
    tr, get_language, set_language, init_language_from_config,
    register_language_listener, unregister_language_listener, TRANSLATIONS
)
from database import (
    DatabaseSetup, get_file_tags, get_all_characters, get_all_series,
    get_all_search_suggestions, toggle_file_favorite, is_file_favorite, set_files_favorite
)
from utils import (
    add_indicator, format_size, overlay_avatar_on_grid, show_in_file_manager,
    make_thumbnail_rgb, load_media_thumbnail, safe_single_shot, get_file_ctime
)
from workers import (
    FolderCacheScanner, ThumbnailGeneratorWorker, ImageLoaderWorker, StreamScanner,
    ApiFetcherWorker, PixivDownloaderWorker, BooruNameUpdateWorker, BackgroundThumbnailPreloader,
    DatabaseOptimizerWorker, close_all_thread_local_conns
)
from components import (
    LoadingOverlay, DuplicateFinderDialog, CorruptFileDialog, DatasetExporterDialog,
    FlowLayout, QuickInspectorPanel, RelocateLibraryDialog, ThumbnailItemDelegate, VirtualGridView
)
from download_dialog import PixivDownloadDialog
from ai_tag_dialog import AiTagDialog
from models import ThumbnailListModel

class PixivManagerApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(AppConfig.WINDOW_TITLE)
        self.resize(1120, 800)
        
        icon_path = os.path.join(os.path.dirname(__file__), "icon.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        
        self.db_setup = DatabaseSetup()
        self.main_db_conn = sqlite3.connect(DB_FILE, check_same_thread=False)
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

        self.inspector_panel = QuickInspectorPanel(self, db_file=DB_FILE)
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

    def setup_list(self, lst):
        s = getattr(self, 'thumb_size', 180)
        lst.setIconSize(QSize(s, s)); lst.setViewMode(QListView.ViewMode.IconMode)
        lst.setResizeMode(QListView.ResizeMode.Adjust)
        lst.setSpacing(6)
        lst.setUniformItemSizes(True)
        lst.setGridSize(QSize(s + 20, s + 60))
        lst.setWordWrap(True)
        lst.setMouseTracking(True)
        lst.setItemDelegate(ThumbnailItemDelegate(lst, thumb_size=s))
        if hasattr(lst, 'zoom_wheel_requested'):
            lst.zoom_wheel_requested.connect(self._on_ctrl_wheel_zoom)

    def _on_ctrl_wheel_zoom(self, step):
        if hasattr(self, 'thumb_zoom_slider'):
            new_val = max(
                self.thumb_zoom_slider.minimum(),
                min(self.thumb_zoom_slider.maximum(), self.thumb_zoom_slider.value() + step),
            )
            if new_val != self.thumb_zoom_slider.value():
                self.thumb_zoom_slider.setValue(new_val)

    def _sync_list_zoom(self, lst, s):
        if lst is None:
            return
        if isinstance(lst, VirtualGridView):
            lst.set_zoom_size(s)
            return
        delegate = lst.itemDelegate()
        if isinstance(delegate, ThumbnailItemDelegate):
            delegate.set_thumb_size(s)
        lst.setIconSize(QSize(s, s))
        lst.setGridSize(QSize(s + 20, s + 60))

    def apply_thumbnail_zoom(self, size, persist=True):
        s = max(120, min(320, int(size)))
        self.thumb_size = s
        if hasattr(self, 'lbl_zoom_size'):
            self.lbl_zoom_size.setText(f"{s}px")

        # VirtualGridView zoom is O(1) (<1ms even with 277k items), so update all 3 views live at 60+ FPS!
        for lst in (getattr(self, 'list_folders', None), getattr(self, 'list_files', None), getattr(self, 'list_detail', None)):
            self._sync_list_zoom(lst, s)

        if hasattr(self, 'stacked_widget'):
            cur = self.stacked_widget.currentWidget()
            if cur == self.page_folders:
                self.folder_scroll_timer.start(25)
            elif cur == self.page_files:
                self.scroll_timer.start(25)
            elif cur == self.page_detail:
                self.detail_scroll_timer.start(25)
        if persist and hasattr(self, 'zoom_save_timer'):
            self.zoom_save_timer.start(400)

    def _persist_thumb_size(self):
        if "unittest" in sys.modules:
            return
        self.config["thumb_size"] = self.thumb_size
        self.save_config()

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

    def toggle_inspector_panel(self, checked):
        if getattr(self, "_is_optimizing_db", False):
            return
        self.inspector_panel.setVisible(checked)
        if checked:
            total_w = max(self.main_splitter.width(), 900)
            self.main_splitter.setSizes([max(500, total_w - 310), 310])
            # Auto-inspect currently selected item if any
            cur = self.stacked_widget.currentWidget()
            view = self.list_folders if cur == self.page_folders else (self.list_detail if cur == self.page_detail else self.list_files)
            idx = view.currentIndex()
            if idx.isValid():
                self.update_inspector_from_view(view, idx)

    def update_inspector_from_view(self, view, index):
        if not hasattr(self, 'inspector_panel') or not self.inspector_panel.isVisible():
            return
        if not index or not index.isValid():
            return
        model = view.model()
        if not model or not hasattr(model, 'get_item_data'):
            return
        item_data = model.get_item_data(index.row())
        if not item_data:
            return
        item_type = item_data.get('type')
        item_id = item_data.get('id')
        icon = item_data.get('icon')
        if item_type == 'FILE' and item_id:
            self.inspector_panel.inspect_file(item_id, icon=icon, db_file=DB_FILE)
        elif item_id:
            folder_path = os.path.join(self.current_folder, str(item_id)) if self.current_folder else str(item_id)
            self.inspector_panel.inspect_folder(
                folder_path=folder_path,
                artist_id=str(item_id),
                display_name=item_data.get('name') or str(item_id),
                file_count=int(item_data.get('count') or 0),
                icon=icon,
                mtime=float(item_data.get('mtime') or 0.0),
                ctime=float(item_data.get('ctime') or 0.0),
            )

    def open_lightbox_for_path(self, file_path):
        if not file_path:
            return
        cur = self.stacked_widget.currentWidget()
        if cur == self.page_detail:
            row = self.detail_model.get_row_by_id(file_path)
            if row >= 0:
                self.open_lightbox_viewer(row, self.detail_model)
                if self.inspector_panel.isVisible() and self.inspector_panel.current_path == file_path:
                    self.inspector_panel.inspect_file(file_path, db_file=DB_FILE)
                return
        elif cur == self.page_files:
            row = self.files_model.get_row_by_id(file_path)
            if row >= 0:
                self.open_lightbox_viewer(row, self.files_model)
                if self.inspector_panel.isVisible() and self.inspector_panel.current_path == file_path:
                    self.inspector_panel.inspect_file(file_path, db_file=DB_FILE)
                return
        if os.path.exists(file_path):
            from lightbox_viewer import LightboxViewerDialog
            dlg = LightboxViewerDialog([file_path], current_index=0, parent=self)
            dlg.tag_search_requested.connect(self.apply_search_query_from_help)
            dlg.exec()
            if self.inspector_panel.isVisible() and self.inspector_panel.current_path == file_path:
                self.inspector_panel.inspect_file(file_path, db_file=DB_FILE)

    def on_inspector_favorite_toggled(self, file_path):
        self.toggle_favorite_for_file(file_path)
        if self.inspector_panel.isVisible() and self.inspector_panel.current_path == file_path:
            self.inspector_panel.inspect_file(file_path, db_file=DB_FILE)

    def open_relocate_library_dialog(self):
        self.reset_and_kill_all()
        dlg = RelocateLibraryDialog(self, current_root=self.current_folder, db_file=DB_FILE)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.new_root_selected:
            new_root = dlg.new_root_selected
            self.current_folder = new_root
            self.path_input.setText(new_root)
            self.config['last_folder'] = new_root
            self.save_config()
            if hasattr(self, 'inspector_panel'):
                self.inspector_panel.clear_inspection()
            self.folders_model.update_data([])
            self.folder_item_map.clear()
            self.files_model.update_data([])
            self.file_item_map.clear()
            self.detail_model.update_data([])
            self.detail_item_map.clear()
            self.refresh_character_filters()
            self.current_view_mode = None
            self.refresh_view()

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
    
    def get_current_queue(self): return self.folder_queue if self.rb_folders.isChecked() else self.file_queue

    def reset_and_kill_all(self):
        if hasattr(self, 'loading_overlay') and self.loading_overlay:
            self.loading_overlay.stop()
        self.scan_gen_id += 1
        
        self.scan_timer.stop()
        self.scroll_timer.stop()
        self.folder_scroll_timer.stop()
        self.detail_scroll_timer.stop()

        if hasattr(self, 'bg_preloader') and self.bg_preloader:
            self.bg_preloader.stop()
            self.bg_preloader = None
        
        self.bg_pool.clear() 
        self.fg_pool.clear()
        self.scan_pool.clear()
        self.api_pool.clear()
        
        if self.name_update_worker:
            try: self.name_update_worker.stop()
            except Exception: pass
            self.name_update_worker = None
        for _nw in getattr(self, "_name_update_workers", []):
            try: _nw.stop()
            except Exception: pass
        if hasattr(self, "_name_update_workers"):
            self._name_update_workers.clear()

        if self.scan_worker:
            self.scan_worker.stop()
            for sig_name in ("scan_batch", "scan_finished", "folder_updated", "folders_removed", "api_log"):
                try:
                    getattr(self.scan_worker.signals, sig_name).disconnect()
                except Exception:
                    pass
            self.scan_worker = None
        
        # Reset icon_loaded for evicted folder covers so they are cleanly released from RAM
        for aid in list(self.folder_icon_lru.keys()):
            it = self.folder_item_map.get(aid)
            if it is not None:
                it['icon'] = self.default_folder_icon
                it['icon_loaded'] = False
        self.folder_icon_lru.clear()

        # Reset in-flight / evicted flags dropped by fg_pool.clear() so visible items never stay stuck gray
        for p in list(self.file_icon_lru.keys()):
            it = self.file_item_map.get(p)
            if it is not None:
                it['icon'] = self.default_file_icon
                it['loaded'] = False
        for p in list(self.detail_icon_lru.keys()):
            it = self.detail_item_map.get(p)
            if it is not None:
                it['icon'] = self.default_file_icon
                it['loaded'] = False
        for p, it in self.file_item_map.items():
            if it.get('loaded'):
                it['icon'] = self.default_file_icon
                it['loaded'] = False
        for p, it in self.detail_item_map.items():
            if it.get('loaded'):
                it['icon'] = self.default_file_icon
                it['loaded'] = False
        self.file_icon_lru.clear()
        self.detail_icon_lru.clear()
            
        self.folder_queue = []
        self.file_queue = []
        self._priority_cover_inflight.clear()
        self.force_thumbnail_update = False
        self.quick_randomize_covers = False

    def _on_rb_folders_clicked(self):
        if self.stacked_widget.currentWidget() == self.page_detail:
            self.go_back()

    def refresh_view(self):
        if not self.current_folder: return
        if getattr(self, "_is_closing", False) or getattr(self, "_is_optimizing_db", False):
            return
        
        if self.rb_folders.isChecked():
            target_mode = 'folders'
        elif self.rb_all.isChecked():
            target_mode = 'all'
        elif self.rb_photos.isChecked():
            target_mode = 'photos'
        else:
            target_mode = 'anim'
            
        if hasattr(self, 'current_view_mode') and self.current_view_mode == target_mode:
            sender = self.sender()
            if sender is not None and isinstance(sender, QRadioButton):
                return
                
        self.current_view_mode = target_mode
        self.reset_and_kill_all()

        # Always clear artist-detail navigation state when switching views via radio buttons / toggles
        if hasattr(self, 'btn_back'):
            self.btn_back.setVisible(False)
        if hasattr(self, 'path_input'):
            self.path_input.setText(self.current_folder)
        if hasattr(self, 'list_detail'):
            self.list_detail.clear_selection()
        if hasattr(self, 'detail_model') and self.detail_model.rowCount() > 0:
            self.detail_model.update_data([])
            self.detail_item_map.clear()

        self.sort_combo.blockSignals(True)
        current_sort_idx = self.sort_combo.currentIndex()
        if current_sort_idx < 0: current_sort_idx = 0

        if self.rb_folders.isChecked():
            self.stacked_widget.setCurrentWidget(self.page_folders); self.btn_rescan.setText(tr("main.act_rescan_folders"))
            self._sync_list_zoom(self.list_folders, self.thumb_size)
            self.btn_randomize_covers.setVisible(True)
            self.advanced_filter_widget.setVisible(False)
            
            self.sort_combo.clear()
            self.sort_combo.addItems(self._sort_combo_labels(folders=True))
            self.sort_combo.setCurrentIndex(min(current_sort_idx, self.sort_combo.count() - 1))
            self.sort_combo.blockSignals(False)
            
            self.apply_sort(self.sort_combo.currentIndex())
            self._sync_selection_ui_for_current_page()
            
            if self.folders_model.rowCount() == 0 or not self._folder_scan_completed:
                self.start_scan_folders_cached(self.current_folder)
            else:
                if not self.folder_queue:
                    self.folder_queue = [
                        aid for aid, it in self.folder_item_map.items()
                        if it.get('grid_blob') is None and int(it.get('count') or 0) > 0
                    ]
                if self.folder_queue: self.scan_timer.start()
                if self.search_input.text().strip() or self.folders_model.rowCount() != len(self.folder_item_map):
                    raw_text = self.search_input.text().strip()
                    from query_parser import parse_search_query
                    parsed_q = parse_search_query(raw_text)
                    has_file_filter = (
                        parsed_q.has_tag_or_rating_filter(active_rating=None)
                        or bool(parsed_q.file_types)
                        or parsed_q.min_size is not None
                        or parsed_q.max_size is not None
                    )
                    all_items = list(self.folder_item_map.values())
                    if raw_text and not has_file_filter:
                        kw = raw_text.lower()
                        filtered = [it for it in all_items if kw in it.get('name', '').lower() or kw in str(it.get('id', '')).lower()]
                    else:
                        filtered = all_items
                    self.folders_model.update_data(filtered)
                    self.folders_model.sort(self.sort_combo.currentIndex())
                    self.status_bar.showMessage(tr("main.status_found_folders", count=len(filtered)))
                    self.folder_scroll_timer.start(50)
                else:
                    self.folder_scroll_timer.start(50)
        else:
            self.stacked_widget.setCurrentWidget(self.page_files); self.btn_rescan.setText(tr("main.act_rescan_files"))
            self._sync_list_zoom(self.list_files, self.thumb_size)
            self.btn_randomize_covers.setVisible(False)
            self.advanced_filter_widget.setVisible(True)
            
            self.sort_combo.clear()
            self.sort_combo.addItems(self._sort_combo_labels(folders=False))
            self.sort_combo.setCurrentIndex(min(current_sort_idx, self.sort_combo.count() - 1))
            self.sort_combo.blockSignals(False)
            
            self.apply_sort(self.sort_combo.currentIndex())
            self._sync_selection_ui_for_current_page()
            self.perform_search()

    def start_scan_folders_cached(self, folder, force_full=False, deep_check=False):
        self._folder_scan_completed = False
        self.folders_model.update_data([])
        self.folder_item_map.clear()
        self.status_bar.showMessage(tr("main.status_loading_folders")); self.progress_bar.setVisible(True)
        self.loading_overlay.start(tr("main.overlay_folders"))
        
        self.scan_worker = FolderCacheScanner(folder, DB_FILE, self.scan_gen_id, force_full=force_full, deep_check=deep_check)
        self.scan_worker.signals.scan_batch.connect(self.handle_folder_cache_batch)
        self.scan_worker.signals.folder_updated.connect(self.handle_folder_updated)
        self.scan_worker.signals.folders_removed.connect(self.handle_folders_removed)
        self.scan_worker.signals.scan_finished.connect(self.handle_new_folder_found)
        self.scan_worker.signals.api_log.connect(self.status_bar.showMessage)
        self.scan_pool.start(self.scan_worker)

    @pyqtSlot(int, list)
    def handle_folder_cache_batch(self, gen_id, batch):
        if gen_id != self.scan_gen_id: return
        new_items = []
        for data in batch:
            aid = data[0]
            name = data[1]
            grid_blob = data[2]
            profile_blob = data[3]
            mtime = data[4] if len(data) > 4 and data[4] is not None else 0.0
            fcount = data[5] if len(data) > 5 and data[5] is not None else 0
            ctime = data[6] if len(data) > 6 and data[6] is not None else 0.0
            item_dict = {
                'id': aid,
                'name': name,
                'icon': self.default_folder_icon,
                'type': 'FOLDER',
                'count': fcount,
                'mtime': mtime,
                'ctime': ctime,
                'grid_blob': grid_blob,
                'profile_blob': profile_blob,
                'icon_loaded': False,
            }
            new_items.append(item_dict)
            self.folder_item_map[aid] = item_dict
            if int(fcount or 0) > 0 and (grid_blob is None or self.force_thumbnail_update or self.quick_randomize_covers):
                self.folder_queue.append(aid)
        self.folders_model.append_items(new_items)
        if self.folder_queue:
            self.total_to_generate = len(self.folder_queue)
            self.generated_count = 0
            self.status_bar.showMessage(tr("main.status_gen_thumbs", count=self.total_to_generate))
            if self.rb_folders.isChecked(): self.scan_timer.start()
        self.folder_scroll_timer.start(50)

    @pyqtSlot(int, str, str, object, int, float, float)
    def handle_cover_generated(self, gen_id, aid, name, blob_data, fcount, mtime=0.0, ctime=0.0):
        """Slot for ThumbnailGeneratorWorker so failed/empty covers never re-queue in an infinite loop."""
        self.handle_folder_updated(gen_id, aid, name, blob_data, fcount, mtime, ctime, allow_requeue=False)

    @pyqtSlot(int, str, str, object, int, float, float)
    def handle_folder_updated(self, gen_id, aid, name, blob_data, fcount, mtime=0.0, ctime=0.0, allow_requeue=True):
        if gen_id != self.scan_gen_id: return
        self._priority_cover_inflight.discard(aid)
        if aid in self.folder_item_map:
            item_dict = self.folder_item_map[aid]
            if blob_data is not None and isinstance(blob_data, (bytes, bytearray)):
                item_dict['grid_blob'] = blob_data
                if aid in self.folder_queue:
                    try:
                        self.folder_queue.remove(aid)
                    except ValueError:
                        pass
                if aid in self.folder_icon_lru or item_dict.get('icon_loaded'):
                    qimg = QImage.fromData(blob_data)
                    if not qimg.isNull():
                        profile_blob = item_dict.get('profile_blob')
                        if profile_blob:
                            qimg = overlay_avatar_on_grid(qimg, profile_blob)
                        item_dict['icon'] = QIcon(QPixmap.fromImage(qimg))
                        item_dict['icon_loaded'] = True
                        self.folder_icon_lru[aid] = True
                        # Refresh Quick Inspector preview live if user is currently inspecting this folder
                        if (
                            hasattr(self, 'inspector_panel')
                            and self.inspector_panel.isVisible()
                            and self.inspector_panel.current_mode == "folder"
                            and self.inspector_panel.current_path
                            and os.path.basename(self.inspector_panel.current_path) == str(aid)
                        ):
                            self.inspector_panel._set_preview_pixmap(item_dict['icon'].pixmap(240, 240))
                else:
                    item_dict['icon_loaded'] = False
            elif blob_data is None:
                # Folder cover was invalidated (e.g. files added/removed) -> clear cached blob so cover worker regenerates it
                item_dict['grid_blob'] = None
                item_dict['icon'] = self.default_folder_icon
                item_dict['icon_loaded'] = False
                self.folder_icon_lru.pop(aid, None)
            item_dict['name'] = name
            item_dict['count'] = fcount
            if mtime: item_dict['mtime'] = mtime
            if ctime: item_dict['ctime'] = ctime
            
            row = self.folders_model.get_row_by_id(aid)
            if row >= 0:
                idx = self.folders_model.index(row, 0)
                self.folders_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole, Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.UserRole + 2, Qt.ItemDataRole.UserRole + 3, Qt.ItemDataRole.UserRole + 4])

            if allow_requeue and blob_data is None and int(fcount or 0) > 0 and aid not in self.folder_queue and aid not in self._priority_cover_inflight:
                self.folder_queue.append(aid)
                if not self.scan_timer.isActive() and self.rb_folders.isChecked():
                    self.scan_timer.start()
                if self.rb_folders.isChecked():
                    self.folder_scroll_timer.start(25)

    @pyqtSlot(int, list)
    def handle_folders_removed(self, gen_id, deleted_aids):
        if gen_id != self.scan_gen_id or not deleted_aids:
            return
        drop_set = set(deleted_aids)
        for aid in drop_set:
            self.folder_item_map.pop(aid, None)
            self.folder_icon_lru.pop(aid, None)
            self._priority_cover_inflight.discard(aid)
        if self.folder_queue:
            self.folder_queue = [a for a in self.folder_queue if a not in drop_set]
        self.folders_model.remove_ids(drop_set)

    @pyqtSlot(int, int)
    def handle_new_folder_found(self, gen_id, count):
        if gen_id != self.scan_gen_id: return
        self._folder_scan_completed = True
        self.progress_bar.setVisible(False); self.status_bar.showMessage(tr("main.status_folders_loaded"))
        idx = self.sort_combo.currentIndex()
        if idx >= 0:
            self.folders_model.sort(idx)
        self.loading_overlay.stop()
        self.folder_scroll_timer.start(50)

    def start_scan_all_files(self, folder, use_cache=True, filter_mode='ALL',
                             min_size=None, max_size=None, min_mtime=None, search_keyword=None,
                             tag_filter=None, parsed_query=None, rating_filter='ALL', sync_disk=False,
                             date_field='mtime'):
        self.files_model.update_data([])
        self.all_scanned_files = []
        self.file_item_map.clear()

        info_parts = [filter_mode]
        if rating_filter and rating_filter != 'ALL':
            info_parts.append(f"Rating: {rating_filter}")
        if tag_filter:
            info_parts.append(f"Tag: {tag_filter}")
        if parsed_query and parsed_query.raw_text:
            info_parts.append(f"Query: {parsed_query.raw_text}")
        elif search_keyword:
            info_parts.append(f"Keyword: {search_keyword}")

        self.status_bar.showMessage(tr("main.status_indexing", info=' | '.join(info_parts))); self.progress_bar.setVisible(True)
        self.loading_overlay.start(tr("main.overlay_files"))
        
        self.scan_worker = StreamScanner(folder, DB_FILE, self.scan_gen_id, use_cache, filter_mode,
                                         min_size, max_size, min_mtime, search_keyword, tag_filter,
                                         parsed_query=parsed_query, rating_filter=rating_filter,
                                         sync_disk=sync_disk, date_field=date_field)
        self.scan_worker.signals.scan_batch.connect(self.handle_stream_batch); self.scan_worker.signals.scan_finished.connect(self.handle_stream_finished)
        self.scan_pool.start(self.scan_worker); self.scan_timer.start()

    def force_rescan_files(self):
        if getattr(self, "_is_optimizing_db", False):
            return
        msgBox = QMessageBox(self)
        msgBox.setWindowTitle(tr("main.rescan_title"))
        msgBox.setText(tr("main.rescan_body"))
        
        btn_quick = msgBox.addButton(tr("main.rescan_quick"), QMessageBox.ButtonRole.AcceptRole)
        btn_full = msgBox.addButton(tr("main.rescan_full"), QMessageBox.ButtonRole.RejectRole)
        btn_optimize = msgBox.addButton(tr("main.rescan_opt"), QMessageBox.ButtonRole.ActionRole)
        btn_cancel = msgBox.addButton(tr("common.cancel"), QMessageBox.ButtonRole.DestructiveRole)
        msgBox.setEscapeButton(btn_cancel)
        msgBox.setDefaultButton(btn_cancel)
        
        msgBox.exec()
        clicked = msgBox.clickedButton()
        
        if clicked == btn_cancel or clicked is None:
            return
            
        if clicked == btn_optimize:
            self.optimize_database()
            return

        if not self.current_folder or not os.path.isdir(self.current_folder):
            QMessageBox.warning(self, tr("main.invalid_folder_title"), tr("main.invalid_folder_body"))
            return

        self.reset_and_kill_all()

        is_full = (clicked == btn_full)

        if self.stacked_widget.currentWidget() == self.page_detail and not is_full:
            detail_path = self.path_input.text().strip()
            if detail_path and os.path.isdir(detail_path):
                self.load_detail_images(detail_path)
            else:
                self.go_back()
            return

        if self.rb_folders.isChecked():
            self.folders_model.update_data([])
            self.folder_item_map.clear()
            
            if is_full:
                try:
                    c = self.main_db_conn.cursor()
                    c.execute("DELETE FROM thumbnails")
                    c.execute("DELETE FROM file_index")
                    self.main_db_conn.commit()
                except Exception as e:
                    logging.error(f"DB Error: {e}")
            self.start_scan_folders_cached(self.current_folder, force_full=is_full, deep_check=True)
        else:
            if is_full:
                try:
                    c = self.main_db_conn.cursor()
                    c.execute("DELETE FROM file_index")
                    self.main_db_conn.commit()
                except Exception as e:
                    logging.error(f"DB Error: {e}")
            self.files_model.update_data([])
            
            mode = 'ALL'
            if self.rb_photos.isChecked(): mode = 'PHOTO'
            elif self.rb_anim.isChecked(): mode = 'ANIMATE'
            self.last_filter_mode = mode
            
            size_idx = self.size_filter.currentIndex()
            min_size, max_size = None, None
            if size_idx == 1: max_size = 2 * 1024 * 1024
            elif size_idx == 2: min_size, max_size = 2 * 1024 * 1024, 10 * 1024 * 1024
            elif size_idx == 3: min_size, max_size = 10 * 1024 * 1024, 50 * 1024 * 1024
            elif size_idx == 4: min_size = 50 * 1024 * 1024

            date_idx = self.date_filter.currentIndex()
            min_mtime = None
            if date_idx == 1: min_mtime = time.time() - 24 * 60 * 60
            elif date_idx == 2: min_mtime = time.time() - 7 * 24 * 60 * 60
            elif date_idx == 3: min_mtime = time.time() - 30 * 24 * 60 * 60
            elif date_idx == 4: min_mtime = time.time() - 365 * 24 * 60 * 60
            
            from query_parser import parse_search_query
            parsed_q = parse_search_query(self.search_input.text().strip())
            active_rating = self.rating_filter.currentData() if hasattr(self, 'rating_filter') else 'ALL'
            if hasattr(self, 'btn_sfw_lock') and self.btn_sfw_lock.isChecked():
                active_rating = 'SFW'
                parsed_q.rating = 'SFW'
            elif hasattr(self, 'btn_nsfw_lock') and self.btn_nsfw_lock.isChecked():
                active_rating = 'NSFW'
                parsed_q.rating = 'NSFW'
            elif parsed_q.rating and parsed_q.rating != 'ALL':
                active_rating = parsed_q.rating

            date_field = self.date_field_combo.currentData() if hasattr(self, 'date_field_combo') else 'mtime'
            char_filter_val = self._get_selected_character_filter()
            self.start_scan_all_files(self.current_folder, use_cache=not is_full, filter_mode=mode,
                                      min_size=min_size, max_size=max_size, min_mtime=min_mtime,
                                      search_keyword=None,
                                      tag_filter=char_filter_val,
                                      parsed_query=parsed_q,
                                      rating_filter=active_rating,
                                      sync_disk=True,
                                      date_field=date_field)

    @pyqtSlot(int, list)
    def handle_stream_batch(self, gen_id, batch_files):
        if gen_id != self.scan_gen_id: return
        self.all_scanned_files.extend(batch_files)
        self.status_bar.showMessage(tr("main.status_found_files", count=len(self.all_scanned_files)))

    @pyqtSlot(int, int)
    def handle_stream_finished(self, gen_id, total_count):
        if gen_id != self.scan_gen_id: return
        self.progress_bar.setVisible(False)
        self.status_bar.showMessage(tr("main.status_building_ui", count=total_count))
        QApplication.processEvents()
        if gen_id != self.scan_gen_id:
            return

        # Deduplicate while preserving order
        seen_paths = {}
        for item_data in self.all_scanned_files:
            path = item_data[0] if isinstance(item_data, tuple) else item_data
            seen_paths[path] = item_data

        new_items = []
        for path, item_data in seen_paths.items():
            size = item_data[1] if isinstance(item_data, tuple) and len(item_data) > 1 else 0
            mtime = item_data[2] if isinstance(item_data, tuple) and len(item_data) > 2 else 0.0
            ctime = item_data[3] if isinstance(item_data, tuple) and len(item_data) > 3 else 0.0

            item_dict = {
                'id': path,
                'name': os.path.basename(path),
                'icon': self.default_file_icon,
                'type': 'FILE',
                'count': size,
                'mtime': mtime or 0.0,
                'ctime': ctime or 0.0,
                'loaded': False
            }
            new_items.append(item_dict)
            self.file_item_map[path] = item_dict

        self.files_model.update_data(new_items)
        idx = self.sort_combo.currentIndex()
        if idx >= 0:
            self.files_model.sort(idx)
        self.status_bar.showMessage(tr("main.status_ready_files", count=len(new_items)))

        self.scroll_timer.start(25)

        paths_only = list(seen_paths.keys())
        self.all_scanned_files = []
        
        if hasattr(self, 'bg_preloader') and self.bg_preloader:
            self.bg_preloader.stop()
            self.bg_preloader = None
        from workers import BackgroundThumbnailPreloader
        self.bg_preloader = BackgroundThumbnailPreloader(paths_only, DB_FILE, self.scan_gen_id)
        self.bg_pool.start(self.bg_preloader)
        self.loading_overlay.stop()

    def process_loading_queue(self):
        queue = self.get_current_queue()
        if not queue:
            self.scan_timer.stop()
            self.force_thumbnail_update = False
            self.quick_randomize_covers = False
            return
        if self.bg_pool.activeThreadCount() >= self.bg_pool.maxThreadCount():
            return
        batch = queue[:20]
        if self.rb_folders.isChecked(): self.folder_queue = self.folder_queue[20:]
        else: self.file_queue = self.file_queue[20:]
        
        is_folder_task = isinstance(batch[0], str) 
        if is_folder_task:
            for aid in batch:
                if aid in self._priority_cover_inflight:
                    continue
                item_dict = self.folder_item_map.get(aid)
                if (
                    item_dict is not None
                    and item_dict.get('grid_blob') is not None
                    and not self.force_thumbnail_update
                    and not self.quick_randomize_covers
                ):
                    continue
                w = ThumbnailGeneratorWorker(aid, os.path.join(self.current_folder, aid), DB_FILE, self.scan_gen_id, force_update=self.force_thumbnail_update, quick_randomize=self.quick_randomize_covers)
                w.signals.folder_updated.connect(self.handle_cover_generated)
                self.bg_pool.start(w, priority=0)

    def handle_main_click(self, index):
        if not index.isValid(): return
        item_data = index.model().get_item_data(index.row())
        if not item_data: return
        data_type = item_data.get('type')
        path_or_id = item_data.get('id')
        if data_type == 'FOLDER': 
            self.open_artist_folder(path_or_id)
        else: 
            self.open_lightbox_viewer(index.row(), index.model())

    def open_artist_folder(self, aid):
        path = os.path.join(self.current_folder, aid)
        if not os.path.exists(path): return
        self.scan_timer.stop()
        self.list_detail.clear_selection()
        self.stacked_widget.setCurrentWidget(self.page_detail)
        self._sync_list_zoom(self.list_detail, self.thumb_size)
        self.btn_back.setVisible(True)
        self.path_input.setText(path)
        self.load_detail_images(path)
        self._sync_selection_ui_for_current_page()

    def load_detail_images(self, path):
        """Loads artist folder images using Viewport Lazy Loading & LRU Cache for instant open and low RAM."""
        self.detail_model.update_data([])
        self.detail_item_map.clear()
        self.detail_icon_lru.clear()
        self.fg_pool.clear()
        self._priority_cover_inflight.clear()
        try:
            files = []
            with os.scandir(path) as it:
                for e in it:
                    if e.is_file() and not e.name.startswith('.') and os.path.splitext(e.name)[1].lower() in ALL_MEDIA_EXT:
                        files.append(e.path)
        except Exception:
            files = []

        new_items = []
        for f in files:
            try:
                st = os.stat(f)
                size = st.st_size
                mtime = st.st_mtime
                ctime = get_file_ctime(st)
            except Exception:
                size = 0
                mtime = 0.0
                ctime = 0.0

            item_dict = {
                'id': f,
                'name': os.path.basename(f),
                'icon': self.default_file_icon,
                'type': 'FILE',
                'count': size,
                'mtime': mtime,
                'ctime': ctime,
                'loaded': False
            }
            new_items.append(item_dict)
            self.detail_item_map[f] = item_dict

        self.detail_model.update_data(new_items)
        self.apply_sort(self.sort_combo.currentIndex())
        self.status_bar.showMessage(tr("main.status_detail_files", count=len(new_items), name=os.path.basename(path)))
        self.detail_scroll_timer.start(15)

        if files:
            if hasattr(self, 'bg_preloader') and self.bg_preloader:
                self.bg_preloader.stop()
                self.bg_preloader = None
            self.bg_preloader = BackgroundThumbnailPreloader(files, DB_FILE, self.scan_gen_id)
            self.bg_pool.start(self.bg_preloader)

    def load_visible_detail_thumbnails(self):
        try:
            if self.stacked_widget.currentWidget() != self.page_detail:
                return

            total_items = self.detail_model.rowCount()
            if total_items == 0:
                return

            viewport = self.list_detail.viewport()
            w = viewport.width()
            h = viewport.height()
            if w <= 0 or h <= 0:
                min_row, max_row = 0, min(total_items - 1, 40)
            else:
                rows = []
                step_y = max(30, h // 8)
                step_x = max(30, w // 6)
                for y in range(0, h + step_y, step_y):
                    cy = min(y, h - 1)
                    for x in range(0, w + step_x, step_x):
                        cx = min(x, w - 1)
                        idx = self.list_detail.indexAt(QPoint(cx, cy))
                        if idx.isValid():
                            rows.append(idx.row())
                if not rows:
                    min_row, max_row = 0, min(total_items - 1, 40)
                else:
                    min_row, max_row = min(rows), max(rows)

            buf_start = max(0, min_row - 25)
            buf_end = min(total_items, max_row + 60)

            current_active_paths = set()
            for r in range(buf_start, buf_end):
                item_dict = self.detail_model.get_item_data(r)
                if not item_dict:
                    continue
                path = item_dict['id']
                current_active_paths.add(path)

                if not item_dict.get('loaded', False):
                    item_dict['loaded'] = True
                    worker = ImageLoaderWorker(path, DB_FILE, self.scan_gen_id, lambda: self.scan_gen_id)
                    worker.signals.image_loaded.connect(self.update_single_detail_thumbnail)
                    self.fg_pool.start(worker)
                else:
                    if path in self.detail_icon_lru:
                        self.detail_icon_lru.move_to_end(path)

            while len(self.detail_icon_lru) > self.MAX_DETAIL_CACHE:
                old_path, _ = self.detail_icon_lru.popitem(last=False)
                if old_path not in current_active_paths:
                    item_dict = self.detail_item_map.get(old_path)
                    if item_dict and item_dict.get('loaded'):
                        item_dict['icon'] = self.default_file_icon
                        item_dict['loaded'] = False
                        row = self.detail_model.get_row_by_id(old_path)
                        if row >= 0:
                            idx = self.detail_model.index(row, 0)
                            self.detail_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])
        except Exception as e:
            logging.debug(f"Exception in load_visible_detail_thumbnails: {e}")

    @pyqtSlot(int, str, QImage, str)
    def update_single_detail_thumbnail(self, gen_id, path, qimg, ftype):
        try:
            if gen_id != self.scan_gen_id:
                return
            if path in self.detail_item_map:
                item_dict = self.detail_item_map[path]
                if qimg and not qimg.isNull():
                    pix = QPixmap.fromImage(qimg)
                else:
                    pix = QPixmap(240, 240)
                    pix.fill(QColor(40, 40, 40))
                pix = add_indicator(pix, ftype)
                item_dict['icon'] = QIcon(pix)

                self.detail_icon_lru[path] = True
                self.detail_icon_lru.move_to_end(path)

                row = self.detail_model.get_row_by_id(path)
                if row >= 0:
                    idx = self.detail_model.index(row, 0)
                    self.detail_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])
        except RuntimeError:
            pass

    @pyqtSlot(int, str, QImage, str)
    def add_detail_item(self, gen_id, path, qimg, ftype):
        if path in self.detail_item_map:
            self.update_single_detail_thumbnail(gen_id, path, qimg, ftype)
            return
        if qimg and not qimg.isNull():
            pix = QPixmap.fromImage(qimg)
        else:
            pix = QPixmap(240, 240)
            pix.fill(QColor(40, 40, 40))
            
        pix = add_indicator(pix, ftype)
        icon = QIcon(pix)
        
        try:
            st = os.stat(path)
            size = st.st_size
            mtime = st.st_mtime
            ctime = get_file_ctime(st)
        except Exception:
            size = 0
            mtime = 0.0
            ctime = 0.0

        item_dict = {
            'id': path,
            'name': os.path.basename(path),
            'icon': icon,
            'type': 'FILE',
            'count': size,
            'mtime': mtime,
            'ctime': ctime
        }
        self.detail_item_map[path] = item_dict
        self.detail_model.append_items([item_dict])

    def open_image_external(self, index):
        if not index.isValid(): return
        self.open_lightbox_viewer(index.row(), self.detail_model)

    def open_lightbox_viewer(self, current_row, model):
        from lightbox_viewer import LightboxViewerDialog
        target_path = None
        selected_item = model.get_item_data(current_row)
        if selected_item:
            target_path = selected_item.get('id')

        file_paths = []
        target_idx = 0
        for r in range(model.rowCount()):
            item = model.get_item_data(r)
            if item and item.get('type') == 'FILE':
                pid = item.get('id')
                if pid:
                    if target_path and pid == target_path:
                        target_idx = len(file_paths)
                    file_paths.append(pid)
        
        if not file_paths:
            return
            
        dlg = LightboxViewerDialog(file_paths, current_index=target_idx, parent=self)
        dlg.tag_search_requested.connect(self.apply_search_query_from_help)
        dlg.exec()
        self._refresh_tooltips_and_inspector()

    def show_folder_context_menu(self, pos):
        index = self.list_folders.indexAt(pos)
        if not index.isValid(): return
        item_data = self.folders_model.get_item_data(index.row())
        if not item_data: return
        aid = item_data.get('id')
        if not aid: return
        
        menu = QMenu(self)
        action_ai_scan = QAction(tr("main.ctx_folder_scan_ai"), self)
        artist_name = item_data.get('name') or aid
        action_ai_scan.triggered.connect(lambda: self.open_ai_tag_dialog(os.path.join(self.current_folder, aid), artist_name))
        menu.addAction(action_ai_scan)

        action_update_name = QAction(tr("main.ctx_folder_update_name"), self)
        action_update_name.triggered.connect(lambda: self.update_single_artist_name(aid))
        menu.addAction(action_update_name)

        action_randomize = QAction(tr("main.ctx_folder_rand_cover"), self)
        action_randomize.triggered.connect(lambda: self.randomize_single_folder_cover(aid))
        menu.addAction(action_randomize)
        menu.exec(self.list_folders.mapToGlobal(pos))

    def update_single_artist_name(self, aid):
        for _nw in getattr(self, "_name_update_workers", []):
            try: _nw.stop()
            except Exception: pass
        if hasattr(self, "_name_update_workers"):
            self._name_update_workers.clear()
        self.status_bar.showMessage(tr("main.status_lookup_artist", aid=aid))
        w = BooruNameUpdateWorker([aid])
        w.signals.api_updated.connect(self.handle_api_update)
        w.signals.api_log.connect(self.status_bar.showMessage)
        self.name_update_worker = w
        self._name_update_workers.append(w)
        self.api_pool.start(w)

    def show_file_context_menu(self, pos):
        sender_list = self.sender()
        if not sender_list: return
        index = sender_list.indexAt(pos)
        if not index.isValid(): return
        item_data = sender_list.model().get_item_data(index.row())
        if not item_data: return
        file_path = item_data.get('id')
        if not file_path: return

        menu = QMenu(self)

        sel_paths = sender_list.selected_paths() if hasattr(sender_list, "selected_paths") else []
        if sel_paths:
            cnt = len(sel_paths)
            act_batch_copy = QAction(tr("main.ctx_sel_copy", count=cnt), self)
            act_batch_copy.triggered.connect(lambda: self.copy_selected_files_to_folder(sel_paths))
            menu.addAction(act_batch_copy)

            act_batch_export = QAction(tr("main.ctx_sel_export", count=cnt), self)
            act_batch_export.triggered.connect(lambda: self.export_selected_dataset(sel_paths))
            menu.addAction(act_batch_export)

            act_batch_fav = QAction(tr("main.ctx_sel_fav", count=cnt), self)
            act_batch_fav.triggered.connect(lambda: self.batch_favorite_selected(sel_paths))
            menu.addAction(act_batch_fav)

            act_clear_sel = QAction(tr("main.ctx_sel_clear"), self)
            act_clear_sel.triggered.connect(sender_list.clear_selection)
            menu.addAction(act_clear_sel)
            menu.addSeparator()
        
        action_lightbox = QAction(tr("main.ctx_file_lightbox"), self)
        action_lightbox.triggered.connect(lambda: self.open_lightbox_viewer(index.row(), sender_list.model()))
        menu.addAction(action_lightbox)

        is_fav = is_file_favorite(DB_FILE, file_path)
        fav_label = tr("main.ctx_file_unfav") if is_fav else tr("main.ctx_file_fav")
        action_fav = QAction(fav_label, self)
        action_fav.triggered.connect(lambda: self.toggle_favorite_for_file(file_path))
        menu.addAction(action_fav)

        action_open = QAction(tr("main.ctx_file_external"), self)
        action_open.triggered.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(file_path)))
        menu.addAction(action_open)

        action_show_tags = QAction(tr("main.ctx_file_view_tags"), self)
        action_show_tags.triggered.connect(lambda: self.show_ai_tags_dialog(file_path))
        menu.addAction(action_show_tags)

        if not sel_paths:
            action_copy_single = QAction(tr("main.ctx_file_copy"), self)
            action_copy_single.triggered.connect(lambda: self.copy_selected_files_to_folder([file_path]))
            menu.addAction(action_copy_single)

            action_export_single = QAction(tr("main.ctx_file_export"), self)
            action_export_single.triggered.connect(lambda: self.export_selected_dataset([file_path]))
            menu.addAction(action_export_single)

        action_explorer = QAction(tr("main.ctx_file_explorer"), self)
        action_explorer.triggered.connect(lambda: self.open_in_explorer(file_path))
        menu.addAction(action_explorer)

        action_reload_thumb = QAction(tr("main.ctx_file_regen_thumb"), self)
        action_reload_thumb.triggered.connect(lambda: self.regenerate_file_thumbnail(file_path, index.row(), sender_list.model()))
        menu.addAction(action_reload_thumb)

        menu.exec(sender_list.mapToGlobal(pos))

    def toggle_favorite_for_file(self, file_path):
        now_fav = toggle_file_favorite(DB_FILE, file_path)
        fname = os.path.basename(file_path)
        self.status_bar.showMessage(tr("main.status_fav_added" if now_fav else "main.status_fav_removed", name=fname), 3000)

    def regenerate_file_thumbnail(self, file_path, row_idx, model):
        pil_img = None
        try:
            pil_img, ftype = load_media_thumbnail(file_path)
            if pil_img and ftype != 'ERROR':
                thumb_img = make_thumbnail_rgb(pil_img, (240, 240))
                bio = io.BytesIO()
                thumb_img.save(bio, 'JPEG', quality=85)
                blob = bio.getvalue()

                cursor = self.main_db_conn.cursor()
                cursor.execute("INSERT OR REPLACE INTO file_thumbnails (path, image_data) VALUES (?, ?)", (file_path, blob))
                self.main_db_conn.commit()

                qimg = QImage()
                qimg.loadFromData(blob)
                pix = QPixmap.fromImage(qimg)
                pix = add_indicator(pix, ftype)
                new_icon = QIcon(pix)

                if file_path in self.file_item_map:
                    self.file_item_map[file_path]['icon'] = new_icon
                    self.file_item_map[file_path]['loaded'] = True
                if file_path in self.detail_item_map:
                    self.detail_item_map[file_path]['icon'] = new_icon
                    self.detail_item_map[file_path]['loaded'] = True

                model.update_icon(row_idx, new_icon)
                self.status_bar.showMessage(tr("main.status_thumb_regen", name=os.path.basename(file_path)), 3000)
            elif ftype == 'ERROR':
                self.status_bar.showMessage(tr("main.status_thumb_err", name=os.path.basename(file_path)), 4000)
        except Exception as e:
            logging.error(f"Error regenerating thumbnail for {file_path}: {e}")
        finally:
            if pil_img is not None:
                try: pil_img.close()
                except Exception: pass

    def open_in_explorer(self, file_path):
        show_in_file_manager(file_path)

    def show_ai_tags_dialog(self, file_path):
        tags = get_file_tags(DB_FILE, file_path)
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("main.tags_dlg_title"))
        dlg.resize(500, 420)
        
        dlg_layout = QVBoxLayout(dlg)
        dlg_layout.setContentsMargins(16, 16, 16, 16)
        dlg_layout.setSpacing(12)

        lbl_fn = QLabel(f"<b>{tr('main.tags_dlg_file')}</b> {html.escape(os.path.basename(file_path))}")
        lbl_fn.setWordWrap(True)
        dlg_layout.addWidget(lbl_fn)

        text_edit = QTextEdit()
        text_edit.setReadOnly(True)
        text_edit.setStyleSheet("""
            QTextEdit {
                background-color: #121216;
                color: #f3f4f6;
                border: 1px solid #2d2d34;
                border-radius: 6px;
                padding: 8px;
                font-size: 13px;
            }
        """)

        html_content = []
        if tags and (tags.get('all') or tags.get('custom') or tags.get('is_favorite')):
            if tags.get('is_favorite'):
                html_content.append(f"<b style='color: #fbbf24;'>{tr('main.tags_dlg_fav')}</b><br><br>")

            if tags.get('custom'):
                html_content.append(f"<b style='color: #fcd34d;'>{tr('main.tags_dlg_custom')}</b><br>")
                custom_str = ", ".join([f"<b>#{html.escape(str(c[0]))}</b>" for c in tags['custom']])
                html_content.append(f"&nbsp;&nbsp;{custom_str}<br><br>")

            if tags.get('characters'):
                html_content.append(f"<b style='color: #60a5fa;'>{tr('main.tags_dlg_chars')}</b><br>")
                for c, conf in tags['characters']:
                    c_esc = html.escape(str(c))
                    c_title = html.escape(c.replace('_', ' ').title())
                    html_content.append(f"&nbsp;&nbsp;• <b>{c_title}</b> ({c_esc}) — <span style='color:#34d399;'>{int(conf*100)}%</span><br>")
                html_content.append("<br>")
            
            if tags.get('series'):
                html_content.append(f"<b style='color: #a78bfa;'>{tr('main.tags_dlg_series')}</b><br>")
                for s, conf in tags['series']:
                    s_esc = html.escape(str(s))
                    s_title = html.escape(s.replace('_', ' ').title())
                    html_content.append(f"&nbsp;&nbsp;• <b>{s_title}</b> ({s_esc}) — <span style='color:#34d399;'>{int(conf*100)}%</span><br>")
                html_content.append("<br>")

            has_rating = any(cat in (5, 9) for _, cat, _ in tags.get('all', []))
            if has_rating and tags.get('rating'):
                r = str(tags['rating'])
                r_color = "#34d399" if r == "general" else "#f59e0b" if r in ("sensitive", "questionable") else "#ef4444"
                html_content.append(f"<b style='color: #fbbf24;'>{tr('main.tags_dlg_rating')}</b> <span style='color: {r_color}; font-weight: bold;'>{html.escape(r.upper())}</span><br><br>")

            if tags.get('general'):
                html_content.append(f"<b style='color: #9ca3af;'>{tr('main.tags_dlg_general')}</b><br>")
                gen_tags = ", ".join([f"<span style='color:#d1d5db;'>{html.escape(str(g[0]))}</span> ({int(g[1]*100)}%)" for g in tags['general']])
                html_content.append(f"&nbsp;&nbsp;{gen_tags}<br>")
        else:
            html_content.append(f"<p style='color: #9ca3af;'>{tr('main.tags_dlg_none')}</p>")

        text_edit.setHtml("".join(html_content))
        dlg_layout.addWidget(text_edit)

        btn_row = QHBoxLayout()
        btn_copy = QPushButton(tr("main.tags_dlg_copy"))
        def copy_tags():
            all_tag_names = [t[0] for t in (tags.get('all', []) if tags else []) if t[0] not in ('__none__', 'favorite')]
            if all_tag_names:
                QApplication.clipboard().setText(", ".join(all_tag_names))
                btn_copy.setText(tr("main.tags_dlg_copied"))
                safe_single_shot(1500, btn_copy, lambda: btn_copy.setText(tr("main.tags_dlg_copy")))
        btn_copy.clicked.connect(copy_tags)
        btn_row.addWidget(btn_copy)

        btn_close = QPushButton(tr("common.close"))
        btn_close.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_close)
        dlg_layout.addLayout(btn_row)

        dlg.exec()

    def randomize_single_folder_cover(self, aid):
        self.status_bar.showMessage(tr("main.status_rand_cover", aid=aid))
        w = ThumbnailGeneratorWorker(aid, os.path.join(self.current_folder, aid), DB_FILE, self.scan_gen_id, force_update=True)
        w.signals.folder_updated.connect(self.handle_cover_generated)
        self.bg_pool.start(w)

    def randomize_folder_covers(self):
        if not self.current_folder:
            return
        msgBox = QMessageBox(self)
        msgBox.setWindowTitle(tr("main.rand_cover_title"))
        msgBox.setText(tr("main.rand_cover_body"))
        
        btn_quick = msgBox.addButton(tr("main.rand_cover_quick"), QMessageBox.ButtonRole.AcceptRole)
        btn_full = msgBox.addButton(tr("main.rand_cover_full"), QMessageBox.ButtonRole.RejectRole)
        btn_cancel = msgBox.addButton(tr("common.cancel"), QMessageBox.ButtonRole.DestructiveRole)
        msgBox.setEscapeButton(btn_cancel)
        msgBox.setDefaultButton(btn_cancel)
        
        msgBox.exec()
        clicked = msgBox.clickedButton()
        if clicked == btn_cancel or clicked is None:
            return
            
        self.reset_and_kill_all()
        if not self.rb_folders.isChecked():
            self.rb_folders.blockSignals(True)
            self.rb_folders.setChecked(True)
            self.rb_folders.blockSignals(False)
            self.current_view_mode = 'folders'
            self.stacked_widget.setCurrentWidget(self.page_folders)
            self.btn_back.setVisible(False)
            self.path_input.setText(self.current_folder)
            self._sync_selection_ui_for_current_page()
        elif self.stacked_widget.currentWidget() == self.page_detail:
            self.stacked_widget.setCurrentWidget(self.page_folders)
            self.btn_back.setVisible(False)
            self.path_input.setText(self.current_folder)
            self._sync_selection_ui_for_current_page()
        
        self.folders_model.update_data([])
        self.folder_item_map.clear()
        
        if clicked == btn_quick:
            self.force_thumbnail_update = False
            self.quick_randomize_covers = True
        else:
            self.force_thumbnail_update = True
            self.quick_randomize_covers = False
            
        self.start_scan_folders_cached(self.current_folder)

    def go_back(self):
        if getattr(self, "_is_optimizing_db", False):
            return
        if self.stacked_widget.currentWidget() != self.page_detail:
            return
        self.detail_scroll_timer.stop()
        if hasattr(self, 'bg_preloader') and self.bg_preloader:
            self.bg_preloader.stop()
            self.bg_preloader = None
        self.fg_pool.clear()
        self._priority_cover_inflight.clear()
        self.list_detail.clear_selection()
        self.detail_model.update_data([])
        self.detail_item_map.clear()
        self.detail_icon_lru.clear()
        if self.rb_folders.isChecked():
            self.stacked_widget.setCurrentWidget(self.page_folders)
            self._sync_list_zoom(self.list_folders, self.thumb_size)
            self.folder_scroll_timer.start(25)
        else:
            self.stacked_widget.setCurrentWidget(self.page_files)
            self._sync_list_zoom(self.list_files, self.thumb_size)
            self.scroll_timer.start(25)
        if self.get_current_queue(): self.scan_timer.start()
        self.btn_back.setVisible(False); self.path_input.setText(self.current_folder)
        self._sync_selection_ui_for_current_page()

    def show_search_help_dialog(self):
        from components import SearchHelpDialog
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
        from query_parser import parse_search_query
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
            self.inspector_panel.inspect_file(fp, icon=(it.get('icon') if it else None), db_file=DB_FILE)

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

    def open_ai_tag_dialog(self, specific_folder=None, artist_name=None):
        if not specific_folder:
            if hasattr(self, 'stacked_widget') and self.stacked_widget.currentWidget() == self.page_detail:
                specific_folder = self.path_input.text()
                artist_name = os.path.basename(specific_folder)
        dlg = AiTagDialog(self, initial_root_path=specific_folder, target_artist_name=artist_name)
        dlg.exec()
        self.refresh_character_filters()
        self._refresh_tooltips_and_inspector()

    def open_dashboard_dialog(self):
        from dashboard_dialog import DashboardDialog
        dlg = DashboardDialog(self, on_apply_query=self.apply_search_query_from_help)
        dlg.exec()

    def open_duplicate_finder_dialog(self):
        dlg = DuplicateFinderDialog(self, root_path=self.current_folder or None, db_file=DB_FILE)
        dlg.exec()
        deleted = getattr(dlg, 'deleted_paths', None)
        if deleted:
            self.files_model.remove_ids(deleted)
            self.detail_model.remove_ids(deleted)
            for p in deleted:
                self.file_item_map.pop(p, None)
                self.detail_item_map.pop(p, None)
                self.file_icon_lru.pop(p, None)
                self.detail_icon_lru.pop(p, None)
            self.sync_after_download(getattr(dlg, 'affected_artists', None), self.current_folder)

    def open_corrupt_checker_dialog(self):
        dlg = CorruptFileDialog(self, root_path=self.current_folder or None)
        dlg.exec()

    def _get_active_file_view(self):
        cur = self.stacked_widget.currentWidget()
        if cur == self.page_detail:
            return self.list_detail
        if cur == self.page_files:
            return self.list_files
        return None

    def _get_current_view_paths(self):
        cur = self.stacked_widget.currentWidget()
        if cur == self.page_detail:
            return [it.get('id') for it in self.detail_model._data if it.get('id')]
        if cur == self.page_files:
            return [it.get('id') for it in self.files_model._data if it.get('id')]
        return []

    def toggle_select_mode(self, checked: bool):
        self.list_files.set_select_mode(bool(checked))
        self.list_detail.set_select_mode(bool(checked))
        self.btn_select_mode.setText(tr("main.btn_selecting") if checked else tr("main.btn_select"))
        self._update_selection_bar()

    def _sync_selection_ui_for_current_page(self):
        is_file_page = self._get_active_file_view() is not None
        if hasattr(self, "btn_select_mode"):
            self.btn_select_mode.setVisible(is_file_page)
        if not is_file_page:
            if hasattr(self, "selection_bar"):
                self.selection_bar.setVisible(False)
            return
        self._update_selection_bar()

    def _update_selection_bar(self, _count=None):
        if not hasattr(self, "selection_bar"):
            return
        active_view = self._get_active_file_view()
        if active_view is None:
            self.selection_bar.setVisible(False)
            return
        cnt = active_view.selected_count()
        in_mode = hasattr(self, "btn_select_mode") and self.btn_select_mode.isChecked()
        self.selection_bar.setVisible(cnt > 0 or in_mode)
        if cnt > 0:
            self.lbl_selection_count.setText(tr("main.sel_count", count=cnt))
        else:
            self.lbl_selection_count.setText(tr("main.sel_hint"))
        has_sel = cnt > 0
        self.btn_sel_copy.setEnabled(has_sel)
        self.btn_sel_export.setEnabled(has_sel)
        self.btn_sel_fav.setEnabled(has_sel)
        self.btn_sel_clear.setEnabled(has_sel or in_mode)

    def select_all_current_view(self):
        active_view = self._get_active_file_view()
        if active_view is not None:
            active_view.select_all()

    def invert_selection_current_view(self):
        active_view = self._get_active_file_view()
        if active_view is not None:
            active_view.invert_selection()

    def clear_selection_current_view(self):
        active_view = self._get_active_file_view()
        had_sel = active_view is not None and active_view.selected_count() > 0
        if active_view is not None:
            active_view.clear_selection()
        if not had_sel and hasattr(self, "btn_select_mode") and self.btn_select_mode.isChecked():
            self.btn_select_mode.setChecked(False)

    def copy_selected_files_to_folder(self, explicit_paths=None):
        active_view = self._get_active_file_view()
        sel_paths = list(explicit_paths) if explicit_paths is not None else (
            active_view.selected_paths() if active_view is not None else []
        )
        if not sel_paths:
            return
        dlg = DatasetExporterDialog(
            self,
            file_paths=self._get_current_view_paths(),
            selected_paths=sel_paths,
            db_file=DB_FILE,
            initial_mode="COPY_ONLY",
            initial_rating="ALL",
        )
        dlg.exec()

    def export_selected_dataset(self, explicit_paths=None):
        active_view = self._get_active_file_view()
        sel_paths = list(explicit_paths) if explicit_paths is not None else (
            active_view.selected_paths() if active_view is not None else []
        )
        if not sel_paths:
            return
        dlg = DatasetExporterDialog(
            self,
            file_paths=self._get_current_view_paths(),
            selected_paths=sel_paths,
            db_file=DB_FILE,
            initial_mode="DATASET",
            initial_rating="ALL",
        )
        dlg.exec()

    def batch_favorite_selected(self, explicit_paths=None):
        active_view = self._get_active_file_view()
        sel_paths = list(explicit_paths) if explicit_paths is not None else (
            active_view.selected_paths() if active_view is not None else []
        )
        if not sel_paths:
            return
        added = set_files_favorite(DB_FILE, sel_paths, fav_state=True)
        self._refresh_tooltips_and_inspector()
        self.status_bar.showMessage(tr("main.status_batch_fav", count=added), 4000)

    def open_dataset_exporter_dialog(self):
        current_paths = self._get_current_view_paths()
        active_view = self._get_active_file_view()
        sel_paths = active_view.selected_paths() if active_view is not None else []

        if sel_paths:
            init_rating = "ALL"
        elif hasattr(self, "btn_sfw_lock") and self.btn_sfw_lock.isChecked():
            init_rating = "SFW"
        elif hasattr(self, "btn_nsfw_lock") and self.btn_nsfw_lock.isChecked():
            init_rating = "NSFW"
        else:
            rf = self.rating_filter.currentData() if hasattr(self, "rating_filter") else None
            if rf in ("QUESTIONABLE", "EXPLICIT"):
                rf = "NSFW"
            init_rating = rf if rf in ("SFW", "GENERAL", "SENSITIVE", "NSFW") else "SFW"

        dlg = DatasetExporterDialog(
            self,
            file_paths=current_paths,
            selected_paths=sel_paths,
            db_file=DB_FILE,
            initial_mode="DATASET",
            initial_rating=init_rating,
        )
        dlg.exec()

    def refresh_character_filters(self):
        if hasattr(self, 'char_filter'):
            current_data = self.char_filter.currentData()
            self.char_filter.blockSignals(True)
            self.char_filter.clear()
            self.char_filter.addItem(tr("main.all_characters"), "__ALL__")
            chars = get_all_characters(DB_FILE, min_count=1)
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
            suggestions = get_all_search_suggestions(DB_FILE)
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
            self.config = load_app_config()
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
            self.config = update_app_config(delta)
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

    def start_name_update(self):
        targets = []
        for item_dict in self.folder_item_map.values():
            aid = str(item_dict.get('id', ''))
            current_name = item_dict.get('name', '')
            if current_name == aid or current_name.startswith(f"{aid} ("):
                targets.append(aid)
                
        if not targets: 
            return QMessageBox.information(self, tr("common.info"), tr("main.update_names_none"))
            
        if len(targets) > 1000:
            reply = QMessageBox.question(self, tr("main.update_names_big_title"),
                                         tr("main.update_names_big_body", count=len(targets)),
                                         QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return
                
        for _nw in getattr(self, "_name_update_workers", []):
            try: _nw.stop()
            except Exception: pass
        if hasattr(self, "_name_update_workers"):
            self._name_update_workers.clear()
        self.status_bar.showMessage(tr("main.status_updating_names", count=len(targets)))
        
        w = BooruNameUpdateWorker(targets)
        w.signals.api_updated.connect(self.handle_api_update)
        w.signals.api_log.connect(self.status_bar.showMessage)
        self.name_update_worker = w
        self._name_update_workers.append(w)
        self.api_pool.start(w)

    @pyqtSlot(str, str, object)
    def handle_api_update(self, aid, name, avatar_blob):
        item_dict = self.folder_item_map.get(aid)
        if item_dict:
            item_dict['name'] = f"{name} ({aid})"
            
            if avatar_blob:
                item_dict['profile_blob'] = avatar_blob
                if aid in self.folder_icon_lru or item_dict.get('icon_loaded'):
                    grid_blob = item_dict.get('grid_blob')
                    if grid_blob:
                        qimg = QImage.fromData(grid_blob)
                        if not qimg.isNull():
                            qimg = overlay_avatar_on_grid(qimg, avatar_blob)
                            item_dict['icon'] = QIcon(QPixmap.fromImage(qimg))
                            self.folder_icon_lru[aid] = True
            
            row = self.folders_model.get_row_by_id(aid)
            if row >= 0:
                idx = self.folders_model.index(row, 0)
                self.folders_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole, Qt.ItemDataRole.DisplayRole])

    @staticmethod
    def _is_legacy_empty_quadrant_cover(qimg: QImage) -> bool:
        """
        Detects pre-V.34 2x2 folder covers that left empty dark (30,30,30) quadrants
        on folders with 1-3 images by sampling 5 points in the bottom-right quadrant (<0.005ms).
        """
        if qimg is None or qimg.isNull() or qimg.width() < 230 or qimg.height() < 230:
            return False
        for px, py in ((140, 140), (180, 180), (220, 140), (140, 220), (220, 220)):
            c = qimg.pixelColor(px, py)
            if abs(c.red() - 30) > 8 or abs(c.green() - 30) > 8 or abs(c.blue() - 30) > 8:
                return False
        return True

    def _queue_adaptive_cover_upgrade(self, aid: str):
        if not self.current_folder:
            return
        folder_path = os.path.join(self.current_folder, str(aid))
        if not os.path.isdir(folder_path):
            return
        w = ThumbnailGeneratorWorker(
            aid, folder_path, DB_FILE, self.scan_gen_id, force_update=True
        )
        w.signals.folder_updated.connect(self.handle_cover_generated)
        self.bg_pool.start(w, priority=1)

    def _queue_priority_missing_cover(self, aid: str):
        """Immediately generates a missing cover for a folder currently visible in the viewport on fg_pool."""
        if not self.current_folder or aid in self._priority_cover_inflight:
            return
        folder_path = os.path.join(self.current_folder, str(aid))
        if not os.path.isdir(folder_path):
            return
        self._priority_cover_inflight.add(aid)
        if aid in self.folder_queue:
            try:
                self.folder_queue.remove(aid)
            except ValueError:
                pass
        w = ThumbnailGeneratorWorker(
            aid, folder_path, DB_FILE, self.scan_gen_id, force_update=False
        )
        w.signals.folder_updated.connect(self.handle_cover_generated)
        self.fg_pool.start(w, priority=2)

    # === Smooth Buffer & LRU Cache (Folder View) ===
    def load_visible_folder_icons(self):
        try:
            if self.stacked_widget.currentWidget() != self.page_folders:
                return

            total_items = self.folders_model.rowCount()
            if total_items == 0:
                return

            viewport = self.list_folders.viewport()
            w = viewport.width()
            h = viewport.height()
            if w <= 0 or h <= 0:
                return

            rows = []
            step_y = max(30, h // 8)
            step_x = max(30, w // 6)
            for y in range(0, h + step_y, step_y):
                cy = min(y, h - 1)
                for x in range(0, w + step_x, step_x):
                    cx = min(x, w - 1)
                    idx = self.list_folders.indexAt(QPoint(cx, cy))
                    if idx.isValid():
                        rows.append(idx.row())

            if not rows:
                min_row = 0
                max_row = min(total_items - 1, 60)
            else:
                min_row = min(rows)
                max_row = max(rows)

            buf_start = max(0, min_row - 50)
            buf_end = min(total_items, max_row + 120)
            upgrade_end = min(total_items, max_row + 16)

            current_active_ids = set()
            changed_rows = []

            for r in range(buf_start, buf_end):
                item_dict = self.folders_model.get_item_data(r)
                if not item_dict:
                    continue
                aid = item_dict['id']
                current_active_ids.add(aid)

                self.folder_icon_lru[aid] = True
                self.folder_icon_lru.move_to_end(aid)

                decoded_qimg = None
                if not item_dict.get('icon_loaded', False):
                    grid_blob = item_dict.get('grid_blob')
                    if grid_blob:
                        qimg = QImage.fromData(grid_blob)
                        if not qimg.isNull():
                            decoded_qimg = qimg
                            profile_blob = item_dict.get('profile_blob')
                            if profile_blob:
                                qimg = overlay_avatar_on_grid(qimg, profile_blob)
                            item_dict['icon'] = QIcon(QPixmap.fromImage(qimg))
                    item_dict['icon_loaded'] = True
                    changed_rows.append(r)

                # Priority visible-first generation: if a visible folder has no cover yet, generate it immediately on fg_pool
                if (
                    min_row <= r < upgrade_end
                    and self.current_folder
                    and item_dict.get('grid_blob') is None
                    and int(item_dict.get('count') or 0) > 0
                    and aid not in self._priority_cover_inflight
                ):
                    self._queue_priority_missing_cover(aid)

                # Seamlessly auto-upgrade visible legacy 1-3 image covers (with empty dark quadrants) in background
                elif (
                    min_row <= r < upgrade_end
                    and self.current_folder
                    and not item_dict.get('adaptive_upgraded', False)
                    and int(item_dict.get('count') or 0) in (1, 2, 3)
                ):
                    item_dict['adaptive_upgraded'] = True
                    check_img = decoded_qimg
                    if check_img is None:
                        grid_blob = item_dict.get('grid_blob')
                        if grid_blob:
                            check_img = QImage.fromData(grid_blob)
                    if check_img is not None and self._is_legacy_empty_quadrant_cover(check_img):
                        self._queue_adaptive_cover_upgrade(aid)

            if changed_rows:
                min_c = min(changed_rows)
                max_c = max(changed_rows)
                top_idx = self.folders_model.index(min_c, 0)
                bottom_idx = self.folders_model.index(max_c, 0)
                self.folders_model.dataChanged.emit(top_idx, bottom_idx, [Qt.ItemDataRole.DecorationRole])

            while len(self.folder_icon_lru) > self.MAX_FOLDER_CACHE:
                old_aid, _ = self.folder_icon_lru.popitem(last=False)
                if old_aid not in current_active_ids:
                    item_dict = self.folder_item_map.get(old_aid)
                    if item_dict and item_dict.get('icon_loaded'):
                        item_dict['icon'] = self.default_folder_icon
                        item_dict['icon_loaded'] = False
                        row = self.folders_model.get_row_by_id(old_aid)
                        if row >= 0:
                            idx = self.folders_model.index(row, 0)
                            self.folders_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])

        except Exception as e:
            logging.debug(f"[main.py] Exception in load_visible_folder_icons: {e}")

    # === Smooth Buffer & LRU Cache (File View) ===
    def load_visible_thumbnails(self):
        try:
            if self.stacked_widget.currentWidget() != self.page_files:
                return

            total_items = self.files_model.rowCount()
            if total_items == 0:
                return

            viewport = self.list_files.viewport()
            w = viewport.width()
            h = viewport.height()
            if w <= 0 or h <= 0:
                return

            rows = []
            step_y = max(30, h // 8)
            step_x = max(30, w // 6)
            for y in range(0, h + step_y, step_y):
                cy = min(y, h - 1)
                for x in range(0, w + step_x, step_x):
                    cx = min(x, w - 1)
                    idx = self.list_files.indexAt(QPoint(cx, cy))
                    if idx.isValid():
                        rows.append(idx.row())

            if not rows:
                min_row = 0
                max_row = min(total_items - 1, 40)
            else:
                min_row = min(rows)
                max_row = max(rows)

            buf_start = max(0, min_row - 30)
            buf_end = min(total_items, max_row + 80)

            current_active_paths = set()
            for r in range(buf_start, buf_end):
                item_dict = self.files_model.get_item_data(r)
                if not item_dict:
                    continue
                path = item_dict['id']
                current_active_paths.add(path)

                if not item_dict.get('loaded', False):
                    item_dict['loaded'] = True
                    w = ImageLoaderWorker(path, DB_FILE, self.scan_gen_id, lambda: self.scan_gen_id)
                    w.signals.image_loaded.connect(self.update_single_file_thumbnail)
                    self.fg_pool.start(w)
                else:
                    if path in self.file_icon_lru:
                        self.file_icon_lru.move_to_end(path)

            while len(self.file_icon_lru) > self.MAX_FILE_CACHE:
                old_path, _ = self.file_icon_lru.popitem(last=False)
                if old_path not in current_active_paths:
                    item_dict = self.file_item_map.get(old_path)
                    if item_dict and item_dict.get('loaded'):
                        item_dict['icon'] = self.default_file_icon
                        item_dict['loaded'] = False
                        row = self.files_model.get_row_by_id(old_path)
                        if row >= 0:
                            idx = self.files_model.index(row, 0)
                            self.files_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])

        except Exception as e:
            logging.debug(f"[main.py] Exception in load_visible_thumbnails: {e}")

    @pyqtSlot(int, str, QImage, str)
    def update_single_file_thumbnail(self, gen_id, path, qimg, ftype):
        try:
            if gen_id != self.scan_gen_id: return
            if path in self.file_item_map:
                item_dict = self.file_item_map[path]
                if qimg and not qimg.isNull():
                    pix = QPixmap.fromImage(qimg)
                else:
                    pix = QPixmap(240, 240)
                    pix.fill(QColor(40, 40, 40))
                pix = add_indicator(pix, ftype)
                item_dict['icon'] = QIcon(pix)
                
                self.file_icon_lru[path] = True
                self.file_icon_lru.move_to_end(path)
                
                row = self.files_model.get_row_by_id(path)
                if row >= 0:
                    idx = self.files_model.index(row, 0)
                    self.files_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])
        except RuntimeError:
            pass
        except Exception as e:
            logging.debug(f"[main.py] Exception in update_single_file_thumbnail for {path}: {e}")

    def optimize_database(self):
        if getattr(self, "_is_optimizing_db", False):
            return
        msg = QMessageBox.question(self, tr("main.opt_db_title"),
                                   tr("main.opt_db_body"),
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if msg == QMessageBox.StandardButton.Yes:
            self._is_optimizing_db = True
            self.reset_and_kill_all()
            for _pool in (self.bg_pool, self.fg_pool, self.scan_pool, self.api_pool):
                _pool.waitForDone(3000)
            if self.centralWidget():
                self.centralWidget().setEnabled(False)
            self.status_bar.showMessage(tr("main.status_opt_running"))
            self.loading_overlay.start(tr("main.overlay_optimize"))
            
            close_all_thread_local_conns()
            try:
                self.main_db_conn.close()
            except Exception:
                pass
                
            w = DatabaseOptimizerWorker(DB_FILE)
            w.signals.api_log.connect(self.handle_optimize_finished)
            self.bg_pool.start(w)

    def handle_optimize_finished(self, status):
        try:
            self.main_db_conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        finally:
            self._is_optimizing_db = False
            if self.centralWidget():
                self.centralWidget().setEnabled(True)
            self.loading_overlay.stop()
        if hasattr(self, 'stacked_widget'):
            cur = self.stacked_widget.currentWidget()
            if cur == self.page_folders:
                self.folder_scroll_timer.start(25)
            elif cur == self.page_files:
                self.scroll_timer.start(25)
            elif cur == self.page_detail:
                self.detail_scroll_timer.start(25)
        if status == "SUCCESS":
            self.status_bar.showMessage(tr("main.status_opt_ok"))
            QMessageBox.information(self, tr("common.success"), tr("main.opt_db_ok"))
        else:
            self.status_bar.showMessage(tr("main.status_opt_fail"))
            QMessageBox.warning(self, tr("common.error"), tr("main.opt_db_fail", status=status))

    def open_download_tool(self):
        dlg = PixivDownloadDialog(self, self.current_folder)
        dlg.exec()

    def sync_after_download(self, affected_artist_ids=None, output_dir=None):
        """
        Instantly synchronizes Folders, Artist Detail, All Files/Photos/Animate,
        and Character/Tag search filters after a download (complete, partial, or cancelled)
        without wiping or re-scanning the entire library from scratch.
        """
        self.refresh_character_filters()
        if not self.current_folder:
            return

        # Verify download target matches current library folder (case/slash insensitive on Windows)
        if output_dir:
            norm_cur = os.path.normcase(os.path.normpath(self.current_folder))
            norm_out = os.path.normcase(os.path.normpath(output_dir))
            if norm_out != norm_cur:
                return

        affected = [str(a).strip() for a in (affected_artist_ids or []) if str(a).strip()]

        # 1. Live-patch affected artist folders directly into folders_model & folder_item_map in 0ms
        if affected and self.folders_model.rowCount() > 0:
            new_items = []
            try:
                cur = self.main_db_conn.cursor()
                for aid in affected:
                    cur.execute(
                        """
                        SELECT t.artist_id, a.name, a.profile_blob, t.image_data,
                               t.folder_mtime, t.file_count, t.folder_ctime
                        FROM thumbnails t
                        LEFT JOIN artists a ON t.artist_id = a.artist_id
                        WHERE t.artist_id = ?
                        """,
                        (aid,)
                    )
                    row = cur.fetchone()
                    if not row:
                        continue
                    _, aname, profile_blob, grid_blob, mtime, fcount, ctime = row
                    dname = f"{aname} ({aid})" if aname else aid
                    mtime = mtime or 0.0
                    ctime = ctime or 0.0
                    fcount = fcount or 0

                    if aid in self.folder_item_map:
                        item_dict = self.folder_item_map[aid]
                        item_dict['name'] = dname
                        item_dict['count'] = fcount
                        item_dict['mtime'] = mtime
                        item_dict['ctime'] = ctime
                        if profile_blob:
                            item_dict['profile_blob'] = profile_blob
                        if grid_blob is None:
                            item_dict['grid_blob'] = None
                            item_dict['icon'] = self.default_folder_icon
                            item_dict['icon_loaded'] = False
                            self.folder_icon_lru.pop(aid, None)
                        else:
                            item_dict['grid_blob'] = grid_blob
                            item_dict['icon_loaded'] = False
                            self.folder_icon_lru.pop(aid, None)
                        r_idx = self.folders_model.get_row_by_id(aid)
                        if r_idx >= 0:
                            idx = self.folders_model.index(r_idx, 0)
                            self.folders_model.dataChanged.emit(
                                idx, idx,
                                [
                                    Qt.ItemDataRole.DecorationRole,
                                    Qt.ItemDataRole.DisplayRole,
                                    Qt.ItemDataRole.UserRole + 2,
                                    Qt.ItemDataRole.UserRole + 3,
                                    Qt.ItemDataRole.UserRole + 4,
                                ]
                            )
                    else:
                        item_dict = {
                            'id': aid,
                            'name': dname,
                            'icon': self.default_folder_icon,
                            'type': 'FOLDER',
                            'count': fcount,
                            'mtime': mtime,
                            'ctime': ctime,
                            'grid_blob': grid_blob,
                            'profile_blob': profile_blob,
                            'icon_loaded': False,
                        }
                        self.folder_item_map[aid] = item_dict
                        new_items.append(item_dict)

                    if grid_blob is None and fcount > 0:
                        self._queue_priority_missing_cover(aid)

                if new_items:
                    self.folders_model.append_items(new_items)
            except Exception as e:
                logging.error(f"Error patching folders after download: {e}")

        # 2. Refresh whichever page the user is currently viewing without kicking them out
        cur_page = self.stacked_widget.currentWidget()
        if cur_page == self.page_detail:
            detail_path = self.path_input.text().strip()
            if detail_path and os.path.isdir(detail_path):
                self.load_detail_images(detail_path)
            else:
                self.go_back()
        elif cur_page == self.page_files:
            self.perform_search()
        else:
            if not affected or self.folders_model.rowCount() == 0:
                self.current_view_mode = None
                self.folders_model.update_data([])
                self.folder_item_map.clear()
                self.refresh_view()
            else:
                if self.search_input.text().strip():
                    self.perform_search()
                else:
                    self.apply_sort(self.sort_combo.currentIndex())
                    self.folder_scroll_timer.start(15)
                self.status_bar.showMessage(
                    tr("main.status_library_synced", count=len(affected)),
                    5000,
                )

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


if __name__ == "__main__":
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(AppConfig.APP_USER_MODEL_ID)
    except Exception:
        pass

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = PixivManagerApp()
    window.show()
    sys.exit(app.exec())
