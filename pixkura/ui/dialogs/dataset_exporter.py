"""LoRA / Kohya_ss dataset exporter dialog and live counter worker."""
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

_DETACHED_COMPONENT_THREADS = set()

class _DatasetCountWorker(QThread):
    """
    Background worker that resolves Dataset Exporter candidate paths using optional
    Rating filter (`ALL` / `SFW` / `GENERAL` / `SENSITIVE` / `NSFW`) and optional
    Danbooru-style Character/Series/Tag query (`char:...`, `series:...`, `-tag`, etc.)
    without blocking the GUI thread.
    """
    finished = pyqtSignal(int, list)  # req_id, resolved_paths

    def __init__(self, req_id, db_file, base_paths, rating_mode="SFW", query_text=""):
        super().__init__()
        self.req_id = int(req_id)
        self.db_file = db_file
        self.base_paths = list(base_paths or [])
        self.rating_mode = (rating_mode or "SFW").upper()
        self.query_text = (query_text or "").strip()
        self._conn = None
        self._is_cancelled = False
        self.result_paths = []

    def stop(self):
        self._is_cancelled = True
        c = self._conn
        if c is not None:
            try:
                c.interrupt()
            except Exception:
                pass

    @staticmethod
    def resolve_dataset_paths(conn, base_paths, rating_mode="SFW", query_text=""):
        """Synchronously resolves matching paths for a given scope, rating mode, and query."""
        from pixkura.data.query_parser import (
            parse_search_query, resolve_matching_paths, SearchQuery,
            NSFW_ALL_FILTER_TAGS, SENSITIVE_ECCHI_TAGS,
        )
        cursor = conn.cursor()
        rating_mode = (rating_mode or "SFW").upper()
        query_text = (query_text or "").strip()

        # 1. Determine base universe
        if base_paths:
            candidates = list(base_paths)
        else:
            cursor.execute("SELECT path FROM file_index")
            candidates = [r[0] for r in cursor.fetchall()]
            if not candidates:
                cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name != '__none__' AND category != 99")
                candidates = [r[0] for r in cursor.fetchall()]

        if not candidates:
            return []

        # Fast-path: no rating filter and no query text -> return base paths untouched
        if rating_mode == "ALL" and not query_text:
            return candidates

        # 2. Apply query_parser if query_text or standard rating filter is active
        parsed = parse_search_query(query_text) if query_text else None
        qp_rating = "SFW" if rating_mode == "GENERAL" else rating_mode
        if parsed is not None:
            if rating_mode != "ALL":
                parsed.rating = qp_rating
            matched = resolve_matching_paths(conn, parsed, active_rating=qp_rating)
        else:
            matched = resolve_matching_paths(conn, SearchQuery(), active_rating=qp_rating)

        # Plain keywords inside query_text match filename OR tag_name
        if parsed is not None and parsed.keywords:
            kw_sets = []
            for kw in parsed.keywords:
                kw_low = kw.lower()
                cursor.execute(
                    "SELECT DISTINCT path FROM file_tags WHERE tag_name = ? OR tag_name LIKE ?",
                    (kw_low, f"%{kw_low}%"),
                )
                tag_hits = {r[0] for r in cursor.fetchall()}
                fn_hits = {p for p in candidates if kw_low in os.path.basename(p).lower()}
                kw_sets.append(tag_hits | fn_hits)
            kw_matched = set.intersection(*kw_sets) if kw_sets else set()
            matched = kw_matched if matched is None else (matched & kw_matched)

        # File type / size filters from query_text
        if parsed is not None and (parsed.file_types or parsed.min_size or parsed.max_size):
            filtered_meta = set()
            for p in candidates:
                if matched is not None and p not in matched:
                    continue
                if parsed.file_types:
                    ext = os.path.splitext(p)[1].lower().lstrip(".")
                    if ext not in parsed.file_types:
                        continue
                if parsed.min_size or parsed.max_size:
                    try:
                        sz = os.path.getsize(p)
                    except Exception:
                        continue
                    if parsed.min_size and sz < parsed.min_size:
                        continue
                    if parsed.max_size and sz > parsed.max_size:
                        continue
                filtered_meta.add(p)
            matched = filtered_meta

        # Strict GENERAL rating = SFW minus Sensitive/Ecchi tags
        if rating_mode == "GENERAL":
            sens_ph = ",".join(["?"] * len(SENSITIVE_ECCHI_TAGS))
            cursor.execute(
                f"SELECT DISTINCT path FROM file_tags WHERE tag_name IN ({sens_ph})",
                SENSITIVE_ECCHI_TAGS,
            )
            sens_set = {r[0] for r in cursor.fetchall()}
            nsfw_ph = ",".join(["?"] * len(NSFW_ALL_FILTER_TAGS))
            cursor.execute(
                f"SELECT DISTINCT path FROM file_tags WHERE tag_name IN ({nsfw_ph})",
                NSFW_ALL_FILTER_TAGS,
            )
            nsfw_set = {r[0] for r in cursor.fetchall()}
            if matched is not None:
                matched = matched - sens_set - nsfw_set
            else:
                matched = set(candidates) - sens_set - nsfw_set

        if matched is None:
            return candidates
        return [p for p in candidates if p in matched]

    def run(self):
        resolved = []
        conn = None
        try:
            conn = sqlite3.connect(self.db_file, timeout=10.0)
            self._conn = conn
            if not self._is_cancelled:
                resolved = self.resolve_dataset_paths(
                    conn, self.base_paths, self.rating_mode, self.query_text
                )
        except Exception:
            if not self._is_cancelled and self.rating_mode == "ALL" and not self.query_text:
                resolved = list(self.base_paths)
        finally:
            self._conn = None
            if conn is not None:
                try: conn.close()
                except Exception: pass

        if not self._is_cancelled:
            self.result_paths = list(resolved)
            self.finished.emit(self.req_id, resolved)

