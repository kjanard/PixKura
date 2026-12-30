import os
import time
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QProgressBar,
    QTabWidget, QWidget, QScrollArea, QFrame, QGridLayout, QLineEdit, QApplication
)
from PyQt6.QtCore import Qt, pyqtSignal, pyqtSlot, QThread, QRectF, QTimer
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QBrush

from pixkura.core.config import DB_FILE
from pixkura.core.i18n import tr
from pixkura.data.database import get_dashboard_analytics
from pixkura.core.utils import format_size
from pixkura.ui.widgets.common import MinimizableDialog, FlowLayout, LoadingOverlay
from pixkura.ui.dialogs.duplicate_finder import DuplicateFinderDialog
from pixkura.ui.dialogs.dataset_exporter import DatasetExporterDialog


_DETACHED_DASH_THREADS = set()


def _quote_query_token(tok: str) -> str:
    """Quotes a search query token if it contains whitespace or quotes so shlex.split preserves it intact."""
    t = str(tok or "").strip()
    if not t:
        return t
    if any(ch in t for ch in (" ", "\t", "'", '"')):
        return '"' + t.replace('"', '\\"') + '"'
    return t


class AnalyticsWorker(QThread):
    finished = pyqtSignal(dict)

    def __init__(self, db_file, force_refresh=False):
        super().__init__()
        self.db_file = db_file
        self.force_refresh = force_refresh
        self._conn = None
        self._cancelled = False

    def _set_conn(self, conn):
        self._conn = conn

    def cancel(self):
        self._cancelled = True
        conn = self._conn
        if conn is not None:
            try:
                conn.interrupt()
            except Exception:
                pass

    def run(self):
        data = get_dashboard_analytics(self.db_file, force_refresh=self.force_refresh, conn_callback=self._set_conn)
        if not self._cancelled:
            self.finished.emit(data)


