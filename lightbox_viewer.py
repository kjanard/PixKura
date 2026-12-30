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

from config import (
    DB_FILE, ALL_MEDIA_EXT, EXT_IMG, EXT_GIF, EXT_VID, EXT_ZIP,
    MAX_UGOIRA_FRAME_BYTES, MAX_UGOIRA_TOTAL_BYTES, MAX_UGOIRA_FRAMES,
    load_app_config, update_app_config
)
from database import get_file_tags, is_file_favorite, toggle_file_favorite, add_custom_file_tag, remove_file_tag
from utils import (
    load_media_thumbnail, make_thumbnail_rgb, format_size,
    show_in_file_manager, safe_single_shot
)
from i18n import tr, register_language_listener, unregister_language_listener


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


from components import MinimizableDialog, FlowLayout


class LightboxViewerDialog(MinimizableDialog):
    """
    Pro-Grade In-App Media Viewer (Lightbox) with real-pixel Zoom/Fit/Fill/Actual(1:1),
    90° rotation, corner minimap, floating nav overlays, background next/prev preloading,
    collapsible filmstrip, slideshow, clickable tag chips, animated GIF/WebP/Ugoira/Video playback,
    Favorites & Custom Tagging, and focus-safe keyboard shortcuts.
    """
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

    def open_on_pixiv(self):
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        illust_id = extract_pixiv_illust_id(self.file_paths[self.current_idx])
        if illust_id:
            url = f"https://www.pixiv.net/artworks/{illust_id}"
            QDesktopServices.openUrl(QUrl(url))
            self.img_view.show_hud(tr("lb.hud_pixiv", id=illust_id))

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

    def setup_media_bar(self, parent_layout):
        """Constructs sleek media playback controls bar for video and animations."""
        self.media_bar = QFrame()
        self.media_bar.setProperty("class", "media-bar")
        self.media_bar.setStyleSheet("""
            QFrame.media-bar {
                background-color: #14141c;
                border: 1px solid #272733;
                border-radius: 8px;
                padding: 4px 12px;
                margin: 0px 4px 6px 4px;
            }
        """)
        media_layout = QHBoxLayout(self.media_bar)
        media_layout.setContentsMargins(6, 4, 6, 4)
        media_layout.setSpacing(10)

        self.btn_play_pause = QPushButton("⏸")
        self.btn_play_pause.setProperty("class", "action-btn")
        self.btn_play_pause.setToolTip(tr("lb.btn_play_tip"))
        self.btn_play_pause.setStyleSheet("font-size: 14px; min-width: 36px; padding: 4px 8px;")
        self.btn_play_pause.clicked.connect(self.toggle_play_pause)
        media_layout.addWidget(self.btn_play_pause)

        self.lbl_time = QLabel("00:00 / 00:00")
        self.lbl_time.setStyleSheet("font-size: 12px; font-weight: 600; color: #9ca3af; min-width: 95px; font-family: Consolas, monospace;")
        media_layout.addWidget(self.lbl_time)

        self.slider_timeline = QSlider(Qt.Orientation.Horizontal)
        self.slider_timeline.setRange(0, 100)
        self.slider_timeline.setValue(0)
        self.slider_timeline.setStyleSheet("""
            QSlider::groove:horizontal {
                height: 6px;
                background: #272738;
                border-radius: 3px;
            }
            QSlider::sub-page:horizontal {
                background: #3b82f6;
                border-radius: 3px;
            }
            QSlider::handle:horizontal {
                background: #ffffff;
                border: 2px solid #3b82f6;
                width: 14px;
                height: 14px;
                margin: -4px 0;
                border-radius: 7px;
            }
            QSlider::handle:horizontal:hover {
                background: #60a5fa;
            }
        """)
        self.slider_timeline.sliderMoved.connect(self.on_timeline_slider_moved)
        self.slider_timeline.sliderReleased.connect(self.on_timeline_slider_released)
        media_layout.addWidget(self.slider_timeline, 1)

        self.btn_loop = QPushButton(tr("lb.btn_loop"))
        self.btn_loop.setProperty("class", "action-btn")
        self.btn_loop.setToolTip(tr("lb.btn_loop_tip"))
        self.btn_loop.setCheckable(True)
        self.btn_loop.setChecked(True)
        self.btn_loop.setStyleSheet("background-color: #2563eb; color: #ffffff; border-color: #3b82f6; font-size: 11px; padding: 4px 8px;")
        self.btn_loop.clicked.connect(self.toggle_loop)
        media_layout.addWidget(self.btn_loop)

        self.btn_speed = QPushButton("1.0x")
        self.btn_speed.setProperty("class", "action-btn")
        self.btn_speed.setToolTip(tr("lb.btn_speed_tip"))
        self.btn_speed.setStyleSheet("font-size: 11px; padding: 4px 8px; min-width: 44px;")
        self.btn_speed.clicked.connect(self.cycle_speed)
        media_layout.addWidget(self.btn_speed)

        self.volume_container = QWidget()
        vol_layout = QHBoxLayout(self.volume_container)
        vol_layout.setContentsMargins(0, 0, 0, 0)
        vol_layout.setSpacing(6)

        self.btn_mute = QPushButton("🔊")
        self.btn_mute.setProperty("class", "action-btn")
        self.btn_mute.setToolTip(tr("lb.btn_mute_tip"))
        self.btn_mute.setStyleSheet("font-size: 13px; min-width: 32px; padding: 4px 6px;")
        self.btn_mute.clicked.connect(self.toggle_mute)
        vol_layout.addWidget(self.btn_mute)

        self.slider_volume = QSlider(Qt.Orientation.Horizontal)
        self.slider_volume.setRange(0, 100)
        self.slider_volume.setValue(80)
        self.slider_volume.setFixedWidth(70)
        self.slider_volume.setToolTip(tr("lb.vol_tip"))
        self.slider_volume.setStyleSheet("""
            QSlider::groove:horizontal {
                height: 4px;
                background: #272738;
                border-radius: 2px;
            }
            QSlider::sub-page:horizontal {
                background: #10b981;
                border-radius: 2px;
            }
            QSlider::handle:horizontal {
                background: #ffffff;
                border: 2px solid #10b981;
                width: 12px;
                height: 12px;
                margin: -4px 0;
                border-radius: 6px;
            }
        """)
        self.slider_volume.valueChanged.connect(self.on_volume_slider_changed)
        vol_layout.addWidget(self.slider_volume)

        media_layout.addWidget(self.volume_container)

        parent_layout.addWidget(self.media_bar)
        self.media_bar.setVisible(False)

    def setup_sidebar(self):
        sidebar_layout = QVBoxLayout(self.sidebar_frame)
        sidebar_layout.setContentsMargins(16, 16, 16, 16)
        sidebar_layout.setSpacing(10)

        self.lbl_sidebar_title = QLabel(tr("lb.sidebar_title"))
        self.lbl_sidebar_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #60a5fa;")
        sidebar_layout.addWidget(self.lbl_sidebar_title)

        self.lbl_rating_badge = QLabel(tr("lb.rating_unknown"))
        self.lbl_rating_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_rating_badge.setStyleSheet("""
            background-color: #1f2937;
            color: #9ca3af;
            border-radius: 6px;
            padding: 6px;
            font-size: 13px;
            font-weight: bold;
        """)
        sidebar_layout.addWidget(self.lbl_rating_badge)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content_w = QWidget()
        self.content_layout = QVBoxLayout(content_w)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(6)

        self.lbl_filesize = QLabel(tr("lb.filesize_init"))
        self.lbl_filesize.setStyleSheet("color: #d1d5db; font-size: 12px;")
        self.content_layout.addWidget(self.lbl_filesize)

        self.hdr_chars = QLabel(tr("lb.hdr_chars"))
        self.hdr_chars.setProperty("class", "section-hdr")
        self.content_layout.addWidget(self.hdr_chars)
        self.chars_chips_widget = QWidget()
        self.chars_chips_layout = FlowLayout(self.chars_chips_widget, margin=0, h_spacing=5, v_spacing=5)
        self.content_layout.addWidget(self.chars_chips_widget)
        self.lbl_chars = QLabel(tr("common.none"))
        self.lbl_chars.setWordWrap(True)
        self.lbl_chars.setStyleSheet("color: #6b7280; font-size: 12px;")
        self.content_layout.addWidget(self.lbl_chars)

        self.hdr_series = QLabel(tr("lb.hdr_series"))
        self.hdr_series.setProperty("class", "section-hdr")
        self.content_layout.addWidget(self.hdr_series)
        self.series_chips_widget = QWidget()
        self.series_chips_layout = FlowLayout(self.series_chips_widget, margin=0, h_spacing=5, v_spacing=5)
        self.content_layout.addWidget(self.series_chips_widget)
        self.lbl_series = QLabel(tr("common.none"))
        self.lbl_series.setWordWrap(True)
        self.lbl_series.setStyleSheet("color: #6b7280; font-size: 12px;")
        self.content_layout.addWidget(self.lbl_series)

        self.hdr_custom = QLabel(tr("lb.hdr_custom"))
        self.hdr_custom.setProperty("class", "section-hdr")
        self.content_layout.addWidget(self.hdr_custom)
        self.custom_chips_widget = QWidget()
        self.custom_chips_layout = FlowLayout(self.custom_chips_widget, margin=0, h_spacing=5, v_spacing=5)
        self.content_layout.addWidget(self.custom_chips_widget)
        self.lbl_custom_tags = QLabel(tr("lb.none_ital"))
        self.lbl_custom_tags.setWordWrap(True)
        self.lbl_custom_tags.setStyleSheet("color: #6b7280; font-size: 12px;")
        self.content_layout.addWidget(self.lbl_custom_tags)

        self.hdr_tags = QLabel(tr("lb.hdr_tags"))
        self.hdr_tags.setProperty("class", "section-hdr")
        self.content_layout.addWidget(self.hdr_tags)
        self.general_chips_widget = QWidget()
        self.general_chips_layout = FlowLayout(self.general_chips_widget, margin=0, h_spacing=4, v_spacing=4)
        self.content_layout.addWidget(self.general_chips_widget)
        self.lbl_tags = QLabel(tr("common.none"))
        self.lbl_tags.setWordWrap(True)
        self.lbl_tags.setStyleSheet("color: #6b7280; font-size: 11px;")
        self.content_layout.addWidget(self.lbl_tags)

        self.content_layout.addStretch()
        scroll.setWidget(content_w)
        sidebar_layout.addWidget(scroll, 1)

        # Add Custom Tag Input Row
        custom_tag_row = QHBoxLayout()
        custom_tag_row.setSpacing(6)
        self.input_custom_tag = QLineEdit()
        self.input_custom_tag.setPlaceholderText(tr("lb.custom_tag_ph"))
        self.input_custom_tag.setStyleSheet("""
            QLineEdit {
                background-color: #1e1e2a;
                color: #f3f4f6;
                border: 1px solid #323244;
                border-radius: 6px;
                padding: 5px 8px;
                font-size: 12px;
            }
            QLineEdit:focus { border-color: #3b82f6; }
        """)
        self.input_custom_tag.returnPressed.connect(self.on_add_custom_tag)
        self.btn_add_tag = QPushButton(tr("lb.btn_add"))
        self.btn_add_tag.setProperty("class", "action-btn")
        self.btn_add_tag.clicked.connect(self.on_add_custom_tag)
        custom_tag_row.addWidget(self.input_custom_tag, 1)
        custom_tag_row.addWidget(self.btn_add_tag)
        sidebar_layout.addLayout(custom_tag_row)

        # Action Buttons
        self.btn_copy_tags = QPushButton(tr("lb.btn_copy_tags"))
        self.btn_copy_tags.setProperty("class", "action-btn")
        self.btn_copy_tags.clicked.connect(self.copy_tags)
        sidebar_layout.addWidget(self.btn_copy_tags)

        self.btn_explorer = QPushButton(tr("lb.btn_explorer"))
        self.btn_explorer.setProperty("class", "action-btn")
        self.btn_explorer.clicked.connect(self.open_explorer)
        sidebar_layout.addWidget(self.btn_explorer)

    def toggle_current_favorite(self):
        """Toggles favorite status for the currently displayed file."""
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        path = self.file_paths[self.current_idx]
        is_fav = toggle_file_favorite(self.db_file, path)
        self._update_favorite_button_ui(is_fav)
        self.img_view.show_hud(tr("lb.hud_fav_on") if is_fav else tr("lb.hud_fav_off"))

    def _update_favorite_button_ui(self, is_fav: bool):
        if not hasattr(self, 'btn_favorite') or not self.btn_favorite:
            return
        if is_fav:
            self.btn_favorite.setText(tr("lb.btn_fav_on"))
            self.btn_favorite.setStyleSheet("""
                background-color: #b45309;
                color: #fef3c7;
                border: 1px solid #f59e0b;
                border-radius: 6px;
                padding: 5px 10px;
                font-weight: bold;
                font-size: 12px;
            """)
        else:
            self.btn_favorite.setText(tr("lb.btn_fav_off"))
            self.btn_favorite.setStyleSheet("")

    def on_add_custom_tag(self):
        """Adds a custom user tag to the current file and refreshes metadata."""
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        raw_tag = self.input_custom_tag.text().strip()
        if not raw_tag:
            return
        path = self.file_paths[self.current_idx]
        if add_custom_file_tag(self.db_file, path, raw_tag):
            self.input_custom_tag.clear()
            self.load_metadata(path)
            self.img_view.show_hud(tr("lb.hud_tag_add", tag=raw_tag))

    def on_remove_custom_tag(self, tag_name: str):
        """Removes a custom tag from the current file and refreshes metadata."""
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        path = self.file_paths[self.current_idx]
        if remove_file_tag(self.db_file, path, tag_name):
            self.load_metadata(path)
            self.img_view.show_hud(tr("lb.hud_tag_del", tag=tag_name))

    def _emit_tag_search(self, query: str):
        """Emits tag search query back to main window and closes Lightbox smoothly."""
        self.tag_search_requested.emit(query)
        self.accept()

    def stop_all_playback(self):
        """Immediately stops all audio, video, movie, and timer playback."""
        if hasattr(self, 'media_player') and self.media_player:
            try:
                self.media_player.stop()
                self.media_player.setSource(QUrl())
            except Exception:
                pass
        if hasattr(self, 'current_movie') and self.current_movie:
            try:
                self.current_movie.stop()
            except Exception:
                pass
            self.current_movie = None
        if hasattr(self, 'ugoira_timer') and self.ugoira_timer:
            try:
                self.ugoira_timer.stop()
                self.ugoira_timer.deleteLater()
            except Exception:
                pass
            self.ugoira_timer = None
        self.ugoira_frames = []
        if hasattr(self, 'cv2_timer') and self.cv2_timer:
            try:
                self.cv2_timer.stop()
                self.cv2_timer.deleteLater()
            except Exception:
                pass
            self.cv2_timer = None
        if hasattr(self, 'cv2_cap') and self.cv2_cap:
            try:
                self.cv2_cap.release()
            except Exception:
                pass
            self.cv2_cap = None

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

    def load_ugoira_frames(self, zip_path):
        """Extracts and parses animation frames and delay metadata from Pixiv Ugoira archives with Zip Bomb protection."""
        import zipfile
        import json
        try:
            with zipfile.ZipFile(zip_path, 'r') as z:
                names = z.namelist()
                frame_delays = {}
                for meta_name in ['animation.json', 'ugoira.json']:
                    if meta_name in names:
                        try:
                            info = z.getinfo(meta_name)
                            if info.file_size <= 5 * 1024 * 1024:
                                meta = json.loads(z.read(meta_name).decode('utf-8'))
                                for item in meta.get('frames', []):
                                    if 'file' in item:
                                        frame_delays[item['file']] = item.get('delay', 100)
                        except Exception:
                            pass
                        break

                img_names = sorted([
                    f for f in names
                    if os.path.splitext(f)[1].lower() in EXT_IMG
                    and not os.path.basename(f).startswith('.')
                    and not f.startswith('__MACOSX')
                ])[:MAX_UGOIRA_FRAMES]
                if not img_names:
                    return []

                frames = []
                total_bytes = 0
                for f in img_names:
                    try:
                        zinfo = z.getinfo(f)
                        if zinfo.file_size > MAX_UGOIRA_FRAME_BYTES:
                            continue
                        total_bytes += zinfo.file_size
                        if total_bytes > MAX_UGOIRA_TOTAL_BYTES:
                            break
                    except KeyError:
                        continue
                    data = z.read(f)
                    qimg = QImage.fromData(data)
                    if not qimg.isNull():
                        pix = QPixmap.fromImage(qimg)
                        raw_delay = frame_delays.get(f, frame_delays.get(os.path.basename(f), 100))
                        try:
                            delay = int(raw_delay) if raw_delay is not None else 100
                        except (TypeError, ValueError):
                            delay = 100
                        frames.append((pix, max(15, delay)))
                return frames
        except Exception as e:
            logging.error(f"Error loading ugoira {zip_path}: {e}")
            return []

    def start_ugoira_timer(self, delay_ms):
        if not self.ugoira_frames:
            return
        if not self.ugoira_timer:
            self.ugoira_timer = QTimer(self)
            self.ugoira_timer.setSingleShot(True)
            self.ugoira_timer.timeout.connect(self.on_ugoira_tick)
        speed = self.SPEEDS[self.speed_idx]
        interval = max(10, int(delay_ms / speed))
        self.ugoira_timer.start(interval)

    def on_ugoira_tick(self):
        if not self.ugoira_frames or self.current_media_type != 'ANIMATION':
            return
        next_idx = self.ugoira_idx + 1
        if next_idx >= len(self.ugoira_frames):
            if not self.is_looping:
                self.btn_play_pause.setText("▶")
                return
            next_idx = 0
        self.ugoira_idx = next_idx
        pix, delay = self.ugoira_frames[self.ugoira_idx]
        self.img_view.update_frame_pixmap(pix)
        if not self.slider_timeline.isSliderDown():
            self.slider_timeline.blockSignals(True)
            self.slider_timeline.setValue(self.ugoira_idx)
            self.slider_timeline.blockSignals(False)
        self.lbl_time.setText(tr("lb.frame_fmt", cur=self.ugoira_idx + 1, total=len(self.ugoira_frames)))
        self.start_ugoira_timer(delay)

    def on_movie_frame_changed(self, frame_num):
        if not self.current_movie or self.current_media_type != 'ANIMATION':
            return
        pix = self.current_movie.currentPixmap()
        if pix and not pix.isNull():
            self.img_view.update_frame_pixmap(pix)
        total = self.current_movie.frameCount()
        if total > 0:
            if not self.slider_timeline.isSliderDown():
                self.slider_timeline.blockSignals(True)
                self.slider_timeline.setValue(frame_num)
                self.slider_timeline.blockSignals(False)
            self.lbl_time.setText(tr("lb.frame_fmt", cur=frame_num + 1, total=total))
            if not self.is_looping and frame_num >= total - 1:
                self.current_movie.setPaused(True)
                self.btn_play_pause.setText("▶")
        else:
            self.lbl_time.setText(tr("lb.frame_only", cur=frame_num + 1))

    def on_player_position_changed(self, pos_ms):
        if self.current_media_type != 'VIDEO':
            return
        if not self.slider_timeline.isSliderDown():
            self.slider_timeline.blockSignals(True)
            self.slider_timeline.setValue(pos_ms)
            self.slider_timeline.blockSignals(False)
        dur_ms = self.media_player.duration()
        self.lbl_time.setText(f"{format_time_ms(pos_ms)} / {format_time_ms(dur_ms)}")

    def on_player_duration_changed(self, dur_ms):
        if self.current_media_type != 'VIDEO':
            return
        if dur_ms > 0:
            self.slider_timeline.setRange(0, dur_ms)
            pos_ms = self.media_player.position()
            self.lbl_time.setText(f"{format_time_ms(pos_ms)} / {format_time_ms(dur_ms)}")
            if self.current_video_res:
                self.lbl_resolution.setText(f"{self.current_video_res} • {format_time_ms(dur_ms)}")

    def on_player_playback_state_changed(self, state):
        if self.current_media_type != 'VIDEO':
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self.btn_play_pause.setText("⏸")
        else:
            self.btn_play_pause.setText("▶")

    def on_player_media_status_changed(self, status):
        if self.current_media_type != 'VIDEO':
            return
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self.is_looping:
                self.media_player.setPosition(0)
                self.media_player.play()
            else:
                self.btn_play_pause.setText("▶")

    def on_player_error(self, error, error_string):
        if self.current_media_type != 'VIDEO':
            return
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        path = self.file_paths[self.current_idx]
        if os.path.splitext(path)[1].lower() not in EXT_VID:
            return
        logging.warning(f"QMediaPlayer error: {error_string} ({error}), attempting OpenCV fallback...")
        self.start_cv2_video_playback(path)

    def start_cv2_video_playback(self, path):
        if not cv2:
            return
        try:
            self.stop_all_playback()
            self.cv2_cap = cv2.VideoCapture(path)
            if not self.cv2_cap.isOpened():
                try:
                    self.cv2_cap.release()
                except Exception:
                    pass
                self.cv2_cap = None
                self.display_stack.setCurrentIndex(0)
                self.img_view.setText(tr("lb.cant_video"))
                return
            fps = self.cv2_cap.get(cv2.CAP_PROP_FPS) or 30.0
            if fps <= 0 or fps > 240:
                fps = 30.0
            self.cv2_fps = fps
            self.cv2_total_frames = int(self.cv2_cap.get(cv2.CAP_PROP_FRAME_COUNT))
            self.cv2_curr_frame = 0

            self.current_media_type = 'VIDEO'
            self.display_stack.setCurrentIndex(0)
            self.media_bar.setVisible(True)
            self.volume_container.setVisible(False)

            ret, frame = self.cv2_cap.read()
            if ret:
                h, w, ch = frame.shape
                bytes_per_line = ch * w
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                qimg = QImage(rgb.data, w, h, bytes_per_line, QImage.Format.Format_RGB888)
                pix = QPixmap.fromImage(qimg.copy())
                self.img_view.set_image(pix)
                self.lbl_resolution.setText(f"{w} × {h} • {fps:.1f} fps (CV2)")

            if self.cv2_total_frames > 0:
                self.slider_timeline.setRange(0, self.cv2_total_frames - 1)
                self.slider_timeline.setValue(0)

            interval_ms = max(10, int(1000 / (self.cv2_fps * self.SPEEDS[self.speed_idx])))
            self.cv2_timer = QTimer(self)
            self.cv2_timer.timeout.connect(self.on_cv2_tick)
            self.cv2_timer.start(interval_ms)
            self.btn_play_pause.setText("⏸")
        except Exception as e:
            logging.error(f"Error in cv2 fallback: {e}")

    def on_cv2_tick(self):
        if not self.cv2_cap or not self.cv2_cap.isOpened():
            return
        ret, frame = self.cv2_cap.read()
        if not ret:
            if self.is_looping:
                self.cv2_cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                self.cv2_curr_frame = 0
                ret, frame = self.cv2_cap.read()
                if not ret:
                    self.cv2_timer.stop()
                    return
            else:
                self.cv2_timer.stop()
                self.btn_play_pause.setText("▶")
                return

        self.cv2_curr_frame += 1
        h, w, ch = frame.shape
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
        pix = QPixmap.fromImage(qimg.copy())
        self.img_view.update_frame_pixmap(pix)
        if not self.slider_timeline.isSliderDown():
            self.slider_timeline.setValue(self.cv2_curr_frame)
        dur_sec = (self.cv2_total_frames / self.cv2_fps) if self.cv2_fps > 0 else 0
        curr_sec = (self.cv2_curr_frame / self.cv2_fps) if self.cv2_fps > 0 else 0
        self.lbl_time.setText(f"{format_time_ms(int(curr_sec * 1000))} / {format_time_ms(int(dur_sec * 1000))}")

    def on_timeline_slider_moved(self, val):
        if self.current_media_type == 'VIDEO':
            if hasattr(self, 'cv2_timer') and self.cv2_cap:
                dur_sec = (self.cv2_total_frames / self.cv2_fps) if self.cv2_fps > 0 else 0
                curr_sec = (val / self.cv2_fps) if self.cv2_fps > 0 else 0
                self.lbl_time.setText(f"{format_time_ms(int(curr_sec * 1000))} / {format_time_ms(int(dur_sec * 1000))}")
            else:
                dur_ms = self.media_player.duration()
                self.lbl_time.setText(f"{format_time_ms(val)} / {format_time_ms(dur_ms)}")
        elif self.current_media_type == 'ANIMATION':
            if self.current_movie:
                total = self.current_movie.frameCount()
                self.lbl_time.setText(tr("lb.frame_fmt", cur=val + 1, total=total) if total > 0 else tr("lb.frame_only", cur=val + 1))
            elif self.ugoira_frames:
                self.lbl_time.setText(tr("lb.frame_fmt", cur=val + 1, total=len(self.ugoira_frames)))

    def on_timeline_slider_released(self):
        val = self.slider_timeline.value()
        if self.current_media_type == 'VIDEO':
            if hasattr(self, 'cv2_timer') and self.cv2_cap:
                self.cv2_cap.set(cv2.CAP_PROP_POS_FRAMES, val)
                self.cv2_curr_frame = val
                ret, frame = self.cv2_cap.read()
                if ret:
                    h, w, ch = frame.shape
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
                    self.img_view.update_frame_pixmap(QPixmap.fromImage(qimg.copy()))
            else:
                self.media_player.setPosition(val)
        elif self.current_media_type == 'ANIMATION':
            if self.current_movie:
                self.current_movie.jumpToFrame(val)
                pix = self.current_movie.currentPixmap()
                if not pix.isNull():
                    self.img_view.update_frame_pixmap(pix)
            elif self.ugoira_frames:
                self.ugoira_idx = max(0, min(val, len(self.ugoira_frames) - 1))
                self.img_view.update_frame_pixmap(self.ugoira_frames[self.ugoira_idx][0])

    def toggle_play_pause(self):
        if self.current_media_type == 'VIDEO':
            if hasattr(self, 'cv2_timer') and self.cv2_timer:
                if self.cv2_timer.isActive():
                    self.cv2_timer.stop()
                    self.btn_play_pause.setText("▶")
                else:
                    if self.cv2_cap and self.cv2_total_frames > 0 and self.cv2_curr_frame >= self.cv2_total_frames - 1:
                        self.cv2_cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        self.cv2_curr_frame = 0
                    interval_ms = max(10, int(1000 / (self.cv2_fps * self.SPEEDS[self.speed_idx])))
                    self.cv2_timer.start(interval_ms)
                    self.btn_play_pause.setText("⏸")
            elif self.media_player:
                if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                    self.media_player.pause()
                else:
                    if self.media_player.position() >= self.media_player.duration() and self.media_player.duration() > 0:
                        self.media_player.setPosition(0)
                    self.media_player.play()
        elif self.current_media_type == 'ANIMATION':
            if self.current_movie:
                if self.current_movie.state() == QMovie.MovieState.Running:
                    self.current_movie.setPaused(True)
                    self.btn_play_pause.setText("▶")
                else:
                    if self.current_movie.currentFrameNumber() >= self.current_movie.frameCount() - 1 and self.current_movie.frameCount() > 1:
                        self.current_movie.jumpToFrame(0)
                    self.current_movie.setPaused(False)
                    self.btn_play_pause.setText("⏸")
            elif self.ugoira_timer:
                if self.ugoira_timer.isActive():
                    self.ugoira_timer.stop()
                    self.btn_play_pause.setText("▶")
                else:
                    if self.ugoira_frames and self.ugoira_idx >= len(self.ugoira_frames) - 1:
                        self.ugoira_idx = 0
                        self.img_view.update_frame_pixmap(self.ugoira_frames[0][0])
                        self.slider_timeline.setValue(0)
                        self.lbl_time.setText(tr("lb.frame_fmt", cur=1, total=len(self.ugoira_frames)))
                    delay = self.ugoira_frames[self.ugoira_idx][1] if self.ugoira_frames else 100
                    self.start_ugoira_timer(delay)
                    self.btn_play_pause.setText("⏸")

    def on_space_pressed(self):
        if self.current_media_type in ('VIDEO', 'ANIMATION'):
            self.toggle_play_pause()
        else:
            self.show_next_image()

    def toggle_loop(self):
        self.is_looping = not self.is_looping
        self.btn_loop.setChecked(self.is_looping)
        if self.is_looping:
            self.btn_loop.setStyleSheet("background-color: #2563eb; color: #ffffff; border-color: #3b82f6; font-size: 11px; padding: 4px 8px;")
        else:
            self.btn_loop.setStyleSheet("background-color: #1f1f2b; color: #9ca3af; border-color: #323244; font-size: 11px; padding: 4px 8px;")

        if self.current_media_type == 'VIDEO' and self.media_player:
            self.media_player.setLoops(QMediaPlayer.Loops.Infinite if self.is_looping else 1)

    def cycle_speed(self):
        self.speed_idx = (self.speed_idx + 1) % len(self.SPEEDS)
        speed = self.SPEEDS[self.speed_idx]
        self.btn_speed.setText(f"{speed}x")

        if self.current_media_type == 'VIDEO':
            if hasattr(self, 'cv2_timer') and self.cv2_timer and self.cv2_timer.isActive():
                interval_ms = max(10, int(1000 / (self.cv2_fps * speed)))
                self.cv2_timer.setInterval(interval_ms)
            elif hasattr(self, 'media_player') and self.media_player:
                self.media_player.setPlaybackRate(speed)
        elif self.current_media_type == 'ANIMATION':
            if self.current_movie:
                self.current_movie.setSpeed(int(speed * 100))
            elif self.ugoira_timer and self.ugoira_timer.isActive():
                delay = self.ugoira_frames[self.ugoira_idx][1] if self.ugoira_frames else 100
                self.ugoira_timer.setInterval(max(10, int(delay / speed)))

    def toggle_mute(self):
        if hasattr(self, 'audio_output') and self.audio_output:
            new_muted = not self.audio_output.isMuted()
            self.audio_output.setMuted(new_muted)
            self.update_volume_ui()

    def volume_up(self):
        if self.current_media_type == 'VIDEO':
            val = min(100, self.slider_volume.value() + 5)
            self.slider_volume.setValue(val)

    def volume_down(self):
        if self.current_media_type == 'VIDEO':
            val = max(0, self.slider_volume.value() - 5)
            self.slider_volume.setValue(val)

    def on_volume_slider_changed(self, val):
        if hasattr(self, 'audio_output') and self.audio_output:
            if self.audio_output.isMuted() and val > 0:
                self.audio_output.setMuted(False)
            self.audio_output.setVolume(val / 100.0)
            self.update_volume_ui()

    def update_volume_ui(self):
        if not hasattr(self, 'audio_output') or not self.audio_output:
            return
        is_muted = self.audio_output.isMuted()
        vol = int(self.audio_output.volume() * 100)
        if is_muted or vol == 0:
            self.btn_mute.setText("🔇")
            self.btn_mute.setToolTip(tr("lb.btn_unmute_tip"))
        elif vol < 50:
            self.btn_mute.setText("🔉")
            self.btn_mute.setToolTip(tr("lb.btn_only_mute_tip"))
        else:
            self.btn_mute.setText("🔊")
            self.btn_mute.setToolTip(tr("lb.btn_only_mute_tip"))

    def _populate_tag_chips(self, host_widget, flow_layout, fallback_label, items, prefix, bg_hex, border_hex, text_hex, removable=False, max_items=35):
        flow_layout.clear_widgets()
        valid = [it for it in (items or []) if it and str(it[0]) != "__none__"]
        if not valid:
            host_widget.setVisible(False)
            fallback_label.setVisible(True)
            return

        host_widget.setVisible(True)
        fallback_label.setVisible(False)
        chip_css = (
            f"QPushButton {{ background-color: {bg_hex}; border: 1px solid {border_hex}; "
            f"border-radius: 10px; padding: 2px 8px; color: {text_hex}; font-size: 11px; font-weight: 600; }}"
            f"QPushButton:hover {{ border: 1px solid #ffffff; color: #ffffff; }}"
        )
        del_css = (
            "QPushButton { background-color: #78350f; border: 1px solid #f59e0b; border-left: none; "
            "border-top-right-radius: 10px; border-bottom-right-radius: 10px; padding: 2px 6px; "
            "color: #fde68a; font-size: 11px; font-weight: bold; }"
            "QPushButton:hover { background-color: #dc2626; border-color: #ef4444; color: #ffffff; }"
        )

        for entry in valid[:max_items]:
            tag_name = str(entry[0])
            conf = entry[1] if len(entry) > 1 else None
            disp = tag_name.replace("_", " ")
            if prefix in ("char:", "series:"):
                disp = disp.title()
            tip = tr("lb.chip_tip", query=f"{prefix}{tag_name}")
            if isinstance(conf, (int, float)) and not removable:
                tip += f" ({int(conf * 100)}%)"

            if removable:
                pair = QWidget(host_widget)
                pl = QHBoxLayout(pair)
                pl.setContentsMargins(0, 0, 0, 0)
                pl.setSpacing(0)
                btn_tag = QPushButton(f"#{disp}", pair)
                btn_tag.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_tag.setToolTip(tip)
                btn_tag.setStyleSheet(
                    f"QPushButton {{ background-color: {bg_hex}; border: 1px solid {border_hex}; "
                    f"border-top-left-radius: 10px; border-bottom-left-radius: 10px; padding: 2px 7px; "
                    f"color: {text_hex}; font-size: 11px; font-weight: 600; }}"
                    f"QPushButton:hover {{ border: 1px solid #ffffff; color: #ffffff; }}"
                )
                btn_tag.clicked.connect(lambda _c=False, q=f"{prefix}{tag_name}": self._emit_tag_search(q))
                btn_del = QPushButton("×", pair)
                btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_del.setToolTip(tr("lb.del_chip_tip", tag=tag_name))
                btn_del.setStyleSheet(del_css)
                btn_del.clicked.connect(lambda _c=False, t=tag_name: self.on_remove_custom_tag(t))
                pl.addWidget(btn_tag)
                pl.addWidget(btn_del)
                pair.adjustSize()
                flow_layout.addWidget(pair)
            else:
                btn = QPushButton(disp, host_widget)
                btn.setAutoDefault(False)
                btn.setDefault(False)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.setToolTip(tip)
                btn.setStyleSheet(chip_css)
                btn.adjustSize()
                btn.clicked.connect(lambda _c=False, q=f"{prefix}{tag_name}": self._emit_tag_search(q))
                flow_layout.addWidget(btn)

        flow_layout.activate()
        host_widget.updateGeometry()

    def load_metadata(self, path):
        """Fetches AI tags, character, series, favorite, and custom tag metadata from SQLite database."""
        tags_info = get_file_tags(self.db_file, path)
        is_fav = bool(tags_info.get('is_favorite')) if tags_info else is_file_favorite(self.db_file, path)
        self._update_favorite_button_ui(is_fav)

        custom_list = tags_info.get('custom', []) if tags_info else []
        if hasattr(self, 'lbl_custom_tags'):
            if custom_list:
                self.lbl_custom_tags.setText(", ".join([f"<b>#{html.escape(str(c[0]))}</b>" for c in custom_list]))
            else:
                self.lbl_custom_tags.setText(tr("lb.none_ital"))
        if hasattr(self, 'custom_chips_layout'):
            self._populate_tag_chips(
                self.custom_chips_widget, self.custom_chips_layout, self.lbl_custom_tags,
                custom_list, "tag:", "#78350f", "#f59e0b", "#fef3c7", removable=True, max_items=20
            )

        if not tags_info or not tags_info.get('all'):
            self.lbl_rating_badge.setText(tr("lb.rating_not_scanned"))
            self.lbl_rating_badge.setStyleSheet("background-color: #1f2937; color: #9ca3af; border-radius: 6px; padding: 6px; font-weight: bold;")
            self.lbl_chars.setText(tr("lb.none_ai"))
            self.lbl_series.setText(tr("lb.none_ital"))
            self.lbl_tags.setText(tr("lb.none_ital"))
            if hasattr(self, 'chars_chips_layout'):
                self._populate_tag_chips(self.chars_chips_widget, self.chars_chips_layout, self.lbl_chars, [], "char:", "#312e81", "#6366f1", "#e0e7ff")
                self._populate_tag_chips(self.series_chips_widget, self.series_chips_layout, self.lbl_series, [], "series:", "#064e3b", "#10b981", "#d1fae5")
                self._populate_tag_chips(self.general_chips_widget, self.general_chips_layout, self.lbl_tags, [], "tag:", "#1f2937", "#4b5563", "#e5e7eb")
            self.current_tags = [c[0] for c in custom_list]
            return

        has_rating = bool(tags_info) and any(cat in (5, 9) for _, cat, _ in tags_info.get('all', []))
        if not has_rating:
            self.lbl_rating_badge.setText(tr("lb.rating_not_scanned"))
            self.lbl_rating_badge.setStyleSheet("background-color: #1f2937; color: #9ca3af; border-radius: 6px; padding: 6px; font-weight: bold;")
        else:
            rating = tags_info.get('rating', 'unknown')
            if rating == 'general':
                self.lbl_rating_badge.setText(tr("lb.rating_general"))
                self.lbl_rating_badge.setStyleSheet("background-color: #064e3b; color: #34d399; border-radius: 6px; padding: 6px; font-weight: bold;")
            elif rating in ('sensitive', 'ecchi'):
                self.lbl_rating_badge.setText(tr("lb.rating_sensitive"))
                self.lbl_rating_badge.setStyleSheet("background-color: #78350f; color: #fbbf24; border-radius: 6px; padding: 6px; font-weight: bold;")
            elif rating in ('questionable', 'explicit', 'r18'):
                self.lbl_rating_badge.setText(tr("lb.rating_explicit"))
                self.lbl_rating_badge.setStyleSheet("background-color: #7f1d1d; color: #f87171; border-radius: 6px; padding: 6px; font-weight: bold;")
            else:
                self.lbl_rating_badge.setText(tr("lb.rating_fmt", rating=html.escape(str(rating).upper())))
                self.lbl_rating_badge.setStyleSheet("background-color: #1f2937; color: #9ca3af; border-radius: 6px; padding: 6px; font-weight: bold;")

        chars = tags_info.get('characters', [])
        if chars:
            c_lines = [f"• <b>{html.escape(c[0].replace('_', ' ').title())}</b> ({int(c[1]*100)}%)" for c in chars]
            self.lbl_chars.setText("<br>".join(c_lines))
        else:
            self.lbl_chars.setText(tr("lb.none_detected"))
        if hasattr(self, 'chars_chips_layout'):
            self._populate_tag_chips(
                self.chars_chips_widget, self.chars_chips_layout, self.lbl_chars,
                chars, "char:", "#312e81", "#6366f1", "#e0e7ff", max_items=16
            )

        series = tags_info.get('series', [])
        if series:
            s_lines = [f"• <b>{html.escape(s[0].replace('_', ' ').title())}</b> ({int(s[1]*100)}%)" for s in series]
            self.lbl_series.setText("<br>".join(s_lines))
        else:
            self.lbl_series.setText(tr("lb.none_detected"))
        if hasattr(self, 'series_chips_layout'):
            self._populate_tag_chips(
                self.series_chips_widget, self.series_chips_layout, self.lbl_series,
                series, "series:", "#064e3b", "#10b981", "#d1fae5", max_items=10
            )

        custom_names = {str(c[0]) for c in custom_list}
        gen = [g for g in tags_info.get('general', []) if str(g[0]) not in custom_names]
        if gen:
            gen_names = [f"{html.escape(str(g[0]))} ({int(g[1]*100)}%)" for g in gen[:40]]
            self.lbl_tags.setText(", ".join(gen_names))
        else:
            self.lbl_tags.setText(tr("lb.none_ital"))
        if hasattr(self, 'general_chips_layout'):
            self._populate_tag_chips(
                self.general_chips_widget, self.general_chips_layout, self.lbl_tags,
                gen, "tag:", "#1f2937", "#4b5563", "#e5e7eb", max_items=35
            )

        self.current_tags = [t[0] for t in tags_info.get('all', []) if t[0] not in ('__none__', 'favorite')]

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

    def load_saved_bg_mode(self) -> str:
        """Loads saved background mode preference from config.json."""
        try:
            cfg = load_app_config()
            val = cfg.get('lightbox_bg_mode', 'AUTO')
            if val in ('AUTO', 'WHITE', 'DARK'):
                return val
        except Exception:
            pass
        return 'AUTO'

    def save_bg_mode(self, mode: str):
        """Saves background mode preference to config.json atomically."""
        try:
            update_app_config({'lightbox_bg_mode': mode})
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

    def toggle_sidebar(self):
        self.sidebar_frame.setVisible(not self.sidebar_frame.isVisible())
        QTimer.singleShot(0, self._reposition_floating_nav)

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

    def copy_tags(self):
        """Copies all AI tags to system clipboard."""
        if hasattr(self, 'current_tags') and self.current_tags:
            tag_str = ", ".join(self.current_tags)
            QApplication.clipboard().setText(tag_str)
            self.btn_copy_tags.setText(tr("lb.btn_copied"))
            safe_single_shot(1500, self.btn_copy_tags, lambda: self.btn_copy_tags.setText(tr("lb.btn_copy_tags")))

    def open_explorer(self):
        """Selects current file in Windows File Explorer or native file manager."""
        if self.file_paths and 0 <= self.current_idx < len(self.file_paths):
            p = self.file_paths[self.current_idx]
            if show_in_file_manager(p):
                if hasattr(self, 'btn_explorer') and self.btn_explorer:
                    self.btn_explorer.setText(tr("lb.btn_opening"))
                    safe_single_shot(1200, self.btn_explorer, lambda: self.btn_explorer.setText(tr("lb.btn_explorer")))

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
