"""Lightbox zoom bar, filmstrip, slideshow, preloader & display mode mixin."""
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


class LightboxFilmstripMixin:
    def setup_zoom_bar(self, parent_layout):
        """Constructs dedicated bottom Zoom, Fit/Fill/1:1 Actual Size, and Background control bar."""
        self.zoom_bar = QFrame()
        self.zoom_bar.setStyleSheet(
            "QFrame { background-color: #12121a; border-top: 1px solid #22222e; }"
        )
        zl = QHBoxLayout(self.zoom_bar)
        zl.setContentsMargins(12, 5, 12, 5)
        zl.setSpacing(6)

        # Zoom Out / Slider / Zoom In / Real-Pixel %
        self.btn_zoom_out = QPushButton("−")
        self.btn_zoom_out.setProperty("class", "action-btn")
        self.btn_zoom_out.setFixedSize(28, 26)
        self.btn_zoom_out.setToolTip(tr("lb.zoom_out_tip"))
        self.btn_zoom_out.clicked.connect(lambda: self.zoom_step(0.8))
        zl.addWidget(self.btn_zoom_out)

        self.zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self.zoom_slider.setRange(10, 400)
        self.zoom_slider.setValue(100)
        self.zoom_slider.setFixedWidth(120)
        self.zoom_slider.setToolTip(tr("lb.zoom_slider_tip"))
        self.zoom_slider.setStyleSheet("""
            QSlider::groove:horizontal { height: 4px; background: #272738; border-radius: 2px; }
            QSlider::sub-page:horizontal { background: #3b82f6; border-radius: 2px; }
            QSlider::handle:horizontal { background: #93c5fd; border: 1px solid #3b82f6; width: 12px; height: 12px; margin: -4px 0; border-radius: 6px; }
        """)
        self.zoom_slider.valueChanged.connect(self._on_zoom_slider_changed)
        zl.addWidget(self.zoom_slider)

        self.btn_zoom_in = QPushButton("+")
        self.btn_zoom_in.setProperty("class", "action-btn")
        self.btn_zoom_in.setFixedSize(28, 26)
        self.btn_zoom_in.setToolTip(tr("lb.zoom_in_tip"))
        self.btn_zoom_in.clicked.connect(lambda: self.zoom_step(1.25))
        zl.addWidget(self.btn_zoom_in)

        self.btn_zoom_pct = QPushButton("100%")
        self.btn_zoom_pct.setProperty("class", "action-btn")
        self.btn_zoom_pct.setFixedWidth(58)
        self.btn_zoom_pct.setToolTip(tr("lb.zoom_pct_tip"))
        self.btn_zoom_pct.clicked.connect(lambda: self.set_scale_mode("ACTUAL"))
        zl.addWidget(self.btn_zoom_pct)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setStyleSheet("color: #2d2d3a;")
        zl.addWidget(sep)

        # 1-Click Segmented Mode Buttons: Fit | Fill | 1:1 Actual
        self.btn_mode_fit = QPushButton(tr("lb.mode_fit"))
        self.btn_mode_fit.setProperty("class", "mode-pill")
        self.btn_mode_fit.setCheckable(True)
        self.btn_mode_fit.setChecked(True)
        self.btn_mode_fit.setToolTip(tr("lb.mode_fit_tip"))
        self.btn_mode_fit.clicked.connect(lambda: self.set_scale_mode("FIT"))
        zl.addWidget(self.btn_mode_fit)

        self.btn_mode_fill = QPushButton(tr("lb.mode_fill"))
        self.btn_mode_fill.setProperty("class", "mode-pill")
        self.btn_mode_fill.setCheckable(True)
        self.btn_mode_fill.setToolTip(tr("lb.mode_fill_tip"))
        self.btn_mode_fill.clicked.connect(lambda: self.set_scale_mode("FILL"))
        zl.addWidget(self.btn_mode_fill)

        self.btn_mode_actual = QPushButton(tr("lb.mode_1to1"))
        self.btn_mode_actual.setProperty("class", "mode-pill")
        self.btn_mode_actual.setCheckable(True)
        self.btn_mode_actual.setToolTip(tr("lb.mode_1to1_tip"))
        self.btn_mode_actual.clicked.connect(lambda: self.set_scale_mode("ACTUAL"))
        zl.addWidget(self.btn_mode_actual)

        # Hidden backward-compatible combo_scale kept 2-way synced for scripts/tests
        self.combo_scale = QComboBox(self.zoom_bar)
        self.combo_scale.setProperty("class", "view-mode-combo")
        self.combo_scale.addItem(tr("lb.combo_fit"), "FIT")
        self.combo_scale.addItem(tr("lb.combo_fill"), "FILL")
        self.combo_scale.addItem(tr("lb.combo_actual"), "ACTUAL")
        self.combo_scale.currentIndexChanged.connect(self.on_scale_mode_selected)
        self.combo_scale.setVisible(False)
        self.btn_fit = self.combo_scale

        zl.addStretch()

        # Background Canvas Mode ComboBox (Auto, White, Dark)
        self.combo_bg = QComboBox()
        self.combo_bg.setProperty("class", "view-mode-combo")
        self.combo_bg.setToolTip(tr("lb.bg_tip"))
        self.combo_bg.addItem(tr("lb.bg_auto"), "AUTO")
        self.combo_bg.addItem(tr("lb.bg_white"), "WHITE")
        self.combo_bg.addItem(tr("lb.bg_dark"), "DARK")
        self.combo_bg.currentIndexChanged.connect(self.on_bg_mode_selected)
        zl.addWidget(self.combo_bg)

        parent_layout.addWidget(self.zoom_bar)

    def setup_filmstrip(self, parent_layout):
        """Constructs lightweight collapsible bottom filmstrip showing nearby thumbnails."""
        self.filmstrip_bar = QFrame()
        self.filmstrip_bar.setFixedHeight(74)
        self.filmstrip_bar.setStyleSheet(
            "QFrame { background-color: #0e0e14; border-top: 1px solid #22222e; }"
        )
        fl = QHBoxLayout(self.filmstrip_bar)
        fl.setContentsMargins(8, 5, 8, 5)
        fl.setSpacing(6)
        fl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.filmstrip_layout = fl
        self.filmstrip_bar.setVisible(len(self.file_paths) > 1)
        parent_layout.addWidget(self.filmstrip_bar)

    def toggle_filmstrip(self, checked):
        if hasattr(self, 'filmstrip_bar'):
            self.filmstrip_bar.setVisible(checked and len(self.file_paths) > 1)
            if self.filmstrip_bar.isVisible():
                self._refresh_filmstrip()
            QTimer.singleShot(0, self._reposition_floating_nav)

    @staticmethod
    def _draw_filmstrip_media_badge(pix: QPixmap, path: str) -> QPixmap:
        """Overlays a crisp mini badge on Filmstrip thumbnails for Video, GIF, Ugoira, and Animated WebP."""
        ext = os.path.splitext(path)[1].lower()
        badge_text = None
        badge_bg = None
        if ext in EXT_VID:
            badge_text, badge_bg = "▶", QColor("#dc2626")
        elif ext in EXT_GIF:
            badge_text, badge_bg = "GIF", QColor("#2563eb")
        elif ext in EXT_ZIP:
            badge_text, badge_bg = "UGO", QColor("#7c3aed")
        elif ext == ".webp" and os.path.exists(path):
            try:
                with Image.open(path) as im:
                    if getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1:
                        badge_text, badge_bg = "ANI", QColor("#2563eb")
            except Exception:
                pass
        if not badge_text:
            return pix

        out = QPixmap(pix)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        font = QFont("Segoe UI", 7, QFont.Weight.Bold)
        painter.setFont(font)
        bw = 20 if badge_text == "▶" else 26
        bh = 13
        badge_rect = QRectF(2.0, 2.0, float(bw), float(bh))
        painter.setBrush(badge_bg)
        painter.setPen(QPen(QColor(255, 255, 255, 160), 0.8))
        painter.drawRoundedRect(badge_rect, 3.0, 3.0)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
        painter.end()
        return out

    def _load_filmstrip_thumb(self, path: str) -> QPixmap:
        cached = self._filmstrip_thumb_cache.get(path)
        if cached is not None:
            self._filmstrip_thumb_cache.move_to_end(path)
            return cached
        pix = None
        # 1. Fast SQLite file_thumbnails cache lookup (<0.2ms)
        conn = None
        try:
            import sqlite3
            conn = sqlite3.connect(self.db_file, timeout=1.0)
            row = conn.execute("SELECT image_data FROM file_thumbnails WHERE path = ?", (path,)).fetchone()
            if row and row[0]:
                qimg = QImage.fromData(row[0])
                if not qimg.isNull():
                    pix = QPixmap.fromImage(qimg)
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        # 2. Direct fast scaled fallback for static images / video / ugoira
        if (pix is None or pix.isNull()) and os.path.exists(path):
            ext = os.path.splitext(path)[1].lower()
            if ext in EXT_IMG or ext in EXT_GIF:
                p = QPixmap(path)
                if not p.isNull():
                    pix = p
            elif ext in EXT_VID or ext in EXT_ZIP:
                try:
                    pil_img, _ = load_media_thumbnail(path)
                    if pil_img:
                        from io import BytesIO
                        bio = BytesIO()
                        make_thumbnail_rgb(pil_img, (120, 120)).save(bio, "JPEG", quality=80)
                        qim = QImage.fromData(bio.getvalue())
                        if not qim.isNull():
                            pix = QPixmap.fromImage(qim)
                except Exception:
                    pass
        if pix is not None and not pix.isNull():
            pix = pix.scaled(56, 56, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
            if pix.width() > 56 or pix.height() > 56:
                cx = max(0, (pix.width() - 56) // 2)
                cy = max(0, (pix.height() - 56) // 2)
                pix = pix.copy(cx, cy, min(56, pix.width()), min(56, pix.height()))
        else:
            pix = QPixmap(56, 56)
            pix.fill(QColor("#1f202a"))
        pix = self._draw_filmstrip_media_badge(pix, path)
        self._filmstrip_thumb_cache[path] = pix
        while len(self._filmstrip_thumb_cache) > 80:
            self._filmstrip_thumb_cache.popitem(last=False)
        return pix

    def _refresh_filmstrip(self):
        if not hasattr(self, 'filmstrip_bar') or self.filmstrip_bar.isHidden():
            return
        while self.filmstrip_layout.count():
            item = self.filmstrip_layout.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        total = len(self.file_paths)
        if total <= 1:
            return

        # Sliding window centered on current_idx (fits cleanly inside window width)
        half = 6
        start = max(0, self.current_idx - half)
        end = min(total, start + half * 2 + 1)
        start = max(0, end - (half * 2 + 1))

        for i in range(start, end):
            p = self.file_paths[i]
            btn = QPushButton()
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setFixedSize(60, 60)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"{i + 1}/{total}: {os.path.basename(p)}")
            pm = self._load_filmstrip_thumb(p)
            btn.setIcon(QIcon(pm))
            btn.setIconSize(QSize(54, 54))
            if i == self.current_idx:
                btn.setStyleSheet(
                    "QPushButton { background-color: #1e3a8a; border: 2px solid #60a5fa; border-radius: 6px; padding: 1px; }"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { background-color: #181822; border: 1px solid #2b2b38; border-radius: 6px; padding: 1px; }"
                    "QPushButton:hover { border: 1px solid #60a5fa; }"
                )
            btn.clicked.connect(lambda _c=False, idx=i: self.jump_to_index(idx))
            self.filmstrip_layout.addWidget(btn)

    def jump_to_index(self, idx: int):
        if 0 <= idx < len(self.file_paths) and idx != self.current_idx:
            self.stop_all_playback()
            self.current_idx = idx
            self.update_current_display()

    def _schedule_preload_neighbors(self):
        self._preload_gen += 1
        gen = self._preload_gen
        total = len(self.file_paths)
        if total <= 1:
            return
        pool = QThreadPool.globalInstance()
        for offset in (1, -1):
            ni = self.current_idx + offset
            if 0 <= ni < total:
                p = self.file_paths[ni]
                if p in self._preload_cache or p in self._preload_inflight:
                    continue
                if os.path.splitext(p)[1].lower() not in EXT_IMG:
                    continue
                self._preload_inflight.add(p)
                worker = _LightboxImagePreloader(gen, p)
                worker.signals.loaded.connect(self._on_preload_ready)
                pool.start(worker)

    @pyqtSlot(int, str, QImage)
    def _on_preload_ready(self, gen_id: int, path: str, qimg: QImage):
        self._preload_inflight.discard(path)
        if gen_id != self._preload_gen:
            return
        if not self.file_paths or qimg.isNull():
            return
        self._preload_cache[path] = qimg
        self._preload_cache.move_to_end(path)
        while len(self._preload_cache) > 5:
            self._preload_cache.popitem(last=False)

    def zoom_step(self, factor: float):
        self.img_view.zoom_by(factor)

    def _on_zoom_slider_changed(self, pct: int):
        self.img_view.set_actual_zoom_percent(float(pct))

    def rotate_image_cw(self):
        deg = self.img_view.rotate_cw()
        self.img_view.show_hud(tr("lb.hud_rotated", deg=deg))

    def rotate_image_ccw(self):
        deg = self.img_view.rotate_ccw()
        self.img_view.show_hud(tr("lb.hud_rotated", deg=deg))

    def copy_image_to_clipboard(self):
        if self.img_view.orig_pixmap and not self.img_view.orig_pixmap.isNull():
            QApplication.clipboard().setPixmap(self.img_view.orig_pixmap)
            self.img_view.show_hud(tr("lb.hud_copied"))

    def _show_slideshow_menu(self, pos):
        menu = QMenu(self)
        for sec in (2, 3, 4, 6, 10):
            mark = '✓ ' if self.slideshow_interval_ms == sec * 1000 else '   '
            act = menu.addAction(tr("lb.slide_interval", mark=mark, sec=sec))
            act.triggered.connect(lambda _c=False, s=sec: self._set_slideshow_interval(s * 1000))
        menu.exec(self.btn_slideshow.mapToGlobal(pos))

    def _set_slideshow_interval(self, ms: int):
        self.slideshow_interval_ms = ms
        if self.slideshow_timer.isActive():
            self.slideshow_timer.start(ms)
        self.img_view.show_hud(tr("lb.hud_slide_int", sec=ms // 1000))

    def toggle_slideshow(self, checked: bool):
        if checked:
            if len(self.file_paths) <= 1:
                self.btn_slideshow.blockSignals(True)
                self.btn_slideshow.setChecked(False)
                self.btn_slideshow.blockSignals(False)
                return
            self.btn_slideshow.setText(tr("lb.btn_slide_on"))
            self.slideshow_timer.start(self.slideshow_interval_ms)
            self.img_view.show_hud(tr("lb.hud_slide_on", sec=self.slideshow_interval_ms // 1000))
        else:
            self.btn_slideshow.setText(tr("lb.btn_slide_off"))
            self.slideshow_timer.stop()
            self.img_view.show_hud(tr("lb.hud_slide_off"))

    def _on_slideshow_tick(self):
        if not self.file_paths or len(self.file_paths) <= 1:
            self.slideshow_timer.stop()
            return
        next_idx = (self.current_idx + 1) % len(self.file_paths)
        self.jump_to_index(next_idx)

    def load_saved_bg_mode(self) -> str:
        """Loads saved background mode preference from config.json."""
        from pixkura.ui.lightbox import dialog as _lb_dlg
        try:
            cfg = _lb_dlg.load_app_config()
            val = cfg.get('lightbox_bg_mode', 'AUTO')
            if val in ('AUTO', 'WHITE', 'DARK'):
                return val
        except Exception:
            pass
        return 'AUTO'

    def save_bg_mode(self, mode: str):
        """Saves background mode preference to config.json atomically."""
        from pixkura.ui.lightbox import dialog as _lb_dlg
        try:
            _lb_dlg.update_app_config({'lightbox_bg_mode': mode})
        except Exception as e:
            logging.error(f"Error saving lightbox_bg_mode: {e}")

    def on_bg_mode_selected(self, index: int):
        mode = self.combo_bg.itemData(index)
        if mode:
            self.img_view.set_bg_mode(mode)
            auto_name = tr("lb.bg_word_white") if getattr(self.img_view, '_auto_bg', 'DARK') == 'WHITE' else tr("lb.bg_word_dark")
            mode_labels = {
                'AUTO': tr("lb.hud_bg_auto", mode=auto_name),
                'WHITE': tr("lb.hud_bg_white"),
                'DARK': tr("lb.hud_bg_dark"),
            }
            self.img_view.show_hud(mode_labels.get(mode, tr("lb.hud_bg_mode", mode=mode)))
            self.save_bg_mode(mode)

    def cycle_background_mode(self):
        next_mode = self.img_view.cycle_bg_mode()
        idx = self.combo_bg.findData(next_mode)
        if idx >= 0:
            self.combo_bg.blockSignals(True)
            self.combo_bg.setCurrentIndex(idx)
            self.combo_bg.blockSignals(False)
        auto_name = tr("lb.bg_word_white") if getattr(self.img_view, '_auto_bg', 'DARK') == 'WHITE' else tr("lb.bg_word_dark")
        mode_labels = {
            'AUTO': tr("lb.hud_bg_auto", mode=auto_name),
            'WHITE': tr("lb.hud_bg_white"),
            'DARK': tr("lb.hud_bg_dark"),
        }
        self.img_view.show_hud(mode_labels.get(next_mode, tr("lb.hud_bg_mode", mode=next_mode)))
        self.save_bg_mode(next_mode)

    def on_scale_mode_selected(self, index):
        if index < 0 or index >= self.combo_scale.count():
            return
        mode = self.combo_scale.itemData(index)
        if mode in ('FIT', 'FILL', 'ACTUAL'):
            if self.combo_scale.count() > 3:
                self.combo_scale.blockSignals(True)
                self.combo_scale.removeItem(3)
                self.combo_scale.blockSignals(False)
            self.set_scale_mode(mode)

    def set_scale_mode(self, mode: str):
        self.img_view.set_view_mode(mode)
        if hasattr(self, 'video_widget') and self.video_widget:
            if mode == 'FILL':
                self.video_widget.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatioByExpanding)
            else:
                self.video_widget.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)

    def on_zoom_changed(self, zoom_factor, view_mode='CUSTOM'):
        actual_pct = self.img_view.get_actual_zoom_percent()

        # Sync dedicated zoom bar controls
        if hasattr(self, 'btn_zoom_pct'):
            self.btn_zoom_pct.setText(f"{actual_pct}%")
        if hasattr(self, 'zoom_slider') and not self.zoom_slider.isSliderDown():
            self.zoom_slider.blockSignals(True)
            self.zoom_slider.setValue(max(10, min(400, actual_pct)))
            self.zoom_slider.blockSignals(False)
        if hasattr(self, 'btn_mode_fit'):
            self.btn_mode_fit.setChecked(view_mode == 'FIT')
            self.btn_mode_fill.setChecked(view_mode == 'FILL')
            self.btn_mode_actual.setChecked(view_mode == 'ACTUAL')

        # Sync backward-compatible combo_scale
        self.combo_scale.blockSignals(True)
        if view_mode == 'FIT':
            if self.combo_scale.count() > 3:
                self.combo_scale.removeItem(3)
            self.combo_scale.setCurrentIndex(0)
        elif view_mode == 'FILL':
            if self.combo_scale.count() > 3:
                self.combo_scale.removeItem(3)
            self.combo_scale.setCurrentIndex(1)
        elif view_mode == 'ACTUAL':
            if self.combo_scale.count() > 3:
                self.combo_scale.removeItem(3)
            self.combo_scale.setCurrentIndex(2)
        else:
            custom_label = tr("lb.combo_zoom", pct=actual_pct)
            if self.combo_scale.count() > 3:
                self.combo_scale.setItemText(3, custom_label)
            else:
                self.combo_scale.addItem(custom_label, "CUSTOM")
            self.combo_scale.setCurrentIndex(3)
        self.combo_scale.blockSignals(False)

    def toggle_zoom(self):
        current = self.img_view.view_mode
        if current == 'FIT':
            self.set_scale_mode('FILL')
        elif current == 'FILL':
            self.set_scale_mode('ACTUAL')
        else:
            self.set_scale_mode('FIT')

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()
