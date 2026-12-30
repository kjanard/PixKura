"""Lightbox zoomable image canvas, video widget, preloader, and helpers."""
import os
import re
import sys
import html
import subprocess
import logging
from collections import OrderedDict
from PIL import Image

try:
    import cv2
except ImportError:
    cv2 = None

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QWidget,
    QScrollArea, QFrame, QApplication, QSplitter, QSizePolicy, QComboBox,
    QStackedWidget, QSlider, QLineEdit, QMenu
)
from PyQt6.QtCore import Qt, QSize, QPoint, QPointF, QTimer, QRectF, QUrl, QEvent, QObject, QRunnable, QThreadPool, pyqtSignal, pyqtSlot
from PyQt6.QtGui import (
    QPixmap, QImage, QPainter, QColor, QFont, QKeySequence, QShortcut,
    QWheelEvent, QMouseEvent, QMovie, QBrush, QPen, QTransform, QDesktopServices, QIcon
)
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput
from PyQt6.QtMultimediaWidgets import QVideoWidget

from pixkura.core.config import (
    DB_FILE, ALL_MEDIA_EXT, EXT_IMG, EXT_GIF, EXT_VID, EXT_ZIP,
    MAX_UGOIRA_FRAME_BYTES, MAX_UGOIRA_TOTAL_BYTES, MAX_UGOIRA_FRAMES,
    load_app_config, update_app_config
)
from pixkura.data.database import get_file_tags, is_file_favorite, toggle_file_favorite, add_custom_file_tag, remove_file_tag
from pixkura.core.utils import (
    load_media_thumbnail, make_thumbnail_rgb, format_size,
    show_in_file_manager, safe_single_shot
)
from pixkura.core.i18n import tr, register_language_listener, unregister_language_listener


def extract_pixiv_illust_id(file_path: str):
    """Extract numeric Pixiv Illust ID from common Pixiv filenames (e.g. '118496907_p0 - title.png')."""
    if not file_path:
        return None
    name = os.path.basename(file_path)
    m = re.match(r"^(\d{5,12})(?:_p\d+|_ugoira\d*|[_\s\-])", name)
    if m:
        return m.group(1)
    m2 = re.match(r"^(\d{5,12})\.[a-zA-Z0-9]+$", name)
    if m2:
        return m2.group(1)
    return None

class _PreloadSignals(QObject):
    loaded = pyqtSignal(int, str, QImage)

class _LightboxImagePreloader(QRunnable):
    """Decodes next/prev static images into thread-safe QImage off the UI thread."""
    def __init__(self, gen_id: int, path: str):
        super().__init__()
        self.gen_id = gen_id
        self.path = path
        self.signals = _PreloadSignals()

    def run(self):
        img = QImage()
        try:
            if self.path and os.path.exists(self.path):
                ext = os.path.splitext(self.path)[1].lower()
                if ext in EXT_IMG:
                    img = QImage(self.path)
        except Exception:
            img = QImage()
        finally:
            try:
                self.signals.loaded.emit(self.gen_id, self.path, img)
            except Exception:
                pass

