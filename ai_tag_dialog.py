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

from config import (
    BASE_DIR, DB_FILE, DEFAULT_CHARACTER_THRESHOLD, DEFAULT_GENERAL_THRESHOLD,
    AVAILABLE_AI_MODELS, DEFAULT_MODEL_KEY, load_app_config, update_app_config
)
from tagger import WD14Tagger, get_model_paths
from workers import AiTaggingWorker, DanbooruTagResolverWorker, MasterCascadeTagWorker
from database import get_tag_stats, backup_database, clear_all_ai_tags
from utils import detect_drive_media_type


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
            bkp_path = backup_database(self.db_file, os.path.join(BASE_DIR, "backups"))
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
            self.finished.emit(True, "ดาวน์โหลดโมเดล AI สำเร็จเรียบร้อยแล้ว!")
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

from components import MinimizableDialog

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
        
        self.setWindowTitle("🤖 AI Character & Tag Scanner (PixKura)")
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
        title_label = QLabel("✨ AI & Booru Tag Scanner")
        title_label.setFont(QFont("Segoe UI", 12, QFont.Weight.Bold))
        title_label.setStyleSheet("color: #38bdf8;")
        self.lbl_hw_info = QLabel("")
        self.lbl_hw_info.setStyleSheet("color: #10b981; font-weight: bold; font-size: 11px;")
        title_row.addWidget(title_label)
        title_row.addStretch()
        title_row.addWidget(self.lbl_hw_info)
        h_layout.addLayout(title_row)

        self.desc_label = QLabel("จัดการแท็กอัตโนมัติด้วยฐานข้อมูล Danbooru, Pixiv และ AI ภายในเครื่อง (DirectML / CUDA / NPU)")
        self.desc_label.setFont(QFont("Segoe UI", 9))
        self.desc_label.setStyleSheet("color: #94a3b8;")
        h_layout.addWidget(self.desc_label)

        self.lbl_stats = QLabel("📊 กำลังโหลดสถิติแท็กในฐานข้อมูล...")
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
        lbl_scope = QLabel("ขอบเขต (Scope):")
        lbl_scope.setStyleSheet(lbl_style)
        self.combo_scope = _setup_combo(QComboBox())
        self.combo_scope.addItem("📁 ทั้งคลังรูปภาพ (All Files in Library)", self.library_root)
        if self.initial_root_path and os.path.abspath(self.initial_root_path) != os.path.abspath(self.library_root or ""):
            name = self.target_artist_name or os.path.basename(self.initial_root_path)
            self.combo_scope.addItem(f"👤 เฉพาะศิลปิน: {name}", self.initial_root_path)
            self.combo_scope.setCurrentIndex(1)

        self.btn_browse_artist = QPushButton("📂 เลือกโฟลเดอร์...")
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
        lbl_mode = QLabel("โหมดการสแกน:")
        lbl_mode.setStyleSheet(lbl_style)
        self.combo_scan_mode = _setup_combo(QComboBox(), bold=True)
        self.combo_scan_mode.addItem("⚡ โหมดด่วน (Quick Mode) - สแกนเฉพาะรูปที่ยังไม่มีแท็ก", False)
        self.combo_scan_mode.addItem("🔄 สแกนใหม่ทั้งหมด (Full Re-scan) - สแกนทับทุกรูปด้วย AI", True)
        self.combo_scan_mode.addItem("🚀 โหมด 3-Tier (Danbooru → Pixiv → AI + ชื่อไฟล์) [แนะนำ]", "cascade_3tier")
        self.combo_scan_mode.currentIndexChanged.connect(self._on_scan_mode_changed)
        mode_row.addWidget(lbl_mode)
        mode_row.addWidget(self.combo_scan_mode, 1)
        tab_main_layout.addLayout(mode_row)

        # Row 3: AI Model Selection
        model_select_row = QHBoxLayout()
        model_select_row.setSpacing(8)
        lbl_model_sel = QLabel("โมเดล AI (Model):")
        lbl_model_sel.setStyleSheet(lbl_style)
        self.combo_model = _setup_combo(QComboBox(), bold=True)
        for m_key, m_info in AVAILABLE_AI_MODELS.items():
            self.combo_model.addItem(m_info["name"], m_key)
        self.combo_model.currentIndexChanged.connect(self.on_model_changed)

        self.btn_download_model = QPushButton("📥 ดาวน์โหลดโมเดล")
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
        lbl_thresh_mode = QLabel("เกณฑ์ความมั่นใจ:")
        lbl_thresh_mode.setStyleSheet(lbl_style)
        self.combo_thresh_mode = _setup_combo(QComboBox(), bold=True)
        self.combo_thresh_mode.addItem("🔒 แนะนำอัตโนมัติตามโมเดล (Auto Recommended) [แนะนำ]", "recommended")
        self.combo_thresh_mode.addItem("🛡️ เข้มงวดพิเศษ (Strict Mode - ลดการเดาตัวละครคล้าย)", "strict")
        self.combo_thresh_mode.addItem("⚙️ ปรับค่าเอง (Custom - เปิดแถบเลื่อน)", "custom")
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
        lbl_thresh = QLabel("กำหนดค่าเอง:")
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
        self.model_status_label = QLabel("🔍 กำลังตรวจสอบสถานะโมเดล AI...")
        self.model_status_label.setStyleSheet("color: #10b981; font-weight: bold; font-size: 11px;")
        self.model_status_label.setWordWrap(True)
        tab_main_layout.addWidget(self.model_status_label)

        self.lbl_mode_hint = QLabel(
            "ℹ️ ทำงานขนาน 3 สายพร้อมกัน:  Danbooru (ชุดละ 60 ID)  ||  Pixiv เหมาศิลปิน 48 ID + เก็บตก (ไม่ส่ง Cookie)  ||  AI ที่เลือก + คลังชื่อไฟล์/Wiki"
        )
        self.lbl_mode_hint.setWordWrap(True)
        self.lbl_mode_hint.setStyleSheet(
            "background-color: #172554; color: #bfdbfe; border: 1px solid #1d4ed8; "
            "border-radius: 5px; padding: 6px 10px; font-size: 11px;"
        )
        self.lbl_mode_hint.setVisible(False)
        tab_main_layout.addWidget(self.lbl_mode_hint)

        self.chk_fast_pixiv_batch = QCheckBox("⚡ โหมดเร่งสปีด (Pixiv เฉพาะแบบเหมาชุด 48 ID — ที่เหลือใช้ AI + คลังชื่อไฟล์/Wiki ทันที) [เร็วขึ้น 5 เท่า]")
        self.chk_fast_pixiv_batch.setChecked(False)
        self.chk_fast_pixiv_batch.setStyleSheet("color: #34d399; font-weight: bold; font-size: 12px; padding: 2px 0;")
        self.chk_fast_pixiv_batch.setToolTip(
            "ข้ามการยิง Pixiv ทีละ 1 รูปสำหรับงาน R-18 ที่ไม่อยู่บน Danbooru (ลดเวลาลงหลายเท่า และแทบไม่เสี่ยง 429)\n"
            "โดยใช้โมเดล AI ที่เลือกวิเคราะห์แท็กภาพ + จับคู่ชื่อตัวละคร/ชื่อเรื่องจากชื่อไฟล์และ Danbooru Wiki แทน"
        )
        self.chk_fast_pixiv_batch.setVisible(False)
        tab_main_layout.addWidget(self.chk_fast_pixiv_batch)

        self.chk_unknown_chars = QCheckBox("🔍 ทวนหาตัวละครซ้ำเฉพาะภาพที่ยังเป็น Unknown Character")
        self.chk_unknown_chars.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 12px; padding: 2px 0;")
        self.chk_unknown_chars.setToolTip("นำภาพที่เคยสแกนแล้วแต่ยังไม่มีชื่อตัวละครกลับมาสแกนซ้ำด้วยโมเดลที่เลือก")
        tab_main_layout.addWidget(self.chk_unknown_chars)

        self.chk_danbooru_fallback = QCheckBox("🌐 ค้นหาตัวละครที่ AI ไม่รู้จักต่อด้วย Danbooru อัตโนมัติ (ไม่แตะ Pixiv)")
        self.chk_danbooru_fallback.setChecked(True)
        self.chk_danbooru_fallback.setStyleSheet("color: #60a5fa; font-weight: bold; font-size: 12px; padding: 2px 0;")
        self.chk_danbooru_fallback.setToolTip("หลัง AI สแกนเสร็จ ภาพที่ยังไม่ทราบชื่อตัวละครจะถูกค้นหาต่อบน Danbooru (Batch pixiv: + Wiki) พร้อมแคชถาวร")
        tab_main_layout.addWidget(self.chk_danbooru_fallback)

        # --- TAB 2: Hardware, Tuning & Backup Tools ---
        tab_adv = QWidget()
        tab_adv_layout = QVBoxLayout(tab_adv)
        tab_adv_layout.setContentsMargins(14, 14, 14, 12)
        tab_adv_layout.setSpacing(10)

        # Hardware Device Row
        hw_row = QHBoxLayout()
        hw_row.setSpacing(8)
        hw_label = QLabel("อุปกรณ์ประมวลผล:")
        hw_label.setStyleSheet(lbl_style)
        self.combo_provider = _setup_combo(QComboBox())
        self.combo_provider.currentIndexChanged.connect(self.on_provider_changed)
        hw_row.addWidget(hw_label)
        hw_row.addWidget(self.combo_provider, 1)
        tab_adv_layout.addLayout(hw_row)

        # Precision & Batch Size Row
        prec_row = QHBoxLayout()
        prec_row.setSpacing(8)
        lbl_prec = QLabel("ความแม่นยำ (FP):")
        lbl_prec.setStyleSheet(lbl_style)
        self.combo_prec = _setup_combo(QComboBox())
        self.combo_prec.addItem("⚡ FP16 Half-Precision (เร็วที่สุด - แนะนำ)", True)
        self.combo_prec.addItem("🔹 FP32 Standard (Full Precision 32-bit)", False)
        self.combo_prec.currentIndexChanged.connect(self._on_precision_changed)

        lbl_batch = QLabel("Batch Size:")
        lbl_batch.setStyleSheet("color: #94a3b8; font-size: 12px; margin-left: 8px;")
        self.combo_batch = _setup_combo(QComboBox())
        self.combo_batch.addItem("Batch = 4 (Low VRAM)", 4)
        self.combo_batch.addItem("Batch = 8 (Balanced)", 8)
        self.combo_batch.addItem("Batch = 16 (Recommended)", 16)
        self.combo_batch.addItem("Batch = 32 (High VRAM)", 32)
        self.combo_batch.setCurrentIndex(2)

        prec_row.addWidget(lbl_prec)
        prec_row.addWidget(self.combo_prec, 1)
        prec_row.addWidget(lbl_batch)
        prec_row.addWidget(self.combo_batch)
        tab_adv_layout.addLayout(prec_row)

        # Storage Drive Profile Row
        storage_row = QHBoxLayout()
        storage_row.setSpacing(8)
        lbl_storage = QLabel("แหล่งเก็บข้อมูล:")
        lbl_storage.setStyleSheet(lbl_style)
        self.combo_storage = _setup_combo(QComboBox())
        storage_row.addWidget(lbl_storage)
        storage_row.addWidget(self.combo_storage, 1)
        tab_adv_layout.addLayout(storage_row)

        # Maintenance Tools Row (Update Check + Backup & Clear)
        tools_row = QHBoxLayout()
        tools_row.setSpacing(10)
        lbl_tools = QLabel("จัดการฐานข้อมูล:")
        lbl_tools.setStyleSheet(lbl_style)

        self.btn_check_update = QPushButton("🔄 ตรวจสอบการอัปเดตโมเดล")
        self.btn_check_update.setMinimumHeight(34)
        self.btn_check_update.setStyleSheet("""
            QPushButton { background-color: #334155; color: #e2e8f0; padding: 6px 14px; border-radius: 5px; font-weight: bold; }
            QPushButton:hover { background-color: #475569; }
        """)
        self.btn_check_update.clicked.connect(self.check_model_update)

        self.btn_backup_clear = QPushButton("💾 Backup && ล้างแท็กเดิม")
        self.btn_backup_clear.setMinimumHeight(34)
        self.btn_backup_clear.setToolTip("สำรองฐานข้อมูลลงโฟลเดอร์ backups/ ก่อน แล้วล้างแท็กเดิมออกทั้งหมด (เก็บ Favorites และ Custom Tags ไว้)")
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

        lbl_api_info = QLabel(
            "🔒 คีย์ทั้งหมดจะถูกเข้ารหัสด้วย Windows DPAPI และบันทึกไว้ใน config.json อัตโนมัติ (กรอกครั้งเดียวจำตลอด ไม่ต้องกรอกซ้ำทุกครั้ง)"
        )
        lbl_api_info.setWordWrap(True)
        lbl_api_info.setStyleSheet(
            "background-color: #0f291e; color: #a7f3d0; border: 1px solid #047857; "
            "border-radius: 5px; padding: 6px 10px; font-size: 11px;"
        )
        tab_api_layout.addWidget(lbl_api_info)

        # Danbooru Credentials Row
        dan_row = QHBoxLayout()
        dan_row.setSpacing(8)
        lbl_dan_api = QLabel("Danbooru API:")
        lbl_dan_api.setStyleSheet(lbl_style)
        self.input_danbooru_user = QLineEdit()
        self.input_danbooru_user.setPlaceholderText("Username (ไม่บังคับ)")
        self.input_danbooru_user.setStyleSheet(input_style)
        self.input_danbooru_user.setMinimumHeight(32)
        self.input_danbooru_key = QLineEdit()
        self.input_danbooru_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.input_danbooru_key.setPlaceholderText("Danbooru API Key (เร่งความเร็ว Danbooru 3× — เข้ารหัส DPAPI)")
        self.input_danbooru_key.setStyleSheet(input_style)
        self.input_danbooru_key.setMinimumHeight(32)
        dan_row.addWidget(lbl_dan_api)
        dan_row.addWidget(self.input_danbooru_user, 2)
        dan_row.addWidget(self.input_danbooru_key, 3)
        tab_api_layout.addLayout(dan_row)

        # Gelbooru Credentials Row
        gel_row = QHBoxLayout()
        gel_row.setSpacing(8)
        lbl_gel_api = QLabel("Gelbooru API:")
        lbl_gel_api.setStyleSheet(lbl_style)
        self.input_gelbooru_uid = QLineEdit()
        self.input_gelbooru_uid.setPlaceholderText("User ID ตัวเลข (เช่น 1234567)")
        self.input_gelbooru_uid.setStyleSheet(input_style)
        self.input_gelbooru_uid.setMinimumHeight(32)
        self.input_gelbooru_key = QLineEdit()
        self.input_gelbooru_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.input_gelbooru_key.setPlaceholderText("Gelbooru API Key (ค้นหา MD5 ~7 req/s ดักจับ R-18 ก่อน Pixiv — DPAPI)")
        self.input_gelbooru_key.setStyleSheet(input_style)
        self.input_gelbooru_key.setMinimumHeight(32)
        gel_row.addWidget(lbl_gel_api)
        gel_row.addWidget(self.input_gelbooru_uid, 2)
        gel_row.addWidget(self.input_gelbooru_key, 3)
        tab_api_layout.addLayout(gel_row)

        # Save + Toggle Visibility + Status Row
        api_btn_row = QHBoxLayout()
        api_btn_row.setSpacing(10)
        self.btn_save_api_keys = QPushButton("💾 บันทึก API Keys")
        self.btn_save_api_keys.setMinimumHeight(32)
        self.btn_save_api_keys.setStyleSheet("""
            QPushButton { background-color: #2563eb; color: white; padding: 5px 16px; border-radius: 5px; font-weight: bold; font-size: 12px; }
            QPushButton:hover { background-color: #3b82f6; }
            QPushButton:disabled { background-color: #334155; color: #64748b; }
        """)
        self.btn_save_api_keys.clicked.connect(lambda: self.save_api_keys(silent=False))

        self.chk_show_api_keys = QCheckBox("👁️ แสดงคีย์")
        self.chk_show_api_keys.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        self.chk_show_api_keys.toggled.connect(self._toggle_api_key_visibility)

        self.lbl_api_status = QLabel("")
        self.lbl_api_status.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold;")

        api_btn_row.addWidget(self.btn_save_api_keys)
        api_btn_row.addWidget(self.chk_show_api_keys)
        api_btn_row.addWidget(self.lbl_api_status, 1)
        tab_api_layout.addLayout(api_btn_row)
        tab_api_layout.addStretch()

        self.settings_tabs.addTab(tab_main, "🎯 ตั้งค่าการสแกน (Scan Setup)")
        self.settings_tabs.addTab(tab_api, "🔑 บัญชี API (Danbooru / Gelbooru)")
        self.settings_tabs.addTab(tab_adv, "⚙️ ฮาร์ดแวร์ && สำรองข้อมูล")
        main_layout.addWidget(self.settings_tabs)

        self._load_saved_api_keys()
        self.update_storage_options()
        self.combo_scope.currentIndexChanged.connect(self.update_storage_options)

        # 3. Progress & Live Preview Card
        prog_group = QGroupBox("📈 ความคืบหน้าและการประมวลผล (Live Progress)")
        prog_group.setStyleSheet("QGroupBox { font-weight: bold; color: #e2e8f0; }")
        prog_layout = QVBoxLayout(prog_group)
        prog_layout.setSpacing(6)
        prog_layout.setContentsMargins(12, 12, 12, 10)

        overall_row = QHBoxLayout()
        self.lbl_overall_title = QLabel("📊 ความคืบหน้ารวม (Overall):")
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
        self.lbl_stage_title = QLabel("🔹 ขั้นตอนปัจจุบัน (Current Stage): พร้อมทำงาน")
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
        self.lbl_processed_count = QLabel("ไฟล์: 0 / 0")
        self.lbl_processed_count.setStyleSheet("color: #e2e8f0; font-weight: bold;")
        self.lbl_speed = QLabel("ความเร็ว: 0.0 FPS")
        self.lbl_speed.setStyleSheet("color: #38bdf8; font-weight: bold;")
        self.lbl_elapsed = QLabel("⏱️ ใช้ไป: 00:00")
        self.lbl_elapsed.setStyleSheet("color: #10b981; font-weight: bold;")
        self.lbl_eta = QLabel("⏳ เหลือ: --:--")
        self.lbl_eta.setStyleSheet("color: #a855f7; font-weight: bold;")
        metrics_row.addWidget(self.lbl_processed_count, 1)
        metrics_row.addWidget(self.lbl_speed, 1)
        metrics_row.addWidget(self.lbl_elapsed, 1)
        metrics_row.addWidget(self.lbl_eta, 1)
        prog_layout.addLayout(metrics_row)

        self.lbl_stage_status = QLabel("⏳ สถานะ: พร้อมเริ่มสแกน...")
        self.lbl_stage_status.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        self.lbl_stage_status.setWordWrap(True)
        prog_layout.addWidget(self.lbl_stage_status)

        self.lbl_current_detected = QLabel("🏷️ แท็กล่าสุด: รอผลสแกน...")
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

        self.btn_start = QPushButton("▶ เริ่มสแกน AI")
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

        self.btn_danbooru_only = QPushButton("🌐 ดึง Danbooru (เฉพาะ Unknown)")
        self.btn_danbooru_only.setMinimumHeight(36)
        self.btn_danbooru_only.setToolTip("ค้นหาตัวละครที่ยังไม่ทราบชื่อจาก Danbooru อย่างเดียว โดยไม่รันโมเดล AI และไม่แตะต้อง Pixiv API")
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

        self.btn_pause = QPushButton("⏸️ พัก")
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

        self.btn_stop = QPushButton("⏹️ หยุด")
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

        self.btn_close = QPushButton("ปิด")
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
            self.combo_provider.addItem("🚀 GPU Acceleration (DirectML - NVIDIA / AMD / Intel)", True)
            self.lbl_hw_info.setText("✅ GPU DirectML พร้อมใช้งาน")
        elif providers_info.get("has_cuda"):
            self.combo_provider.addItem("🚀 GPU Acceleration (NVIDIA CUDA)", True)
            self.lbl_hw_info.setText("✅ GPU CUDA พร้อมใช้งาน")
        elif providers_info.get("has_openvino"):
            self.combo_provider.addItem("🧠 NPU / GPU Acceleration (Intel OpenVINO)", True)
            self.lbl_hw_info.setText("✅ Intel OpenVINO พร้อมใช้งาน")
        elif providers_info.get("has_qnn"):
            self.combo_provider.addItem("🧠 NPU Acceleration (Qualcomm QNN)", True)
            self.lbl_hw_info.setText("✅ Qualcomm QNN NPU พร้อมใช้งาน")
        else:
            self.lbl_hw_info.setText("⚠️ ไม่พบ GPU ที่รองรับ")
        
        self.combo_provider.addItem("🐢 CPU Only (ช้ากว่ามาก)", False)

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
                    tip_lines.append(f"{s_name}: ตัวละคร ≥ {sc:.2f}, ทั่วไป ≥ {sg:.2f}")
                self.lbl_thresh_val.setText(f"{badge} {' / '.join(sub_vals)}")
                self.lbl_thresh_val.setToolTip("ค่าเกณฑ์ความมั่นใจแยกอัตโนมัติตามแต่ละโมเดล:\n" + "\n".join(tip_lines))
            else:
                badge = "🔒" if mode == "recommended" else "🛡️"
                self.lbl_thresh_val.setText(f"{badge} ตัวละคร ≥ {char_t:.2f} | ทั่วไป ≥ {gen_t:.2f}")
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
            self.model_status_label.setText(f"✅ ติดตั้งโมเดล {model_name} เรียบร้อยพร้อมใช้งาน")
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
                self.model_status_label.setText(f"⚠️ ขาดโมเดลย่อยอีก {len(missing)} ตัว ({missing_txt})")
                self.btn_download_model.setText(f"📥 ดาวน์โหลดโมเดลที่ขาด ({len(missing)} ตัว)")
            else:
                self.model_status_label.setText(f"⚠️ ยังไม่ได้ดาวน์โหลด {model_name} (กดดาวน์โหลดก่อนใช้งาน)")
                self.btn_download_model.setText(f"📥 ดาวน์โหลด {model_name} ({size_hint})")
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
            self.combo_prec.setToolTip(f"โมเดล {model_name} บังคับใช้ FP32 เพื่อความแม่นยำสูงสุด (ป้องกันค่า Overflow จาก FP16)")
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
                auto_label = f"🤖 อัตโนมัติ (Auto Detect - ตรวจพบ {drive_letter} เป็น HDD จานหมุน) [แนะนำ]"
            elif detected == "SSD":
                auto_label = f"🤖 อัตโนมัติ (Auto Detect - ตรวจพบ {drive_letter} เป็น SSD ความเร็วสูง) [แนะนำ]"
            else:
                auto_label = "🤖 อัตโนมัติ (Auto Detect - ปรับตามประเภทไดรฟ์) [แนะนำ]"

            self.combo_storage.addItem(auto_label, "auto")
            self.combo_storage.addItem("💾 HDD จานหมุน (Low I/O Concurrency / 3-4 Threads ถนอมหัวอ่าน)", "hdd")
            self.combo_storage.addItem("⚡ SSD / NVMe (High Concurrency / 16 Threads เร่งสปีดเต็มพิกัด)", "ssd")

            idx = self.combo_storage.findData(current_val)
            if idx >= 0:
                self.combo_storage.setCurrentIndex(idx)

    def update_stopwatch(self):
        if self.scan_start_time is not None:
            elapsed = time.time() - self.scan_start_time
            mins, secs = divmod(int(elapsed), 60)
            hrs, mins = divmod(mins, 60)
            if hrs > 0:
                self.lbl_elapsed.setText(f"⏱️ ใช้ไป: {hrs:02d}:{mins:02d}:{secs:02d}")
            else:
                self.lbl_elapsed.setText(f"⏱️ ใช้ไป: {mins:02d}:{secs:02d}")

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
                f"📊 สถิติปัจจุบัน: รูปภาพที่สแกนแล้ว <b>{stats['total_tagged_files']:,}</b> ไฟล์ | "
                f"ตัวละครที่รู้จัก <b>{stats['unique_characters']:,}</b> ตัว | "
                f"แท็กทั้งหมด <b>{stats['unique_tags']:,}</b> รายการ"
            )
        except RuntimeError:
            pass

    def on_provider_changed(self, idx):
        use_gpu = self.combo_provider.currentData()
        if not use_gpu:
            QMessageBox.information(
                self, "CPU Mode Warning",
                "⚠️ คำเตือน: การประมวลผลด้วย CPU จะมีความเร็วเฉลี่ยเพียง 1 - 2 รูปต่อวินาที (ช้ากว่า GPU 10 - 20 เท่า)\n"
                "แนะนำให้ใช้ GPU DirectML เพื่อความรวดเร็วสูงสุดครับ"
            )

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
        self.log_text.append(f"🔄 กำลังตรวจสอบการอัปเดตโมเดล {model_name} จาก Hugging Face...")
        self.update_check_thread = ModelUpdateCheckThread(model_key=model_key, parent=self)
        self.update_check_thread.finished.connect(self._on_model_update_checked)
        self.update_check_thread.start()

    def _on_model_update_checked(self, model_key, has_update, remote_sz, local_sz, err):
        self.update_check_thread = None
        if hasattr(self, "btn_check_update"):
            self.btn_check_update.setEnabled(True)
        model_name = AVAILABLE_AI_MODELS.get(model_key, {}).get("short_name", model_key)
        if err:
            self.log_text.append(f"❌ ตรวจสอบอัปเดตโมเดลไม่สำเร็จ: {err}")
            return
        if has_update:
            msg = f"มีโมเดล {model_name} เวอร์ชันใหม่บน Hugging Face (ขนาด {remote_sz/(1024*1024):.1f} MB vs ในเครื่อง {local_sz/(1024*1024):.1f} MB)\nคุณต้องการดาวน์โหลดอัปเดตใหม่หรือไม่?"
            ret = QMessageBox.question(self, "พบการอัปเดตโมเดล", msg, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if ret == QMessageBox.StandardButton.Yes:
                self.start_download_model(force_redownload=True)
        else:
            self.log_text.append(f"✅ โมเดล {model_name} ในเครื่องเป็นเวอร์ชันล่าสุดแล้ว")
            QMessageBox.information(self, "โมเดลเวอร์ชันล่าสุด", f"✅ โมเดล {model_name} ในเครื่องเป็นเวอร์ชันล่าสุดเรียบร้อยแล้วครับ")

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
        self.log_text.append(f"📥 เริ่มต้นการดาวน์โหลดโมเดล {model_name} จาก Hugging Face...")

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
            QMessageBox.information(self, "ดาวน์โหลดสำเร็จ", f"{msg}\nโมเดลพร้อมใช้งานทันทีครับ")
        else:
            self.log_text.append(f"❌ ดาวน์โหลดล้มเหลว: {msg}")
            QMessageBox.critical(self, "เกิดข้อผิดพลาด", f"ไม่สามารถดาวน์โหลดโมเดลได้:\n{msg}")

    def browse_specific_folder(self):
        start_dir = self.library_root or ""
        folder = QFileDialog.getExistingDirectory(self, "เลือกโฟลเดอร์ศิลปินที่ต้องการสแกน", start_dir)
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
            item_text = f"👤 โฟลเดอร์: {name}"
            idx = self.combo_scope.findData(folder)
            if idx >= 0:
                self.combo_scope.setCurrentIndex(idx)
            else:
                self.combo_scope.addItem(item_text, folder)
                self.combo_scope.setCurrentIndex(self.combo_scope.count() - 1)

    def _on_scan_mode_changed(self, idx=0):
        scan_mode = self.combo_scan_mode.currentData()
        if scan_mode == "cascade_3tier":
            self.chk_unknown_chars.setEnabled(False)
            self.chk_unknown_chars.setVisible(False)
            self.chk_danbooru_fallback.setEnabled(False)
            self.chk_danbooru_fallback.setVisible(False)
            self.lbl_mode_hint.setVisible(True)
            self.chk_fast_pixiv_batch.setEnabled(True)
            self.chk_fast_pixiv_batch.setVisible(True)
            self.btn_start.setText("🚀 เริ่มสแกน 3-Tier")
            for preferred_key in ("speed-duo-ensemble", "all-best-ensemble"):
                idx_pref = self.combo_model.findData(preferred_key)
                if idx_pref >= 0 and WD14Tagger.is_model_installed(preferred_key):
                    self.combo_model.setCurrentIndex(idx_pref)
                    break
        elif scan_mode is True:
            self.chk_unknown_chars.setEnabled(False)
            self.chk_unknown_chars.setVisible(False)
            self.chk_danbooru_fallback.setEnabled(True)
            self.chk_danbooru_fallback.setVisible(True)
            self.lbl_mode_hint.setVisible(False)
            self.chk_fast_pixiv_batch.setEnabled(False)
            self.chk_fast_pixiv_batch.setVisible(False)
            self.btn_start.setText("▶ เริ่มสแกน AI")
        else:
            self.chk_unknown_chars.setEnabled(True)
            self.chk_unknown_chars.setVisible(True)
            self.chk_danbooru_fallback.setEnabled(True)
            self.chk_danbooru_fallback.setVisible(True)
            self.lbl_mode_hint.setVisible(False)
            self.chk_fast_pixiv_batch.setEnabled(False)
            self.chk_fast_pixiv_batch.setVisible(False)
            self.btn_start.setText("▶ เริ่มสแกน AI")

    def backup_and_clear_tags(self):
        if self.worker or (self.backup_thread and self.backup_thread.isRunning()):
            return
        scope_path = self.combo_scope.currentData()
        is_full_lib = (scope_path == self.library_root)
        scope_label = "ทั้งคลังรูปภาพ" if is_full_lib else f"โฟลเดอร์ {os.path.basename(scope_path or '')}"
        reply = QMessageBox.question(
            self,
            "ยืนยันการ Backup และล้างแท็กเดิม",
            f"ระบบจะดำเนินการ 2 ขั้นตอน:\n"
            f"1. สร้างไฟล์ Backup ฐานข้อมูลทั้งหมดลงในโฟลเดอร์ backups/\n"
            f"2. ล้างแท็กเดิมทั้งหมดในขอบเขต: {scope_label}\n"
            f"   (เก็บรักษา Favorites และ Custom Tags ของคุณไว้ครบ 100%)\n\n"
            f"คุณต้องการดำเนินการต่อหรือไม่?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._set_scan_controls_running(True)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.lbl_current_detected.setText("💾 กำลังสำรองฐานข้อมูล (Backup) และล้างแท็กเดิม กรุณารอสักครู่...")
        self.log_text.append("💾 กำลังทำ Backup ฐานข้อมูลลงโฟลเดอร์ backups/ ...")

        target_root = None if is_full_lib else scope_path
        self.backup_thread = BackupAndClearThread(DB_FILE, root_path=target_root, parent=self)
        self.backup_thread.finished.connect(self._on_backup_clear_finished)
        self.backup_thread.start()

    def _on_backup_clear_finished(self, ok, info, deleted_rows):
        self.backup_thread = None
        self._set_scan_controls_running(False)
        if ok:
            self.log_text.append(f"✅ สำรองฐานข้อมูลสำเร็จ: {info}")
            self.log_text.append(f"🧹 ล้างแท็กเดิมเรียบร้อยแล้ว {deleted_rows:,} รายการ (คงไว้ซึ่ง Favorites & Custom Tags)")
            self.lbl_current_detected.setText("✅ Backup และล้างแท็กเดิมเสร็จสมบูรณ์ พร้อมเริ่มสแกนโหมด 3-Tier!")
            self.refresh_stats(force_refresh=True)
            QMessageBox.information(
                self, "Backup และล้างแท็กสำเร็จ",
                f"สำรองฐานข้อมูลไว้ที่:\n{info}\n\nล้างแท็กเดิมออก {deleted_rows:,} รายการเรียบร้อยแล้วครับ"
            )
        else:
            self.log_text.append(f"❌ Backup/ล้างแท็กล้มเหลว: {info}")
            QMessageBox.critical(self, "เกิดข้อผิดพลาด", f"ไม่สามารถ Backup หรือล้างแท็กได้:\n{info}")

    def _set_scan_controls_running(self, is_running: bool):
        if is_running:
            self.btn_start.setEnabled(False)
            self.btn_danbooru_only.setEnabled(False)
            self.btn_backup_clear.setEnabled(False)
            self.btn_pause.setEnabled(True)
            self.btn_pause.setText("⏸️ พัก")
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
        parts.append("Danbooru ✅ (3× Speed)" if has_dan else "Danbooru: Anonymous")
        parts.append("Gelbooru MD5 ✅ (~7 req/s)" if has_gel else "Gelbooru: ปิดอยู่")
        self.lbl_api_status.setText("  |  ".join(parts))
        self.lbl_api_status.setStyleSheet(
            "color: #34d399; font-size: 11px; font-weight: bold;" if (has_dan or has_gel)
            else "color: #94a3b8; font-size: 11px;"
        )
        if has_gel:
            self.lbl_mode_hint.setText(
                "ℹ️ ทำงานขนาน 4 สาย:  Danbooru (60 ID)  ||  Gelbooru MD5 (~7/s ดัก R-18)  ||  Pixiv 48-ID + เก็บตก (ไม่ส่ง Cookie)  ||  AI + คลังชื่อไฟล์/Wiki"
            )
        else:
            self.lbl_mode_hint.setText(
                "ℹ️ ทำงานขนาน 3 สายพร้อมกัน:  Danbooru (ชุดละ 60 ID)  ||  Pixiv เหมาศิลปิน 48 ID + เก็บตก (ไม่ส่ง Cookie)  ||  AI ที่เลือก + คลังชื่อไฟล์/Wiki"
            )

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
                self.lbl_api_status.setText("✅ บันทึก API Keys ลง config.json (เข้ารหัส DPAPI) เรียบร้อยแล้ว!")
                self.lbl_api_status.setStyleSheet("color: #10b981; font-size: 11px; font-weight: bold;")
        except Exception as e:
            if not silent:
                QMessageBox.critical(self, "บันทึกไม่สำเร็จ", f"ไม่สามารถบันทึก API Keys ได้:\n{e}")

    def start_scan(self):
        if self._is_busy():
            return
        self.save_api_keys(silent=True)
        scan_mode = self.combo_scan_mode.currentData()
        model_key = self.combo_model.currentData() or DEFAULT_MODEL_KEY
        if scan_mode != "cascade_3tier" and not WD14Tagger.is_model_installed(model_key):
            QMessageBox.warning(self, "ไม่พบโมเดล", "กรุณาดาวน์โหลดโมเดล AI ก่อนเริ่มการสแกน")
            return

        use_gpu = self.combo_provider.currentData()
        providers_info = WD14Tagger.get_available_providers()

        if use_gpu and not providers_info["has_gpu"]:
            reply = QMessageBox.warning(
                self, "ไม่พบ GPU",
                "⚠️ ไม่พบการ์ดจอที่รองรับ DirectML ในระบบ\n"
                "คุณต้องการสลับไปประมวลผลด้วย CPU แทนหรือไม่?\n\n"
                "(คำเตือน: การใช้ CPU จะใช้เวลานานและช้ากว่า GPU มาก)",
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
        self.lbl_stage_title.setText("🔹 ขั้นตอนปัจจุบัน (Current Stage): กำลังเตรียมระบบ...")
        self.lbl_stage_status.setText("⏳ กำลังเตรียมระบบ...")
        self.lbl_current_detected.setText("🏷️ แท็กล่าสุด: รอผลแท็กภาพแรก...")

        # Start Stopwatch
        self.scan_start_time = time.time()
        self.lbl_elapsed.setText("⏱️ ใช้ไป: 00:00")
        self.lbl_eta.setText("⏳ เหลือ: คำนวณ...")
        self.timer_stopwatch.start(1000)

        if scan_mode == "cascade_3tier":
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
                pixiv_batch_only=self.chk_fast_pixiv_batch.isChecked(),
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
        self.lbl_stage_title.setText("🔹 ขั้นตอนปัจจุบัน (Current Stage): กำลังเตรียมค้นหา Danbooru...")
        self.lbl_stage_status.setText("🌐 กำลังเตรียมค้นหาโพสต์บน Danbooru...")
        self.lbl_current_detected.setText("🏷️ แท็กล่าสุด: รอผลจับคู่จาก Danbooru...")

        self.scan_start_time = time.time()
        self.lbl_elapsed.setText("⏱️ ใช้ไป: 00:00")
        self.lbl_eta.setText("⏳ เหลือ: คำนวณ...")
        self.timer_stopwatch.start(1000)

        self.log_text.append("🌐 เริ่มค้นหาชื่อตัวละครสำหรับภาพ Unknown Character ด้วย Danbooru API (ไม่แตะ Pixiv)...")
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
            self.btn_pause.setText("▶ ต่อ")
            self.lbl_speed.setText("⏸️ พักชั่วคราว")
        else:
            self.btn_pause.setText("⏸️ พัก")

    def stop_scan(self):
        if self.worker:
            self.log_text.append("🛑 กำลังสั่งหยุดการสแกน...")
            self.worker.stop()
            self.btn_stop.setEnabled(False)
            self.btn_pause.setEnabled(False)

    def _format_eta_text(self, eta_sec: float) -> str:
        if eta_sec <= 0:
            return "เวลาที่เหลือ (Stage): คำนวณ..."
        mins, secs = divmod(int(eta_sec), 60)
        hrs, mins = divmod(mins, 60)
        if hrs > 0:
            return f"เวลาที่เหลือ (Stage): ~{hrs} ชม. {mins} นาที"
        return f"เวลาที่เหลือ (Stage): ~{mins} น. {secs} วิ"

    @pyqtSlot(str, str, int, int, int, str, float, float)
    def on_stage_progress(self, stage_label, unit_label, stage_cur, stage_tot, overall_pct, detail_text, rate, eta_sec):
        self._has_stage_progress = True
        ov = max(0, min(100, int(overall_pct)))
        st_pct = int((stage_cur / stage_tot) * 100) if stage_tot > 0 else 0
        self.progress_bar.setValue(ov)
        self.stage_progress_bar.setValue(st_pct)
        self.lbl_stage_title.setText(f"🔹 {stage_label} ({st_pct}%)")

        if unit_label == "Illust IDs":
            self.lbl_processed_count.setText(f"Illust ID ที่ยิง API: {stage_cur:,} / {stage_tot:,} ({st_pct}%)")
            self.lbl_speed.setText(f"ความเร็ว: {rate:.1f} ID/s")
        elif unit_label == "ชื่อ/Wiki":
            self.lbl_processed_count.setText(f"ชื่อ/Wiki ที่ค้นหา: {stage_cur:,} / {stage_tot:,} ({st_pct}%)")
            self.lbl_speed.setText(f"ความเร็ว: {rate:.1f} รายการ/s")
        else:
            self.lbl_processed_count.setText(f"ไฟล์ที่ประมวลผล: {stage_cur:,} / {stage_tot:,} ({st_pct}%)")
            self.lbl_speed.setText(f"ความเร็ว: {rate:.1f} FPS")

        self.lbl_eta.setText(self._format_eta_text(eta_sec))

    @pyqtSlot(int, int, str, float, float)
    def on_scan_progress(self, current, total, filename, fps, eta_sec):
        if getattr(self, "_has_stage_progress", False):
            return
        pct = int((current / total) * 100) if total > 0 else 0
        self.progress_bar.setValue(pct)
        self.stage_progress_bar.setValue(pct)
        self.lbl_stage_title.setText(f"🔹 ขั้นตอนปัจจุบัน (Current Stage): ประมวลผล ({pct}%)")
        self.lbl_processed_count.setText(f"ไฟล์ที่ประมวลผล: {current:,} / {total:,} ({pct}%)")
        self.lbl_speed.setText(f"ความเร็ว: {fps:.1f} FPS")
        self.lbl_eta.setText(self._format_eta_text(eta_sec))

    @pyqtSlot(str, list, list, list, str)
    def on_item_tagged(self, path, chars, series, general, rating):
        fname = html.escape(os.path.basename(path))
        char_text = ", ".join([f"{html.escape(str(c[0]))} ({int(c[1]*100)}%)" for c in chars[:3]]) if chars else "Unknown Character"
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
        self.lbl_speed.setText("ความเร็ว: 0.0 FPS")

        mins, secs = divmod(int(elapsed), 60)
        hrs, mins = divmod(mins, 60)
        if hrs > 0:
            self.lbl_elapsed.setText(f"⏱️ ใช้ไป: {hrs:02d}:{mins:02d}:{secs:02d} (เสร็จ)")
        else:
            self.lbl_elapsed.setText(f"⏱️ ใช้ไป: {mins:02d}:{secs:02d} (เสร็จ)")

        if not was_stopped:
            self.progress_bar.setValue(100)
            self.stage_progress_bar.setValue(100)
            self.lbl_stage_title.setText("🔹 ขั้นตอนปัจจุบัน: เสร็จสมบูรณ์ ✨")
            self.lbl_stage_status.setText(f"✅ เสร็จสมบูรณ์ (บันทึก/อัปเดต {total_tagged:,} รายการ, ข้อผิดพลาด {errors})")
            self.lbl_eta.setText("⏳ เหลือ: สำเร็จ ✨")
        else:
            self.lbl_stage_title.setText("🔹 ขั้นตอนปัจจุบัน: หยุดโดยผู้ใช้")
            self.lbl_stage_status.setText(f"🛑 หยุดการสแกนแล้ว (ดำเนินการไปแล้ว {total_tagged:,} รายการ)")
            self.lbl_eta.setText("⏳ เหลือ: หยุดแล้ว")
        self.refresh_stats(force_refresh=True)
        self._disconnect_worker()

    def closeEvent(self, event):
        if self.backup_thread is not None and self.backup_thread.isRunning():
            QMessageBox.warning(
                self, "กำลังสำรองฐานข้อมูล",
                "กำลังสำรองฐานข้อมูลและล้างแท็กเดิมอยู่ กรุณารอให้เสร็จสิ้นก่อนปิดหน้าต่างเพื่อป้องกันฐานข้อมูลเสียหายครับ"
            )
            event.ignore()
            return
        if self.worker and getattr(self.worker, "running", False):
            reply = QMessageBox.question(
                self, "ยืนยันการปิดหน้าต่าง",
                "กำลังดำเนินการสแกน AI อยู่ในขณะนี้ คุณต้องการหยุดการสแกนและปิดหน้าต่างใช่หรือไม่?",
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
