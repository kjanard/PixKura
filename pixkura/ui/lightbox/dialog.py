"""Full-screen media lightbox viewer dialog assembling all lightbox mixins."""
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
from pixkura.ui.lightbox.filmstrip_mixin import LightboxFilmstripMixin
from pixkura.ui.lightbox.playback_mixin import LightboxPlaybackMixin
from pixkura.ui.lightbox.sidebar_mixin import LightboxSidebarMixin


class LightboxViewerDialog(
    LightboxPlaybackMixin,
    LightboxSidebarMixin,
    LightboxFilmstripMixin,
    MinimizableDialog,
):
    SPEEDS = [0.5, 1.0, 1.5, 2.0]
    tag_search_requested = pyqtSignal(str)

    def __init__(self, file_paths, current_index=0, parent=None, db_file=DB_FILE):
        super().__init__(parent)
        self.file_paths = file_paths or []
        self.current_idx = max(0, min(current_index, len(self.file_paths) - 1)) if self.file_paths else 0
        self.db_file = db_file or DB_FILE

        # Playback, preload, slideshow & filmstrip state
        self.current_media_type = 'IMAGE'  # 'IMAGE', 'ANIMATION', 'VIDEO'
        self.current_movie = None
        self.ugoira_frames = []
        self.ugoira_idx = 0
        self.ugoira_timer = None
        self.cv2_cap = None
        self.cv2_timer = None
        self.cv2_fps = 30.0
        self.cv2_total_frames = 0
        self.cv2_curr_frame = 0
        self.is_looping = True
        self.speed_idx = 1  # 1.0x default
        self.current_video_res = ""
        self.current_tags = []

        self._preload_gen = 0
        self._preload_cache = OrderedDict()  # path -> QImage (LRU max 5)
        self._preload_inflight = set()
        self._filmstrip_thumb_cache = OrderedDict()  # path -> QPixmap (LRU max 80)

        self.slideshow_interval_ms = 4000
        self.slideshow_timer = QTimer(self)
        self.slideshow_timer.timeout.connect(self._on_slideshow_tick)

        # Setup Qt Multimedia
        self.media_player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.media_player.setAudioOutput(self.audio_output)
        self.audio_output.setVolume(0.8)  # 80% default volume

        self.setWindowTitle("🖼️ PixKura Lightbox Viewer")
        self.resize(1240, 840)
        self.setStyleSheet("""
            QDialog {
                background-color: #0d0d11;
                color: #e5e7eb;
            }
            QFrame.sidebar {
                background-color: #14141c;
                border-left: 1px solid #272733;
            }
            QPushButton.nav-btn {
                background-color: rgba(18, 18, 26, 0.72);
                color: #ffffff;
                border: 1px solid rgba(255, 255, 255, 0.16);
                border-radius: 22px;
                font-size: 20px;
                font-weight: bold;
            }
            QPushButton.nav-btn:hover {
                background-color: rgba(37, 99, 235, 0.92);
                border-color: #60a5fa;
            }
            QPushButton.action-btn {
                background-color: #20202c;
                color: #f3f4f6;
                border: 1px solid #2d2d3a;
                border-radius: 6px;
                padding: 5px 10px;
                font-weight: 600;
                font-size: 12px;
            }
            QPushButton.action-btn:hover {
                background-color: #2563eb;
                border-color: #3b82f6;
                color: #ffffff;
            }
            QPushButton.action-btn:checked {
                background-color: #1e3a8a;
                border-color: #60a5fa;
                color: #ffffff;
            }
            QPushButton.action-btn:disabled {
                background-color: #16161e;
                color: #4b5563;
                border-color: #22222c;
            }
            QPushButton.mode-pill {
                background-color: #1b1b26;
                color: #9ca3af;
                border: 1px solid #2d2d3c;
                border-radius: 6px;
                padding: 4px 10px;
                font-weight: 600;
                font-size: 12px;
            }
            QPushButton.mode-pill:hover {
                background-color: #262638;
                color: #ffffff;
                border-color: #3b82f6;
            }
            QPushButton.mode-pill:checked {
                background-color: #2563eb;
                color: #ffffff;
                border-color: #60a5fa;
            }
            QLabel.section-hdr {
                color: #9ca3af;
                font-size: 11px;
                font-weight: bold;
                text-transform: uppercase;
                margin-top: 8px;
                margin-bottom: 2px;
            }
            QScrollArea {
                border: none;
                background: transparent;
            }
            QComboBox.view-mode-combo {
                background-color: #1f1f2b;
                color: #f3f4f6;
                border: 1px solid #323244;
                border-radius: 6px;
                padding: 4px 10px;
                font-weight: 600;
                font-size: 12px;
                min-width: 118px;
            }
            QComboBox.view-mode-combo:hover {
                border-color: #3b82f6;
                background-color: #272738;
            }
            QComboBox.view-mode-combo::drop-down {
                border: none;
                width: 18px;
            }
            QComboBox.view-mode-combo::down-arrow {
                image: none;
                border-left: 4px solid transparent;
                border-right: 4px solid transparent;
                border-top: 5px solid #9ca3af;
                margin-right: 6px;
            }
            QComboBox.view-mode-combo QAbstractItemView {
                background-color: #181822;
                color: #f3f4f6;
                selection-background-color: #3b82f6;
                selection-color: #ffffff;
                border: 1px solid #323244;
                border-radius: 6px;
                padding: 4px;
                outline: none;
            }
        """)

        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Left / Center Area: Top Bar + Full-Bleed Viewer + Floating Nav + Zoom/Media Bar + Filmstrip
        img_container = QWidget()
        img_layout = QVBoxLayout(img_container)
        img_layout.setContentsMargins(0, 0, 0, 0)
        img_layout.setSpacing(0)

        # --- Sleek Top Bar ---
        top_bar = QWidget()
        top_bar.setStyleSheet("background-color: #121218; border-bottom: 1px solid #22222e;")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(10, 6, 10, 6)
        top_layout.setSpacing(6)

        self.lbl_counter = QLabel("0 / 0")
        self.lbl_counter.setStyleSheet(
            "font-size: 12px; font-weight: bold; color: #93c5fd; background-color: #1b2236; "
            "border: 1px solid #2c3a5e; border-radius: 6px; padding: 3px 8px;"
        )
        top_layout.addWidget(self.lbl_counter)

        self.lbl_filename = QLabel("")
        self.lbl_filename.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_filename.setStyleSheet("font-size: 13px; font-weight: 600; color: #f3f4f6; padding-left: 4px;")
        top_layout.addWidget(self.lbl_filename, 1)

        self.lbl_resolution = QLabel("")
        self.lbl_resolution.setStyleSheet("font-size: 11px; color: #9ca3af; padding: 0px 6px;")
        top_layout.addWidget(self.lbl_resolution)

        self.btn_favorite = QPushButton(tr("lb.btn_fav_off"))
        self.btn_favorite.setProperty("class", "action-btn")
        self.btn_favorite.setToolTip(tr("lb.btn_fav_tip"))
        self.btn_favorite.clicked.connect(self.toggle_current_favorite)
        top_layout.addWidget(self.btn_favorite)

        self.btn_open_pixiv = QPushButton(tr("lb.btn_pixiv"))
        self.btn_open_pixiv.setProperty("class", "action-btn")
        self.btn_open_pixiv.setToolTip(tr("lb.btn_pixiv_tip"))
        self.btn_open_pixiv.clicked.connect(self.open_on_pixiv)
        top_layout.addWidget(self.btn_open_pixiv)

        self.btn_copy_image = QPushButton(tr("lb.btn_copy"))
        self.btn_copy_image.setProperty("class", "action-btn")
        self.btn_copy_image.setToolTip(tr("lb.btn_copy_tip"))
        self.btn_copy_image.clicked.connect(self.copy_image_to_clipboard)
        top_layout.addWidget(self.btn_copy_image)

        self.btn_rotate = QPushButton(tr("lb.btn_rotate"))
        self.btn_rotate.setProperty("class", "action-btn")
        self.btn_rotate.setToolTip(tr("lb.btn_rotate_tip"))
        self.btn_rotate.clicked.connect(self.rotate_image_cw)
        top_layout.addWidget(self.btn_rotate)

        self.btn_slideshow = QPushButton(tr("lb.btn_slide_off"))
        self.btn_slideshow.setProperty("class", "action-btn")
        self.btn_slideshow.setCheckable(True)
        self.btn_slideshow.setToolTip(tr("lb.btn_slide_tip"))
        self.btn_slideshow.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_slideshow.customContextMenuRequested.connect(self._show_slideshow_menu)
        self.btn_slideshow.toggled.connect(self.toggle_slideshow)
        top_layout.addWidget(self.btn_slideshow)

        self.btn_fullscreen = QPushButton("⛶")
        self.btn_fullscreen.setProperty("class", "action-btn")
        self.btn_fullscreen.setToolTip(tr("lb.btn_full_tip"))
        self.btn_fullscreen.clicked.connect(self.toggle_fullscreen)
        top_layout.addWidget(self.btn_fullscreen)

        self.btn_toggle_filmstrip = QPushButton("🎞️")
        self.btn_toggle_filmstrip.setProperty("class", "action-btn")
        self.btn_toggle_filmstrip.setCheckable(True)
        self.btn_toggle_filmstrip.setChecked(len(self.file_paths) > 1)
        self.btn_toggle_filmstrip.setToolTip(tr("lb.btn_film_tip"))
        self.btn_toggle_filmstrip.toggled.connect(self.toggle_filmstrip)
        top_layout.addWidget(self.btn_toggle_filmstrip)

        self.btn_toggle_sidebar = QPushButton(tr("lb.btn_tags"))
        self.btn_toggle_sidebar.setProperty("class", "action-btn")
        self.btn_toggle_sidebar.setToolTip(tr("lb.btn_tags_tip"))
        self.btn_toggle_sidebar.clicked.connect(self.toggle_sidebar)
        top_layout.addWidget(self.btn_toggle_sidebar)

        btn_close = QPushButton("✕")
        btn_close.setFixedSize(28, 28)
        btn_close.setStyleSheet(
            "QPushButton { background-color: #272733; color: white; border-radius: 14px; font-weight: bold; padding: 0px; }"
            "QPushButton:hover { background-color: #dc2626; }"
        )
        btn_close.clicked.connect(self.accept)
        top_layout.addWidget(btn_close)

        img_layout.addWidget(top_bar)

        # --- Full-Bleed Viewer Area with Floating Prev/Next Overlays ---
        viewer_area = QWidget()
        viewer_layout = QVBoxLayout(viewer_area)
        viewer_layout.setContentsMargins(0, 0, 0, 0)
        viewer_layout.setSpacing(0)

        self.display_stack = QStackedWidget()

        self.img_view = ZoomableImageLabel(self)
        self.img_view.on_zoom_changed = self.on_zoom_changed
        self.saved_bg_mode = self.load_saved_bg_mode()
        self.img_view.set_bg_mode(self.saved_bg_mode)
        self.display_stack.addWidget(self.img_view)  # Page 0

        self.video_widget = VideoDisplayWidget(self)
        self.media_player.setVideoOutput(self.video_widget)
        self.display_stack.addWidget(self.video_widget)  # Page 1

        viewer_layout.addWidget(self.display_stack, 1)

        # Floating Prev / Next buttons overlaid on display_stack (zero wasted side margin!)
        self.btn_prev = QPushButton("⟨", self.display_stack)
        self.btn_prev.setProperty("class", "nav-btn")
        self.btn_prev.setFixedSize(44, 44)
        self.btn_prev.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_prev.setToolTip(tr("lb.btn_prev_tip"))
        self.btn_prev.clicked.connect(self.show_prev_image)
        self.btn_prev.raise_()

        self.btn_next = QPushButton("⟩", self.display_stack)
        self.btn_next.setProperty("class", "nav-btn")
        self.btn_next.setFixedSize(44, 44)
        self.btn_next.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_next.setToolTip(tr("lb.btn_next_tip"))
        self.btn_next.clicked.connect(self.show_next_image)
        self.btn_next.raise_()

        # Media Control Bar (Play/Pause, Timeline, Frame/Time, Loop, Speed, Volume)
        self.setup_media_bar(viewer_layout)

        # --- Dedicated Bottom Zoom & View-Mode Control Strip ---
        self.setup_zoom_bar(viewer_layout)

        # --- Collapsible Bottom Filmstrip ---
        self.setup_filmstrip(viewer_layout)

        img_layout.addWidget(viewer_area, 1)
        main_layout.addWidget(img_container, 1)

        # Right Area: AI Tags & Metadata Sidebar
        self.sidebar_frame = QFrame()
        self.sidebar_frame.setProperty("class", "sidebar")
        self.sidebar_frame.setFixedWidth(330)
        self.setup_sidebar()
        main_layout.addWidget(self.sidebar_frame)

        # Sync saved BG mode into combo_bg
        bg_idx = self.combo_bg.findData(self.saved_bg_mode)
        if bg_idx >= 0:
            self.combo_bg.blockSignals(True)
            self.combo_bg.setCurrentIndex(bg_idx)
            self.combo_bg.blockSignals(False)

        # Connect QMediaPlayer signals
        self.media_player.positionChanged.connect(self.on_player_position_changed)
        self.media_player.durationChanged.connect(self.on_player_duration_changed)
        self.media_player.playbackStateChanged.connect(self.on_player_playback_state_changed)
        self.media_player.mediaStatusChanged.connect(self.on_player_media_status_changed)
        self.media_player.errorOccurred.connect(self.on_player_error)

        # Focus-Safe Keyboard Navigation & Media Shortcuts (never hijack typing inside QLineEdit!)
        self._bind_shortcut("Left", self.show_prev_image)
        self._bind_shortcut("A", self.show_prev_image)
        self._bind_shortcut("Right", self.show_next_image)
        self._bind_shortcut("D", self.show_next_image)
        self._bind_shortcut("Escape", self._on_escape_pressed, allow_in_input=True)
        self._bind_shortcut("Space", self.on_space_pressed)
        self._bind_shortcut("F", self.toggle_fullscreen)
        self._bind_shortcut("S", self.toggle_current_favorite)
        self._bind_shortcut("L", self.toggle_loop)
        self._bind_shortcut("M", self.toggle_mute)
        self._bind_shortcut("K", self.toggle_play_pause)
        self._bind_shortcut("T", lambda: self.btn_toggle_filmstrip.setChecked(not self.btn_toggle_filmstrip.isChecked()))
        self._bind_shortcut("I", self.toggle_sidebar)
        self._bind_shortcut("Up", self.volume_up)
        self._bind_shortcut("Down", self.volume_down)
        self._bind_shortcut("+", lambda: self.zoom_step(1.25))
        self._bind_shortcut("=", lambda: self.zoom_step(1.25))
        self._bind_shortcut("-", lambda: self.zoom_step(0.8))
        self._bind_shortcut("0", lambda: self.set_scale_mode("FIT"))
        self._bind_shortcut("R", lambda: self.set_scale_mode("FIT"))
        self._bind_shortcut("1", lambda: self.set_scale_mode("FIT"))
        self._bind_shortcut("2", lambda: self.set_scale_mode("FILL"))
        self._bind_shortcut("3", lambda: self.set_scale_mode("ACTUAL"))
        self._bind_shortcut("Ctrl+R", self.rotate_image_cw, allow_in_input=True)
        self._bind_shortcut("Ctrl+Shift+R", self.rotate_image_ccw, allow_in_input=True)
        self._bind_shortcut("Ctrl+C", self.copy_image_to_clipboard, allow_in_input=False)
        self._bind_shortcut("Ctrl+E", self.open_explorer, allow_in_input=True)
        self._bind_shortcut("E", self.open_explorer)
        self._bind_shortcut("B", self.cycle_background_mode)
        self._bind_shortcut("Ctrl+B", self.cycle_background_mode, allow_in_input=True)

        # Disable autoDefault on all dialog buttons so pressing Enter in input_custom_tag never toggles Favorite
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

        # Load initial media
        self.update_current_display()
        QTimer.singleShot(0, self._reposition_floating_nav)

    def _bind_shortcut(self, key_seq: str, callback, allow_in_input: bool = False):
        sc = QShortcut(QKeySequence(key_seq), self)
        if allow_in_input:
            sc.activated.connect(callback)
        else:
            def _guarded():
                fw = QApplication.focusWidget()
                if isinstance(fw, QLineEdit):
                    return
                callback()
            sc.activated.connect(_guarded)
        return sc

    def _on_escape_pressed(self):
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit):
            fw.clearFocus()
            self.setFocus()
            return
        if self.isFullScreen():
            self.showNormal()
            return
        self.accept()

    def _reposition_floating_nav(self):
        if not hasattr(self, 'display_stack') or not hasattr(self, 'btn_prev'):
            return
        w = self.display_stack.width()
        h = self.display_stack.height()
        cy = max(12, (h - self.btn_prev.height()) // 2)
        self.btn_prev.move(12, cy)
        self.btn_next.move(max(12, w - self.btn_next.width() - 12), cy)
        total = len(self.file_paths)
        self.btn_prev.setVisible(total > 1 and self.current_idx > 0)
        self.btn_next.setVisible(total > 1 and self.current_idx < total - 1)
        self.btn_prev.raise_()
        self.btn_next.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reposition_floating_nav()

    def update_current_display(self):
        """Loads and plays the current media file (Image, GIF/WebP animation, Ugoira, or Video)."""
        self.stop_all_playback()

        if not self.file_paths or self.current_idx >= len(self.file_paths):
            self.lbl_counter.setText("0 / 0")
            self.lbl_filename.setText(tr("lb.no_file"))
            self.lbl_resolution.setText("")
            self.img_view.setText(tr("lb.no_image"))
            self.media_bar.setVisible(False)
            return

        path = self.file_paths[self.current_idx]
        filename = os.path.basename(path)
        ext = os.path.splitext(path)[1].lower()

        self.lbl_counter.setText(f"{self.current_idx + 1} / {len(self.file_paths)}")
        if hasattr(self, 'btn_open_pixiv'):
            illust_id = extract_pixiv_illust_id(path)
            self.btn_open_pixiv.setEnabled(bool(illust_id))
            self.btn_open_pixiv.setToolTip(
                tr("lb.btn_pixiv_id_tip", id=illust_id) if illust_id else tr("lb.btn_pixiv_none_tip")
            )

        self.slider_timeline.blockSignals(True)
        self.slider_timeline.setRange(0, 100)
        self.slider_timeline.setValue(0)
        self.slider_timeline.blockSignals(False)
        self.btn_play_pause.setText("⏸")
        self.lbl_time.setText("00:00 / 00:00")
        self.btn_speed.setText(f"{self.SPEEDS[self.speed_idx]}x")

        if ext in EXT_VID:
            self.current_media_type = 'VIDEO'
            self.img_view.setText("")
            self.lbl_filename.setText(f"🎬 {filename}")
            self.display_stack.setCurrentIndex(1)
            self.media_bar.setVisible(True)
            self.volume_container.setVisible(True)

            vw, vh = 0, 0
            if cv2:
                cap = None
                try:
                    cap = cv2.VideoCapture(path)
                    vw = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                    vh = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                except Exception:
                    pass
                finally:
                    if cap is not None:
                        try:
                            cap.release()
                        except Exception:
                            pass
            self.current_video_res = f"{vw} × {vh}" if vw > 0 and vh > 0 else tr("lb.video")
            self.lbl_resolution.setText(self.current_video_res)

            try:
                self.media_player.setSource(QUrl.fromLocalFile(os.path.abspath(path)))
                self.media_player.setLoops(QMediaPlayer.Loops.Infinite if self.is_looping else 1)
                self.media_player.setPlaybackRate(self.SPEEDS[self.speed_idx])
                self.media_player.play()
            except Exception as e:
                logging.error(f"Error starting video playback: {e}")
                self.start_cv2_video_playback(path)

        elif ext in EXT_GIF:
            self.current_media_type = 'ANIMATION'
            self.lbl_filename.setText(f"🎞️ {filename}")
            self.display_stack.setCurrentIndex(0)
            self.media_bar.setVisible(True)
            self.volume_container.setVisible(False)

            movie = QMovie(path)
            movie.setCacheMode(QMovie.CacheMode.CacheAll)
            if movie.isValid():
                self.current_movie = movie
                movie.start()
                first_pix = movie.currentPixmap()
                if not first_pix.isNull():
                    self.img_view.set_image(first_pix)
                    fc = movie.frameCount()
                    fc_str = tr("lb.frames_suffix", count=fc) if fc > 0 else ""
                    self.lbl_resolution.setText(f"{first_pix.width()} × {first_pix.height()}{fc_str}")
                movie.frameChanged.connect(self.on_movie_frame_changed)
                total = movie.frameCount()
                if total > 0:
                    self.slider_timeline.setRange(0, total - 1)
                    self.slider_timeline.setValue(0)
                    self.lbl_time.setText(tr("lb.frame_fmt", cur=1, total=total))
                else:
                    self.slider_timeline.setRange(0, 100)
                    self.lbl_time.setText(tr("lb.frame_only", cur=1))
                self.current_movie.setSpeed(int(self.SPEEDS[self.speed_idx] * 100))
            else:
                pix = QPixmap(path)
                if pix and not pix.isNull():
                    self.lbl_resolution.setText(f"{pix.width()} × {pix.height()}")
                    self.img_view.set_image(pix)
                else:
                    self.img_view.setText(tr("lb.cant_gif"))
                self.media_bar.setVisible(False)

        elif ext in EXT_ZIP:
            frames = self.load_ugoira_frames(path)
            if frames and len(frames) > 1:
                self.current_media_type = 'ANIMATION'
                self.lbl_filename.setText(f"📦 {filename}")
                self.display_stack.setCurrentIndex(0)
                self.media_bar.setVisible(True)
                self.volume_container.setVisible(False)
                self.ugoira_frames = frames
                self.ugoira_idx = 0
                first_pix, delay = frames[0]
                self.img_view.set_image(first_pix)
                self.lbl_resolution.setText(f"{first_pix.width()} × {first_pix.height()}{tr('lb.frames_suffix', count=len(frames))}")
                self.slider_timeline.setRange(0, len(frames) - 1)
                self.slider_timeline.setValue(0)
                self.lbl_time.setText(tr("lb.frame_fmt", cur=1, total=len(frames)))
                self.start_ugoira_timer(delay)
            elif frames and len(frames) == 1:
                self.current_media_type = 'IMAGE'
                self.lbl_filename.setText(f"📦 {filename}")
                self.display_stack.setCurrentIndex(0)
                self.media_bar.setVisible(False)
                self.img_view.set_image(frames[0][0])
                self.lbl_resolution.setText(f"{frames[0][0].width()} × {frames[0][0].height()}")
            else:
                self.current_media_type = 'IMAGE'
                self.lbl_filename.setText(f"📦 {filename}")
                self.display_stack.setCurrentIndex(0)
                self.media_bar.setVisible(False)
                pil_img, loaded_ftype = load_media_thumbnail(path)
                if pil_img and loaded_ftype != 'ERROR':
                    from io import BytesIO
                    bio = BytesIO()
                    thumb_img = make_thumbnail_rgb(pil_img, (1920, 1080))
                    thumb_img.save(bio, "JPEG")
                    pix = QPixmap.fromImage(QImage.fromData(bio.getvalue()))
                    self.lbl_resolution.setText(f"{pil_img.width} × {pil_img.height}")
                    self.img_view.set_image(pix)
                else:
                    if pil_img is not None:
                        try: pil_img.close()
                        except Exception: pass
                    self.lbl_resolution.setText(tr("common.unknown"))
                    self.img_view.setText(tr("lb.cant_archive"))

        elif ext == '.webp':
            is_animated = False
            try:
                with Image.open(path) as im:
                    is_animated = getattr(im, 'is_animated', False) and getattr(im, 'n_frames', 1) > 1
            except Exception:
                pass

            if is_animated:
                self.current_media_type = 'ANIMATION'
                self.lbl_filename.setText(f"🎞️ {filename}")
                self.display_stack.setCurrentIndex(0)
                self.media_bar.setVisible(True)
                self.volume_container.setVisible(False)

                movie = QMovie(path)
                movie.setCacheMode(QMovie.CacheMode.CacheAll)
                if movie.isValid():
                    self.current_movie = movie
                    movie.start()
                    first_pix = movie.currentPixmap()
                    if not first_pix.isNull():
                        self.img_view.set_image(first_pix)
                        fc = movie.frameCount()
                        fc_str = tr("lb.frames_suffix", count=fc) if fc > 0 else ""
                        self.lbl_resolution.setText(f"{first_pix.width()} × {first_pix.height()}{fc_str}")
                    movie.frameChanged.connect(self.on_movie_frame_changed)
                    total = movie.frameCount()
                    if total > 0:
                        self.slider_timeline.setRange(0, total - 1)
                        self.slider_timeline.setValue(0)
                        self.lbl_time.setText(tr("lb.frame_fmt", cur=1, total=total))
                    else:
                        self.slider_timeline.setRange(0, 100)
                        self.lbl_time.setText(tr("lb.frame_only", cur=1))
                    self.current_movie.setSpeed(int(self.SPEEDS[self.speed_idx] * 100))
                else:
                    pix = QPixmap(path)
                    self.img_view.set_image(pix)
                    self.media_bar.setVisible(False)
            else:
                self.current_media_type = 'IMAGE'
                self.lbl_filename.setText(f"🖼️ {filename}")
                self.display_stack.setCurrentIndex(0)
                self.media_bar.setVisible(False)
                pix = QPixmap(path)
                if pix and not pix.isNull():
                    self.lbl_resolution.setText(f"{pix.width()} × {pix.height()}")
                    self.img_view.set_image(pix)
                else:
                    self.img_view.setText(tr("lb.cant_preview"))

        else:
            self.current_media_type = 'IMAGE'
            self.lbl_filename.setText(f"🖼️ {filename}")
            self.display_stack.setCurrentIndex(0)
            self.media_bar.setVisible(False)

            cached_qimg = self._preload_cache.get(path)
            if cached_qimg is not None and not cached_qimg.isNull():
                self._preload_cache.move_to_end(path)
                pix = QPixmap.fromImage(cached_qimg)
            else:
                pix = QPixmap(path)
            if pix and not pix.isNull():
                self.lbl_resolution.setText(f"{pix.width()} × {pix.height()}")
                self.img_view.set_image(pix)
            else:
                pil_img, loaded_ftype = load_media_thumbnail(path)
                if pil_img and loaded_ftype != 'ERROR':
                    from io import BytesIO
                    bio = BytesIO()
                    thumb_img = make_thumbnail_rgb(pil_img, (1920, 1080))
                    thumb_img.save(bio, "JPEG")
                    pix = QPixmap.fromImage(QImage.fromData(bio.getvalue()))
                    self.lbl_resolution.setText(f"{pil_img.width} × {pil_img.height}")
                    self.img_view.set_image(pix)
                else:
                    if pil_img is not None:
                        try: pil_img.close()
                        except Exception: pass
                    self.lbl_resolution.setText(tr("lb.unknown_res"))
                    self.img_view.setText(tr("lb.cant_preview"))

        try:
            sz = os.path.getsize(path)
            self.lbl_filesize.setText(tr("lb.filesize", size=format_size(sz)))
        except Exception:
            self.lbl_filesize.setText(tr("lb.filesize_unknown"))

        self.load_metadata(path)
        self._reposition_floating_nav()
        self._refresh_filmstrip()
        self._schedule_preload_neighbors()

    def show_prev_image(self):
        if self.current_idx > 0:
            self.stop_all_playback()
            self.current_idx -= 1
            self.update_current_display()

    def show_next_image(self):
        if self.current_idx < len(self.file_paths) - 1:
            self.stop_all_playback()
            self.current_idx += 1
            self.update_current_display()

    def _cleanup_resources(self):
        if hasattr(self, 'slideshow_timer') and self.slideshow_timer:
            self.slideshow_timer.stop()
        self.stop_all_playback()
        self._preload_gen += 1
        self._preload_cache.clear()
        self._preload_inflight.clear()
        self._filmstrip_thumb_cache.clear()
        if hasattr(self, 'img_view') and self.img_view:
            self.img_view.orig_pixmap = None
            self.img_view.placeholder_text = ""
        self.file_paths = []

    def closeEvent(self, event):
        self._cleanup_resources()
        super().closeEvent(event)

    def accept(self):
        self._cleanup_resources()
        super().accept()

    def reject(self):
        self._cleanup_resources()
        super().reject()