def format_time_ms(ms: int) -> str:
    """Format milliseconds into MM:SS or HH:MM:SS string."""
    if ms < 0:
        return "00:00"
    total_sec = int(ms // 1000)
    m, s = divmod(total_sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"

class ZoomableImageLabel(QWidget):
    """
    High-performance zoomable, pannable & rotatable image display widget using custom paintEvent.
    Features real-pixel-accurate zoom percentage, cursor-pinned zooming, smart double-click (1:1 at cursor <-> FIT),
    edge-clamped panning whenever image exceeds viewport, 90-degree rotation, and corner minimap navigator.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(100, 100)
        self.setStyleSheet("background-color: #0c0c0e;")
        self.orig_pixmap = None
        self.placeholder_text = ""
        self.view_mode = 'FIT'  # 'FIT', 'FILL', 'ACTUAL', 'CUSTOM'
        self.zoom_factor = 1.0  # Relative to FIT scale (1.0 == FIT)
        self.rotation_deg = 0   # 0, 90, 180, 270
        self.pan_offset = QPointF(0.0, 0.0)
        self.is_panning = False
        self.pan_start = QPointF(0.0, 0.0)
        self.on_zoom_changed = None
        self._minimap_rect = QRectF()
        self._dragging_minimap = False
        self.setMouseTracking(True)

        self.bg_mode = 'AUTO'  # 'AUTO', 'WHITE', 'DARK'
        self._auto_bg = 'DARK'

        # Floating on-screen HUD toast badge
        self._hud_message = ""
        self._hud_timer = QTimer(self)
        self._hud_timer.setSingleShot(True)
        self._hud_timer.timeout.connect(self._clear_hud)

    def _clear_hud(self):
        self._hud_message = ""
        self.update()

    def show_hud(self, text: str, duration_ms: int = 1500):
        self._hud_message = text
        self._hud_timer.start(duration_ms)
        self.update()

    def _effective_image_size(self):
        if not self.orig_pixmap or self.orig_pixmap.isNull():
            return 0, 0
        iw = self.orig_pixmap.width()
        ih = self.orig_pixmap.height()
        if self.rotation_deg % 180 == 90:
            return ih, iw
        return iw, ih

    def _fit_scale(self) -> float:
        eff_w, eff_h = self._effective_image_size()
        vw = max(1, self.width())
        vh = max(1, self.height())
        if eff_w <= 0 or eff_h <= 0:
            return 1.0
        return min(vw / eff_w, vh / eff_h)

    def get_display_scale(self) -> float:
        """True image-pixel to screen-pixel scale (1.0 == 100% Actual Size 1:1)."""
        return self._fit_scale() * self.zoom_factor

    def get_actual_zoom_percent(self) -> int:
        """Real pixel percentage (100% == 1:1 Actual Size)."""
        return max(1, int(round(self.get_display_scale() * 100.0)))

    def _draw_dimensions(self):
        eff_w, eff_h = self._effective_image_size()
        scale = self.get_display_scale()
        return eff_w * scale, eff_h * scale

    def _is_pannable(self) -> bool:
        draw_w, draw_h = self._draw_dimensions()
        return draw_w > self.width() + 1.0 or draw_h > self.height() + 1.0

    def _clamp_pan(self):
        draw_w, draw_h = self._draw_dimensions()
        vw = float(max(1, self.width()))
        vh = float(max(1, self.height()))
        if draw_w <= vw + 1.0:
            self.pan_offset.setX(0.0)
        else:
            max_x = (draw_w - vw) / 2.0 + 24.0
            self.pan_offset.setX(max(-max_x, min(max_x, self.pan_offset.x())))
        if draw_h <= vh + 1.0:
            self.pan_offset.setY(0.0)
        else:
            max_y = (draw_h - vh) / 2.0 + 24.0
            self.pan_offset.setY(max(-max_y, min(max_y, self.pan_offset.y())))

    def _refresh_cursor(self):
        if self.is_panning:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif self._is_pannable():
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)

    def _detect_optimal_bg(self, pixmap) -> str:
        if not pixmap or pixmap.isNull() or not pixmap.hasAlphaChannel():
            return 'DARK'
        try:
            small = pixmap.toImage().convertToFormat(QImage.Format.Format_RGBA8888).scaled(
                32, 32, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.FastTransformation
            )
            data = small.constBits().asstring(32 * 32 * 4)
            has_transparency = False
            total_lum = 0
            vis_count = 0
            for i in range(0, len(data), 4):
                r = data[i]
                g = data[i + 1]
                b = data[i + 2]
                a = data[i + 3]
                if a < 250:
                    has_transparency = True
                if a > 30:
                    total_lum += 0.299 * r + 0.587 * g + 0.114 * b
                    vis_count += 1
            if not has_transparency:
                return 'DARK'
            if vis_count == 0:
                return 'WHITE'
            mean_lum = total_lum / vis_count
            return 'DARK' if mean_lum > 140 else 'WHITE'
        except Exception:
            return 'WHITE'

    def set_bg_mode(self, mode: str):
        if mode in ('AUTO', 'WHITE', 'DARK'):
            self.bg_mode = mode
            self.update()

    def cycle_bg_mode(self):
        modes = ['AUTO', 'WHITE', 'DARK']
        try:
            idx = modes.index(self.bg_mode)
            next_mode = modes[(idx + 1) % len(modes)]
        except ValueError:
            next_mode = 'AUTO'
        self.set_bg_mode(next_mode)
        return next_mode

    def rotate_cw(self):
        self.rotation_deg = (self.rotation_deg + 90) % 360
        mode = self.view_mode if self.view_mode in ('FIT', 'FILL', 'ACTUAL') else 'FIT'
        self.set_view_mode(mode)
        return self.rotation_deg

    def rotate_ccw(self):
        self.rotation_deg = (self.rotation_deg - 90) % 360
        mode = self.view_mode if self.view_mode in ('FIT', 'FILL', 'ACTUAL') else 'FIT'
        self.set_view_mode(mode)
        return self.rotation_deg

    def reset_rotation(self):
        self.rotation_deg = 0

    def sizeHint(self):
        return QSize(750, 550)

    def set_image(self, pixmap, reset_rotation=True):
        self.orig_pixmap = pixmap
        if reset_rotation:
            self.rotation_deg = 0
        self._auto_bg = self._detect_optimal_bg(pixmap)
        self.placeholder_text = ""
        active_mode = self.view_mode if self.view_mode in ('FIT', 'FILL', 'ACTUAL') else 'FIT'
        self.set_view_mode(active_mode)

    def update_frame_pixmap(self, pixmap):
        if pixmap and not pixmap.isNull():
            self.orig_pixmap = pixmap
            self._auto_bg = self._detect_optimal_bg(pixmap)
            self.update()

    def setText(self, text):
        self.orig_pixmap = None
        self.placeholder_text = text
        self._refresh_cursor()
        self.update()

    def set_view_mode(self, mode: str, center_pos=None):
        self.view_mode = mode
        if not self.orig_pixmap or self.orig_pixmap.isNull():
            self._refresh_cursor()
            self.update()
            return

        eff_w, eff_h = self._effective_image_size()
        vw = self.width()
        vh = self.height()
        if eff_w <= 0 or eff_h <= 0 or vw <= 0 or vh <= 0:
            return

        base_scale = min(vw / eff_w, vh / eff_h)
        old_zoom = max(1e-4, self.zoom_factor)

        if mode == 'FIT':
            self.zoom_factor = 1.0
            self.pan_offset = QPointF(0.0, 0.0)
        elif mode == 'FILL':
            fill_scale = max(vw / eff_w, vh / eff_h)
            self.zoom_factor = (fill_scale / base_scale) if base_scale > 0 else 1.0
            self.pan_offset = QPointF(0.0, 0.0)
        elif mode == 'ACTUAL':
            new_zoom = (1.0 / base_scale) if base_scale > 0 else 1.0
            if center_pos is not None:
                cx, cy = vw / 2.0, vh / 2.0
                cp = QPointF(center_pos)
                rel_x = cp.x() - (cx + self.pan_offset.x())
                rel_y = cp.y() - (cy + self.pan_offset.y())
                ratio = new_zoom / old_zoom
                self.pan_offset = QPointF(cp.x() - cx - rel_x * ratio, cp.y() - cy - rel_y * ratio)
            else:
                self.pan_offset = QPointF(0.0, 0.0)
            self.zoom_factor = new_zoom

        self._clamp_pan()
        self._refresh_cursor()
        self.update()
        if self.on_zoom_changed:
            self.on_zoom_changed(self.zoom_factor, self.view_mode)

    def set_actual_zoom_percent(self, percent: float, center_pos=None):
        """Sets zoom directly to a true pixel percentage (e.g. 100.0 == Actual Size 1:1)."""
        if not self.orig_pixmap or self.orig_pixmap.isNull():
            return
        base_scale = self._fit_scale()
        if base_scale <= 0:
            return
        target_scale = max(0.05, min(16.0, float(percent) / 100.0))
        target_zoom_factor = target_scale / base_scale
        ratio = target_zoom_factor / max(1e-4, self.zoom_factor)
        self.zoom_by(ratio, center_pos=center_pos)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.view_mode in ('FIT', 'FILL', 'ACTUAL'):
            self.set_view_mode(self.view_mode)
        else:
            self._clamp_pan()
            self._refresh_cursor()

    def reset_zoom(self):
        self.set_view_mode('FIT')

    def zoom_to_actual(self):
        self.set_view_mode('ACTUAL')

    def zoom_by(self, factor, center_pos=None):
        if not self.orig_pixmap or self.orig_pixmap.isNull():
            return

        base_scale = max(1e-4, self._fit_scale())
        min_zoom = min(0.15, 0.05 / base_scale)
        max_zoom = max(20.0, 16.0 / base_scale)

        old_zoom = self.zoom_factor
        new_zoom = max(min_zoom, min(max_zoom, old_zoom * factor))
        if abs(new_zoom - old_zoom) < 1e-4:
            return

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        cp = QPointF(cx, cy) if center_pos is None else QPointF(center_pos)

        rel_x = cp.x() - (cx + self.pan_offset.x())
        rel_y = cp.y() - (cy + self.pan_offset.y())
        scale_ratio = new_zoom / old_zoom

        self.pan_offset = QPointF(
            cp.x() - cx - (rel_x * scale_ratio),
            cp.y() - cy - (rel_y * scale_ratio),
        )
        self.zoom_factor = new_zoom
        self.view_mode = 'CUSTOM'
        self._clamp_pan()
        self._refresh_cursor()
        self.update()
        if self.on_zoom_changed:
            self.on_zoom_changed(self.zoom_factor, self.view_mode)

    def wheelEvent(self, event: QWheelEvent):
        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.angleDelta().x()
        if delta == 0:
            return
        # Smooth proportional zoom (1.15x per standard wheel notch)
        steps = delta / 120.0
        factor = 1.15 ** steps
        pos = event.position() if hasattr(event, 'position') else event.pos()
        self.zoom_by(factor, pos)

    def _pan_from_minimap_pos(self, pos: QPointF):
        if self._minimap_rect.isEmpty():
            return
        draw_w, draw_h = self._draw_dimensions()
        nx = (pos.x() - self._minimap_rect.left()) / max(1.0, self._minimap_rect.width())
        ny = (pos.y() - self._minimap_rect.top()) / max(1.0, self._minimap_rect.height())
        nx = max(0.0, min(1.0, nx))
        ny = max(0.0, min(1.0, ny))
        self.pan_offset = QPointF((0.5 - nx) * draw_w, (0.5 - ny) * draw_h)
        self._clamp_pan()
        self.update()

    def mousePressEvent(self, event: QMouseEvent):
        pos = QPointF(event.position() if hasattr(event, 'position') else event.pos())
        if event.button() == Qt.MouseButton.LeftButton:
            if not self._minimap_rect.isEmpty() and self._minimap_rect.contains(pos):
                self._dragging_minimap = True
                self._pan_from_minimap_pos(pos)
                return
            self.is_panning = True
            self.pan_start = pos
            self._refresh_cursor()
        elif event.button() == Qt.MouseButton.MiddleButton:
            self.reset_zoom()

    def mouseMoveEvent(self, event: QMouseEvent):
        pos = QPointF(event.position() if hasattr(event, 'position') else event.pos())
        if self._dragging_minimap:
            self._pan_from_minimap_pos(pos)
            return
        if self.is_panning and self._is_pannable():
            delta = pos - self.pan_start
            self.pan_start = pos
            self.pan_offset += delta
            self._clamp_pan()
            self.update()
        else:
            self._refresh_cursor()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self.is_panning = False
            self._dragging_minimap = False
            self._refresh_cursor()

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position() if hasattr(event, 'position') else event.pos()
            if self.view_mode == 'FIT':
                if self._fit_scale() < 0.98:
                    self.set_view_mode('ACTUAL', center_pos=pos)
                else:
                    self.set_actual_zoom_percent(200.0, center_pos=pos)
            else:
                self.set_view_mode('FIT')

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#0c0c0e"))
        self._minimap_rect = QRectF()

        if not self.orig_pixmap or self.orig_pixmap.isNull():
            painter.setPen(QColor("#6b7280"))
            painter.setFont(QFont("Segoe UI", 13))
            text = self.placeholder_text or "No Image"
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, text)
            return

        vw = float(self.width())
        vh = float(self.height())
        iw = float(self.orig_pixmap.width())
        ih = float(self.orig_pixmap.height())
        eff_w, eff_h = self._effective_image_size()
        if eff_w <= 0 or eff_h <= 0 or vw <= 0 or vh <= 0:
            return

        total_scale = self.get_display_scale()
        # Use SmoothPixmapTransform below 400%, nearest-neighbor at >= 400% for razor-sharp pixel inspection
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, total_scale < 4.0)

        draw_w = eff_w * total_scale
        draw_h = eff_h * total_scale
        self._clamp_pan()

        cx = vw / 2.0 + self.pan_offset.x()
        cy = vh / 2.0 + self.pan_offset.y()

        target_rect = QRectF(cx - draw_w / 2.0, cy - draw_h / 2.0, draw_w, draw_h)
        has_alpha = bool(self.orig_pixmap and self.orig_pixmap.hasAlphaChannel())
        eff_mode = self._auto_bg if self.bg_mode == 'AUTO' else self.bg_mode

        if eff_mode == 'WHITE':
            painter.fillRect(target_rect, QColor("#ffffff"))
            painter.setPen(QColor(0, 0, 0, 45))
            painter.drawRect(target_rect)
        elif eff_mode == 'DARK' and has_alpha:
            painter.setPen(QColor(255, 255, 255, 25))
            painter.drawRect(target_rect)

        painter.save()
        painter.translate(cx, cy)
        if self.rotation_deg:
            painter.rotate(self.rotation_deg)
        unrot_w = iw * total_scale
        unrot_h = ih * total_scale
        painter.drawPixmap(
            QRectF(-unrot_w / 2.0, -unrot_h / 2.0, unrot_w, unrot_h),
            self.orig_pixmap,
            QRectF(0.0, 0.0, iw, ih),
        )
        painter.restore()

        # Real-pixel zoom badge (bottom-left)
        actual_pct = self.get_actual_zoom_percent()
        if self.view_mode == 'ACTUAL':
            badge_text = tr("lb.badge_1to1")
        elif self.view_mode == 'FILL':
            badge_text = tr("lb.badge_fill", pct=actual_pct)
        elif self.view_mode == 'FIT':
            badge_text = tr("lb.badge_fit", pct=actual_pct)
        else:
            badge_text = tr("lb.badge_zoom", pct=actual_pct)
        if self.rotation_deg:
            badge_text += f" • {self.rotation_deg}°"

        painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        fm_b = painter.fontMetrics()
        bw = fm_b.horizontalAdvance(badge_text) + 20
        badge_rect = QRectF(14, vh - 34, bw, 22)
        painter.setBrush(QColor(18, 18, 26, 200))
        painter.setPen(QColor(255, 255, 255, 40))
        painter.drawRoundedRect(badge_rect, 6, 6)
        painter.setPen(QColor("#93c5fd"))
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)

        # Corner Minimap Navigator when zoomed larger than viewport
        if (draw_w > vw + 24.0 or draw_h > vh + 24.0) and vw > 260 and vh > 200:
            max_side = 96.0
            mm_scale = min(max_side / eff_w, max_side / eff_h)
            mm_w = max(24.0, eff_w * mm_scale)
            mm_h = max(24.0, eff_h * mm_scale)
            mm_x = vw - mm_w - 16.0
            mm_y = vh - mm_h - 16.0
            mm_box = QRectF(mm_x - 4, mm_y - 4, mm_w + 8, mm_h + 8)
            painter.setBrush(QColor(14, 14, 20, 215))
            painter.setPen(QColor(255, 255, 255, 55))
            painter.drawRoundedRect(mm_box, 6, 6)

            self._minimap_rect = QRectF(mm_x, mm_y, mm_w, mm_h)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.translate(mm_x + mm_w / 2.0, mm_y + mm_h / 2.0)
            if self.rotation_deg:
                painter.rotate(self.rotation_deg)
            u_mw = iw * mm_scale
            u_mh = ih * mm_scale
            painter.drawPixmap(
                QRectF(-u_mw / 2.0, -u_mh / 2.0, u_mw, u_mh),
                self.orig_pixmap,
                QRectF(0.0, 0.0, iw, ih),
            )
            painter.restore()

            # Viewport rectangle inside minimap
            vis_left = max(0.0, (0.0 - target_rect.left()) / draw_w)
            vis_top = max(0.0, (0.0 - target_rect.top()) / draw_h)
            vis_right = min(1.0, (vw - target_rect.left()) / draw_w)
            vis_bottom = min(1.0, (vh - target_rect.top()) / draw_h)
            vp_rect = QRectF(
                mm_x + vis_left * mm_w,
                mm_y + vis_top * mm_h,
                max(4.0, (vis_right - vis_left) * mm_w),
                max(4.0, (vis_bottom - vis_top) * mm_h),
            )
            painter.setBrush(QColor(59, 130, 246, 55))
            painter.setPen(QPen(QColor("#60a5fa"), 1.5))
            painter.drawRect(vp_rect)

        # Floating HUD toast
        if self._hud_message:
            painter.setFont(QFont("Segoe UI", 11, QFont.Weight.Bold))
            fm = painter.fontMetrics()
            tw = fm.horizontalAdvance(self._hud_message) + 36
            th = 32
            hud_rect = QRectF((vw - tw) / 2.0, 18, tw, th)
            painter.setBrush(QColor(15, 15, 22, 232))
            painter.setPen(QColor(59, 130, 246, 200))
            painter.drawRoundedRect(hud_rect, 8, 8)
            painter.setPen(QColor("#f3f4f6"))
            painter.drawText(hud_rect, Qt.AlignmentFlag.AlignCenter, self._hud_message)

class VideoDisplayWidget(QVideoWidget):
    """
    Hardware-accelerated video display widget supporting click-to-play/pause,
    double-click fullscreen, and scroll wheel volume control.
    """
    def __init__(self, parent_dialog=None):
        super().__init__(parent_dialog)
        self.parent_dialog = parent_dialog
        self.setStyleSheet("background-color: #0c0c0e;")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.parent_dialog:
                self.parent_dialog.toggle_play_pause()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.parent_dialog:
                self.parent_dialog.toggle_fullscreen()
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent):
        delta = event.angleDelta().y()
        if self.parent_dialog:
            if delta > 0:
                self.parent_dialog.volume_up()
            elif delta < 0:
                self.parent_dialog.volume_down()
        super().wheelEvent(event)
