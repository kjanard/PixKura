"""Perceptual dHash duplicate image finder dialog."""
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

class DuplicateFinderDialog(MinimizableDialog):
    """
    Perceptual Hash (dHash) Duplicate & Similar Artwork Finder Dialog.
    Detects identical and visually similar artworks across folders.
    """
    def __init__(self, parent=None, root_path=None, db_file=DB_FILE):
        super().__init__(parent)
        self.root_path = root_path
        self.db_file = db_file or DB_FILE
        self.worker = None
        self.duplicate_groups = []
        self.deleted_paths = []
        self.affected_artists = set()
        self._is_closing = False

        self.setWindowTitle(tr("dup.title"))
        self.resize(820, 620)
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
            QComboBox {
                background-color: #1e1e2a; color: white;
                border: 1px solid #374151; border-radius: 6px; padding: 5px;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        lbl_title = QLabel(tr("dup.header"))
        lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #60a5fa;")
        layout.addWidget(lbl_title)

        top_row = QHBoxLayout()
        top_row.addWidget(QLabel(tr("dup.lbl_dist")))
        self.combo_dist = QComboBox()
        self.combo_dist.addItem(tr("dup.dist_0"), 0)
        self.combo_dist.addItem(tr("dup.dist_2"), 2)
        self.combo_dist.addItem(tr("dup.dist_4"), 4)
        self.combo_dist.addItem(tr("dup.dist_6"), 6)
        self.combo_dist.setCurrentIndex(1)
        top_row.addWidget(self.combo_dist, 1)

        self.btn_scan = QPushButton(tr("dup.btn_scan"))
        self.btn_scan.setStyleSheet("background-color: #059669; color: white;")
        self.btn_scan.clicked.connect(self.start_scan)
        top_row.addWidget(self.btn_scan)
        layout.addLayout(top_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.lbl_status = QLabel(tr("dup.status_idle"))
        self.lbl_status.setStyleSheet("color: #9ca3af;")
        layout.addWidget(self.lbl_status)

        self.list_results = QListWidget()
        self.list_results.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list_results.itemDoubleClicked.connect(self.on_item_double_clicked)
        layout.addWidget(self.list_results, 1)

        footer = QHBoxLayout()
        btn_preview = QPushButton(tr("dup.btn_preview"))
        btn_preview.clicked.connect(self.open_selected_in_lightbox)
        footer.addWidget(btn_preview)

        btn_explorer = QPushButton(tr("dup.btn_explorer"))
        btn_explorer.clicked.connect(self.open_selected_in_explorer)
        footer.addWidget(btn_explorer)

        btn_delete = QPushButton(tr("dup.btn_delete"))
        btn_delete.setStyleSheet("background-color: #7f1d1d; border-color: #ef4444; color: #fecaca;")
        btn_delete.clicked.connect(self.delete_selected_files)
        footer.addWidget(btn_delete)

        footer.addStretch()
        btn_close = QPushButton(tr("common.close"))
        btn_close.clicked.connect(self.close)
        footer.addWidget(btn_close)
        layout.addLayout(footer)
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def start_scan(self):
        from pixkura.workers import DuplicateScannerWorker
        self.btn_scan.setEnabled(False)
        self.list_results.clear()
        self.progress_bar.setValue(0)
        self.lbl_status.setText(tr("dup.status_scanning"))

        dist = self.combo_dist.currentData()
        self.worker = DuplicateScannerWorker(
            root_path=self.root_path,
            db_file=self.db_file,
            max_hamming_distance=dist if dist is not None else 2
        )
        self.worker.signals.progress.connect(self.on_progress)
        self.worker.signals.finished.connect(self.on_finished)
        QThreadPool.globalInstance().start(self.worker)

    @pyqtSlot(int, int, str)
    def on_progress(self, cur, tot, fname):
        if getattr(self, "_is_closing", False):
            return
        pct = int((cur / tot) * 100) if tot > 0 else 0
        self.progress_bar.setValue(pct)
        self.lbl_status.setText(tr("dup.status_progress", cur=cur, tot=tot, name=fname))

    @pyqtSlot(list)
    def on_finished(self, groups):
        if getattr(self, "_is_closing", False):
            return
        self.btn_scan.setEnabled(True)
        self.progress_bar.setValue(100)
        self.duplicate_groups = groups or []
        self.list_results.clear()

        if not self.duplicate_groups:
            self.lbl_status.setText(tr("dup.status_none"))
            return

        total_dups = sum(len(g) for g in self.duplicate_groups)
        self.lbl_status.setText(tr("dup.status_found", groups=len(self.duplicate_groups), files=total_dups))

        for g_idx, group in enumerate(self.duplicate_groups, 1):
            hdr = QListWidgetItem(tr("dup.group_header", idx=g_idx, count=len(group)))
            hdr.setFlags(Qt.ItemFlag.NoItemFlags)
            hdr.setForeground(QColor("#60a5fa"))
            self.list_results.addItem(hdr)

            for rank, (path, size, mtime, dhash) in enumerate(group):
                tag = tr("dup.badge_orig") if rank == 0 else tr("dup.badge_dup")
                folder_name = os.path.basename(os.path.dirname(path))
                suffix = tr("dup.item_suffix", folder=folder_name, dhash=dhash)
                item = QListWidgetItem(f"   {tag} {os.path.basename(path)}  ({format_size(size)})  {suffix}")
                item.setData(Qt.ItemDataRole.UserRole, path)
                self.list_results.addItem(item)

    def on_item_double_clicked(self, item):
        path = item.data(Qt.ItemDataRole.UserRole)
        if path and os.path.exists(path):
            from pixkura.ui.lightbox.dialog import LightboxViewerDialog
            dlg = LightboxViewerDialog([path], 0, self, db_file=self.db_file)
            dlg.exec()

    def open_selected_in_lightbox(self):
        paths = [
            it.data(Qt.ItemDataRole.UserRole)
            for it in self.list_results.selectedItems()
            if it.data(Qt.ItemDataRole.UserRole) and os.path.exists(it.data(Qt.ItemDataRole.UserRole))
        ]
        if paths:
            from pixkura.ui.lightbox.dialog import LightboxViewerDialog
            dlg = LightboxViewerDialog(paths, 0, self, db_file=self.db_file)
            dlg.exec()

    def open_selected_in_explorer(self):
        for it in self.list_results.selectedItems():
            p = it.data(Qt.ItemDataRole.UserRole)
            if p and os.path.exists(p):
                show_in_file_manager(p)
                break

    def delete_selected_files(self):
        selected_items = [it for it in self.list_results.selectedItems() if it.data(Qt.ItemDataRole.UserRole)]
        if not selected_items:
            return
        reply = QMessageBox.question(
            self, tr("dup.confirm_del_title"),
            tr("dup.confirm_del_body", count=len(selected_items)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        deleted = 0
        conn = None
        try:
            conn = sqlite3.connect(self.db_file, timeout=15.0)
            cursor = conn.cursor()
            for it in selected_items:
                p = it.data(Qt.ItemDataRole.UserRole)
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                        cursor.execute("DELETE FROM file_index WHERE path = ?", (p,))
                        cursor.execute("DELETE FROM file_thumbnails WHERE path = ?", (p,))
                        cursor.execute("DELETE FROM file_tags WHERE path = ?", (p,))
                        self.deleted_paths.append(p)
                        parent_dir = os.path.dirname(p)
                        aid = os.path.basename(parent_dir)
                        if aid:
                            self.affected_artists.add(aid)
                        row = self.list_results.row(it)
                        self.list_results.takeItem(row)
                        deleted += 1
                    except Exception:
                        pass
            # Refresh affected folder counts & invalidate covers in thumbnails
            if self.affected_artists:
                from pixkura.core.config import ALL_MEDIA_EXT
                for aid in self.affected_artists:
                    try:
                        # Find parent folder from deleted paths matching this aid
                        sample = next((dp for dp in self.deleted_paths if os.path.basename(os.path.dirname(dp)) == aid), None)
                        pdir = os.path.dirname(sample) if sample else None
                        if pdir and os.path.isdir(pdir):
                            st = os.stat(pdir)
                            cnt = sum(
                                1 for e in os.scandir(pdir)
                                if not e.name.startswith('.') and os.path.splitext(e.name)[1].lower() in ALL_MEDIA_EXT
                            )
                            cursor.execute(
                                "UPDATE thumbnails SET image_data = NULL, file_count = ?, folder_mtime = ? WHERE artist_id = ?",
                                (cnt, st.st_mtime, aid),
                            )
                    except Exception:
                        pass
            conn.commit()
            if deleted > 0:
                from pixkura.data.database import invalidate_tag_stats_cache
                invalidate_tag_stats_cache(self.db_file)
        finally:
            if conn is not None:
                try: conn.close()
                except Exception: pass
        self.lbl_status.setText(tr("dup.status_deleted", count=deleted))

    def _cleanup_dup_worker(self):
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
        self._cleanup_dup_worker()
        super().closeEvent(event)

    def reject(self):
        self._cleanup_dup_worker()
        super().reject()