class SafetyRatioBar(QWidget):
    """Crisp custom-painted 3-segment safety distribution bar (General / Sensitive / NSFW)."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(16)
        self._general = 1
        self._sensitive = 0
        self._nsfw = 0

    def set_counts(self, general: int, sensitive: int, nsfw: int):
        self._general = max(0, int(general))
        self._sensitive = max(0, int(sensitive))
        self._nsfw = max(0, int(nsfw))
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 6.0, 6.0)
        painter.setClipPath(clip)
        painter.fillRect(rect, QColor("#1e1e28"))

        total = self._general + self._sensitive + self._nsfw
        if total > 0:
            w = rect.width()
            x = rect.left()
            for count, color in (
                (self._general, "#059669"),
                (self._sensitive, "#d97706"),
                (self._nsfw, "#dc2626"),
            ):
                if count <= 0:
                    continue
                seg_w = (count / total) * w
                painter.fillRect(QRectF(x, rect.top(), seg_w + 0.5, rect.height()), QColor(color))
                x += seg_w

        painter.setClipping(False)
        painter.setPen(QColor("#2d2d3c"))
        painter.drawRoundedRect(rect, 6.0, 6.0)
        painter.end()


class ClickableKpiCard(QFrame):
    """Interactive KPI card that emits clicked() so users can jump straight to a filter or tab."""
    clicked = pyqtSignal()

    def __init__(self, title: str, val: str, sub: str, val_color: str = "#f9fafb", parent=None):
        super().__init__(parent)
        self.setProperty("class", "kpi-card")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        l = QVBoxLayout(self)
        l.setContentsMargins(12, 9, 12, 9)
        l.setSpacing(2)

        self.lbl_title = QLabel(title)
        self.lbl_title.setProperty("class", "kpi-title")
        l.addWidget(self.lbl_title)

        self.lbl_val = QLabel(val)
        self.lbl_val.setProperty("class", "kpi-value")
        self.lbl_val.setStyleSheet(f"color: {val_color}; font-size: 20px; font-weight: bold; background: transparent;")
        l.addWidget(self.lbl_val)

        self.lbl_sub = QLabel(sub)
        self.lbl_sub.setProperty("class", "kpi-sub")
        l.addWidget(self.lbl_sub)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class DashboardDialog(MinimizableDialog):
    """
    Visual Dashboard, Interactive Analytics & Multi-Tag Query Builder for PixKura (V.34).
    Displays clickable KPI cards, 3-color safety ratio, Top 150 Characters, Top 100 Series,
    Top 100 Artists, live-searchable 200-tag FlowLayout Cloud, Storage & Media Breakdown,
    and a Multi-Tag Query Builder basket.
    """
    query_selected = pyqtSignal(str)

    def __init__(self, parent=None, on_apply_query=None, db_file=DB_FILE):
        super().__init__(parent)
        self.on_apply_query = on_apply_query
        self.db_file = db_file or DB_FILE
        self.worker = None
        self._data = {}
        self._builder_tokens = []
        self._tag_cloud_mode = "ALL"  # 'ALL' | 'CUSTOM'

        self.setWindowTitle(tr("dash.title"))
        self.resize(1060, 790)
        self.setStyleSheet("""
            QDialog {
                background-color: #111218;
                color: #e5e7eb;
            }
            QFrame.kpi-card {
                background-color: #171923;
                border: 1px solid #292d3e;
                border-radius: 10px;
            }
            QFrame.kpi-card:hover {
                border-color: #3b82f6;
                background-color: #1c2030;
            }
            QLabel.kpi-title {
                color: #9ca3af;
                font-size: 11px;
                font-weight: 600;
                background: transparent;
            }
            QLabel.kpi-sub {
                color: #7c8598;
                font-size: 11px;
                background: transparent;
            }
            QTabWidget::pane {
                border: 1px solid #282c3d;
                background-color: #151720;
                border-radius: 8px;
            }
            QTabBar::tab {
                background-color: #181a25;
                color: #9ca3af;
                padding: 8px 16px;
                border: 1px solid #282c3d;
                border-bottom: none;
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
                margin-right: 4px;
                font-weight: 600;
            }
            QTabBar::tab:selected {
                background-color: #1e293b;
                color: #93c5fd;
                border-color: #3b82f6;
            }
            QTabBar::tab:hover:!selected {
                color: #ffffff;
                background-color: #202436;
            }
            QScrollArea {
                border: none;
                background: transparent;
            }
            QLineEdit.dash-search {
                background-color: #10121a;
                color: #f3f4f6;
                border: 1px solid #2d3246;
                border-radius: 6px;
                padding: 5px 10px;
                font-size: 12px;
            }
            QLineEdit.dash-search:focus {
                border-color: #3b82f6;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # --- Modern Gradient Header Banner ---
        header_card = QFrame()
        header_card.setStyleSheet("""
            QFrame {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #182038, stop:1 #131522);
                border: 1px solid #2b3554;
                border-radius: 10px;
            }
            QLabel { background: transparent; border: none; }
        """)
        h_layout = QHBoxLayout(header_card)
        h_layout.setContentsMargins(14, 10, 14, 10)
        h_layout.setSpacing(10)

        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        lbl_title = QLabel(tr("dash.banner_title"))
        lbl_title.setStyleSheet("font-size: 17px; font-weight: bold; color: #93c5fd;")
        lbl_sub = QLabel(tr("dash.banner_sub"))
        lbl_sub.setStyleSheet("font-size: 12px; color: #9ca3af;")
        title_box.addWidget(lbl_title)
        title_box.addWidget(lbl_sub)
        h_layout.addLayout(title_box, 1)

        self.btn_duplicates = QPushButton(tr("dash.btn_duplicates"))
        self.btn_duplicates.setToolTip(tr("dash.btn_duplicates_tip"))
        self.btn_duplicates.clicked.connect(self.open_duplicate_finder)
        h_layout.addWidget(self.btn_duplicates)

        self.btn_export_ds = QPushButton(tr("dash.btn_export"))
        self.btn_export_ds.setToolTip(tr("dash.btn_export_tip"))
        self.btn_export_ds.clicked.connect(self.open_dataset_exporter)
        h_layout.addWidget(self.btn_export_ds)

        self.btn_refresh = QPushButton(tr("dash.btn_refresh"))
        self.btn_refresh.setToolTip(tr("dash.btn_refresh_tip"))
        self.btn_refresh.clicked.connect(lambda: self.load_data(force_refresh=True))
        h_layout.addWidget(self.btn_refresh)
        layout.addWidget(header_card)

        # --- 5 Clickable KPI Cards ---
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)

        self.card_files = self.create_kpi_card(tr("dash.kpi_files"), "0", tr("dash.kpi_files_sub_init"), "#f9fafb", lambda: self.tabs.setCurrentIndex(1))
        self.card_storage = self.create_kpi_card(tr("dash.kpi_storage"), "0 B", tr("dash.kpi_storage_sub", favs=0, oc=0), "#38bdf8", lambda: self.tabs.setCurrentIndex(3))
        self.card_tagged = self.create_kpi_card(tr("dash.kpi_tagged"), "0", tr("dash.kpi_tagged_sub", pct=0.0), "#a78bfa", lambda: self.tabs.setCurrentIndex(3))
        self.card_sfw = self.create_kpi_card(tr("dash.kpi_sfw"), "0", tr("dash.kpi_sfw_sub_init"), "#34d399", lambda: self.handle_item_click("rating:sfw"))
        self.card_nsfw = self.create_kpi_card(tr("dash.kpi_nsfw"), "0", tr("dash.kpi_nsfw_sub_init"), "#f87171", lambda: self.handle_item_click("rating:nsfw"))

        for c in (self.card_files, self.card_storage, self.card_tagged, self.card_sfw, self.card_nsfw):
            kpi_row.addWidget(c['frame'], 1)
        layout.addLayout(kpi_row)

        # --- 3-Color Safety Distribution Bar ---
        safety_box = QVBoxLayout()
        safety_box.setSpacing(4)
        safety_header = QHBoxLayout()
        safety_title = QLabel(tr("dash.safety_title"))
        safety_title.setStyleSheet("font-size: 12px; font-weight: bold; color: #d1d5db;")
        self.lbl_safety_ratio = QLabel(tr("common.loading"))
        self.lbl_safety_ratio.setStyleSheet("font-size: 11px; color: #9ca3af;")
        safety_header.addWidget(safety_title)
        safety_header.addStretch()
        safety_header.addWidget(self.lbl_safety_ratio)
        safety_box.addLayout(safety_header)

        self.safety_bar = SafetyRatioBar()
        safety_box.addWidget(self.safety_bar)
        layout.addLayout(safety_box)

        # --- 4 Detailed Analytics Tabs ---
        self.tabs = QTabWidget()

        self.tab_chars = QWidget()
        self.setup_characters_tab()
        self.tabs.addTab(self.tab_chars, tr("dash.tab_chars"))

        self.tab_artists = QWidget()
        self.setup_artists_tab()
        self.tabs.addTab(self.tab_artists, tr("dash.tab_artists"))

        self.tab_tags = QWidget()
        self.setup_tag_cloud_tab()
        self.tabs.addTab(self.tab_tags, tr("dash.tab_cloud"))

        self.tab_storage = QWidget()
        self.setup_storage_tab()
        self.tabs.addTab(self.tab_storage, tr("dash.tab_storage"))

        layout.addWidget(self.tabs, 1)

        # --- Multi-Tag Query Builder Bar ---
        self.builder_card = QFrame()
        self.builder_card.setStyleSheet(
            "QFrame { background-color: #161824; border: 1px solid #2b334c; border-radius: 8px; }"
            "QLabel { background: transparent; border: none; }"
        )
        b_outer = QVBoxLayout(self.builder_card)
        b_outer.setContentsMargins(10, 7, 10, 7)
        b_outer.setSpacing(6)

        b_top = QHBoxLayout()
        b_top.setSpacing(8)
        self.btn_multi_mode = QPushButton(tr("dash.builder_multi"))
        self.btn_multi_mode.setCheckable(True)
        self.btn_multi_mode.setToolTip(tr("dash.builder_multi_tip"))
        self.btn_multi_mode.setStyleSheet(
            "QPushButton { background-color: #1f2232; border: 1px solid #374151; border-radius: 6px; padding: 4px 10px; font-size: 12px; font-weight: 600; color: #d1d5db; }"
            "QPushButton:hover { border-color: #3b82f6; color: #ffffff; }"
            "QPushButton:checked { background-color: #1e3a8a; border-color: #60a5fa; color: #eff6ff; }"
        )
        b_top.addWidget(self.btn_multi_mode)

        self.lbl_builder_hint = QLabel(tr("dash.builder_lbl"))
        self.lbl_builder_hint.setStyleSheet("font-size: 11px; color: #9ca3af;")
        b_top.addWidget(self.lbl_builder_hint, 1)

        self.btn_clear_builder = QPushButton(tr("dash.builder_clear"))
        self.btn_clear_builder.setStyleSheet("padding: 4px 10px; font-size: 12px;")
        self.btn_clear_builder.setVisible(False)
        self.btn_clear_builder.clicked.connect(self.clear_query_builder)
        b_top.addWidget(self.btn_clear_builder)

        self.btn_run_builder = QPushButton(tr("dash.builder_run", count=0))
        self.btn_run_builder.setStyleSheet(
            "QPushButton { background-color: #2563eb; border: 1px solid #60a5fa; border-radius: 6px; padding: 4px 12px; color: #ffffff; font-size: 12px; font-weight: bold; }"
            "QPushButton:hover { background-color: #3b82f6; }"
        )
        self.btn_run_builder.setVisible(False)
        self.btn_run_builder.clicked.connect(self.run_query_builder)
        b_top.addWidget(self.btn_run_builder)
        b_outer.addLayout(b_top)

        self.builder_chips_widget = QWidget()
        self.builder_chips_widget.setStyleSheet("background: transparent;")
        self.builder_chips_layout = FlowLayout(self.builder_chips_widget, margin=0, h_spacing=6, v_spacing=4)
        self.builder_chips_widget.setVisible(False)
        b_outer.addWidget(self.builder_chips_widget)
        layout.addWidget(self.builder_card)

        # --- Footer Quick Filters ---
        footer = QHBoxLayout()
        footer.setSpacing(8)
        btn_view_fav = QPushButton("⭐ Favorites")
        btn_view_fav.clicked.connect(lambda: self.handle_item_click("is:fav"))
        footer.addWidget(btn_view_fav)

        btn_view_oc = QPushButton("🎨 OC / Original")
        btn_view_oc.clicked.connect(lambda: self.handle_item_click("series:original"))
        footer.addWidget(btn_view_oc)

        btn_view_sfw = QPushButton("🟢 SFW Only")
        btn_view_sfw.clicked.connect(lambda: self.handle_item_click("rating:sfw"))
        footer.addWidget(btn_view_sfw)

        btn_view_nsfw = QPushButton("🔞 NSFW Only")
        btn_view_nsfw.clicked.connect(lambda: self.handle_item_click("rating:nsfw"))
        footer.addWidget(btn_view_nsfw)

        footer.addStretch()
        btn_close = QPushButton(tr("dash.btn_close"))
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        layout.addLayout(footer)

        # Animated loading overlay + live elapsed timer
        self.loading_overlay = LoadingOverlay(self)
        self._load_started_at = 0.0
        self._load_elapsed_timer = QTimer(self)
        self._load_elapsed_timer.setInterval(500)
        self._load_elapsed_timer.timeout.connect(self._update_loading_elapsed)

        # Disable autoDefault on all buttons so pressing Enter in dashboard search boxes never opens DuplicateFinderDialog
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

        # Trigger initial data load (uses instant RAM cache if already computed!)
        self.load_data(force_refresh=False)

    def create_kpi_card(self, title, val, sub, val_color="#f9fafb", on_click=None):
        card = ClickableKpiCard(title, val, sub, val_color=val_color)
        if on_click:
            card.clicked.connect(on_click)
        return {'frame': card, 'val': card.lbl_val, 'sub': card.lbl_sub}

    # --- Tab 1: Characters & Series ---
    def setup_characters_tab(self):
        outer = QVBoxLayout(self.tab_chars)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)

        self.search_chars_input = QLineEdit()
        self.search_chars_input.setProperty("class", "dash-search")
        self.search_chars_input.setPlaceholderText(tr("dash.search_chars_ph"))
        self.search_chars_input.textChanged.connect(self._render_chars_and_series)
        outer.addWidget(self.search_chars_input)

        cols = QHBoxLayout()
        cols.setSpacing(14)

        col_chars = QVBoxLayout()
        self.lbl_chars_hdr = QLabel(tr("dash.hdr_chars_init"))
        self.lbl_chars_hdr.setStyleSheet("font-size: 13px; font-weight: bold; color: #60a5fa;")
        col_chars.addWidget(self.lbl_chars_hdr)
        scroll_c = QScrollArea()
        scroll_c.setWidgetResizable(True)
        self.widget_chars = QWidget()
        self.widget_chars.setStyleSheet("background: transparent;")
        self.layout_chars = QVBoxLayout(self.widget_chars)
        self.layout_chars.setContentsMargins(0, 0, 4, 0)
        self.layout_chars.setSpacing(5)
        self.layout_chars.addStretch()
        scroll_c.setWidget(self.widget_chars)
        col_chars.addWidget(scroll_c)
        cols.addLayout(col_chars, 3)

        col_series = QVBoxLayout()
        self.lbl_series_hdr = QLabel(tr("dash.hdr_series_init"))
        self.lbl_series_hdr.setStyleSheet("font-size: 13px; font-weight: bold; color: #a78bfa;")
        col_series.addWidget(self.lbl_series_hdr)
        scroll_s = QScrollArea()
        scroll_s.setWidgetResizable(True)
        self.widget_series = QWidget()
        self.widget_series.setStyleSheet("background: transparent;")
        self.layout_series = QVBoxLayout(self.widget_series)
        self.layout_series.setContentsMargins(0, 0, 4, 0)
        self.layout_series.setSpacing(5)
        self.layout_series.addStretch()
        scroll_s.setWidget(self.widget_series)
        col_series.addWidget(scroll_s)
        cols.addLayout(col_series, 2)

        outer.addLayout(cols, 1)

    # --- Tab 2: Top Artists ---
    def setup_artists_tab(self):
        outer = QVBoxLayout(self.tab_artists)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)

        top = QHBoxLayout()
        self.search_artists_input = QLineEdit()
        self.search_artists_input.setProperty("class", "dash-search")
        self.search_artists_input.setPlaceholderText(tr("dash.search_artists_ph"))
        self.search_artists_input.textChanged.connect(self._render_artists)
        top.addWidget(self.search_artists_input, 1)
        self.lbl_artists_count = QLabel("")
        self.lbl_artists_count.setStyleSheet("font-size: 12px; color: #9ca3af;")
        top.addWidget(self.lbl_artists_count)
        outer.addLayout(top)

        scroll_a = QScrollArea()
        scroll_a.setWidgetResizable(True)
        self.widget_artists = QWidget()
        self.widget_artists.setStyleSheet("background: transparent;")
        self.layout_artists = QGridLayout(self.widget_artists)
        self.layout_artists.setContentsMargins(0, 0, 4, 0)
        self.layout_artists.setSpacing(8)
        scroll_a.setWidget(self.widget_artists)
        outer.addWidget(scroll_a, 1)

    # --- Tab 3: Interactive FlowLayout Tag Cloud ---
    def setup_tag_cloud_tab(self):
        outer = QVBoxLayout(self.tab_tags)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.search_tags_input = QLineEdit()
        self.search_tags_input.setProperty("class", "dash-search")
        self.search_tags_input.setPlaceholderText(tr("dash.search_tags_ph"))
        self.search_tags_input.textChanged.connect(self._render_tag_cloud)
        top.addWidget(self.search_tags_input, 1)

        self.btn_cloud_all = QPushButton(tr("dash.btn_cloud_all"))
        self.btn_cloud_all.setCheckable(True)
        self.btn_cloud_all.setChecked(True)
        self.btn_cloud_all.clicked.connect(lambda: self._set_tag_cloud_mode("ALL"))
        top.addWidget(self.btn_cloud_all)

        self.btn_cloud_custom = QPushButton(tr("dash.btn_cloud_custom"))
        self.btn_cloud_custom.setCheckable(True)
        self.btn_cloud_custom.clicked.connect(lambda: self._set_tag_cloud_mode("CUSTOM"))
        top.addWidget(self.btn_cloud_custom)
        outer.addLayout(top)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.widget_cloud = QWidget()
        self.widget_cloud.setStyleSheet("background: transparent;")
        self.layout_cloud = FlowLayout(self.widget_cloud, margin=4, h_spacing=7, v_spacing=7)
        scroll.setWidget(self.widget_cloud)
        outer.addWidget(scroll, 1)

    def _set_tag_cloud_mode(self, mode: str):
        self._tag_cloud_mode = mode
        self.btn_cloud_all.setChecked(mode == "ALL")
        self.btn_cloud_custom.setChecked(mode == "CUSTOM")
        self._render_tag_cloud()

    # --- Tab 4: Storage & Library Health ---
    def setup_storage_tab(self):
        outer = QHBoxLayout(self.tab_storage)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(16)

        # Left: Media Type Cards + File Extension Storage Breakdown
        left_col = QVBoxLayout()
        left_col.setSpacing(8)
        lbl_m = QLabel(tr("dash.storage_hdr"))
        lbl_m.setStyleSheet("font-size: 13px; font-weight: bold; color: #38bdf8;")
        left_col.addWidget(lbl_m)

        media_grid = QGridLayout()
        media_grid.setSpacing(8)
        self.mcard_images = self.create_kpi_card(tr("dash.mcard_images"), "0", "0 B", "#60a5fa", lambda: self.handle_item_click("type:image"))
        self.mcard_gifs = self.create_kpi_card(tr("dash.mcard_gifs"), "0", "0 B", "#34d399", lambda: self.handle_item_click("type:gif"))
        self.mcard_videos = self.create_kpi_card(tr("dash.mcard_videos"), "0", "0 B", "#f87171", lambda: self.handle_item_click("type:video"))
        self.mcard_ugoira = self.create_kpi_card(tr("dash.mcard_ugoira"), "0", "0 B", "#c084fc", lambda: self.handle_item_click("type:ugoira"))
        media_grid.addWidget(self.mcard_images['frame'], 0, 0)
        media_grid.addWidget(self.mcard_gifs['frame'], 0, 1)
        media_grid.addWidget(self.mcard_videos['frame'], 1, 0)
        media_grid.addWidget(self.mcard_ugoira['frame'], 1, 1)
        left_col.addLayout(media_grid)

        lbl_ext = QLabel(tr("dash.ext_hdr"))
        lbl_ext.setStyleSheet("font-size: 12px; font-weight: bold; color: #9ca3af; margin-top: 6px;")
        left_col.addWidget(lbl_ext)

        scroll_ext = QScrollArea()
        scroll_ext.setWidgetResizable(True)
        self.widget_ext = QWidget()
        self.widget_ext.setStyleSheet("background: transparent;")
        self.layout_ext = QVBoxLayout(self.widget_ext)
        self.layout_ext.setContentsMargins(0, 0, 4, 0)
        self.layout_ext.setSpacing(6)
        self.layout_ext.addStretch()
        scroll_ext.setWidget(self.widget_ext)
        left_col.addWidget(scroll_ext, 1)
        outer.addLayout(left_col, 1)

        # Right: 4-Level Safety Breakdown & Tag Coverage Health
        right_col = QVBoxLayout()
        right_col.setSpacing(8)
        lbl_r = QLabel(tr("dash.health_hdr"))
        lbl_r.setStyleSheet("font-size: 13px; font-weight: bold; color: #fbbf24;")
        right_col.addWidget(lbl_r)

        self.widget_ratings = QWidget()
        self.widget_ratings.setStyleSheet("background: transparent;")
        self.layout_ratings = QVBoxLayout(self.widget_ratings)
        self.layout_ratings.setContentsMargins(0, 0, 0, 0)
        self.layout_ratings.setSpacing(8)
        right_col.addWidget(self.widget_ratings)

        self.lbl_health_summary = QLabel(tr("common.loading"))
        self.lbl_health_summary.setWordWrap(True)
        self.lbl_health_summary.setStyleSheet(
            "background-color: #181b26; border: 1px solid #2b3248; border-radius: 8px; "
            "padding: 12px; color: #d1d5db; font-size: 12px; line-height: 1.5;"
        )
        right_col.addWidget(self.lbl_health_summary)
        right_col.addStretch()
        outer.addLayout(right_col, 1)

    def _update_loading_elapsed(self):
        if self.loading_overlay.isVisible():
            sec = int(max(0, time.monotonic() - self._load_started_at))
            self.loading_overlay.label.setText(tr("dash.loading_text", sec=sec))

    # --- Data Loading ---
    def load_data(self, force_refresh: bool = False):
        if self.worker is not None and self.worker.isRunning():
            return
        from pixkura.data.database import _DASHBOARD_ANALYTICS_CACHE
        if not force_refresh and self.db_file in _DASHBOARD_ANALYTICS_CACHE:
            self.on_data_loaded(dict(_DASHBOARD_ANALYTICS_CACHE[self.db_file]))
            return
        self.btn_refresh.setEnabled(False)
        self.btn_refresh.setText(tr("dash.btn_loading"))
        self._load_started_at = time.monotonic()
        self.loading_overlay.start(
            tr("dash.loading_text", sec=0),
            sub_text=tr("dash.loading_sub"),
        )
        self._load_elapsed_timer.start()
        self.worker = AnalyticsWorker(self.db_file, force_refresh=force_refresh)
        self.worker.finished.connect(self.on_data_loaded)
        self.worker.start()

    @pyqtSlot(dict)
    def on_data_loaded(self, data):
        self._load_elapsed_timer.stop()
        if hasattr(self, 'loading_overlay'):
            self.loading_overlay.stop()
        self._data = data or {}
        self.btn_refresh.setEnabled(True)
        self.btn_refresh.setText(tr("dash.btn_refresh"))

        tot_files = self._data.get("total_files", 0)
        tot_folders = self._data.get("total_folders", 0)
        tot_bytes = self._data.get("total_size_bytes", 0)
        tagged = self._data.get("tagged_files", 0)
        sfw = self._data.get("sfw_count", 0)
        nsfw = self._data.get("nsfw_count", 0)
        favs = self._data.get("favorite_count", 0)
        oc_cnt = self._data.get("original_count", 0)
        rb = self._data.get("rating_breakdown") or {}

        self.card_files['val'].setText(f"{tot_files:,}")
        self.card_files['sub'].setText(tr("dash.kpi_files_sub", count=tot_folders))

        self.card_storage['val'].setText(format_size(tot_bytes))
        self.card_storage['sub'].setText(tr("dash.kpi_storage_sub", favs=favs, oc=oc_cnt))

        coverage = min(100.0, (tagged / tot_files * 100.0)) if tot_files > 0 else 0.0
        self.card_tagged['val'].setText(f"{tagged:,}")
        self.card_tagged['sub'].setText(tr("dash.kpi_tagged_sub", pct=coverage))

        sfw_pct = (sfw / tagged * 100.0) if tagged > 0 else 0.0
        nsfw_pct = (nsfw / tagged * 100.0) if tagged > 0 else 0.0
        self.card_sfw['val'].setText(f"{sfw:,}")
        self.card_sfw['sub'].setText(tr("dash.kpi_sfw_sub", pct=sfw_pct))
        self.card_nsfw['val'].setText(f"{nsfw:,}")
        self.card_nsfw['sub'].setText(tr("dash.kpi_nsfw_sub", pct=nsfw_pct))

        # 3-Color Safety Bar (General / Sensitive / NSFW)
        gen_c = rb.get("general", 0)
        sens_c = rb.get("sensitive", 0)
        nsfw_r = rb.get("questionable", 0) + rb.get("explicit", 0)
        if (gen_c + sens_c + nsfw_r) == 0:
            gen_c, sens_c, nsfw_r = sfw, 0, nsfw
        tot_r = max(1, gen_c + sens_c + nsfw_r)
        self.safety_bar.set_counts(gen_c, sens_c, nsfw_r)
        self.lbl_safety_ratio.setText(
            tr("dash.safety_ratio", gen=gen_c, gp=gen_c/tot_r*100, sens=sens_c, sp=sens_c/tot_r*100, nsfw=nsfw_r, np=nsfw_r/tot_r*100)
        )

        self._render_chars_and_series()
        self._render_artists()
        self._render_tag_cloud()
        self._render_storage_and_health()

    def _make_rank_row(self, rank, label_text, query, count, max_cnt, accent_hex, bg_hex, text_hex, rank_prefix="#"):
        row_w = QWidget()
        row_l = QHBoxLayout(row_w)
        row_l.setContentsMargins(2, 1, 2, 1)
        row_l.setSpacing(8)

        lbl_r = QLabel(f"{rank_prefix}{rank}")
        lbl_r.setFixedWidth(36)
        lbl_r.setStyleSheet("color: #6b7280; font-size: 11px; font-weight: bold;")
        row_l.addWidget(lbl_r)

        btn = QPushButton(f"{label_text}  ({count:,})")
        btn.setAutoDefault(False)
        btn.setDefault(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(
            f"QPushButton {{ background-color: {bg_hex}; color: {text_hex}; border: 1px solid {accent_hex}; "
            f"border-radius: 6px; padding: 4px 8px; text-align: left; font-size: 12px; font-weight: 600; }}"
            f"QPushButton:hover {{ background-color: {accent_hex}; color: #ffffff; }}"
        )
        btn.clicked.connect(lambda _c=False, q=query: self.handle_item_click(q))
        row_l.addWidget(btn, 1)

        bar = QProgressBar()
        bar.setRange(0, max(1, max_cnt))
        bar.setValue(count)
        bar.setTextVisible(False)
        bar.setFixedSize(72, 7)
        bar.setStyleSheet(
            f"QProgressBar {{ background-color: #1e202c; border-radius: 3px; border: none; }}"
            f"QProgressBar::chunk {{ background-color: {accent_hex}; border-radius: 3px; }}"
        )
        row_l.addWidget(bar)
        return row_w

    def _render_chars_and_series(self):
        kw = self.search_chars_input.text().strip().lower() if hasattr(self, 'search_chars_input') else ""

        self.clear_layout(self.layout_chars)
        all_chars = self._data.get("top_characters", [])
        filtered_chars = [
            (r, n, c) for r, (n, c) in enumerate(all_chars, 1)
            if not kw or kw in n.lower() or kw in n.replace("_", " ").lower()
        ]
        self.lbl_chars_hdr.setText(tr("dash.hdr_chars", shown=len(filtered_chars), total=len(all_chars)))
        max_c = all_chars[0][1] if all_chars else 1
        for rank, c_name, cnt in filtered_chars[:100]:
            disp = c_name.replace("_", " ").title()
            self.layout_chars.addWidget(
                self._make_rank_row(rank, disp, f"char:{c_name}", cnt, max_c, "#3b82f6", "#1d2233", "#93c5fd")
            )
        if not filtered_chars:
            lbl = QLabel(tr("dash.empty_chars_kw") if kw else tr("dash.empty_chars"))
            lbl.setStyleSheet("color: #6b7280; padding: 10px;")
            self.layout_chars.addWidget(lbl)
        self.layout_chars.addStretch()

        self.clear_layout(self.layout_series)
        all_series = self._data.get("top_series", [])
        filtered_series = [
            (r, n, c) for r, (n, c) in enumerate(all_series, 1)
            if not kw or kw in n.lower() or kw in n.replace("_", " ").lower()
        ]
        self.lbl_series_hdr.setText(tr("dash.hdr_series", shown=len(filtered_series), total=len(all_series)))
        max_s = all_series[0][1] if all_series else 1
        for rank, s_name, cnt in filtered_series[:80]:
            disp = s_name.replace("_", " ").title()
            self.layout_series.addWidget(
                self._make_rank_row(rank, disp, f"series:{s_name}", cnt, max_s, "#8b5cf6", "#231d36", "#d8b4fe")
            )
        if not filtered_series:
            lbl = QLabel(tr("dash.empty_series_kw") if kw else tr("dash.empty_series"))
            lbl.setStyleSheet("color: #6b7280; padding: 10px;")
            self.layout_series.addWidget(lbl)
        self.layout_series.addStretch()

    def _render_artists(self):
        kw = self.search_artists_input.text().strip().lower() if hasattr(self, 'search_artists_input') else ""
        self.clear_layout(self.layout_artists)

        all_artists = self._data.get("top_artists", [])
        filtered = [
            (r, aid, name, cnt) for r, (aid, name, cnt) in enumerate(all_artists, 1)
            if not kw or kw in str(aid).lower() or kw in str(name).lower()
        ]
        self.lbl_artists_count.setText(tr("dash.artists_count", shown=len(filtered), total=len(all_artists)))
        max_a = all_artists[0][2] if all_artists else 1

        for idx, (rank, aid, name, cnt) in enumerate(filtered):
            label = f"{name} ({aid})" if str(name) != str(aid) else str(aid)
            artist_q = f"artist:{_quote_query_token(aid)}" if (" " in str(aid) or "'" in str(aid)) else f"artist:{aid}"
            row_w = self._make_rank_row(rank, label, artist_q, cnt, max_a, "#06b6d4", "#17252e", "#a5f3fc")
            self.layout_artists.addWidget(row_w, idx // 2, idx % 2)

        if not filtered:
            lbl = QLabel(tr("dash.empty_artists_kw") if kw else tr("dash.empty_artists"))
            lbl.setStyleSheet("color: #6b7280; padding: 14px;")
            self.layout_artists.addWidget(lbl, 0, 0)

    def _render_tag_cloud(self):
        kw = self.search_tags_input.text().strip().lower() if hasattr(self, 'search_tags_input') else ""
        self.layout_cloud.clear_widgets()

        source = self._data.get("custom_tags", []) if self._tag_cloud_mode == "CUSTOM" else self._data.get("top_tags", [])
        filtered = [
            (idx, t, c) for idx, (t, c) in enumerate(source)
            if not kw or kw in t.lower() or kw in t.replace("_", " ").lower()
        ]

        for idx, t_name, cnt in filtered:
            btn = QPushButton(f"{t_name.replace('_', ' ')} ({cnt:,})", self.widget_cloud)
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if self._tag_cloud_mode == "CUSTOM":
                css = (
                    "QPushButton { background-color: #451a03; color: #fde68a; border: 1px solid #f59e0b; "
                    "border-radius: 12px; padding: 4px 10px; font-size: 12px; font-weight: 600; }"
                    "QPushButton:hover { background-color: #d97706; color: #ffffff; }"
                )
            elif idx < 12:
                css = (
                    "QPushButton { background-color: #3f1522; color: #fda4af; border: 1px solid #f43f5e; "
                    "border-radius: 13px; padding: 5px 12px; font-size: 13px; font-weight: bold; }"
                    "QPushButton:hover { background-color: #e11d48; color: #ffffff; }"
                )
            elif idx < 50:
                css = (
                    "QPushButton { background-color: #172554; color: #93c5fd; border: 1px solid #3b82f6; "
                    "border-radius: 12px; padding: 4px 10px; font-size: 12px; font-weight: 600; }"
                    "QPushButton:hover { background-color: #2563eb; color: #ffffff; }"
                )
            else:
                css = (
                    "QPushButton { background-color: #1f2230; color: #d1d5db; border: 1px solid #374151; "
                    "border-radius: 11px; padding: 3px 9px; font-size: 11px; font-weight: 500; }"
                    "QPushButton:hover { background-color: #374151; border-color: #60a5fa; color: #ffffff; }"
                )
            btn.setStyleSheet(css)
            btn.adjustSize()
            btn.clicked.connect(lambda _c=False, t=t_name: self.handle_item_click(f"tag:{t}"))
            self.layout_cloud.addWidget(btn)

        if not filtered:
            lbl = QLabel(tr("dash.empty_tags_kw") if kw else tr("dash.empty_tags"), self.widget_cloud)
            lbl.setStyleSheet("color: #6b7280; padding: 12px;")
            self.layout_cloud.addWidget(lbl)

        self.layout_cloud.activate()
        self.widget_cloud.updateGeometry()

    def _render_storage_and_health(self):
        mb = self._data.get("media_breakdown") or {}
        for key, card in (
            ("images", self.mcard_images),
            ("gifs", self.mcard_gifs),
            ("videos", self.mcard_videos),
            ("ugoira", self.mcard_ugoira),
        ):
            cnt, bsz = mb.get(key, (0, 0))
            card['val'].setText(f"{cnt:,}")
            card['sub'].setText(format_size(bsz))

        # File extensions storage breakdown
        self.clear_layout(self.layout_ext)
        exts = self._data.get("ext_breakdown", [])
        tot_b = max(1, self._data.get("total_size_bytes", 1))
        for ext, cnt, bsz in exts:
            pct = (bsz / tot_b) * 100.0
            row = QWidget()
            rl = QHBoxLayout(row)
            rl.setContentsMargins(2, 2, 2, 2)
            rl.setSpacing(8)
            lbl_e = QLabel(f"<b>{ext.upper()}</b>")
            lbl_e.setFixedWidth(56)
            lbl_e.setStyleSheet("color: #93c5fd; font-size: 12px;")
            rl.addWidget(lbl_e)

            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setValue(int(pct * 10))
            bar.setTextVisible(False)
            bar.setFixedHeight(10)
            bar.setStyleSheet(
                "QProgressBar { background-color: #1e202c; border-radius: 5px; border: none; }"
                "QProgressBar::chunk { background-color: #38bdf8; border-radius: 5px; }"
            )
            rl.addWidget(bar, 1)

            lbl_stat = QLabel(tr("dash.ext_stat", count=cnt, size=format_size(bsz), pct=pct))
            lbl_stat.setFixedWidth(185)
            lbl_stat.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            lbl_stat.setStyleSheet("color: #d1d5db; font-size: 11px;")
            rl.addWidget(lbl_stat)
            self.layout_ext.addWidget(row)
        self.layout_ext.addStretch()

        # 4-Level Safety Breakdown
        self.clear_layout(self.layout_ratings)
        rb = self._data.get("rating_breakdown") or {}
        tot_r = max(1, sum(rb.values()))
        levels = [
            (tr("dash.lvl_general"), "rating:sfw", rb.get("general", 0), "#10b981", "#064e3b", "#d1fae5"),
            (tr("dash.lvl_sensitive"), "rating:sensitive", rb.get("sensitive", 0), "#f59e0b", "#451a03", "#fef3c7"),
            (tr("dash.lvl_questionable"), "rating:questionable", rb.get("questionable", 0), "#f97316", "#431407", "#ffedd5"),
            (tr("dash.lvl_explicit"), "rating:explicit", rb.get("explicit", 0), "#ef4444", "#450a0a", "#fee2e2"),
        ]
        for label, q, cnt, accent, bg, txt in levels:
            pct = (cnt / tot_r) * 100.0
            self.layout_ratings.addWidget(
                self._make_rank_row(f"{pct:.0f}%", label, q, cnt, tot_r, accent, bg, txt, rank_prefix="")
            )

        tot_files = self._data.get("total_files", 0)
        tagged = self._data.get("tagged_files", 0)
        untagged = max(0, tot_files - tagged)
        oc_cnt = self._data.get("original_count", 0)
        favs = self._data.get("favorite_count", 0)
        tot_b = self._data.get("total_size_bytes", 0)
        avg_sz = (tot_b // tot_files) if tot_files > 0 else 0

        self.lbl_health_summary.setText(
            tr("dash.health_summary", tagged=tagged, total=tot_files, untagged=untagged, oc=oc_cnt, favs=favs, avg=format_size(avg_sz), size=format_size(tot_b))
        )

    # --- Multi-Tag Query Builder ---
    def handle_item_click(self, query: str):
        mods = QApplication.keyboardModifiers()
        is_multi = self.btn_multi_mode.isChecked() or bool(mods & Qt.KeyboardModifier.ControlModifier)
        if is_multi:
            self.add_builder_token(query)
        else:
            self.apply_query_and_close(query)

    def add_builder_token(self, token: str):
        tok = (token or "").strip()
        if not tok or tok in self._builder_tokens:
            return
        self._builder_tokens.append(tok)
        self._refresh_builder_ui()

    def remove_builder_token(self, token: str):
        if token in self._builder_tokens:
            self._builder_tokens.remove(token)
            self._refresh_builder_ui()

    def clear_query_builder(self):
        self._builder_tokens.clear()
        self._refresh_builder_ui()

    def _refresh_builder_ui(self):
        self.builder_chips_layout.clear_widgets()
        has_tokens = len(self._builder_tokens) > 0
        self.btn_clear_builder.setVisible(has_tokens)
        self.btn_run_builder.setVisible(has_tokens)
        self.btn_run_builder.setText(tr("dash.builder_run", count=len(self._builder_tokens)))
        self.builder_chips_widget.setVisible(has_tokens)

        for tok in self._builder_tokens:
            btn = QPushButton(f"{tok}  ×", self.builder_chips_widget)
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                "QPushButton { background-color: #1e293b; border: 1px solid #3b82f6; border-radius: 11px; "
                "padding: 2px 9px; color: #dbeafe; font-size: 11px; font-weight: 600; }"
                "QPushButton:hover { background-color: #7f1d1d; border-color: #f87171; color: #ffffff; }"
            )
            btn.adjustSize()
            btn.clicked.connect(lambda _c=False, t=tok: self.remove_builder_token(t))
            self.builder_chips_layout.addWidget(btn)

        if has_tokens:
            self.builder_chips_layout.activate()
            self.builder_chips_widget.updateGeometry()

    def run_query_builder(self):
        if not self._builder_tokens:
            return
        combined = " ".join(_quote_query_token(tok) for tok in self._builder_tokens)
        self.apply_query_and_close(combined)

    def open_duplicate_finder(self):
        root = getattr(self.parent(), 'current_folder', None) if self.parent() else None
        dlg = DuplicateFinderDialog(self, root_path=root, db_file=self.db_file)
        dlg.exec()
        deleted = getattr(dlg, 'deleted_paths', None)
        if deleted:
            parent_app = self.parent()
            if parent_app is not None and hasattr(parent_app, 'files_model'):
                parent_app.files_model.remove_ids(deleted)
                parent_app.detail_model.remove_ids(deleted)
                for p in deleted:
                    parent_app.file_item_map.pop(p, None)
                    parent_app.detail_item_map.pop(p, None)
                    parent_app.file_icon_lru.pop(p, None)
                    parent_app.detail_icon_lru.pop(p, None)
                if hasattr(parent_app, 'sync_after_download'):
                    parent_app.sync_after_download(getattr(dlg, 'affected_artists', None), root)
            self.load_data(force_refresh=True)

    def open_dataset_exporter(self):
        dlg = DatasetExporterDialog(self, db_file=self.db_file)
        dlg.exec()

    def clear_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.setParent(None)
                widget.deleteLater()

    def _cleanup(self):
        if hasattr(self, '_load_elapsed_timer'):
            self._load_elapsed_timer.stop()
        if hasattr(self, 'loading_overlay'):
            self.loading_overlay.stop()
        w = getattr(self, 'worker', None)
        if w is not None:
            try:
                w.finished.disconnect(self.on_data_loaded)
            except Exception:
                pass
            if w.isRunning():
                w.cancel()
                if not w.wait(500):
                    try:
                        w.setParent(None)
                    except Exception:
                        pass
                    _DETACHED_DASH_THREADS.add(w)
                    w.finished.connect(lambda t=w: (_DETACHED_DASH_THREADS.discard(t), t.deleteLater()))
            self.worker = None

    def apply_query_and_close(self, query):
        self.query_selected.emit(query)
        if self.on_apply_query:
            self.on_apply_query(query)
        self.accept()

    def accept(self):
        self._cleanup()
        super().accept()

    def reject(self):
        self._cleanup()
        super().reject()

    def closeEvent(self, event):
        self._cleanup()
        super().closeEvent(event)
