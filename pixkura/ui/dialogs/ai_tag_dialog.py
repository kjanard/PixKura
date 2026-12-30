import os
import time
import html
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QProgressBar, QTextEdit, QSlider, QCheckBox, QComboBox,
    QGroupBox, QMessageBox, QFrame, QWidget, QSplitter, QFileDialog,
    QTabWidget, QLineEdit
)
from PyQt6.QtCore import Qt, QThreadPool, pyqtSlot, QThread, pyqtSignal, QTimer, QObject, QRunnable
from PyQt6.QtGui import QFont, QColor, QIcon, QPixmap

from pixkura.core.paths import BACKUPS_DIR
from pixkura.core.config import (
    BASE_DIR, DB_FILE, DEFAULT_CHARACTER_THRESHOLD, DEFAULT_GENERAL_THRESHOLD,
    AVAILABLE_AI_MODELS, DEFAULT_MODEL_KEY, load_app_config, update_app_config,
    get_ai_model_display_name
)
from pixkura.core.i18n import tr
from pixkura.services.tagger import WD14Tagger, get_model_paths
from pixkura.workers import AiTaggingWorker, DanbooruTagResolverWorker, MasterCascadeTagWorker
from pixkura.data.database import get_tag_stats, backup_database, clear_all_ai_tags
from pixkura.core.utils import detect_drive_media_type


_DETACHED_THREADS = set()


def _detach_running_thread(thread_obj):
    """Safely detaches a still-running QThread from a closing WA_DeleteOnClose dialog."""
    if thread_obj is None:
        return
    try:
        thread_obj.setParent(None)
    except Exception:
        pass
    _DETACHED_THREADS.add(thread_obj)
    try:
        thread_obj.finished.connect(
            lambda t=thread_obj: (_DETACHED_THREADS.discard(t), t.deleteLater())
        )
    except Exception:
        pass


class ModelUpdateCheckThread(QThread):
    finished = pyqtSignal(str, bool, int, int, str)  # model_key, has_update, remote_sz, local_sz, err

    def __init__(self, model_key=DEFAULT_MODEL_KEY, parent=None):
        super().__init__(parent)
        self.model_key = model_key

    def run(self):
        try:
            has_update, remote_sz, local_sz = WD14Tagger.check_for_updates(self.model_key)
            self.finished.emit(self.model_key, bool(has_update), int(remote_sz or 0), int(local_sz or 0), "")
        except Exception as e:
            self.finished.emit(self.model_key, False, 0, 0, str(e))


class BackupAndClearThread(QThread):
    finished = pyqtSignal(bool, str, int)

    def __init__(self, db_file=DB_FILE, root_path=None, parent=None):
        super().__init__(parent)
        self.db_file = db_file
        self.root_path = root_path

    def run(self):
        try:
            bkp_path = backup_database(self.db_file, BACKUPS_DIR)
            deleted = clear_all_ai_tags(self.db_file, preserve_user_tags=True, root_path=self.root_path)
            self.finished.emit(True, bkp_path, deleted)
        except Exception as e:
            self.finished.emit(False, str(e), 0)

class ModelDownloadThread(QThread):
    progress = pyqtSignal(int, int, str)
    finished = pyqtSignal(bool, str)

    def __init__(self, model_key=DEFAULT_MODEL_KEY, parent=None, force_redownload=False):
        super().__init__(parent)
        self.model_key = model_key
        self.force_redownload = force_redownload
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    def run(self):
        try:
            WD14Tagger.download_models(
                model_key=self.model_key,
                progress_callback=lambda d, t, m: self.progress.emit(d, t, m),
                cancel_check=lambda: self.cancelled,
                force_redownload=self.force_redownload
            )
            self.finished.emit(True, tr("ai.dl_ok_msg"))
        except Exception as e:
            self.finished.emit(False, str(e))

class TagStatsSignals(QObject):
    finished = pyqtSignal(dict)

class TagStatsWorker(QRunnable):
    def __init__(self, db_file, force_refresh=False):
        super().__init__()
        self.db_file = db_file
        self.force_refresh = force_refresh
        self.signals = TagStatsSignals()

    @pyqtSlot()
    def run(self):
        try:
            stats = get_tag_stats(self.db_file, force_refresh=self.force_refresh)
            self.signals.finished.emit(stats)
        except Exception:
            pass

from pixkura.ui.widgets.common import MinimizableDialog

