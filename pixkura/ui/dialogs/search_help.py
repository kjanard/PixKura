"""Search syntax help dialog."""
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

class SearchHelpDialog(MinimizableDialog):
    """
    Dialog explaining Danbooru-style multi-tag search, safety rating filters,
    and query syntax with clickable example chips.
    """
    def __init__(self, parent=None, on_apply_query=None):
        super().__init__(parent)
        self.on_apply_query = on_apply_query
        self.setWindowTitle(tr("help.title"))
        self.resize(740, 640)
        self.setStyleSheet("""
            QDialog {
                background-color: #121216;
                color: #e5e7eb;
            }
            QTextEdit {
                background-color: #181820;
                color: #f3f4f6;
                border: 1px solid #2d2d38;
                border-radius: 8px;
                padding: 12px;
                font-family: 'Segoe UI', Arial, sans-serif;
                font-size: 13px;
                line-height: 1.6;
            }
            QPushButton.chip {
                background-color: #222230;
                color: #60a5fa;
                border: 1px solid #3b82f6;
                border-radius: 12px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton.chip:hover {
                background-color: #3b82f6;
                color: #ffffff;
            }
            QPushButton.chip-sfw {
                background-color: #142a20;
                color: #34d399;
                border: 1px solid #10b981;
                border-radius: 12px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton.chip-sfw:hover {
                background-color: #10b981;
                color: #ffffff;
            }
            QPushButton.chip-nsfw {
                background-color: #301820;
                color: #f87171;
                border: 1px solid #ef4444;
                border-radius: 12px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton.chip-nsfw:hover {
                background-color: #ef4444;
                color: #ffffff;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        title_label = QLabel(tr("help.header"))
        title_label.setStyleSheet("font-size: 16px; font-weight: bold; color: #60a5fa;")
        layout.addWidget(title_label)

        sub_label = QLabel(tr("help.subtitle"))
        sub_label.setStyleSheet("font-size: 12px; color: #9ca3af;")
        sub_label.setWordWrap(True)
        layout.addWidget(sub_label)

        doc_view = QTextEdit()
        doc_view.setReadOnly(True)
        doc_view.setHtml(tr("help.html"))
        layout.addWidget(doc_view)

        layout.addWidget(QLabel(tr("help.quick_try")))
        chips_layout = QHBoxLayout()
        chips_layout.setSpacing(8)

        examples = [
            (tr("help.chip_fav"), "is:fav", "chip"),
            (tr("help.chip_sfw"), "rating:sfw", "chip-sfw"),
            (tr("help.chip_nsfw"), "rating:nsfw", "chip-nsfw"),
            (tr("help.chip_swim"), "swimsuit -glasses", "chip"),
            (tr("help.chip_miku"), "char:hatsune_miku rating:sfw", "chip-sfw"),
            (tr("help.chip_mp4"), "type:mp4", "chip"),
            (tr("help.chip_large"), "size:>5mb", "chip"),
        ]

        for label_text, query_text, chip_class in examples:
            btn = QPushButton(label_text)
            btn.setProperty("class", chip_class)
            btn.setStyleSheet(self.styleSheet())
            btn.clicked.connect(lambda checked, q=query_text: self.apply_example(q))
            chips_layout.addWidget(btn)

        layout.addLayout(chips_layout)

        footer = QHBoxLayout()
        footer.addStretch()
        btn_close = QPushButton(tr("common.close"))
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        layout.addLayout(footer)
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def apply_example(self, query):
        if self.on_apply_query:
            self.on_apply_query(query)
            self.accept()
        else:
            QApplication.clipboard().setText(query)
