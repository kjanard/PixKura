"""Virtual O(1) thumbnail grid view and item delegate."""
import base64
import hashlib
import os
import re
import secrets
import sqlite3
from urllib.parse import parse_qs, urlparse

import requests
from PyQt6.QtCore import (
    QEvent, QModelIndex, QPoint, QRect, QRectF, QSize, Qt, QThread,
    QThreadPool, QTimer, QUrl, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import (
    QBrush, QColor, QDesktopServices, QIcon, QImage, QPainter, QPainterPath,
    QPen, QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractItemView, QAbstractScrollArea, QApplication, QButtonGroup,
    QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QGroupBox,
    QHBoxLayout, QLabel, QLayout, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QProgressBar, QPushButton, QRadioButton, QScrollArea,
    QSizePolicy, QSlider, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QTextEdit, QToolTip, QVBoxLayout, QWidget,
)

from pixkura.core.config import AppConfig, DB_FILE
from pixkura.core.i18n import tr
from pixkura.core.utils import (
    format_size, format_timestamp, get_file_ctime, safe_single_shot,
    show_in_file_manager,
)

class ThumbnailItemDelegate(QStyledItemDelegate):
    """
    Custom high-DPI gallery item delegate that smoothly scales thumbnails across
    the entire 120px-320px zoom range (including upscaling 240px cached covers cleanly)
    and guarantees a crisp, always-visible 2-line title below every thumbnail.
    """
    def __init__(self, parent=None, thumb_size=180):
        super().__init__(parent)
        self.thumb_size = int(thumb_size)

    def set_thumb_size(self, size: int):
        self.thumb_size = max(120, min(320, int(size)))

    def sizeHint(self, option, index):
        s = self.thumb_size
        return QSize(s + 16, s + 56)

    def paint(self, painter: QPainter, option, index, is_checked: bool = False, show_checkbox: bool = False):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        s = self.thumb_size
        cell = option.rect
        card = cell.adjusted(3, 3, -3, -3)

        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hover = bool(option.state & QStyle.StateFlag.State_MouseOver)

        # Card background & hover/selection highlight
        path = QPainterPath()
        path.addRoundedRect(QRectF(card), 8.0, 8.0)
        if is_checked:
            painter.fillPath(path, QBrush(QColor("#172554")))
            painter.setPen(QPen(QColor("#3b82f6"), 2.0))
            painter.drawPath(path)
        elif is_selected:
            painter.fillPath(path, QBrush(QColor("#1e3a8a")))
            painter.setPen(QPen(QColor("#60a5fa"), 1.5))
            painter.drawPath(path)
        elif is_hover:
            painter.fillPath(path, QBrush(QColor("#20202a")))
            painter.setPen(QPen(QColor("#3b82f6"), 1.2))
            painter.drawPath(path)
        else:
            painter.fillPath(path, QBrush(QColor("#17171d")))
            painter.setPen(QPen(QColor("#23232c"), 1.0))
            painter.drawPath(path)

        # Thumbnail square area
        img_side = min(s, card.width() - 10)
        img_x = card.left() + (card.width() - img_side) // 2
        img_y = card.top() + 5
        img_rect = QRect(img_x, img_y, img_side, img_side)

        icon = index.data(Qt.ItemDataRole.DecorationRole)
        pm = QPixmap()
        if isinstance(icon, QIcon) and not icon.isNull():
            avail = icon.availableSizes()
            src_sz = max(avail, key=lambda sz: sz.width() * sz.height()) if avail else QSize(240, 240)
            pm = icon.pixmap(src_sz)
        elif isinstance(icon, QPixmap) and not icon.isNull():
            pm = icon
        elif isinstance(icon, QImage) and not icon.isNull():
            pm = QPixmap.fromImage(icon)
        if not pm.isNull():
            # Preserve aspect ratio while scaling smoothly up OR down to fill img_rect
            scaled_sz = pm.size().scaled(img_side, img_side, Qt.AspectRatioMode.KeepAspectRatio)
            dx = img_rect.left() + (img_side - scaled_sz.width()) // 2
            dy = img_rect.top() + (img_side - scaled_sz.height()) // 2
            target_rect = QRect(dx, dy, scaled_sz.width(), scaled_sz.height())
            clip_path = QPainterPath()
            clip_path.addRoundedRect(QRectF(target_rect), 5.0, 5.0)
            painter.save()
            painter.setClipPath(clip_path)
            painter.drawPixmap(target_rect, pm)
            painter.restore()

        # Multi-Select Checkbox Badge (top-right corner so it NEVER collides with top-left GIF/Play badges)
        if is_checked or show_checkbox:
            cb_size = 22
            cb_rect = QRectF(card.right() - cb_size - 7, card.top() + 8, cb_size, cb_size)
            cb_path = QPainterPath()
            cb_path.addRoundedRect(cb_rect, 6.0, 6.0)
            if is_checked:
                painter.fillPath(cb_path, QBrush(QColor("#2563eb")))
                painter.setPen(QPen(QColor("#93c5fd"), 1.5))
                painter.drawPath(cb_path)
                chk_pen = QPen(QColor("#ffffff"), 2.3)
                chk_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                chk_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(chk_pen)
                x0, y0 = cb_rect.left(), cb_rect.top()
                chk = QPainterPath()
                chk.moveTo(x0 + 5.5, y0 + 11.5)
                chk.lineTo(x0 + 9.5, y0 + 15.5)
                chk.lineTo(x0 + 16.8, y0 + 6.8)
                painter.drawPath(chk)
            else:
                painter.fillPath(cb_path, QBrush(QColor(15, 23, 42, 180)))
                painter.setPen(QPen(QColor(226, 232, 240, 210), 1.5))
                painter.drawPath(cb_path)

        # Title area (always visible directly beneath thumbnail, clean 2-line wrapping with zero overflow)
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        text_top = img_rect.bottom() + 4
        text_h = max(18, card.bottom() - text_top - 3)
        text_rect = QRect(card.left() + 6, text_top, max(10, card.width() - 12), text_h)

        painter.save()
        painter.setClipRect(text_rect)
        painter.setPen(QColor("#ffffff" if (is_selected or is_checked) else "#e5e7eb"))
        fm = option.fontMetrics
        max_w = text_rect.width()
        line_h = fm.height()

        if fm.horizontalAdvance(text) <= max_w or text_h < line_h * 2 - 2:
            line1 = fm.elidedText(text, Qt.TextElideMode.ElideRight, max_w)
            painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop), line1)
        else:
            # Find clean split point for line 1 (prefer space/underscore/hyphen near end, else wrap anywhere)
            split_idx = len(text)
            for i in range(1, len(text) + 1):
                if fm.horizontalAdvance(text[:i]) > max_w:
                    split_idx = max(1, i - 1)
                    break
            # Prefer breaking at a separator in the back half of line 1
            best_sep = -1
            for sep in (" ", "_", "-"):
                pos = text.rfind(sep, max(1, split_idx // 2), split_idx)
                if pos > best_sep:
                    best_sep = pos
            if best_sep > 0:
                line1 = text[:best_sep + (0 if text[best_sep] == " " else 1)].rstrip()
                rem = text[best_sep + 1:].lstrip()
            else:
                line1 = text[:split_idx]
                rem = text[split_idx:].lstrip()

            line2 = fm.elidedText(rem, Qt.TextElideMode.ElideRight, max_w)
            r1 = QRect(text_rect.left(), text_rect.top(), max_w, line_h)
            r2 = QRect(text_rect.left(), text_rect.top() + line_h, max_w, max(line_h, text_h - line_h))
            painter.drawText(r1, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter), line1)
            painter.drawText(r2, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter), line2)

        painter.restore()
        painter.restore()

