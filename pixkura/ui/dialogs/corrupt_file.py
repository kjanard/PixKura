"""Read-only corrupt media file checker dialog."""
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

class CorruptFileDialog(MinimizableDialog):
    """
    Read-only Media Integrity / Corrupt File Checker dialog.
    Scans images, GIFs, Ugoira ZIPs, and videos without modifying or deleting any file,
    and supports exporting findings to CSV.
    """
    def __init__(self, parent=None, root_path=None):
        super().__init__(parent)
        self.root_path = root_path or ""
        self.worker = None
        self.corrupt_files = []  # [(path, problem), ...]
        self._is_closing = False

        self.setWindowTitle(tr("corrupt.title"))
        self.resize(800, 560)
        self.setStyleSheet("""
            QDialog { background-color: #121216; color: #e5e7eb; }
            QListWidget {
                background-color: #181822; color: #f3f4f6;
                border: 1px solid #2d2d38; border-radius: 8px; padding: 6px;
                font-size: 12px;
            }
            QListWidget::item { padding: 6px; border-bottom: 1px solid #222230; }
            QListWidget::item:selected { background-color: #2563eb; color: white; }
            QPushButton {
                background-color: #252538; color: #f3f4f6;
                border: 1px solid #3b82f6; border-radius: 6px;
                padding: 6px 12px; font-weight: bold;
            }
            QPushButton:hover { background-color: #3b82f6; color: white; }
            QPushButton:disabled { background-color: #1a1a22; border-color: #2d2d36; color: #64748b; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        lbl_title = QLabel(tr("corrupt.header"))
        lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #38bdf8;")
        layout.addWidget(lbl_title)

        top_row = QHBoxLayout()
        self.input_root = QLineEdit(self.root_path)
        self.input_root.setPlaceholderText(tr("corrupt.placeholder"))
        top_row.addWidget(self.input_root, 1)

        self.btn_browse = QPushButton(tr("corrupt.btn_browse"))
        self.btn_browse.clicked.connect(self._browse_root)
        top_row.addWidget(self.btn_browse)

        self.btn_scan = QPushButton(tr("corrupt.btn_scan"))
        self.btn_scan.setStyleSheet("background-color: #059669; border-color: #10b981; color: white;")
        self.btn_scan.clicked.connect(self.start_scan)
        top_row.addWidget(self.btn_scan)

        self.btn_stop = QPushButton(tr("corrupt.btn_stop"))
        self.btn_stop.setStyleSheet("background-color: #991b1b; border-color: #ef4444; color: white;")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_scan)
        top_row.addWidget(self.btn_stop)
        layout.addLayout(top_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.lbl_status = QLabel(tr("corrupt.status_idle"))
        self.lbl_status.setStyleSheet("color: #9ca3af;")
        layout.addWidget(self.lbl_status)

        self.list_results = QListWidget()
        self.list_results.itemDoubleClicked.connect(self._on_item_double_clicked)
        layout.addWidget(self.list_results, 1)

        footer = QHBoxLayout()
        self.btn_explorer = QPushButton(tr("corrupt.btn_explorer"))
        self.btn_explorer.clicked.connect(self._open_selected_in_explorer)
        footer.addWidget(self.btn_explorer)

        self.btn_export_csv = QPushButton(tr("corrupt.btn_export_csv"))
        self.btn_export_csv.setEnabled(False)
        self.btn_export_csv.clicked.connect(self.export_csv)
        footer.addWidget(self.btn_export_csv)

        footer.addStretch()
        btn_close = QPushButton(tr("common.close"))
        btn_close.clicked.connect(self.close)
        footer.addWidget(btn_close)
        layout.addLayout(footer)

        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def _browse_root(self):
        folder = QFileDialog.getExistingDirectory(self, tr("corrupt.browse_title"), self.input_root.text())
        if folder:
            self.root_path = folder
            self.input_root.setText(folder)

    def start_scan(self):
        target = self.input_root.text().strip()
        if not target or not os.path.isdir(target):
            QMessageBox.warning(self, tr("corrupt.warn_invalid_title"), tr("corrupt.warn_invalid_body"))
            return
        from pixkura.workers import CorruptScannerWorker
        self.root_path = target
        self.corrupt_files = []
        self.list_results.clear()
        self.progress_bar.setValue(0)
        self.btn_scan.setEnabled(False)
        self.btn_browse.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_export_csv.setEnabled(False)
        self.lbl_status.setText(tr("corrupt.status_starting"))

        self.worker = CorruptScannerWorker(target)
        self.worker.signals.progress.connect(self.on_progress)
        self.worker.signals.finished.connect(self.on_finished)
        QThreadPool.globalInstance().start(self.worker)

    def stop_scan(self):
        if self.worker is not None:
            self.worker.stop()
            self.btn_stop.setEnabled(False)
            self.lbl_status.setText(tr("corrupt.status_stopping"))

    @pyqtSlot(int, int, str)
    def on_progress(self, cur, tot, fname):
        if getattr(self, "_is_closing", False):
            return
        pct = int((cur / tot) * 100) if tot > 0 else 0
        self.progress_bar.setValue(pct)
        self.lbl_status.setText(tr("corrupt.status_progress", cur=cur, tot=tot, name=fname))

    @pyqtSlot(list, int)
    def on_finished(self, bad_files, total_checked):
        if getattr(self, "_is_closing", False):
            return
        self.worker = None
        self.btn_scan.setEnabled(True)
        self.btn_browse.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.corrupt_files = list(bad_files or [])
        self.progress_bar.setValue(100)
        self.list_results.clear()

        if not self.corrupt_files:
            self.btn_export_csv.setEnabled(False)
            self.lbl_status.setText(tr("corrupt.status_clean", total=total_checked))
            return

        self.btn_export_csv.setEnabled(True)
        self.lbl_status.setText(tr("corrupt.status_found", total=total_checked, bad=len(self.corrupt_files)))
        for path, problem in self.corrupt_files:
            item = QListWidgetItem(f"❌ {os.path.basename(path)}  —  [{problem}]  ({os.path.dirname(path)})")
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.list_results.addItem(item)

    def _on_item_double_clicked(self, item):
        p = item.data(Qt.ItemDataRole.UserRole)
        if p and os.path.exists(p):
            show_in_file_manager(p)

    def _open_selected_in_explorer(self):
        cur = self.list_results.currentItem()
        if cur is not None:
            self._on_item_double_clicked(cur)

    def export_csv(self, output_path=None):
        import csv
        if not self.corrupt_files:
            return False
        target = output_path
        if not target:
            default_csv = os.path.join(self.root_path or os.getcwd(), "corrupt_files.csv")
            target, _ = QFileDialog.getSaveFileName(self, tr("corrupt.save_csv_title"), default_csv, "CSV Files (*.csv)")
        if not target:
            return False
        with open(target, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["path", "problem"])
            writer.writerows(self.corrupt_files)
        self.lbl_status.setText(tr("corrupt.status_exported", path=target, count=len(self.corrupt_files)))
        return True

    def _cleanup_corrupt_worker(self):
        self._is_closing = True
        if self.worker is not None:
            try:
                self.worker.signals.progress.disconnect(self.on_progress)
            except Exception:
                pass
            try:
                self.worker.signals.finished.disconnect(self.on_finished)
            except Exception:
                pass
            try:
                self.worker.stop()
            except Exception:
                pass

    def closeEvent(self, event):
        self._cleanup_corrupt_worker()
        super().closeEvent(event)

    def reject(self):
        self._cleanup_corrupt_worker()
        super().reject()