class AiTagDialog(MinimizableDialog):
    def __init__(self, parent=None, initial_root_path=None, target_artist_name=None):
        super().__init__(parent)
        self.initial_root_path = initial_root_path
        self.target_artist_name = target_artist_name
        self.worker = None
        self.download_thread = None
        self.backup_thread = None
        self.update_check_thread = None
        self._stats_worker = None
        self.thread_pool = QThreadPool.globalInstance()
        self.scan_start_time = None
        self._user_prefer_fp16 = True
        self._has_stage_progress = False
        self.timer_stopwatch = QTimer(self)
        self.timer_stopwatch.timeout.connect(self.update_stopwatch)

        # Determine library root
        self.library_root = None
        if parent and hasattr(parent, 'current_folder') and parent.current_folder:
            self.library_root = parent.current_folder
        elif initial_root_path and not target_artist_name:
            self.library_root = initial_root_path
        else:
            try:
                self.library_root = load_app_config().get('last_folder')
            except Exception:
                pass
        
        self.setWindowTitle(tr("ai.title"))
        self.resize(860, 740)
        self.setMinimumSize(780, 640)
        
        self.init_ui()
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)
        self.check_system_status()

    def init_ui(self):
        combo_style = """
            QComboBox {
                background-color: #1e293b;
                color: #f8fafc;
                border: 1px solid #475569;
                border-radius: 5px;
                padding: 4px 10px;
                min-height: 22px;
                font-size: 12px;
            }
            QComboBox:hover { border-color: #38bdf8; }
            QComboBox:disabled { background-color: #0f172a; color: #64748b; border-color: #334155; }
        """
        combo_bold_style = combo_style.replace("font-size: 12px;", "font-size: 12px; font-weight: bold;")
        lbl_style = "color: #94a3b8; font-size: 12px; min-width: 118px;"

        def _setup_combo(cb, bold=False):
            cb.setStyleSheet(combo_bold_style if bold else combo_style)
            cb.setMinimumHeight(32)
            return cb

        main_layout = QVBoxLayout(self)
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(16, 14, 16, 14)

        # 1. Compact Header Card with Live Stats
        header_card = QFrame()
        header_card.setObjectName("header_card")
        header_card.setStyleSheet("""
            #header_card {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #1e293b, stop:1 #0f172a);
                border: 1px solid #334155;
                border-radius: 8px;
            }
        """)
        h_layout = QVBoxLayout(header_card)
        h_layout.setContentsMargins(14, 10, 14, 10)
        h_layout.setSpacing(4)

        title_row = QHBoxLayout()
        title_label = QLabel(tr("ai.header_title"))
        title_label.setFont(QFont("Segoe UI", 12, QFont.Weight.Bold))
        title_label.setStyleSheet("color: #38bdf8;")
        self.lbl_hw_info = QLabel("")
        self.lbl_hw_info.setStyleSheet("color: #10b981; font-weight: bold; font-size: 11px;")
        title_row.addWidget(title_label)
        title_row.addStretch()
        title_row.addWidget(self.lbl_hw_info)
        h_layout.addLayout(title_row)

        self.desc_label = QLabel(tr("ai.desc"))
        self.desc_label.setFont(QFont("Segoe UI", 9))
        self.desc_label.setStyleSheet("color: #94a3b8;")
        h_layout.addWidget(self.desc_label)

        self.lbl_stats = QLabel(tr("ai.stats_loading"))
        self.lbl_stats.setStyleSheet("color: #cbd5e1; font-size: 11px; padding-top: 2px;")
        h_layout.addWidget(self.lbl_stats)
        main_layout.addWidget(header_card)

        # 2. Tabbed Configuration Card (Main Scan Setup vs Hardware & Backup)
        self.settings_tabs = QTabWidget()
        self.settings_tabs.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid #334155;
                border-radius: 6px;
                background-color: #111827;
                top: -1px;
            }
            QTabBar::tab {
                background-color: #1e293b;
                color: #94a3b8;
                border: 1px solid #334155;
                border-bottom: none;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                padding: 7px 16px;
                margin-right: 4px;
                font-weight: bold;
                font-size: 12px;
            }
            QTabBar::tab:selected {
                background-color: #111827;
                color: #38bdf8;
                border-color: #38bdf8;
            }
            QTabBar::tab:hover:!selected {
                background-color: #263449;
                color: #e2e8f0;
            }
        """)

        # --- TAB 1: Main Scan Setup ---
        tab_main = QWidget()
        tab_main_layout = QVBoxLayout(tab_main)
        tab_main_layout.setContentsMargins(14, 14, 14, 12)
        tab_main_layout.setSpacing(10)

        # Row 1: Scope Selection
        scope_row = QHBoxLayout()
        scope_row.setSpacing(8)
        lbl_scope = QLabel(tr("ai.lbl_scope"))
        lbl_scope.setStyleSheet(lbl_style)
        self.combo_scope = _setup_combo(QComboBox())
        self.combo_scope.addItem(tr("ai.scope_all"), self.library_root)
        if self.initial_root_path and os.path.abspath(self.initial_root_path) != os.path.abspath(self.library_root or ""):
            name = self.target_artist_name or os.path.basename(self.initial_root_path)
            self.combo_scope.addItem(tr("ai.scope_artist", name=name), self.initial_root_path)
            self.combo_scope.setCurrentIndex(1)

        self.btn_browse_artist = QPushButton(tr("ai.btn_browse_folder"))
        self.btn_browse_artist.setMinimumHeight(32)
        self.btn_browse_artist.setStyleSheet("""
            QPushButton {
                background-color: #334155;
                color: #e2e8f0;
                padding: 4px 12px;
                border-radius: 5px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #475569; }
        """)
        self.btn_browse_artist.clicked.connect(self.browse_specific_folder)
        scope_row.addWidget(lbl_scope)
        scope_row.addWidget(self.combo_scope, 1)
        scope_row.addWidget(self.btn_browse_artist)
        tab_main_layout.addLayout(scope_row)

        # Row 2: Scan Mode
        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        lbl_mode = QLabel(tr("ai.lbl_mode"))
        lbl_mode.setStyleSheet(lbl_style)
        self.combo_scan_mode = _setup_combo(QComboBox(), bold=True)
        self.combo_scan_mode.addItem(tr("ai.mode_quick"), False)
        self.combo_scan_mode.addItem(tr("ai.mode_full"), True)
        self.combo_scan_mode.addItem(tr("ai.mode_cascade"), "cascade_3tier")
        self.combo_scan_mode.addItem(tr("ai.mode_no_ai"), "cascade_no_ai")
        self.combo_scan_mode.currentIndexChanged.connect(self._on_scan_mode_changed)
        mode_row.addWidget(lbl_mode)
        mode_row.addWidget(self.combo_scan_mode, 1)
        tab_main_layout.addLayout(mode_row)

        # Row 3: AI Model Selection
        model_select_row = QHBoxLayout()
        model_select_row.setSpacing(8)
        lbl_model_sel = QLabel(tr("ai.lbl_model"))
        lbl_model_sel.setStyleSheet(lbl_style)
        self.combo_model = _setup_combo(QComboBox(), bold=True)
        for m_key, m_info in AVAILABLE_AI_MODELS.items():
            self.combo_model.addItem(get_ai_model_display_name(m_key), m_key)
        self.combo_model.currentIndexChanged.connect(self.on_model_changed)

        self.btn_download_model = QPushButton(tr("ai.btn_dl_model"))
        self.btn_download_model.setMinimumHeight(32)
        self.btn_download_model.setStyleSheet("background-color: #2563eb; color: white; padding: 4px 14px; border-radius: 5px; font-weight: bold;")
        self.btn_download_model.clicked.connect(self.start_download_model)
        self.btn_download_model.setVisible(False)

        model_select_row.addWidget(lbl_model_sel)
        model_select_row.addWidget(self.combo_model, 1)
        model_select_row.addWidget(self.btn_download_model)
        tab_main_layout.addLayout(model_select_row)

        # Row 4: Confidence Preset + Compact Badge
        thresh_mode_row = QHBoxLayout()
        thresh_mode_row.setSpacing(8)
        lbl_thresh_mode = QLabel(tr("ai.lbl_conf"))
        lbl_thresh_mode.setStyleSheet(lbl_style)
        self.combo_thresh_mode = _setup_combo(QComboBox(), bold=True)
        self.combo_thresh_mode.addItem(tr("ai.thresh_rec"), "recommended")
        self.combo_thresh_mode.addItem(tr("ai.thresh_strict"), "strict")
        self.combo_thresh_mode.addItem(tr("ai.thresh_custom"), "custom")
        self.combo_thresh_mode.currentIndexChanged.connect(self._update_threshold_ui)

        self.lbl_thresh_val = QLabel(f"{DEFAULT_CHARACTER_THRESHOLD:.2f}")
        self.lbl_thresh_val.setStyleSheet(
            "background-color: #0f172a; color: #38bdf8; border: 1px solid #334155; "
            "border-radius: 5px; padding: 4px 10px; font-weight: bold; font-size: 11px;"
        )
        self.lbl_thresh_val.setMinimumHeight(32)
        self.lbl_thresh_val.setAlignment(Qt.AlignmentFlag.AlignCenter)

        thresh_mode_row.addWidget(lbl_thresh_mode)
        thresh_mode_row.addWidget(self.combo_thresh_mode, 1)
        thresh_mode_row.addWidget(self.lbl_thresh_val)
        tab_main_layout.addLayout(thresh_mode_row)

        # Optional Row 4b: Custom Confidence Slider (Hidden unless 'custom' is selected!)
        self.custom_slider_container = QWidget()
        thresh_row = QHBoxLayout(self.custom_slider_container)
        thresh_row.setContentsMargins(0, 0, 0, 0)
        thresh_row.setSpacing(8)
        lbl_thresh = QLabel(tr("ai.lbl_custom_slider"))
        lbl_thresh.setStyleSheet(lbl_style)
        self.slider_thresh = QSlider(Qt.Orientation.Horizontal)
        self.slider_thresh.setRange(20, 95)
        self.slider_thresh.setValue(int(DEFAULT_CHARACTER_THRESHOLD * 100))
        self.slider_thresh.valueChanged.connect(self._on_slider_thresh_changed)
        thresh_row.addWidget(lbl_thresh)
        thresh_row.addWidget(self.slider_thresh, 1)
        self.custom_slider_container.setVisible(False)
        tab_main_layout.addWidget(self.custom_slider_container)

        # Row 5: Model Status & Mode-Contextual Options (never shows disabled clutter)
        self.model_status_label = QLabel(tr("ai.model_checking"))
        self.model_status_label.setStyleSheet("color: #10b981; font-weight: bold; font-size: 11px;")
        self.model_status_label.setWordWrap(True)
        tab_main_layout.addWidget(self.model_status_label)

        self.lbl_mode_hint = QLabel(tr("ai.hint_3lane"))
        self.lbl_mode_hint.setWordWrap(True)
        self.lbl_mode_hint.setStyleSheet(
            "background-color: #172554; color: #bfdbfe; border: 1px solid #1d4ed8; "
            "border-radius: 5px; padding: 6px 10px; font-size: 11px;"
        )
        self.lbl_mode_hint.setVisible(False)
        tab_main_layout.addWidget(self.lbl_mode_hint)

        self.chk_fast_pixiv_batch = QCheckBox(tr("ai.chk_fast_batch"))
        self.chk_fast_pixiv_batch.setChecked(False)
        self.chk_fast_pixiv_batch.setStyleSheet("color: #34d399; font-weight: bold; font-size: 12px; padding: 2px 0;")
        self.chk_fast_pixiv_batch.setToolTip(tr("ai.chk_fast_batch_tip"))
        self.chk_fast_pixiv_batch.setVisible(False)
        tab_main_layout.addWidget(self.chk_fast_pixiv_batch)

        self.chk_unknown_chars = QCheckBox(tr("ai.chk_unknown"))
        self.chk_unknown_chars.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 12px; padding: 2px 0;")
        self.chk_unknown_chars.setToolTip(tr("ai.chk_unknown_tip"))
        tab_main_layout.addWidget(self.chk_unknown_chars)

        self.chk_danbooru_fallback = QCheckBox(tr("ai.chk_danbooru_fb"))
        self.chk_danbooru_fallback.setChecked(True)
        self.chk_danbooru_fallback.setStyleSheet("color: #60a5fa; font-weight: bold; font-size: 12px; padding: 2px 0;")
        self.chk_danbooru_fallback.setToolTip(tr("ai.chk_danbooru_fb_tip"))
        tab_main_layout.addWidget(self.chk_danbooru_fallback)

        # --- TAB 2: Hardware, Tuning & Backup Tools ---
        tab_adv = QWidget()
        tab_adv_layout = QVBoxLayout(tab_adv)
        tab_adv_layout.setContentsMargins(14, 14, 14, 12)
        tab_adv_layout.setSpacing(10)

        # Hardware Device Row
        hw_row = QHBoxLayout()
        hw_row.setSpacing(8)
        hw_label = QLabel(tr("ai.lbl_device"))
        hw_label.setStyleSheet(lbl_style)
        self.combo_provider = _setup_combo(QComboBox())
        self.combo_provider.currentIndexChanged.connect(self.on_provider_changed)
        hw_row.addWidget(hw_label)
        hw_row.addWidget(self.combo_provider, 1)
        tab_adv_layout.addLayout(hw_row)

        # Precision & Batch Size Row
        prec_row = QHBoxLayout()
        prec_row.setSpacing(8)
        lbl_prec = QLabel(tr("ai.lbl_prec"))
        lbl_prec.setStyleSheet(lbl_style)
        self.combo_prec = _setup_combo(QComboBox())
        self.combo_prec.addItem(tr("ai.prec_fp16"), True)
        self.combo_prec.addItem(tr("ai.prec_fp32"), False)
        self.combo_prec.currentIndexChanged.connect(self._on_precision_changed)

        lbl_batch = QLabel(tr("ai.lbl_batch"))
        lbl_batch.setStyleSheet("color: #94a3b8; font-size: 12px; margin-left: 8px;")
        self.combo_batch = _setup_combo(QComboBox())
        self.combo_batch.addItem(tr("ai.batch_4"), 4)
        self.combo_batch.addItem(tr("ai.batch_8"), 8)
        self.combo_batch.addItem(tr("ai.batch_16"), 16)
        self.combo_batch.addItem(tr("ai.batch_32"), 32)
        self.combo_batch.setCurrentIndex(2)

        prec_row.addWidget(lbl_prec)
        prec_row.addWidget(self.combo_prec, 1)
        prec_row.addWidget(lbl_batch)
        prec_row.addWidget(self.combo_batch)
        tab_adv_layout.addLayout(prec_row)

        # Storage Drive Profile Row
        storage_row = QHBoxLayout()
        storage_row.setSpacing(8)
        lbl_storage = QLabel(tr("ai.lbl_storage"))
        lbl_storage.setStyleSheet(lbl_style)
        self.combo_storage = _setup_combo(QComboBox())
        storage_row.addWidget(lbl_storage)
        storage_row.addWidget(self.combo_storage, 1)
        tab_adv_layout.addLayout(storage_row)

        # Maintenance Tools Row (Update Check + Backup & Clear)
        tools_row = QHBoxLayout()
        tools_row.setSpacing(10)
        lbl_tools = QLabel(tr("ai.lbl_db_tools"))
        lbl_tools.setStyleSheet(lbl_style)

        self.btn_check_update = QPushButton(tr("ai.btn_check_update"))
        self.btn_check_update.setMinimumHeight(34)
        self.btn_check_update.setStyleSheet("""
            QPushButton { background-color: #334155; color: #e2e8f0; padding: 6px 14px; border-radius: 5px; font-weight: bold; }
            QPushButton:hover { background-color: #475569; }
        """)
        self.btn_check_update.clicked.connect(self.check_model_update)

        self.btn_backup_clear = QPushButton(tr("ai.btn_backup_clear"))
        self.btn_backup_clear.setMinimumHeight(34)
        self.btn_backup_clear.setToolTip(tr("ai.btn_backup_clear_tip"))
        self.btn_backup_clear.setStyleSheet("""
            QPushButton { background-color: #9a3412; color: #ffedd5; padding: 6px 14px; border-radius: 5px; font-weight: bold; }
            QPushButton:hover { background-color: #c2410c; }
            QPushButton:disabled { background-color: #334155; color: #64748b; }
        """)
        self.btn_backup_clear.clicked.connect(self.backup_and_clear_tags)

        tools_row.addWidget(lbl_tools)
        tools_row.addWidget(self.btn_check_update)
        tools_row.addWidget(self.btn_backup_clear)
        tools_row.addStretch()
        tab_adv_layout.addLayout(tools_row)
        tab_adv_layout.addStretch()

        # --- TAB 2: API Keys (Danbooru & Gelbooru — DPAPI Protected) ---
        tab_api = QWidget()
        tab_api_layout = QVBoxLayout(tab_api)
        tab_api_layout.setContentsMargins(14, 14, 14, 12)
        tab_api_layout.setSpacing(10)

        input_style = """
            QLineEdit {
                background-color: #1e293b;
                color: #f8fafc;
                border: 1px solid #475569;
                border-radius: 5px;
                padding: 4px 10px;
                min-height: 24px;
                font-size: 12px;
            }
            QLineEdit:focus { border-color: #38bdf8; }
            QLineEdit:disabled { background-color: #0f172a; color: #64748b; border-color: #334155; }
        """

        lbl_api_info = QLabel(tr("ai.api_info"))
        lbl_api_info.setWordWrap(True)
        lbl_api_info.setStyleSheet(
            "background-color: #0f291e; color: #a7f3d0; border: 1px solid #047857; "
            "border-radius: 5px; padding: 6px 10px; font-size: 11px;"
        )
        tab_api_layout.addWidget(lbl_api_info)

        # Danbooru Credentials Row
        dan_row = QHBoxLayout()
        dan_row.setSpacing(8)
        lbl_dan_api = QLabel(tr("ai.api_dan_lbl"))
        lbl_dan_api.setStyleSheet(lbl_style)
        self.input_danbooru_user = QLineEdit()
        self.input_danbooru_user.setPlaceholderText(tr("ai.api_dan_user_ph"))
        self.input_danbooru_user.setStyleSheet(input_style)
        self.input_danbooru_user.setMinimumHeight(32)
        self.input_danbooru_key = QLineEdit()
        self.input_danbooru_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.input_danbooru_key.setPlaceholderText(tr("ai.api_dan_key_ph"))
        self.input_danbooru_key.setStyleSheet(input_style)
        self.input_danbooru_key.setMinimumHeight(32)
        dan_row.addWidget(lbl_dan_api)
        dan_row.addWidget(self.input_danbooru_user, 2)
        dan_row.addWidget(self.input_danbooru_key, 3)
        tab_api_layout.addLayout(dan_row)

        # Gelbooru Credentials Row
        gel_row = QHBoxLayout()
        gel_row.setSpacing(8)
        lbl_gel_api = QLabel(tr("ai.api_gel_lbl"))
        lbl_gel_api.setStyleSheet(lbl_style)
        self.input_gelbooru_uid = QLineEdit()
        self.input_gelbooru_uid.setPlaceholderText(tr("ai.api_gel_uid_ph"))
        self.input_gelbooru_uid.setStyleSheet(input_style)
        self.input_gelbooru_uid.setMinimumHeight(32)
        self.input_gelbooru_key = QLineEdit()
        self.input_gelbooru_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.input_gelbooru_key.setPlaceholderText(tr("ai.api_gel_key_ph"))
        self.input_gelbooru_key.setStyleSheet(input_style)
        self.input_gelbooru_key.setMinimumHeight(32)
        gel_row.addWidget(lbl_gel_api)
        gel_row.addWidget(self.input_gelbooru_uid, 2)
        gel_row.addWidget(self.input_gelbooru_key, 3)
        tab_api_layout.addLayout(gel_row)

        # Save + Toggle Visibility + Status Row
        api_btn_row = QHBoxLayout()
        api_btn_row.setSpacing(10)
        self.btn_save_api_keys = QPushButton(tr("ai.btn_save_api"))
        self.btn_save_api_keys.setMinimumHeight(32)
        self.btn_save_api_keys.setStyleSheet("""
            QPushButton { background-color: #2563eb; color: white; padding: 5px 16px; border-radius: 5px; font-weight: bold; font-size: 12px; }
            QPushButton:hover { background-color: #3b82f6; }
            QPushButton:disabled { background-color: #334155; color: #64748b; }
        """)
        self.btn_save_api_keys.clicked.connect(lambda: self.save_api_keys(silent=False))

        self.chk_show_api_keys = QCheckBox(tr("ai.chk_show_api"))
        self.chk_show_api_keys.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        self.chk_show_api_keys.toggled.connect(self._toggle_api_key_visibility)

        self.lbl_api_status = QLabel("")
        self.lbl_api_status.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold;")

        api_btn_row.addWidget(self.btn_save_api_keys)
        api_btn_row.addWidget(self.chk_show_api_keys)
        api_btn_row.addWidget(self.lbl_api_status, 1)
        tab_api_layout.addLayout(api_btn_row)
        tab_api_layout.addStretch()

        self.settings_tabs.addTab(tab_main, tr("ai.tab_setup"))
        self.settings_tabs.addTab(tab_api, tr("ai.tab_api"))
        self.settings_tabs.addTab(tab_adv, tr("ai.tab_adv"))
        main_layout.addWidget(self.settings_tabs)

        self._load_saved_api_keys()
        self.update_storage_options()
        self.combo_scope.currentIndexChanged.connect(self.update_storage_options)

        # 3. Progress & Live Preview Card
        prog_group = QGroupBox(tr("ai.grp_progress"))
        prog_group.setStyleSheet("QGroupBox { font-weight: bold; color: #e2e8f0; }")
        prog_layout = QVBoxLayout(prog_group)
        prog_layout.setSpacing(6)
        prog_layout.setContentsMargins(12, 12, 12, 10)

        overall_row = QHBoxLayout()
        self.lbl_overall_title = QLabel(tr("ai.lbl_overall"))
        self.lbl_overall_title.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: bold;")
        overall_row.addWidget(self.lbl_overall_title)
        overall_row.addStretch()
        prog_layout.addLayout(overall_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setMinimumHeight(20)
        self.progress_bar.setStyleSheet("""
            QProgressBar {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 6px;
                text-align: center;
                color: white;
                font-weight: bold;
                font-size: 11px;
            }
            QProgressBar::chunk {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #3b82f6, stop:1 #06b6d4);
                border-radius: 5px;
            }
        """)
        prog_layout.addWidget(self.progress_bar)

        stage_row = QHBoxLayout()
        self.lbl_stage_title = QLabel(tr("ai.stage_idle"))
        self.lbl_stage_title.setStyleSheet("color: #34d399; font-size: 11px; font-weight: bold;")
        stage_row.addWidget(self.lbl_stage_title)
        stage_row.addStretch()
        prog_layout.addLayout(stage_row)

        self.stage_progress_bar = QProgressBar()
        self.stage_progress_bar.setRange(0, 100)
        self.stage_progress_bar.setValue(0)
        self.stage_progress_bar.setTextVisible(True)
        self.stage_progress_bar.setMinimumHeight(18)
        self.stage_progress_bar.setStyleSheet("""
            QProgressBar {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 5px;
                text-align: center;
                color: white;
                font-weight: bold;
                font-size: 10px;
            }
            QProgressBar::chunk {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #059669, stop:1 #14b8a6);
                border-radius: 4px;
            }
        """)
        prog_layout.addWidget(self.stage_progress_bar)

        metrics_row = QHBoxLayout()
        self.lbl_processed_count = QLabel(tr("ai.count_idle"))
        self.lbl_processed_count.setStyleSheet("color: #e2e8f0; font-weight: bold;")
        self.lbl_speed = QLabel(tr("ai.speed_idle"))
        self.lbl_speed.setStyleSheet("color: #38bdf8; font-weight: bold;")
        self.lbl_elapsed = QLabel(tr("ai.elapsed_fmt", time="00:00"))
        self.lbl_elapsed.setStyleSheet("color: #10b981; font-weight: bold;")
        self.lbl_eta = QLabel(tr("ai.eta_idle"))
        self.lbl_eta.setStyleSheet("color: #a855f7; font-weight: bold;")
        metrics_row.addWidget(self.lbl_processed_count, 1)
        metrics_row.addWidget(self.lbl_speed, 1)
        metrics_row.addWidget(self.lbl_elapsed, 1)
        metrics_row.addWidget(self.lbl_eta, 1)
        prog_layout.addLayout(metrics_row)

        self.lbl_stage_status = QLabel(tr("ai.status_ready"))
        self.lbl_stage_status.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        self.lbl_stage_status.setWordWrap(True)
        prog_layout.addWidget(self.lbl_stage_status)

        self.lbl_current_detected = QLabel(tr("ai.detected_idle"))
        self.lbl_current_detected.setStyleSheet("color: #94a3b8; font-style: italic; font-size: 11px;")
        self.lbl_current_detected.setWordWrap(True)
        prog_layout.addWidget(self.lbl_current_detected)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.document().setMaximumBlockCount(2000)
        self.log_text.setMinimumHeight(125)
        self.log_text.setStyleSheet("""
            QTextEdit {
                background-color: #0f172a;
                color: #e2e8f0;
                border: 1px solid #1e293b;
                border-radius: 5px;
                font-family: 'Consolas', 'Courier New', monospace;
                font-size: 11px;
                padding: 4px;
            }
        """)
        prog_layout.addWidget(self.log_text, 1)
        main_layout.addWidget(prog_group, 1)

        # 4. Bottom Action Buttons (Spacious, Zero Text Clipping)
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)

        self.btn_start = QPushButton(tr("ai.btn_start_ai"))
        self.btn_start.setMinimumHeight(36)
        self.btn_start.setStyleSheet("""
            QPushButton {
                background-color: #059669;
                color: white;
                font-size: 12px;
                font-weight: bold;
                padding: 6px 18px;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #10b981; }
            QPushButton:disabled { background-color: #334155; color: #64748b; }
        """)
        self.btn_start.clicked.connect(self.start_scan)

        self.btn_danbooru_only = QPushButton(tr("ai.btn_danbooru_only"))
        self.btn_danbooru_only.setMinimumHeight(36)
        self.btn_danbooru_only.setToolTip(tr("ai.btn_danbooru_only_tip"))
        self.btn_danbooru_only.setStyleSheet("""
            QPushButton {
                background-color: #0284c7;
                color: white;
                font-size: 12px;
                font-weight: bold;
                padding: 6px 16px;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #0ea5e9; }
            QPushButton:disabled { background-color: #334155; color: #64748b; }
        """)
        self.btn_danbooru_only.clicked.connect(self.start_danbooru_only_scan)

        self.btn_pause = QPushButton(tr("ai.btn_pause"))
        self.btn_pause.setMinimumHeight(36)
        self.btn_pause.setStyleSheet("""
            QPushButton {
                background-color: #d97706;
                color: white;
                font-size: 12px;
                font-weight: bold;
                padding: 6px 14px;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #f59e0b; }
            QPushButton:disabled { background-color: #334155; color: #64748b; }
        """)
        self.btn_pause.setEnabled(False)
        self.btn_pause.clicked.connect(self.toggle_pause)

        self.btn_stop = QPushButton(tr("ai.btn_stop"))
        self.btn_stop.setMinimumHeight(36)
        self.btn_stop.setStyleSheet("""
            QPushButton {
                background-color: #dc2626;
                color: white;
                font-size: 12px;
                font-weight: bold;
                padding: 6px 14px;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #ef4444; }
            QPushButton:disabled { background-color: #334155; color: #64748b; }
        """)
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_scan)

        self.btn_close = QPushButton(tr("ai.btn_close"))
        self.btn_close.setMinimumHeight(36)
        self.btn_close.setStyleSheet("""
            QPushButton {
                background-color: #334155;
                color: #e2e8f0;
                font-size: 12px;
                font-weight: bold;
                padding: 6px 16px;
                border-radius: 6px;
            }
            QPushButton:hover { background-color: #475569; }
        """)
        self.btn_close.clicked.connect(self.close)

        btn_layout.addWidget(self.btn_start)
        btn_layout.addWidget(self.btn_danbooru_only)
        btn_layout.addWidget(self.btn_pause)
        btn_layout.addWidget(self.btn_stop)
        btn_layout.addStretch()
        btn_layout.addWidget(self.btn_close)
        main_layout.addLayout(btn_layout)

    def check_system_status(self):
        """Checks model availability and hardware execution providers."""
        providers_info = WD14Tagger.get_available_providers()
        self.combo_provider.clear()
        
        if providers_info.get("has_directml"):
            self.combo_provider.addItem(tr("ai.prov_dml"), True)
            self.lbl_hw_info.setText(tr("ai.hw_dml"))
        elif providers_info.get("has_cuda"):
            self.combo_provider.addItem(tr("ai.prov_cuda"), True)
            self.lbl_hw_info.setText(tr("ai.hw_cuda"))
        elif providers_info.get("has_openvino"):
            self.combo_provider.addItem(tr("ai.prov_openvino"), True)
            self.lbl_hw_info.setText(tr("ai.hw_openvino"))
        elif providers_info.get("has_qnn"):
            self.combo_provider.addItem(tr("ai.prov_qnn"), True)
            self.lbl_hw_info.setText(tr("ai.hw_qnn"))
        else:
            self.lbl_hw_info.setText(tr("ai.hw_none"))
        
        self.combo_provider.addItem(tr("ai.prov_cpu"), False)

        # 2. Check Model Installation
        self.on_model_changed(self.combo_model.currentIndex())

        # 3. Update Database Tag Stats
        self.refresh_stats()

    def _on_precision_changed(self, idx=0):
        if hasattr(self, 'combo_prec') and self.combo_prec.isEnabled():
            self._user_prefer_fp16 = bool(self.combo_prec.currentData())

    def _on_slider_thresh_changed(self, val):
        if hasattr(self, 'combo_thresh_mode') and self.combo_thresh_mode.currentData() == "custom":
            self.lbl_thresh_val.setText(f"⚙️ {val / 100.0:.2f}")

    def _update_threshold_ui(self, idx=0):
        mode = self.combo_thresh_mode.currentData() or "recommended"
        model_key = self.combo_model.currentData() or DEFAULT_MODEL_KEY
        model_meta = AVAILABLE_AI_MODELS.get(model_key, {})

        if mode in ("recommended", "strict"):
            char_t, gen_t = WD14Tagger.get_recommended_thresholds(model_key, mode=mode)
            self.slider_thresh.blockSignals(True)
            self.slider_thresh.setValue(int(round(char_t * 100)))
            self.slider_thresh.blockSignals(False)
            self.slider_thresh.setEnabled(False)
            self.custom_slider_container.setVisible(False)

            if model_meta.get("is_heterogeneous"):
                badge = "🔒" if mode == "recommended" else "🛡️"
                sub_keys = model_meta.get("ensemble_keys", [])
                sub_vals = []
                tip_lines = []
                for sk in sub_keys:
                    sc, sg = WD14Tagger.get_recommended_thresholds(sk, mode=mode)
                    sub_vals.append(f"{sc:.2f}")
                    s_name = AVAILABLE_AI_MODELS.get(sk, {}).get("short_name", sk)
                    tip_lines.append(tr("ai.thresh_tip_line_pair", name=s_name, c=sc, g=sg))
                self.lbl_thresh_val.setText(f"{badge} {' / '.join(sub_vals)}")
                self.lbl_thresh_val.setToolTip(tr("ai.thresh_tip_header") + "\n".join(tip_lines))
            else:
                badge = "🔒" if mode == "recommended" else "🛡️"
                self.lbl_thresh_val.setText(tr("ai.thresh_val_pair", badge=badge, c=char_t, g=gen_t))
                self.lbl_thresh_val.setToolTip("")
            self.lbl_thresh_val.setStyleSheet(
                "background-color: #0f172a; color: #38bdf8; border: 1px solid #334155; "
                "border-radius: 5px; padding: 4px 10px; font-weight: bold; font-size: 11px;"
            )
        else:
            self.slider_thresh.setEnabled(True)
            self.custom_slider_container.setVisible(True)
            val = self.slider_thresh.value() / 100.0
            self.lbl_thresh_val.setText(f"⚙️ {val:.2f}")
            self.lbl_thresh_val.setStyleSheet(
                "background-color: #0f172a; color: #f59e0b; border: 1px solid #b45309; "
                "border-radius: 5px; padding: 4px 10px; font-weight: bold; font-size: 11px;"
            )

    def on_model_changed(self, idx):
        model_key = self.combo_model.currentData() or DEFAULT_MODEL_KEY
        is_installed = WD14Tagger.is_model_installed(model_key)
        model_meta = AVAILABLE_AI_MODELS.get(model_key, {})
        model_name = model_meta.get("short_name", model_key)
        size_hint = model_meta.get("size_hint", "~370 MB")
        if is_installed:
            self.model_status_label.setText(tr("ai.model_ready", name=model_name))
            self.model_status_label.setStyleSheet("color: #10b981; font-weight: bold;")
            self.btn_download_model.setVisible(False)
            self.btn_start.setEnabled(True)
        else:
            if model_meta.get("is_ensemble"):
                missing = [
                    AVAILABLE_AI_MODELS.get(k, {}).get("short_name", k)
                    for k in model_meta.get("ensemble_keys", [])
                    if not WD14Tagger.is_model_installed(k)
                ]
                missing_txt = ", ".join(missing) if missing else size_hint
                self.model_status_label.setText(tr("ai.model_missing_sub", count=len(missing), names=missing_txt))
                self.btn_download_model.setText(tr("ai.btn_dl_missing", count=len(missing)))
            else:
                self.model_status_label.setText(tr("ai.model_missing", name=model_name))
                self.btn_download_model.setText(tr("ai.btn_dl_named", name=model_name, size=size_hint))
            self.model_status_label.setStyleSheet("color: #f59e0b; font-weight: bold;")
            self.btn_download_model.setEnabled(True)
            self.btn_download_model.setVisible(True)
            self.btn_start.setEnabled(False)

        # Sync Precision combo with allow_fp16 safety guard
        allow_fp16 = bool(model_meta.get("allow_fp16", True))
        self.combo_prec.blockSignals(True)
        if not allow_fp16:
            fp32_idx = self.combo_prec.findData(False)
            if fp32_idx >= 0:
                self.combo_prec.setCurrentIndex(fp32_idx)
            self.combo_prec.setEnabled(False)
            self.combo_prec.setToolTip(tr("ai.prec_forced_fp32_tip", name=model_name))
        else:
            self.combo_prec.setEnabled(True)
            pref_idx = self.combo_prec.findData(self._user_prefer_fp16)
            if pref_idx >= 0:
                self.combo_prec.setCurrentIndex(pref_idx)
            self.combo_prec.setToolTip("")
        self.combo_prec.blockSignals(False)

        self._update_threshold_ui()

    def update_storage_options(self):
        target_root = self.combo_scope.currentData() if hasattr(self, 'combo_scope') else None
        if not target_root:
            try:
                target_root = load_app_config().get('last_folder', '')
            except Exception:
                target_root = ''

        detected = detect_drive_media_type(target_root) if target_root else "UNKNOWN"
        drive_letter = os.path.splitdrive(os.path.abspath(target_root))[0] if target_root else ""
        if drive_letter and not drive_letter.endswith(':'):
            drive_letter += ':'

        current_val = self.combo_storage.currentData() if hasattr(self, 'combo_storage') and self.combo_storage.count() > 0 else "auto"

        if hasattr(self, 'combo_storage'):
            self.combo_storage.clear()
            if detected == "HDD":
                auto_label = tr("ai.stor_auto_hdd", drive=drive_letter)
            elif detected == "SSD":
                auto_label = tr("ai.stor_auto_ssd", drive=drive_letter)
            else:
                auto_label = tr("ai.stor_auto_gen")

            self.combo_storage.addItem(auto_label, "auto")
            self.combo_storage.addItem(tr("ai.stor_hdd"), "hdd")
            self.combo_storage.addItem(tr("ai.stor_ssd"), "ssd")

            idx = self.combo_storage.findData(current_val)
            if idx >= 0:
                self.combo_storage.setCurrentIndex(idx)

    def update_stopwatch(self):
        if self.scan_start_time is not None:
            elapsed = time.time() - self.scan_start_time
            mins, secs = divmod(int(elapsed), 60)
            hrs, mins = divmod(mins, 60)
            if hrs > 0:
                self.lbl_elapsed.setText(tr("ai.elapsed_fmt", time=f"{hrs:02d}:{mins:02d}:{secs:02d}"))
            else:
                self.lbl_elapsed.setText(tr("ai.elapsed_fmt", time=f"{mins:02d}:{secs:02d}"))

    def refresh_stats(self, force_refresh=False):
        if self._stats_worker is not None:
            try:
                self._stats_worker.signals.finished.disconnect(self._on_stats_loaded)
            except Exception:
                pass
        worker = TagStatsWorker(DB_FILE, force_refresh=force_refresh)
        worker.signals.finished.connect(self._on_stats_loaded)
        self._stats_worker = worker
        self.thread_pool.start(worker)

    @pyqtSlot(dict)
    def _on_stats_loaded(self, stats):
        try:
            self.lbl_stats.setText(
                tr(
                    "ai.stats_loaded",
                    files=stats['total_tagged_files'],
                    chars=stats['unique_characters'],
                    tags=stats['unique_tags'],
                )
            )
        except RuntimeError:
            pass

    def on_provider_changed(self, idx):
        use_gpu = self.combo_provider.currentData()
        if not use_gpu:
            QMessageBox.information(self, tr("ai.msg_cpu_title"), tr("ai.msg_cpu_body"))

    def _is_busy(self) -> bool:
        if self.worker is not None:
            return True
        for t in (self.download_thread, self.backup_thread, self.update_check_thread):
            if t is not None and t.isRunning():
                return True
        return False

    @pyqtSlot(str)
    def _on_model_loading(self, msg):
        if hasattr(self, "lbl_stage_status"):
            self.lbl_stage_status.setText(msg)
        elif hasattr(self, "lbl_current_detected"):
            self.lbl_current_detected.setText(msg)

    def _disconnect_worker(self):
        w = self.worker
        if w is not None:
            for sig_name, slot in (
                ("progress", self.on_scan_progress),
                ("stage_progress", self.on_stage_progress),
                ("item_tagged", self.on_item_tagged),
                ("log", self.on_scan_log),
                ("finished", self.on_scan_finished),
                ("paused", self.on_scan_paused),
                ("model_loading", self._on_model_loading),
            ):
                try:
                    getattr(w.signals, sig_name).disconnect(slot)
                except Exception:
                    pass
        self.worker = None

    def check_model_update(self):
        if self._is_busy():
            return
        model_key = self.combo_model.currentData() or DEFAULT_MODEL_KEY
        model_name = AVAILABLE_AI_MODELS.get(model_key, {}).get("short_name", model_key)
        self.btn_check_update.setEnabled(False)
        self.log_text.append(tr("ai.log_check_update", name=model_name))
        self.update_check_thread = ModelUpdateCheckThread(model_key=model_key, parent=self)
        self.update_check_thread.finished.connect(self._on_model_update_checked)
        self.update_check_thread.start()

    def _on_model_update_checked(self, model_key, has_update, remote_sz, local_sz, err):
        self.update_check_thread = None
        if hasattr(self, "btn_check_update"):
            self.btn_check_update.setEnabled(True)
        model_name = AVAILABLE_AI_MODELS.get(model_key, {}).get("short_name", model_key)
        if err:
            self.log_text.append(tr("ai.log_check_update_err", err=err))
            return
        if has_update:
            msg = tr("ai.msg_upd_found_body_sz", name=model_name, remote=remote_sz/(1024*1024), local=local_sz/(1024*1024))
            ret = QMessageBox.question(self, tr("ai.msg_upd_found_title"), msg, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if ret == QMessageBox.StandardButton.Yes:
                self.start_download_model(force_redownload=True)
        else:
            self.log_text.append(tr("ai.log_upd_latest", name=model_name))
            QMessageBox.information(self, tr("ai.msg_upd_latest_title"), tr("ai.msg_upd_latest_body", name=model_name))

    def start_download_model(self, force_redownload=False):
        if self._is_busy():
            return
        model_key = self.combo_model.currentData() or DEFAULT_MODEL_KEY
        model_name = AVAILABLE_AI_MODELS.get(model_key, {}).get("short_name", model_key)
        self.btn_download_model.setEnabled(False)
        self.btn_start.setEnabled(False)
        self.combo_model.setEnabled(False)
        for btn_attr in ("btn_danbooru_only", "btn_backup_clear", "btn_check_update"):
            btn = getattr(self, btn_attr, None)
            if btn is not None:
                btn.setEnabled(False)
        self.progress_bar.setValue(0)
        self.log_text.append(tr("ai.log_dl_start", name=model_name))

        self.download_thread = ModelDownloadThread(
            model_key=model_key,
            parent=self,
            force_redownload=bool(force_redownload)
        )
        self.download_thread.progress.connect(self.on_download_progress)
        self.download_thread.finished.connect(self.on_download_finished)
        self.download_thread.start()

    def on_download_progress(self, downloaded, total, msg):
        if total > 0:
            pct = int((downloaded / total) * 100)
            self.progress_bar.setValue(pct)
            self.lbl_processed_count.setText(f"{downloaded / (1024*1024):.1f} MB / {total / (1024*1024):.1f} MB")
        self.desc_label.setText(msg)

    def on_download_finished(self, success, msg):
        self.download_thread = None
        self.combo_model.setEnabled(True)
        self.btn_download_model.setEnabled(True)
        for btn_attr in ("btn_danbooru_only", "btn_backup_clear", "btn_check_update"):
            btn = getattr(self, btn_attr, None)
            if btn is not None:
                btn.setEnabled(True)
        if success:
            self.on_model_changed(self.combo_model.currentIndex())
            self.progress_bar.setValue(100)
            self.log_text.append(f"🎉 {msg}")
            QMessageBox.information(self, tr("ai.msg_dl_ok_title"), tr("ai.msg_dl_ok_body", msg=msg))
        else:
            self.log_text.append(tr("ai.log_dl_fail", msg=msg))
            QMessageBox.critical(self, tr("common.error"), tr("ai.msg_dl_fail_body", msg=msg))

    def browse_specific_folder(self):
        start_dir = self.library_root or ""
        folder = QFileDialog.getExistingDirectory(self, tr("ai.browse_folder_title"), start_dir)
        if folder:
            # Preserve exact root slash prefix of self.library_root so paths match pixiv_artists.db primary keys
            if self.library_root:
                root_norm = os.path.normcase(os.path.normpath(self.library_root))
                root_prefix = root_norm if root_norm.endswith(os.sep) else root_norm + os.sep
                fold_norm = os.path.normcase(os.path.normpath(folder))
                if fold_norm == root_norm:
                    folder = self.library_root
                elif fold_norm.startswith(root_prefix):
                    folder = os.path.join(self.library_root, os.path.relpath(folder, self.library_root))
            name = os.path.basename(folder.rstrip("/\\")) or folder
            item_text = tr("ai.scope_folder", name=name)
            idx = self.combo_scope.findData(folder)
            if idx >= 0:
                self.combo_scope.setCurrentIndex(idx)
            else:
                self.combo_scope.addItem(item_text, folder)
                self.combo_scope.setCurrentIndex(self.combo_scope.count() - 1)

    def _on_scan_mode_changed(self, idx=0):
        scan_mode = self.combo_scan_mode.currentData()
        if scan_mode in ("cascade_3tier", "cascade_no_ai"):
            is_no_ai = (scan_mode == "cascade_no_ai")
            self.chk_unknown_chars.setEnabled(True)
            self.chk_unknown_chars.setVisible(True)
            self.chk_danbooru_fallback.setEnabled(False)
            self.chk_danbooru_fallback.setVisible(False)
            self.lbl_mode_hint.setVisible(True)
            self.chk_fast_pixiv_batch.setEnabled(True)
            self.chk_fast_pixiv_batch.setVisible(True)
            self.combo_model.setEnabled(not is_no_ai)
            self.combo_thresh_mode.setEnabled(not is_no_ai)
            self.combo_batch.setEnabled(not is_no_ai)
            self.combo_provider.setEnabled(not is_no_ai)
            if is_no_ai:
                self.combo_prec.setEnabled(False)
                self.slider_thresh.setEnabled(False)
                self.custom_slider_container.setVisible(False)
                self.btn_download_model.setVisible(False)
                self.btn_start.setText(tr("ai.btn_start_no_ai"))
                self.btn_start.setEnabled(True)
            else:
                self.btn_start.setText(tr("ai.btn_start_3tier"))
                self.on_model_changed(self.combo_model.currentIndex())
                for preferred_key in ("speed-duo-ensemble", "all-best-ensemble"):
                    idx_pref = self.combo_model.findData(preferred_key)
                    if idx_pref >= 0 and WD14Tagger.is_model_installed(preferred_key):
                        self.combo_model.setCurrentIndex(idx_pref)
                        break
            self._update_api_status_labels()
        elif scan_mode is True:
            self.combo_model.setEnabled(True)
            self.combo_thresh_mode.setEnabled(True)
            self.combo_batch.setEnabled(True)
            self.combo_provider.setEnabled(True)
            self.chk_unknown_chars.setEnabled(False)
            self.chk_unknown_chars.setVisible(False)
            self.chk_danbooru_fallback.setEnabled(True)
            self.chk_danbooru_fallback.setVisible(True)
            self.lbl_mode_hint.setVisible(False)
            self.chk_fast_pixiv_batch.setEnabled(False)
            self.chk_fast_pixiv_batch.setVisible(False)
            self.btn_start.setText(tr("ai.btn_start_ai"))
            self.on_model_changed(self.combo_model.currentIndex())
        else:
            self.combo_model.setEnabled(True)
            self.combo_thresh_mode.setEnabled(True)
            self.combo_batch.setEnabled(True)
            self.combo_provider.setEnabled(True)
            self.chk_unknown_chars.setEnabled(True)
            self.chk_unknown_chars.setVisible(True)
            self.chk_danbooru_fallback.setEnabled(True)
            self.chk_danbooru_fallback.setVisible(True)
            self.lbl_mode_hint.setVisible(False)
            self.chk_fast_pixiv_batch.setEnabled(False)
            self.chk_fast_pixiv_batch.setVisible(False)
            self.btn_start.setText(tr("ai.btn_start_ai"))
            self.on_model_changed(self.combo_model.currentIndex())

    def backup_and_clear_tags(self):
        if self.worker or (self.backup_thread and self.backup_thread.isRunning()):
            return
        scope_path = self.combo_scope.currentData()
        is_full_lib = (scope_path == self.library_root)
        scope_label = tr("ai.scope_label_all") if is_full_lib else tr("ai.scope_label_folder", name=os.path.basename(scope_path or ''))
        reply = QMessageBox.question(
            self,
            tr("ai.msg_backup_confirm_title"),
            tr("ai.msg_backup_confirm_scope", scope=scope_label),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._set_scan_controls_running(True)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.lbl_current_detected.setText(tr("ai.backup_running"))
        self.log_text.append(tr("ai.log_backup_start"))

        target_root = None if is_full_lib else scope_path
        self.backup_thread = BackupAndClearThread(DB_FILE, root_path=target_root, parent=self)
        self.backup_thread.finished.connect(self._on_backup_clear_finished)
        self.backup_thread.start()

    def _on_backup_clear_finished(self, ok, info, deleted_rows):
        self.backup_thread = None
        self._set_scan_controls_running(False)
        if ok:
            self.log_text.append(tr("ai.log_backup_ok", path=info))
            self.log_text.append(tr("ai.log_backup_cleared", rows=deleted_rows))
            self.lbl_current_detected.setText(tr("ai.backup_done"))
            self.refresh_stats(force_refresh=True)
            QMessageBox.information(
                self, tr("ai.msg_backup_ok_title"),
                tr("ai.msg_backup_ok_body", path=info, rows=deleted_rows)
            )
        else:
            self.log_text.append(tr("ai.log_backup_fail", err=info))
            QMessageBox.critical(self, tr("common.error"), tr("ai.msg_backup_fail_body", err=info))

    def _set_scan_controls_running(self, is_running: bool):
        if is_running:
            self.btn_start.setEnabled(False)
            self.btn_danbooru_only.setEnabled(False)
            self.btn_backup_clear.setEnabled(False)
            self.btn_pause.setEnabled(True)
            self.btn_pause.setText(tr("ai.btn_pause"))
            self.btn_stop.setEnabled(True)
            self.combo_model.setEnabled(False)
            self.combo_scope.setEnabled(False)
            self.combo_provider.setEnabled(False)
            self.combo_prec.setEnabled(False)
            self.combo_batch.setEnabled(False)
            self.combo_storage.setEnabled(False)
            self.combo_scan_mode.setEnabled(False)
            self.chk_unknown_chars.setEnabled(False)
            self.chk_danbooru_fallback.setEnabled(False)
            self.chk_fast_pixiv_batch.setEnabled(False)
            self.combo_thresh_mode.setEnabled(False)
            self.slider_thresh.setEnabled(False)
            self.input_danbooru_user.setEnabled(False)
            self.input_danbooru_key.setEnabled(False)
            self.input_gelbooru_uid.setEnabled(False)
            self.input_gelbooru_key.setEnabled(False)
            self.btn_save_api_keys.setEnabled(False)
        else:
            self.btn_pause.setEnabled(False)
            self.btn_stop.setEnabled(False)
            self.btn_danbooru_only.setEnabled(True)
            self.btn_backup_clear.setEnabled(True)
            self.combo_model.setEnabled(True)
            self.combo_scope.setEnabled(True)
            self.combo_provider.setEnabled(True)
            self.combo_batch.setEnabled(True)
            self.combo_storage.setEnabled(True)
            self.combo_scan_mode.setEnabled(True)
            self.chk_danbooru_fallback.setEnabled(True)
            self.combo_thresh_mode.setEnabled(True)
            self.input_danbooru_user.setEnabled(True)
            self.input_danbooru_key.setEnabled(True)
            self.input_gelbooru_uid.setEnabled(True)
            self.input_gelbooru_key.setEnabled(True)
            self.btn_save_api_keys.setEnabled(True)
            self._on_scan_mode_changed()
            self.on_model_changed(self.combo_model.currentIndex())

    def _toggle_api_key_visibility(self, checked: bool):
        mode = QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        self.input_danbooru_key.setEchoMode(mode)
        self.input_gelbooru_key.setEchoMode(mode)

    def _update_api_status_labels(self):
        has_dan = bool(self.input_danbooru_user.text().strip() and self.input_danbooru_key.text().strip())
        has_gel = bool(self.input_gelbooru_uid.text().strip() and self.input_gelbooru_key.text().strip())
        parts = []
        parts.append(tr("ai.api_dan_on") if has_dan else tr("ai.api_dan_off"))
        parts.append(tr("ai.api_gel_on") if has_gel else tr("ai.api_gel_off"))
        self.lbl_api_status.setText("  |  ".join(parts))
        self.lbl_api_status.setStyleSheet(
            "color: #34d399; font-size: 11px; font-weight: bold;" if (has_dan or has_gel)
            else "color: #94a3b8; font-size: 11px;"
        )
        is_no_ai = (hasattr(self, "combo_scan_mode") and self.combo_scan_mode.currentData() == "cascade_no_ai")
        if is_no_ai:
            self.lbl_mode_hint.setText(tr("ai.hint_no_ai_4lane" if has_gel else "ai.hint_no_ai_3lane"))
        elif has_gel:
            self.lbl_mode_hint.setText(tr("ai.hint_4lane"))
        else:
            self.lbl_mode_hint.setText(tr("ai.hint_3lane"))

    def _load_saved_api_keys(self):
        try:
            cfg = load_app_config()
            self.input_danbooru_user.setText(str(cfg.get("danbooru_username") or ""))
            self.input_danbooru_key.setText(str(cfg.get("danbooru_api_key") or ""))
            self.input_gelbooru_uid.setText(str(cfg.get("gelbooru_user_id") or ""))
            self.input_gelbooru_key.setText(str(cfg.get("gelbooru_api_key") or ""))
        except Exception:
            pass
        self._update_api_status_labels()

    def save_api_keys(self, silent: bool = False):
        updates = {
            "danbooru_username": self.input_danbooru_user.text().strip(),
            "danbooru_api_key": self.input_danbooru_key.text().strip(),
            "gelbooru_user_id": self.input_gelbooru_uid.text().strip(),
            "gelbooru_api_key": self.input_gelbooru_key.text().strip(),
        }
        try:
            update_app_config(updates)
            self._update_api_status_labels()
            if not silent:
                self.lbl_api_status.setText(tr("ai.api_saved"))
                self.lbl_api_status.setStyleSheet("color: #10b981; font-size: 11px; font-weight: bold;")
        except Exception as e:
            if not silent:
                QMessageBox.critical(self, tr("ai.api_save_err_title"), str(e))

    def start_scan(self):
        if self._is_busy():
            return
        self.save_api_keys(silent=True)
        scan_mode = self.combo_scan_mode.currentData()
        is_no_ai = (scan_mode == "cascade_no_ai")
        is_cascade = scan_mode in ("cascade_3tier", "cascade_no_ai")
        model_key = self.combo_model.currentData() or DEFAULT_MODEL_KEY
        if not is_cascade and not WD14Tagger.is_model_installed(model_key):
            QMessageBox.warning(self, tr("ai.msg_nomodel_title"), tr("ai.msg_nomodel_body"))
            return

        use_gpu = False if is_no_ai else self.combo_provider.currentData()
        providers_info = WD14Tagger.get_available_providers()

        if not is_no_ai and use_gpu and not providers_info["has_gpu"]:
            reply = QMessageBox.warning(
                self, tr("ai.msg_nogpu_title"),
                tr("ai.msg_nogpu_body"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                use_gpu = False
            else:
                return

        target_root = self.combo_scope.currentData()
        thresh_mode = self.combo_thresh_mode.currentData() or "recommended"
        if thresh_mode in ("recommended", "strict"):
            char_thresh, gen_thresh = WD14Tagger.get_recommended_thresholds(model_key, mode=thresh_mode)
        else:
            char_thresh = self.slider_thresh.value() / 100.0
            gen_thresh = char_thresh
        use_fp16 = self.combo_prec.currentData()
        storage_mode = self.combo_storage.currentData() or "auto"
        inf_batch = self.combo_batch.currentData() or 16

        self._set_scan_controls_running(True)
        self._has_stage_progress = False
        self.progress_bar.setValue(0)
        self.stage_progress_bar.setValue(0)
        self.lbl_stage_title.setText(tr("ai.stage_prep_no_ai" if is_no_ai else "ai.stage_prep"))
        self.lbl_stage_status.setText(tr("ai.status_preparing"))
        self.lbl_current_detected.setText(tr("ai.detected_no_ai" if is_no_ai else "ai.detected_first"))

        # Start Stopwatch
        self.scan_start_time = time.time()
        self.lbl_elapsed.setText(tr("ai.elapsed_fmt", time="00:00"))
        self.lbl_eta.setText(tr("ai.eta_calc"))
        self.timer_stopwatch.start(1000)

        if is_cascade:
            self.worker = MasterCascadeTagWorker(
                root_path=target_root,
                db_file=DB_FILE,
                use_gpu=use_gpu,
                use_fp16=use_fp16,
                model_key=model_key,
                storage_mode=storage_mode,
                char_threshold=char_thresh,
                gen_threshold=gen_thresh,
                threshold_mode=thresh_mode,
                inference_batch=inf_batch,
                run_ai_tier=(not is_no_ai),
                pixiv_batch_only=self.chk_fast_pixiv_batch.isChecked(),
                rescan_unknown_chars=self.chk_unknown_chars.isChecked(),
            )
        else:
            rescan = bool(scan_mode)
            rescan_unknown = self.chk_unknown_chars.isChecked() and not rescan
            use_danbooru_fallback = self.chk_danbooru_fallback.isChecked()
            self.worker = AiTaggingWorker(
                root_path=target_root,
                db_file=DB_FILE,
                use_gpu=use_gpu,
                use_fp16=use_fp16,
                model_key=model_key,
                storage_mode=storage_mode,
                char_threshold=char_thresh,
                gen_threshold=gen_thresh,
                rescan_existing=rescan,
                rescan_unknown_chars=rescan_unknown,
                inference_batch=inf_batch,
                threshold_mode=thresh_mode,
                use_danbooru_fallback=use_danbooru_fallback
            )
        self.worker.signals.progress.connect(self.on_scan_progress)
        self.worker.signals.stage_progress.connect(self.on_stage_progress)
        self.worker.signals.item_tagged.connect(self.on_item_tagged)
        self.worker.signals.log.connect(self.on_scan_log)
        self.worker.signals.finished.connect(self.on_scan_finished)
        self.worker.signals.paused.connect(self.on_scan_paused)
        self.worker.signals.model_loading.connect(self._on_model_loading)

        self.thread_pool.start(self.worker)

    def start_danbooru_only_scan(self):
        if self._is_busy():
            return
        self.save_api_keys(silent=True)
        target_root = self.combo_scope.currentData()
        self._set_scan_controls_running(True)
        self._has_stage_progress = False
        self.progress_bar.setValue(0)
        self.stage_progress_bar.setValue(0)
        self.lbl_stage_title.setText(tr("ai.stage_prep_danbooru"))
        self.lbl_stage_status.setText(tr("ai.status_preparing_db"))
        self.lbl_current_detected.setText(tr("ai.detected_danbooru"))

        self.scan_start_time = time.time()
        self.lbl_elapsed.setText(tr("ai.elapsed_fmt", time="00:00"))
        self.lbl_eta.setText(tr("ai.eta_calc"))
        self.timer_stopwatch.start(1000)

        self.log_text.append(tr("ai.log_danbooru_start"))
        self.worker = DanbooruTagResolverWorker(
            root_path=target_root,
            db_file=DB_FILE
        )
        self.worker.signals.progress.connect(self.on_scan_progress)
        self.worker.signals.stage_progress.connect(self.on_stage_progress)
        self.worker.signals.item_tagged.connect(self.on_item_tagged)
        self.worker.signals.log.connect(self.on_scan_log)
        self.worker.signals.finished.connect(self.on_scan_finished)
        self.worker.signals.paused.connect(self.on_scan_paused)
        self.worker.signals.model_loading.connect(self._on_model_loading)

        self.thread_pool.start(self.worker)

    def toggle_pause(self):
        if not self.worker: return
        if self.worker.is_paused:
            self.worker.resume()
        else:
            self.worker.pause()

    def on_scan_paused(self, is_paused):
        if is_paused:
            self.btn_pause.setText(tr("ai.btn_resume"))
            self.lbl_speed.setText(tr("ai.speed_paused"))
        else:
            self.btn_pause.setText(tr("ai.btn_pause"))

    def stop_scan(self):
        if self.worker:
            self.log_text.append(tr("ai.log_stopping"))
            self.worker.stop()
            self.btn_stop.setEnabled(False)
            self.btn_pause.setEnabled(False)

    def _format_eta_text(self, eta_sec: float) -> str:
        if eta_sec <= 0:
            return tr("ai.eta_stage_calc")
        mins, secs = divmod(int(eta_sec), 60)
        hrs, mins = divmod(mins, 60)
        if hrs > 0:
            return tr("ai.eta_stage_hm", h=hrs, m=mins)
        return tr("ai.eta_stage_ms", m=mins, s=secs)

    @pyqtSlot(str, str, int, int, int, str, float, float)
    def on_stage_progress(self, stage_label, unit_label, stage_cur, stage_tot, overall_pct, detail_text, rate, eta_sec):
        self._has_stage_progress = True
        ov = max(0, min(100, int(overall_pct)))
        st_pct = int((stage_cur / stage_tot) * 100) if stage_tot > 0 else 0
        self.progress_bar.setValue(ov)
        self.stage_progress_bar.setValue(st_pct)
        self.lbl_stage_title.setText(tr("ai.stage_running_fmt", label=stage_label, pct=st_pct))

        if unit_label in ("Illust IDs", tr("wk.dan_unit_ids")):
            self.lbl_processed_count.setText(tr("ai.count_ids", cur=stage_cur, tot=stage_tot, pct=st_pct))
            self.lbl_speed.setText(tr("ai.speed_ids", rate=rate))
        elif unit_label in ("ชื่อ/Wiki", "Names/Wiki", tr("wk.dan_unit_wiki")):
            self.lbl_processed_count.setText(tr("ai.count_wiki", cur=stage_cur, tot=stage_tot, pct=st_pct))
            self.lbl_speed.setText(tr("ai.speed_wiki", rate=rate))
        else:
            self.lbl_processed_count.setText(tr("ai.count_files", cur=stage_cur, tot=stage_tot, pct=st_pct))
            self.lbl_speed.setText(tr("ai.speed_fps", rate=rate))

        self.lbl_eta.setText(self._format_eta_text(eta_sec))

    @pyqtSlot(int, int, str, float, float)
    def on_scan_progress(self, current, total, filename, fps, eta_sec):
        if getattr(self, "_has_stage_progress", False):
            return
        pct = int((current / total) * 100) if total > 0 else 0
        self.progress_bar.setValue(pct)
        self.stage_progress_bar.setValue(pct)
        self.lbl_stage_title.setText(tr("ai.stage_processing_fmt", pct=pct))
        self.lbl_processed_count.setText(tr("ai.count_files", cur=current, tot=total, pct=pct))
        self.lbl_speed.setText(tr("ai.speed_fps", rate=fps))
        self.lbl_eta.setText(self._format_eta_text(eta_sec))

    @pyqtSlot(str, list, list, list, str)
    def on_item_tagged(self, path, chars, series, general, rating):
        fname = html.escape(os.path.basename(path))
        char_text = ", ".join([f"{html.escape(str(c[0]))} ({int(c[1]*100)}%)" for c in chars[:3]]) if chars else tr("ai.unknown_char")
        if series:
            series_names = ", ".join([html.escape(str(s[0])) for s in series[:2]])
            series_text = f" <span style='color:#a78bfa;'>[{series_names}]</span>"
        else:
            series_text = ""
        self.lbl_current_detected.setText(f"🏷️ <b>{fname}</b>: <span style='color:#38bdf8;'>{char_text}</span>{series_text}")

    @pyqtSlot(str)
    def on_scan_log(self, text):
        self.log_text.append(text)
        sb = self.log_text.verticalScrollBar()
        sb.setValue(sb.maximum())

    @pyqtSlot(int, int, float)
    def on_scan_finished(self, total_tagged, errors, elapsed):
        self.timer_stopwatch.stop()
        was_stopped = bool(self.worker and getattr(self.worker, "_user_stopped", False))
        self._set_scan_controls_running(False)
        self.lbl_speed.setText(tr("ai.speed_idle"))

        mins, secs = divmod(int(elapsed), 60)
        hrs, mins = divmod(mins, 60)
        if hrs > 0:
            self.lbl_elapsed.setText(tr("ai.elapsed_done", time=f"{hrs:02d}:{mins:02d}:{secs:02d}"))
        else:
            self.lbl_elapsed.setText(tr("ai.elapsed_done", time=f"{mins:02d}:{secs:02d}"))

        if not was_stopped:
            self.progress_bar.setValue(100)
            self.stage_progress_bar.setValue(100)
            self.lbl_stage_title.setText(tr("ai.stage_done"))
            self.lbl_stage_status.setText(tr("ai.status_done", count=total_tagged, errors=errors))
            self.lbl_eta.setText(tr("ai.eta_done"))
        else:
            self.lbl_stage_title.setText(tr("ai.stage_stopped"))
            self.lbl_stage_status.setText(tr("ai.status_stopped", count=total_tagged))
            self.lbl_eta.setText(tr("ai.eta_stopped"))
        self.refresh_stats(force_refresh=True)
        self._disconnect_worker()

    def closeEvent(self, event):
        if self.backup_thread is not None and self.backup_thread.isRunning():
            QMessageBox.warning(
                self, tr("ai.msg_close_backup_title"),
                tr("ai.msg_close_backup_body")
            )
            event.ignore()
            return
        if self.worker and getattr(self.worker, "running", False):
            reply = QMessageBox.question(
                self, tr("ai.msg_close_scan_title"),
                tr("ai.msg_close_scan_body"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self.timer_stopwatch.stop()
        if self._stats_worker is not None:
            try:
                self._stats_worker.signals.finished.disconnect(self._on_stats_loaded)
            except Exception:
                pass
            self._stats_worker = None
        if self.worker is not None:
            if getattr(self.worker, "running", False):
                try:
                    self.worker.stop()
                except Exception:
                    pass
            self._disconnect_worker()
        if self.download_thread is not None and self.download_thread.isRunning():
            try:
                self.download_thread.progress.disconnect(self.on_download_progress)
            except Exception:
                pass
            try:
                self.download_thread.finished.disconnect(self.on_download_finished)
            except Exception:
                pass
            self.download_thread.cancel()
            if not self.download_thread.wait(1000):
                _detach_running_thread(self.download_thread)
            self.download_thread = None
        if self.update_check_thread is not None and self.update_check_thread.isRunning():
            try:
                self.update_check_thread.finished.disconnect(self._on_model_update_checked)
            except Exception:
                pass
            if not self.update_check_thread.wait(500):
                _detach_running_thread(self.update_check_thread)
            self.update_check_thread = None
        super().closeEvent(event)