class VirtualGridView(QAbstractScrollArea):
    """
    True O(1) math-based virtualized gallery grid capable of smooth 60+ FPS continuous
    zooming, resizing, and scrolling even with 277,000+ artworks.
    Provides a drop-in QListView-compatible API for PixKura's Folders, All Files, and Detail views.
    """
    clicked = pyqtSignal(QModelIndex)
    doubleClicked = pyqtSignal(QModelIndex)
    zoom_wheel_requested = pyqtSignal(int)
    selection_changed = pyqtSignal(int)

    def __init__(self, parent=None, thumb_size=180):
        super().__init__(parent)
        self._model = None
        self._thumb_size = max(120, min(320, int(thumb_size)))
        self._icon_size = QSize(self._thumb_size, self._thumb_size)
        self._grid_size = QSize(self._thumb_size + 20, self._thumb_size + 60)
        self._spacing = 6
        self._pad = 10
        self._current_row = -1
        self._hover_row = -1
        self._multi_select_enabled = False
        self._select_mode = False
        self._selected_rows = set()
        self._selection_anchor = -1
        self._delegate = ThumbnailItemDelegate(self, thumb_size=self._thumb_size)

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setStyleSheet("QAbstractScrollArea { background-color: #121214; border: none; }")

    # --- QListView drop-in compatibility API ---
    def setModel(self, model):
        if self._model is not None:
            for sig_name in ("modelReset", "layoutAboutToBeChanged", "layoutChanged", "rowsInserted", "rowsRemoved", "dataChanged"):
                try:
                    getattr(self._model, sig_name).disconnect()
                except Exception:
                    pass
        self._model = model
        self._current_row = -1
        self._hover_row = -1
        self._selected_rows.clear()
        self._selection_anchor = -1
        self._pending_layout_selected_ids = None
        self._pending_layout_anchor_id = None
        if self._model is not None:
            self._model.modelReset.connect(self._on_model_reset)
            self._model.layoutAboutToBeChanged.connect(self._on_model_layout_about_to_change)
            self._model.layoutChanged.connect(self._on_model_layout_changed)
            self._model.rowsInserted.connect(self._on_model_structure_changed)
            self._model.rowsRemoved.connect(self._on_model_structure_changed)
            self._model.dataChanged.connect(self._on_model_data_changed)
        self._update_scrollbar()
        self.viewport().update()

    # --- Multi-Select API ---
    def set_multi_select_enabled(self, enabled: bool):
        self._multi_select_enabled = bool(enabled)
        if not self._multi_select_enabled:
            self._select_mode = False
            if self._selected_rows:
                self._selected_rows.clear()
                self._selection_anchor = -1
                self.selection_changed.emit(0)
        self.viewport().update()

    def set_select_mode(self, active: bool):
        if not self._multi_select_enabled:
            return
        self._select_mode = bool(active)
        self.viewport().update()

    def is_select_mode(self) -> bool:
        return bool(self._select_mode)

    def selected_rows(self):
        total = self._row_count()
        return sorted(r for r in self._selected_rows if 0 <= r < total)

    def selected_paths(self):
        if self._model is None:
            return []
        paths = []
        for r in self.selected_rows():
            item = self._model.get_item_data(r)
            if item and item.get('id'):
                paths.append(item['id'])
        return paths

    def selected_count(self) -> int:
        return len(self._selected_rows)

    def select_all(self):
        if not self._multi_select_enabled:
            return
        total = self._row_count()
        self._selected_rows = set(range(total))
        if total > 0 and self._selection_anchor < 0:
            self._selection_anchor = 0
        self.viewport().update()
        self.selection_changed.emit(len(self._selected_rows))

    def clear_selection(self):
        changed = bool(self._selected_rows)
        self._selected_rows.clear()
        self._selection_anchor = -1
        self.viewport().update()
        if changed:
            self.selection_changed.emit(0)

    def invert_selection(self):
        if not self._multi_select_enabled:
            return
        total = self._row_count()
        all_rows = set(range(total))
        self._selected_rows = all_rows - self._selected_rows
        self.viewport().update()
        self.selection_changed.emit(len(self._selected_rows))

    def _on_model_reset(self, *_args):
        had_sel = bool(self._selected_rows)
        self._selected_rows.clear()
        self._selection_anchor = -1
        self._current_row = -1
        self._hover_row = -1
        self._update_scrollbar()
        self.viewport().update()
        if had_sel:
            self.selection_changed.emit(0)

    def model(self):
        return self._model

    def setItemDelegate(self, delegate):
        if delegate is not None:
            self._delegate = delegate
            self.viewport().update()

    def itemDelegate(self):
        return self._delegate

    def iconSize(self) -> QSize:
        return QSize(self._icon_size)

    def setIconSize(self, sz: QSize):
        self._icon_size = QSize(sz)
        self._thumb_size = max(120, min(320, sz.width()))
        if isinstance(self._delegate, ThumbnailItemDelegate):
            self._delegate.set_thumb_size(self._thumb_size)

    def gridSize(self) -> QSize:
        return QSize(self._grid_size)

    def setGridSize(self, sz: QSize):
        if sz == self._grid_size:
            return
        self._grid_size = QSize(sz)
        self._update_scrollbar()
        self.viewport().update()

    def set_zoom_size(self, size: int):
        """O(1) continuous zoom preserving the exact artwork currently at the top of the viewport."""
        s = max(120, min(320, int(size)))
        if s == self._thumb_size and self._grid_size == QSize(s + 20, s + 60):
            return

        # Capture anchor item & fractional row offset BEFORE changing cell geometry
        sb = self.verticalScrollBar()
        scroll_y = sb.value()
        old_cols = self._columns()
        old_cell_h = max(1, self._grid_size.height())
        anchor_item = 0
        frac_row = 0.0
        if scroll_y > 0:
            y_eff = max(0, scroll_y - self._pad)
            old_row = y_eff // old_cell_h
            frac_row = (y_eff % old_cell_h) / float(old_cell_h)
            anchor_item = old_row * old_cols

        self._thumb_size = s
        self._icon_size = QSize(s, s)
        self._grid_size = QSize(s + 20, s + 60)
        if isinstance(self._delegate, ThumbnailItemDelegate):
            self._delegate.set_thumb_size(s)

        self._update_scrollbar()

        if scroll_y > 0:
            new_cols = self._columns()
            new_cell_h = max(1, self._grid_size.height())
            new_row = anchor_item // new_cols
            new_y = int(self._pad + (new_row + frac_row) * new_cell_h)
            sb.setValue(max(0, min(sb.maximum(), new_y)))

        self.viewport().update()

    def setSpacing(self, spacing: int):
        self._spacing = max(0, int(spacing))

    def setViewMode(self, _mode):
        pass

    def setResizeMode(self, _mode):
        pass

    def setUniformItemSizes(self, _flag):
        pass

    def setWordWrap(self, _flag):
        pass

    def currentIndex(self) -> QModelIndex:
        if self._model is not None and 0 <= self._current_row < self._model.rowCount():
            return self._model.index(self._current_row, 0)
        return QModelIndex()

    def scrollTo(self, index: QModelIndex, hint=None):
        if self._model is None or not index.isValid():
            return
        row_idx = index.row()
        if row_idx < 0 or row_idx >= self._model.rowCount():
            return
        cols = self._columns()
        grid_row = row_idx // cols
        cell_h = max(1, self._grid_size.height())
        item_top = self._pad + grid_row * cell_h
        item_bottom = item_top + cell_h
        sb = self.verticalScrollBar()
        vh = max(1, self.viewport().height())
        if hint is not None and hint == QAbstractItemView.ScrollHint.PositionAtTop:
            sb.setValue(max(0, min(sb.maximum(), item_top)))
        elif item_top < sb.value():
            sb.setValue(max(0, item_top))
        elif item_bottom > sb.value() + vh:
            sb.setValue(max(0, min(sb.maximum(), item_bottom - vh)))

    # --- O(1) Virtual Grid Math ---
    def _row_count(self) -> int:
        return self._model.rowCount() if self._model is not None else 0

    def _columns(self) -> int:
        vw = max(1, self.viewport().width() - self._pad * 2)
        cw = max(1, self._grid_size.width())
        return max(1, vw // cw)

    def _update_scrollbar(self):
        total = self._row_count()
        cols = self._columns()
        grid_rows = (total + cols - 1) // cols if total > 0 else 0
        cell_h = max(1, self._grid_size.height())
        total_h = self._pad * 2 + grid_rows * cell_h
        vh = max(1, self.viewport().height())
        sb = self.verticalScrollBar()
        sb.setPageStep(vh)
        sb.setSingleStep(max(36, cell_h // 4))
        sb.setRange(0, max(0, total_h - vh))

    def _item_rect(self, item_idx: int, cols: int, scroll_y: int) -> QRect:
        r = item_idx // cols
        c = item_idx % cols
        cw = self._grid_size.width()
        ch = self._grid_size.height()
        x = self._pad + c * cw
        y = self._pad + r * ch - scroll_y
        return QRect(x, y, cw - 4, ch - 4)

    def indexAt(self, pos: QPoint) -> QModelIndex:
        if self._model is None:
            return QModelIndex()
        total = self._model.rowCount()
        if total == 0:
            return QModelIndex()
        cols = self._columns()
        cw = max(1, self._grid_size.width())
        ch = max(1, self._grid_size.height())
        x = pos.x() - self._pad
        y = pos.y() + self.verticalScrollBar().value() - self._pad
        if x < 0 or y < 0:
            return QModelIndex()
        col = x // cw
        row = y // ch
        if col >= cols:
            return QModelIndex()
        idx = row * cols + col
        if 0 <= idx < total:
            # Verify cursor is inside actual card area (not dead margin to right of card)
            if (x % cw) <= (cw - 4) and (y % ch) <= (ch - 4):
                return self._model.index(idx, 0)
        return QModelIndex()

    def _on_model_layout_about_to_change(self, *_args):
        if self._model is not None and self._selected_rows:
            self._pending_layout_selected_ids = set(self.selected_paths())
            anchor_item = self._model.get_item_data(self._selection_anchor) if self._selection_anchor >= 0 else None
            self._pending_layout_anchor_id = anchor_item.get('id') if anchor_item else None
        else:
            self._pending_layout_selected_ids = None
            self._pending_layout_anchor_id = None

    def _on_model_layout_changed(self, *_args):
        if self._model is not None and self._pending_layout_selected_ids is not None:
            new_rows = set()
            if hasattr(self._model, "get_row_by_id"):
                for pid in self._pending_layout_selected_ids:
                    r = self._model.get_row_by_id(pid)
                    if r >= 0:
                        new_rows.add(r)
                if self._pending_layout_anchor_id:
                    self._selection_anchor = self._model.get_row_by_id(self._pending_layout_anchor_id)
                else:
                    self._selection_anchor = -1
            before = len(self._selected_rows)
            self._selected_rows = new_rows
            self._pending_layout_selected_ids = None
            self._pending_layout_anchor_id = None
            if len(self._selected_rows) != before:
                self.selection_changed.emit(len(self._selected_rows))
        self._on_model_structure_changed()

    def _on_model_structure_changed(self, *_args):
        total = self._row_count()
        if self._current_row >= total:
            self._current_row = -1
        if self._hover_row >= total:
            self._hover_row = -1
        if self._selected_rows:
            before = len(self._selected_rows)
            self._selected_rows = {r for r in self._selected_rows if 0 <= r < total}
            if len(self._selected_rows) != before:
                self.selection_changed.emit(len(self._selected_rows))
        self._update_scrollbar()
        self.viewport().update()

    def _on_model_data_changed(self, *_args):
        self.viewport().update()

    # --- Rendering & Events ---
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_scrollbar()
        self.viewport().update()

    def scrollContentsBy(self, dx, dy):
        self.viewport().update()

    def paintEvent(self, event):
        painter = QPainter(self.viewport())
        painter.fillRect(event.rect(), QColor("#121214"))

        total = self._row_count()
        if total == 0 or self._model is None:
            return

        cols = self._columns()
        ch = max(1, self._grid_size.height())
        scroll_y = self.verticalScrollBar().value()
        vh = self.viewport().height()

        first_row = max(0, (scroll_y - self._pad) // ch)
        last_row = min((total - 1) // cols, (scroll_y + vh - self._pad) // ch + 1)

        base_opt = QStyleOptionViewItem()
        base_opt.initFrom(self)
        base_opt.font = self.font()
        base_opt.fontMetrics = self.fontMetrics()

        has_any_sel = bool(self._selected_rows)
        for gr in range(first_row, last_row + 1):
            start_i = gr * cols
            end_i = min(total, start_i + cols)
            for i in range(start_i, end_i):
                rect = self._item_rect(i, cols, scroll_y)
                if not rect.intersects(event.rect()):
                    continue
                opt = QStyleOptionViewItem(base_opt)
                opt.rect = rect
                state = QStyle.StateFlag.State_Enabled
                if i == self._current_row:
                    state |= QStyle.StateFlag.State_Selected
                if i == self._hover_row:
                    state |= QStyle.StateFlag.State_MouseOver
                opt.state = state
                idx = self._model.index(i, 0)
                is_checked = self._multi_select_enabled and (i in self._selected_rows)
                show_cb = self._multi_select_enabled and (
                    self._select_mode or has_any_sel or (i == self._hover_row)
                )
                self._delegate.paint(painter, opt, idx, is_checked=is_checked, show_checkbox=show_cb)

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.ToolTip and self._model is not None:
            idx = self.indexAt(event.pos())
            if idx.isValid():
                tip = self._model.data(idx, Qt.ItemDataRole.ToolTipRole)
                if tip:
                    QToolTip.showText(event.globalPos(), str(tip), self.viewport())
                    return True
            QToolTip.hideText()
            return True
        return super().viewportEvent(event)

    def mouseMoveEvent(self, event):
        idx = self.indexAt(event.position().toPoint())
        new_hover = idx.row() if idx.isValid() else -1
        if new_hover != self._hover_row:
            self._hover_row = new_hover
            self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hover_row != -1:
            self._hover_row = -1
            self.viewport().update()
        super().leaveEvent(event)

    def _is_point_in_checkbox(self, row: int, pos: QPoint) -> bool:
        if not self._multi_select_enabled or row < 0:
            return False
        cols = self._columns()
        scroll_y = self.verticalScrollBar().value()
        rect = self._item_rect(row, cols, scroll_y)
        card = rect.adjusted(3, 3, -3, -3)
        cb_hit = QRect(card.right() - 32, card.top() + 4, 30, 30)
        return cb_hit.contains(pos)

    def mousePressEvent(self, event):
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        if idx.isValid():
            row = idx.row()
            self._current_row = row
            mods = event.modifiers()
            if event.button() == Qt.MouseButton.LeftButton:
                if self._multi_select_enabled:
                    is_ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
                    is_shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
                    hit_cb = self._is_point_in_checkbox(row, pos)
                    if is_shift:
                        anchor = self._selection_anchor if self._selection_anchor >= 0 else 0
                        lo, hi = min(anchor, row), max(anchor, row)
                        if not is_ctrl:
                            self._selected_rows = set(range(lo, hi + 1))
                        else:
                            self._selected_rows.update(range(lo, hi + 1))
                        self.viewport().update()
                        self.selection_changed.emit(len(self._selected_rows))
                    elif is_ctrl or self._select_mode or hit_cb:
                        if row in self._selected_rows:
                            self._selected_rows.discard(row)
                        else:
                            self._selected_rows.add(row)
                        self._selection_anchor = row
                        self.viewport().update()
                        self.selection_changed.emit(len(self._selected_rows))
                    else:
                        had_sel = bool(self._selected_rows)
                        if had_sel:
                            self._selected_rows.clear()
                            self.selection_changed.emit(0)
                        self._selection_anchor = row
                        self.viewport().update()
                else:
                    self.viewport().update()
                self.clicked.emit(idx)
            elif event.button() == Qt.MouseButton.RightButton:
                self.viewport().update()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid():
                row = idx.row()
                if self._multi_select_enabled and (self._select_mode or self._is_point_in_checkbox(row, pos)):
                    self._current_row = row
                    if row in self._selected_rows:
                        self._selected_rows.discard(row)
                    else:
                        self._selected_rows.add(row)
                    self._selection_anchor = row
                    self.viewport().update()
                    self.selection_changed.emit(len(self._selected_rows))
                    event.accept()
                    return
                self._current_row = row
                self.viewport().update()
                self.doubleClicked.emit(idx)
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta != 0:
                self.zoom_wheel_requested.emit(20 if delta > 0 else -20)
                event.accept()
                return
        delta = event.angleDelta().y()
        if delta != 0:
            sb = self.verticalScrollBar()
            step = int(-delta / 120.0 * max(70, self._grid_size.height() // 3))
            sb.setValue(max(0, min(sb.maximum(), sb.value() + step)))
            event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event):
        total = self._row_count()
        if total == 0 or self._model is None:
            super().keyPressEvent(event)
            return
        key = event.key()
        mods = event.modifiers()
        if self._multi_select_enabled:
            if key == Qt.Key.Key_A and (mods & Qt.KeyboardModifier.ControlModifier):
                self.select_all()
                return
            if key == Qt.Key.Key_Escape and self._selected_rows:
                self.clear_selection()
                return
        cols = self._columns()
        cur = self._current_row
        new_row = cur
        if key == Qt.Key.Key_Right:
            new_row = min(total - 1, cur + 1) if cur >= 0 else 0
        elif key == Qt.Key.Key_Left:
            new_row = max(0, cur - 1) if cur >= 0 else 0
        elif key == Qt.Key.Key_Down:
            new_row = min(total - 1, cur + cols) if cur >= 0 else 0
        elif key == Qt.Key.Key_Up:
            new_row = max(0, cur - cols) if cur >= 0 else 0
        elif key == Qt.Key.Key_Home:
            new_row = 0
        elif key == Qt.Key.Key_End:
            new_row = total - 1
        elif key == Qt.Key.Key_PageDown:
            sb = self.verticalScrollBar()
            sb.setValue(min(sb.maximum(), sb.value() + sb.pageStep()))
            return
        elif key == Qt.Key.Key_PageUp:
            sb = self.verticalScrollBar()
            sb.setValue(max(0, sb.value() - sb.pageStep()))
            return
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and cur >= 0:
            self.doubleClicked.emit(self._model.index(cur, 0))
            return
        else:
            super().keyPressEvent(event)
            return

        if new_row != cur and 0 <= new_row < total:
            self._current_row = new_row
            idx = self._model.index(new_row, 0)
            self.scrollTo(idx)
            self.viewport().update()
            self.clicked.emit(idx)
