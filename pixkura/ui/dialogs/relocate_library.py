"""Atomic library path relocation dialog."""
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
from pixkura.ui.widgets.common import MinimizableDialog

class RelocateLibraryDialog(MinimizableDialog):
    """Dialog to update stored library path prefixes in SQLite when moving folders or drives."""
    def __init__(self, parent=None, current_root="", db_file=DB_FILE):
        super().__init__(parent)
        self.db_file = db_file
        self.new_root_selected = None
        self.setWindowTitle(tr("reloc.title"))
        self.resize(580, 300)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)

        banner = QLabel(tr("reloc.banner"))
        banner.setWordWrap(True)
        banner.setStyleSheet(
            "background-color: #161822; border: 1px solid #2b344d; border-radius: 8px; padding: 12px;"
        )
        layout.addWidget(banner)

        row_old = QHBoxLayout()
        lbl_old = QLabel(tr("reloc.lbl_old"))
        lbl_old.setFixedWidth(115)
        self.old_path_input = QLineEdit(current_root or "")
        self.old_path_input.setPlaceholderText(tr("reloc.old_placeholder"))
        row_old.addWidget(lbl_old)
        row_old.addWidget(self.old_path_input)
        layout.addLayout(row_old)

        row_new = QHBoxLayout()
        lbl_new = QLabel(tr("reloc.lbl_new"))
        lbl_new.setFixedWidth(115)
        self.new_path_input = QLineEdit()
        self.new_path_input.setPlaceholderText(tr("reloc.new_placeholder"))
        btn_browse = QPushButton(tr("reloc.btn_browse"))
        btn_browse.clicked.connect(self._browse_new_path)
        row_new.addWidget(lbl_new)
        row_new.addWidget(self.new_path_input)
        row_new.addWidget(btn_browse)
        layout.addLayout(row_new)

        self.lbl_status = QLabel(tr("reloc.tip"))
        self.lbl_status.setStyleSheet("color: #9ca3af; font-size: 12px;")
        self.lbl_status.setWordWrap(True)
        layout.addWidget(self.lbl_status)

        layout.addStretch()

        btns = QHBoxLayout()
        btns.addStretch()
        btn_cancel = QPushButton(tr("reloc.btn_cancel"))
        btn_cancel.clicked.connect(self.reject)
        self.btn_apply = QPushButton(tr("reloc.btn_apply"))
        self.btn_apply.setStyleSheet(
            "QPushButton { background-color: #0d9488; border: 1px solid #14b8a6; color: #ffffff; font-weight: bold; padding: 7px 16px; }"
            "QPushButton:hover { background-color: #14b8a6; }"
        )
        self.btn_apply.clicked.connect(self._apply_relocate)
        btns.addWidget(btn_cancel)
        btns.addWidget(self.btn_apply)
        layout.addLayout(btns)
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def _browse_new_path(self):
        folder = QFileDialog.getExistingDirectory(self, tr("reloc.browse_title"))
        if folder:
            self.new_path_input.setText(folder)

    def _apply_relocate(self):
        from pixkura.data.database import relocate_library_paths

        old_p = self.old_path_input.text().strip()
        new_p = self.new_path_input.text().strip()
        if not old_p or not new_p:
            QMessageBox.warning(self, tr("reloc.warn_missing_title"), tr("reloc.warn_missing_body"))
            return

        reply = QMessageBox.question(
            self,
            tr("reloc.confirm_title"),
            tr("reloc.confirm_body", old_p=old_p, new_p=new_p),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            res = relocate_library_paths(self.db_file, old_p, new_p)
            self.new_root_selected = new_p
            QMessageBox.information(
                self,
                tr("reloc.done_title"),
                tr("reloc.done_body", file_index=res['file_index'], file_tags=res['file_tags'], file_thumbnails=res['file_thumbnails']),
            )
            self.accept()
        except Exception as e:
            QMessageBox.critical(self, tr("common.error"), tr("reloc.err_body", err=e))