class DatasetExporterDialog(MinimizableDialog):
    """
    One-Click Dataset Exporter & File Copier for Kohya_ss / Stable Diffusion LoRA / Colab training.
    Supports Multi-Select scope, 5-level Rating filter, Character/Series/Tag query filter,
    Images+.txt / Copy Images Only / .txt Only modes, Tag Blacklist, and Cancel.
    """
    def __init__(self, parent=None, file_paths=None, default_dir="", db_file=DB_FILE,
                 selected_paths=None, initial_mode="DATASET", initial_rating=None, initial_query=""):
        super().__init__(parent)
        self.db_file = db_file or DB_FILE
        self.view_file_paths = list(file_paths or [])
        self.selected_file_paths = list(selected_paths or [])
        self.initial_file_paths = list(self.selected_file_paths or self.view_file_paths)
        self.output_dir = default_dir or ""
        self.worker = None
        self._last_exported_dir = ""
        self._req_counter = 0
        self._resolved_paths = []
        self._candidates_loaded = False
        self._count_worker = None
        self._is_closing = False

        self.setWindowTitle(tr("export.title"))
        self.resize(700, 620)
        self.setStyleSheet("""
            QDialog { background-color: #121216; color: #e5e7eb; }
            QGroupBox {
                border: 1px solid #2d2d38;
                border-radius: 8px;
                margin-top: 10px;
                padding-top: 12px;
                font-weight: bold;
                color: #60a5fa;
            }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; }
            QLineEdit, QComboBox {
                background-color: #1e1e2a; color: #f3f4f6;
                border: 1px solid #374151; border-radius: 6px; padding: 6px 8px;
            }
            QLineEdit:focus, QComboBox:focus { border: 1px solid #3b82f6; }
            QPushButton {
                background-color: #252538; color: #f3f4f6;
                border: 1px solid #3b82f6; border-radius: 6px;
                padding: 7px 14px; font-weight: bold;
            }
            QPushButton:hover { background-color: #3b82f6; color: white; }
            QPushButton:disabled { background-color: #1a1a22; border-color: #2d2d36; color: #64748b; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        lbl_title = QLabel(tr("export.banner"))
        lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #38bdf8;")
        layout.addWidget(lbl_title)

        # --- Group 1: Source Scope & Filter Conditions ---
        filter_group = QGroupBox(tr("export.grp_scope"))
        flt_layout = QVBoxLayout(filter_group)
        flt_layout.setSpacing(8)

        self.scope_group = QButtonGroup(self)
        self.rb_scope_selected = QRadioButton(tr("export.rb_selected", count=len(self.selected_file_paths)))
        self.rb_scope_view = QRadioButton(
            tr("export.rb_current_view", count=len(self.view_file_paths))
            if self.view_file_paths else tr("export.rb_library")
        )
        self.scope_group.addButton(self.rb_scope_selected)
        self.scope_group.addButton(self.rb_scope_view)

        scope_row = QHBoxLayout()
        scope_row.setSpacing(14)
        if self.selected_file_paths:
            self.rb_scope_selected.setChecked(True)
            scope_row.addWidget(self.rb_scope_selected)
            if self.view_file_paths and len(self.view_file_paths) != len(self.selected_file_paths):
                scope_row.addWidget(self.rb_scope_view)
        else:
            self.rb_scope_view.setChecked(True)
            self.rb_scope_selected.setVisible(False)
            scope_row.addWidget(self.rb_scope_view)
        scope_row.addStretch()
        flt_layout.addLayout(scope_row)

        self.rb_scope_selected.toggled.connect(self._schedule_count_refresh)
        self.rb_scope_view.toggled.connect(self._schedule_count_refresh)

        rating_row = QHBoxLayout()
        lbl_rat = QLabel(tr("export.lbl_rating"))
        lbl_rat.setFixedWidth(165)
        rating_row.addWidget(lbl_rat)
        self.combo_rating = QComboBox()
        self.combo_rating.addItem(tr("export.rating_sfw"), "SFW")
        self.combo_rating.addItem(tr("export.rating_general"), "GENERAL")
        self.combo_rating.addItem(tr("export.rating_sensitive"), "SENSITIVE")
        self.combo_rating.addItem(tr("export.rating_nsfw"), "NSFW")
        self.combo_rating.addItem(tr("export.rating_all"), "ALL")
        default_rat = (initial_rating or ("ALL" if self.selected_file_paths else "SFW")).upper()
        r_idx = self.combo_rating.findData(default_rat)
        self.combo_rating.setCurrentIndex(r_idx if r_idx >= 0 else 0)
        self.combo_rating.currentIndexChanged.connect(self._schedule_count_refresh)
        rating_row.addWidget(self.combo_rating, 1)
        flt_layout.addLayout(rating_row)

        query_row = QHBoxLayout()
        lbl_q = QLabel(tr("export.lbl_filter"))
        lbl_q.setFixedWidth(165)
        query_row.addWidget(lbl_q)
        self.input_filter_query = QLineEdit(initial_query or "")
        self.input_filter_query.setPlaceholderText(tr("export.filter_placeholder"))
        self.input_filter_query.textChanged.connect(self._schedule_count_refresh)
        query_row.addWidget(self.input_filter_query, 1)
        flt_layout.addLayout(query_row)

        self.lbl_count = QLabel(tr("export.count_loading"))
        self.lbl_count.setStyleSheet("color: #34d399; font-weight: bold; font-size: 13px; padding-top: 2px;")
        flt_layout.addWidget(self.lbl_count)

        layout.addWidget(filter_group)

        # --- Group 2: Export Mode & Caption Options ---
        opt_group = QGroupBox(tr("export.grp_options"))
        opt_layout = QVBoxLayout(opt_group)
        opt_layout.setSpacing(8)

        mode_row = QHBoxLayout()
        lbl_mode = QLabel(tr("export.lbl_mode"))
        lbl_mode.setFixedWidth(165)
        mode_row.addWidget(lbl_mode)
        self.combo_export_mode = QComboBox()
        self.combo_export_mode.addItem(tr("export.mode_dataset"), "DATASET")
        self.combo_export_mode.addItem(tr("export.mode_copy"), "COPY_ONLY")
        self.combo_export_mode.addItem(tr("export.mode_txt"), "TXT_ONLY")
        m_idx = self.combo_export_mode.findData((initial_mode or "DATASET").upper())
        self.combo_export_mode.setCurrentIndex(m_idx if m_idx >= 0 else 0)
        self.combo_export_mode.currentIndexChanged.connect(self._on_export_mode_changed)
        mode_row.addWidget(self.combo_export_mode, 1)
        opt_layout.addLayout(mode_row)

        self.chk_spaces = QCheckBox(tr("export.chk_spaces"))
        self.chk_spaces.setChecked(True)
        opt_layout.addWidget(self.chk_spaces)

        prefix_row = QHBoxLayout()
        lbl_pre = QLabel(tr("export.lbl_trigger"))
        lbl_pre.setFixedWidth(165)
        prefix_row.addWidget(lbl_pre)
        self.input_prefix = QLineEdit()
        self.input_prefix.setPlaceholderText(tr("export.trigger_placeholder"))
        prefix_row.addWidget(self.input_prefix, 1)
        opt_layout.addLayout(prefix_row)

        excl_row = QHBoxLayout()
        lbl_excl = QLabel(tr("export.lbl_blacklist"))
        lbl_excl.setFixedWidth(165)
        excl_row.addWidget(lbl_excl)
        self.input_exclude_tags = QLineEdit()
        self.input_exclude_tags.setPlaceholderText(tr("export.blacklist_placeholder"))
        excl_row.addWidget(self.input_exclude_tags, 1)
        opt_layout.addLayout(excl_row)

        thresh_row = QHBoxLayout()
        lbl_conf = QLabel(tr("export.lbl_min_conf"))
        lbl_conf.setFixedWidth(165)
        thresh_row.addWidget(lbl_conf)
        self.slider_conf = QSlider(Qt.Orientation.Horizontal)
        self.slider_conf.setRange(20, 85)
        self.slider_conf.setValue(35)
        self.lbl_conf_val = QLabel("0.35")
        self.lbl_conf_val.setStyleSheet("color: #38bdf8; font-weight: bold; min-width: 36px;")
        self.slider_conf.valueChanged.connect(lambda v: self.lbl_conf_val.setText(f"{v/100:.2f}"))
        thresh_row.addWidget(self.slider_conf, 1)
        thresh_row.addWidget(self.lbl_conf_val)
        opt_layout.addLayout(thresh_row)

        dir_row = QHBoxLayout()
        lbl_dir = QLabel(tr("export.lbl_dest"))
        lbl_dir.setFixedWidth(165)
        dir_row.addWidget(lbl_dir)
        self.input_dir = QLineEdit(self.output_dir)
        self.input_dir.setPlaceholderText(tr("export.dest_placeholder"))
        dir_row.addWidget(self.input_dir, 1)
        self.btn_browse = QPushButton(tr("export.btn_browse"))
        self.btn_browse.clicked.connect(self.browse_dir)
        dir_row.addWidget(self.btn_browse)
        opt_layout.addLayout(dir_row)

        layout.addWidget(opt_group)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.lbl_status = QLabel(tr("export.status_ready"))
        self.lbl_status.setStyleSheet("color: #9ca3af;")
        layout.addWidget(self.lbl_status)

        btn_row = QHBoxLayout()
        self.btn_export = QPushButton(tr("export.btn_start_dataset"))
        self.btn_export.setStyleSheet("background-color: #059669; border-color: #10b981; color: white; padding: 8px 18px;")
        self.btn_export.clicked.connect(self.start_export)
        btn_row.addWidget(self.btn_export)

        self.btn_cancel = QPushButton(tr("export.btn_cancel"))
        self.btn_cancel.setStyleSheet(
            "QPushButton { background-color: #991b1b; border-color: #ef4444; color: white; padding: 8px 14px; }"
            "QPushButton:hover { background-color: #dc2626; }"
            "QPushButton:disabled { background-color: #1a1a22; border-color: #2d2d36; color: #64748b; }"
        )
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self.cancel_export)
        btn_row.addWidget(self.btn_cancel)

        self.btn_open_out = QPushButton(tr("export.btn_open_out"))
        self.btn_open_out.setVisible(False)
        self.btn_open_out.clicked.connect(self._open_output_folder)
        btn_row.addWidget(self.btn_open_out)

        btn_row.addStretch()
        btn_close = QPushButton(tr("common.close"))
        btn_close.clicked.connect(self.close)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

        self._filter_debounce = QTimer(self)
        self._filter_debounce.setSingleShot(True)
        self._filter_debounce.setInterval(200)
        self._filter_debounce.timeout.connect(self._start_async_count)

        self._on_export_mode_changed()
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)
        safe_single_shot(0, self, self._start_async_count)

    def _active_base_paths(self):
        if self.selected_file_paths and self.rb_scope_selected.isChecked():
            return self.selected_file_paths
        return self.view_file_paths

    def _on_export_mode_changed(self):
        mode = self.combo_export_mode.currentData() or "DATASET"
        uses_captions = (mode != "COPY_ONLY")
        needs_dir = (mode != "TXT_ONLY")
        self.chk_spaces.setEnabled(uses_captions)
        self.input_prefix.setEnabled(uses_captions)
        self.input_exclude_tags.setEnabled(uses_captions)
        self.slider_conf.setEnabled(uses_captions)
        self.input_dir.setEnabled(needs_dir)
        self.btn_browse.setEnabled(needs_dir)
        if mode == "COPY_ONLY":
            self.btn_export.setText(tr("export.btn_start_copy"))
        elif mode == "TXT_ONLY":
            self.btn_export.setText(tr("export.btn_start_txt"))
        else:
            self.btn_export.setText(tr("export.btn_start_dataset"))

    def _schedule_count_refresh(self):
        self._candidates_loaded = False
        self._resolved_paths = []
        self.lbl_count.setText(tr("export.count_matching"))
        self._filter_debounce.start()

    def _start_async_count(self):
        self._stop_count_worker()
        self._req_counter += 1
        req_id = self._req_counter
        base_paths = self._active_base_paths()
        rating_mode = self.combo_rating.currentData() or "SFW"
        query_text = self.input_filter_query.text().strip()

        if base_paths and rating_mode == "ALL" and not query_text:
            self._on_candidates_loaded(req_id, list(base_paths))
            return

        self._count_worker = _DatasetCountWorker(
            req_id, self.db_file, base_paths, rating_mode=rating_mode, query_text=query_text
        )
        self._count_worker.finished.connect(self._on_candidates_loaded)
        self._count_worker.start()

    @pyqtSlot(int, list)
    def _on_candidates_loaded(self, req_id, resolved_paths):
        if req_id != self._req_counter:
            return
        self._resolved_paths = list(resolved_paths or [])
        self._candidates_loaded = True
        base_paths = self._active_base_paths()
        if base_paths:
            self.lbl_count.setText(tr("export.count_result_sub", resolved=len(self._resolved_paths), base=len(base_paths)))
        else:
            self.lbl_count.setText(tr("export.count_result", resolved=len(self._resolved_paths)))

    def _stop_count_worker(self):
        w = self._count_worker
        self._count_worker = None
        if w is not None:
            try:
                w.finished.disconnect(self._on_candidates_loaded)
            except Exception:
                pass
            if w.isRunning():
                w.stop()
                if not w.wait(300):
                    try:
                        w.setParent(None)
                    except Exception:
                        pass
                    _DETACHED_COMPONENT_THREADS.add(w)
                    try:
                        w.finished.connect(
                            lambda t=w: (_DETACHED_COMPONENT_THREADS.discard(t), t.deleteLater())
                        )
                    except Exception:
                        pass

    def _cleanup_export_workers(self):
        self._is_closing = True
        if hasattr(self, "_filter_debounce"):
            self._filter_debounce.stop()
        self._stop_count_worker()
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
        self._cleanup_export_workers()
        super().closeEvent(event)

    def reject(self):
        self._cleanup_export_workers()
        super().reject()

    def browse_dir(self):
        d = QFileDialog.getExistingDirectory(self, tr("export.browse_title"), self.input_dir.text())
        if d:
            self.input_dir.setText(d)

    def _open_output_folder(self):
        target = self._last_exported_dir or self.input_dir.text().strip()
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def cancel_export(self):
        if self.worker is not None:
            self.worker.stop()
            self.btn_cancel.setEnabled(False)
            self.lbl_status.setText(tr("export.status_stopping"))

    def start_export(self):
        mode = self.combo_export_mode.currentData() or "DATASET"
        copy_images = (mode in ("DATASET", "COPY_ONLY"))
        write_captions = (mode in ("DATASET", "TXT_ONLY"))

        out_dir = self.input_dir.text().strip()
        if copy_images and not out_dir:
            QMessageBox.warning(self, tr("common.warning"), tr("export.warn_no_dir"))
            return
        if hasattr(self, "_filter_debounce"):
            self._filter_debounce.stop()
        if not self._candidates_loaded:
            cw = self._count_worker
            if cw is not None and cw.isRunning() and cw.wait(4000):
                self._resolved_paths = list(getattr(cw, "result_paths", []))
                self._candidates_loaded = True
            else:
                self._stop_count_worker()
                conn = sqlite3.connect(self.db_file, timeout=10.0)
                try:
                    self._resolved_paths = _DatasetCountWorker.resolve_dataset_paths(
                        conn,
                        self._active_base_paths(),
                        rating_mode=self.combo_rating.currentData() or "SFW",
                        query_text=self.input_filter_query.text().strip(),
                    )
                    self._candidates_loaded = True
                finally:
                    conn.close()
        if not self._resolved_paths:
            QMessageBox.warning(self, tr("common.warning"), tr("export.warn_no_files"))
            return

        from pixkura.workers import DatasetExportWorker
        self.btn_export.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.btn_open_out.setVisible(False)
        self.progress_bar.setValue(0)
        self.lbl_status.setText(
            tr("export.status_copying") if mode == "COPY_ONLY" else tr("export.status_exporting")
        )

        self.worker = DatasetExportWorker(
            file_paths=self._resolved_paths,
            output_dir=out_dir,
            db_file=self.db_file,
            min_confidence=self.slider_conf.value() / 100.0,
            format_spaces=self.chk_spaces.isChecked(),
            prefix_tags=self.input_prefix.text().strip(),
            copy_images=copy_images,
            write_captions=write_captions,
            exclude_tags=self.input_exclude_tags.text().strip(),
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
        self.lbl_status.setText(tr("export.status_progress", cur=cur, tot=tot, name=fname))

    @pyqtSlot(int, str)
    def on_finished(self, count, out_dir):
        if getattr(self, "_is_closing", False):
            return
        was_cancelled = bool(self.worker and self.worker.was_cancelled)
        self.worker = None
        self.btn_export.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self._last_exported_dir = out_dir or ""
        if out_dir and os.path.isdir(out_dir):
            self.btn_open_out.setVisible(True)

        if was_cancelled:
            self.lbl_status.setText(tr("export.status_cancelled", count=count))
            QMessageBox.information(
                self, tr("export.done_cancelled_title"),
                tr("export.done_cancelled_body", count=count)
            )
        else:
            self.progress_bar.setValue(100)
            self.lbl_status.setText(tr("export.status_done", count=count, out_dir=out_dir))
            QMessageBox.information(
                self, tr("export.done_ok_title"),
                tr("export.done_ok_body", count=count)
            )
