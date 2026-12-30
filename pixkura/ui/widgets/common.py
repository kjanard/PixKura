"""Reusable Qt helper widgets, loading overlays, flow layout, and MinimizableDialog."""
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

class NaturalSortItem(QListWidgetItem):
    sort_mode = 0 
    def __lt__(self, other):
        if self.sort_mode == 1:
            try:
                val1 = self.data(Qt.ItemDataRole.UserRole + 2) or 0
                val2 = other.data(Qt.ItemDataRole.UserRole + 2) or 0
                return val1 < val2
            except Exception: 
                pass
        try: 
            return self.natural_keys(self.text()) < self.natural_keys(other.text())
        except Exception: 
            return self.text() < other.text()
    def natural_keys(self, text):
        return [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', text) if c]

class LoadingSpinner(QWidget):
    def __init__(self, parent=None, center_on_parent=True):
        super().__init__(parent)
        self.center_on_parent = center_on_parent
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.rotate)
        self.angle = 0
        self.setFixedSize(50, 50)
        self.setVisible(False)

    def start(self):
        self.timer.start(50)  # 50ms interval
        self.setVisible(True)
        if self.center_on_parent and self.parentWidget():
            self.center()

    def stop(self):
        self.timer.stop()
        self.setVisible(False)

    def rotate(self):
        self.angle = (self.angle + 30) % 360
        self.update()

    def center(self):
        if self.parentWidget():
            p_rect = self.parentWidget().rect()
            self.move(
                (p_rect.width() - self.width()) // 2,
                (p_rect.height() - self.height()) // 2
            )

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        painter.translate(self.width() / 2, self.height() / 2)
        painter.rotate(self.angle)
        
        color = QColor("#3b82f6")
        for i in range(12):
            painter.setPen(Qt.PenStyle.NoPen)
            alpha = int(255 * (i / 11))
            color.setAlpha(alpha)
            painter.setBrush(color)
            
            painter.drawRoundedRect(QRectF(-2.5, -20, 5, 12), 2.5, 2.5)
            painter.rotate(30)

class LoadingOverlay(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.parent = parent
        self.parent.installEventFilter(self)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame(self)
        card.setStyleSheet(
            "QFrame { background-color: rgba(20, 22, 34, 238); border: 1px solid #334155; border-radius: 14px; }"
            "QLabel { background: transparent; border: none; }"
        )
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(32, 24, 32, 24)
        card_layout.setSpacing(10)
        card_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        
        self.spinner = LoadingSpinner(card, center_on_parent=False)
        card_layout.addWidget(self.spinner, alignment=Qt.AlignmentFlag.AlignCenter)
        
        self.label = QLabel(tr("comp.overlay_default"), card)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setStyleSheet("color: #93c5fd; font-size: 14px; font-weight: bold;")
        card_layout.addWidget(self.label, alignment=Qt.AlignmentFlag.AlignCenter)

        self.sub_label = QLabel(tr("comp.overlay_sub"), card)
        self.sub_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub_label.setStyleSheet("color: #9ca3af; font-size: 11px;")
        self.sub_label.setVisible(False)
        card_layout.addWidget(self.sub_label, alignment=Qt.AlignmentFlag.AlignCenter)

        layout.addWidget(card, alignment=Qt.AlignmentFlag.AlignCenter)
        self.setVisible(False)

    def retranslate_ui(self):
        if not self.isVisible():
            self.label.setText(tr("comp.overlay_default"))
            self.sub_label.setText(tr("comp.overlay_sub"))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(10, 11, 16, 195))
        painter.end()

    def start(self, text=None, sub_text=""):
        self.label.setText(text if text is not None else tr("comp.overlay_default"))
        if sub_text:
            self.sub_label.setText(sub_text)
            self.sub_label.setVisible(True)
        else:
            self.sub_label.setVisible(False)
        self.spinner.start()
        self.resize(self.parent.size())
        self.raise_()
        self.setVisible(True)

    def stop(self):
        self.spinner.stop()
        self.setVisible(False)

    def eventFilter(self, obj, event):
        if obj == self.parent and event.type() == QEvent.Type.Resize:
            self.resize(self.parent.size())
        return super().eventFilter(obj, event)

class MinimizableDialog(QDialog):
    """
    Base QDialog supporting Minimize and Maximize buttons on Windows,
    with synchronized minimizing/restoring with the parent QMainWindow
    so the entire application cleanly minimizes to the Taskbar.
    """
    def __init__(self, parent=None, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)
        self.setWindowFlags(
            self.windowFlags() 
            | Qt.WindowType.WindowMinimizeButtonHint 
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

    def closeEvent(self, event):
        self._in_close_event = True
        try:
            super().closeEvent(event)
        finally:
            try:
                self._in_close_event = False
            except RuntimeError:
                pass

    def reject(self):
        # When invoked from QDialog.closeEvent (via X button / close()) or while hidden,
        # finish rejecting cleanly via QDialog.reject() without re-entering close().
        if (
            getattr(self, "_in_close_event", False)
            or getattr(self, "_in_close_reject", False)
            or not self.isVisible()
        ):
            super().reject()
            return
        self._in_close_reject = True
        try:
            self.close()
        finally:
            try:
                self._in_close_reject = False
            except RuntimeError:
                pass

    def changeEvent(self, event):
        if event.type() == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                p = self.parent()
                if not p:
                    for top in QApplication.topLevelWidgets():
                        if top != self and top.isWindow() and top.isVisible() and hasattr(top, 'showMinimized'):
                            p = top
                            break
                if p and hasattr(p, 'showMinimized') and not p.isMinimized():
                    p.showMinimized()
            elif not self.isMinimized():
                p = self.parent()
                if not p:
                    for top in QApplication.topLevelWidgets():
                        if top != self and top.isWindow() and top.isVisible() and hasattr(top, 'showNormal'):
                            p = top
                            break
                if p and hasattr(p, 'showNormal') and p.isMinimized():
                    p.showNormal()
        super().changeEvent(event)

class FlowLayout(QLayout):
    """Lightweight horizontal wrapping layout for tag chips and active filter pills."""
    def __init__(self, parent=None, margin=0, h_spacing=6, v_spacing=6):
        super().__init__(parent)
        self._items = []
        self._h_space = h_spacing
        self._v_space = v_spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def __del__(self):
        while self.count():
            self.takeAt(0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def clear_widgets(self):
        while self.count():
            item = self.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _do_layout(self, rect, test_only):
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = eff.x()
        y = eff.y()
        line_h = 0
        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden() and not test_only:
                continue
            hint = item.sizeHint()
            next_x = x + hint.width() + self._h_space
            if next_x - self._h_space > eff.right() and line_h > 0:
                x = eff.x()
                y = y + line_h + self._v_space
                next_x = x + hint.width() + self._h_space
                line_h = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_h = max(line_h, hint.height())
        return y + line_h - rect.y() + m.bottom()
