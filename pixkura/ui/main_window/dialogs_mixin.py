"""Inspector drawer, Lightbox launcher, tool dialogs, and DB/download sync mixin."""
import html
import io
import json
import logging
import os
import shlex
import sqlite3
import sys
import time
from collections import OrderedDict

from PyQt6.QtCore import (
    QEvent, QPoint, QSize, QStringListModel, Qt, QThreadPool, QTimer, QUrl,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QAction, QColor, QDesktopServices, QIcon, QImage, QKeySequence, QPixmap,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QCompleter, QDialog, QFileDialog,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListView, QMainWindow, QMenu,
    QMessageBox, QProgressBar, QPushButton, QRadioButton, QSlider, QSplitter,
    QStackedWidget, QTextEdit, QToolButton, QVBoxLayout, QWidget,
)

from pixkura.core.paths import ICON_ICO
from pixkura.core.config import (
    ALL_MEDIA_EXT, AppConfig, CONFIG_FILE,
)
from pixkura.core.i18n import (
    TRANSLATIONS, get_language, init_language_from_config,
    register_language_listener, set_language, tr, unregister_language_listener,
)
from pixkura.core.utils import (
    add_indicator, format_size, get_file_ctime, load_media_thumbnail,
    make_thumbnail_rgb, overlay_avatar_on_grid, safe_single_shot,
    show_in_file_manager,
)
from pixkura.data.database import (
    DatabaseSetup, get_all_characters, get_all_search_suggestions,
    get_all_series, get_file_tags, is_file_favorite, set_files_favorite,
    toggle_file_favorite,
)
from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog
from pixkura.ui.dialogs.corrupt_file import CorruptFileDialog
from pixkura.ui.dialogs.dataset_exporter import DatasetExporterDialog
from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog
from pixkura.ui.dialogs.duplicate_finder import DuplicateFinderDialog
from pixkura.ui.dialogs.relocate_library import RelocateLibraryDialog
from pixkura.ui.models.thumbnail_model import ThumbnailListModel
from pixkura.ui.style_sheet import DARK_STYLESHEET
from pixkura.ui.widgets.common import FlowLayout, LoadingOverlay
from pixkura.ui.widgets.quick_inspector import QuickInspectorPanel
from pixkura.ui.widgets.virtual_grid import ThumbnailItemDelegate, VirtualGridView
from pixkura.workers import (
    ApiFetcherWorker, BackgroundThumbnailPreloader, BooruNameUpdateWorker,
    DatabaseOptimizerWorker, FolderCacheScanner, ImageLoaderWorker,
    PixivDownloaderWorker, StreamScanner, ThumbnailGeneratorWorker,
    close_all_thread_local_conns,
)

import pixkura.ui.main_window as _mw


class MainWindowDialogsMixin:
    def toggle_inspector_panel(self, checked):
        if getattr(self, "_is_optimizing_db", False):
            return
        self.inspector_panel.setVisible(checked)
        if checked:
            total_w = max(self.main_splitter.width(), 900)
            self.main_splitter.setSizes([max(500, total_w - 310), 310])
            # Auto-inspect currently selected item if any
            cur = self.stacked_widget.currentWidget()
            view = self.list_folders if cur == self.page_folders else (self.list_detail if cur == self.page_detail else self.list_files)
            idx = view.currentIndex()
            if idx.isValid():
                self.update_inspector_from_view(view, idx)

    def update_inspector_from_view(self, view, index):
        if not hasattr(self, 'inspector_panel') or not self.inspector_panel.isVisible():
            return
        if not index or not index.isValid():
            return
        model = view.model()
        if not model or not hasattr(model, 'get_item_data'):
            return
        item_data = model.get_item_data(index.row())
        if not item_data:
            return
        item_type = item_data.get('type')
        item_id = item_data.get('id')
        icon = item_data.get('icon')
        if item_type == 'FILE' and item_id:
            self.inspector_panel.inspect_file(item_id, icon=icon, db_file=_mw.DB_FILE)
        elif item_id:
            folder_path = os.path.join(self.current_folder, str(item_id)) if self.current_folder else str(item_id)
            self.inspector_panel.inspect_folder(
                folder_path=folder_path,
                artist_id=str(item_id),
                display_name=item_data.get('name') or str(item_id),
                file_count=int(item_data.get('count') or 0),
                icon=icon,
                mtime=float(item_data.get('mtime') or 0.0),
                ctime=float(item_data.get('ctime') or 0.0),
            )

    def open_lightbox_for_path(self, file_path):
        if not file_path:
            return
        cur = self.stacked_widget.currentWidget()
        if cur == self.page_detail:
            row = self.detail_model.get_row_by_id(file_path)
            if row >= 0:
                self.open_lightbox_viewer(row, self.detail_model)
                if self.inspector_panel.isVisible() and self.inspector_panel.current_path == file_path:
                    self.inspector_panel.inspect_file(file_path, db_file=_mw.DB_FILE)
                return
        elif cur == self.page_files:
            row = self.files_model.get_row_by_id(file_path)
            if row >= 0:
                self.open_lightbox_viewer(row, self.files_model)
                if self.inspector_panel.isVisible() and self.inspector_panel.current_path == file_path:
                    self.inspector_panel.inspect_file(file_path, db_file=_mw.DB_FILE)
                return
        if os.path.exists(file_path):
            from pixkura.ui.lightbox.dialog import LightboxViewerDialog
            dlg = LightboxViewerDialog([file_path], current_index=0, parent=self)
            dlg.tag_search_requested.connect(self.apply_search_query_from_help)
            dlg.exec()
            if self.inspector_panel.isVisible() and self.inspector_panel.current_path == file_path:
                self.inspector_panel.inspect_file(file_path, db_file=_mw.DB_FILE)

    def on_inspector_favorite_toggled(self, file_path):
        self.toggle_favorite_for_file(file_path)
        if self.inspector_panel.isVisible() and self.inspector_panel.current_path == file_path:
            self.inspector_panel.inspect_file(file_path, db_file=_mw.DB_FILE)

    def open_image_external(self, index):
        if not index.isValid(): return
        self.open_lightbox_viewer(index.row(), self.detail_model)

    def open_lightbox_viewer(self, current_row, model):
        from pixkura.ui.lightbox.dialog import LightboxViewerDialog
        target_path = None
        selected_item = model.get_item_data(current_row)
        if selected_item:
            target_path = selected_item.get('id')

        file_paths = []
        target_idx = 0
        for r in range(model.rowCount()):
            item = model.get_item_data(r)
            if item and item.get('type') == 'FILE':
                pid = item.get('id')
                if pid:
                    if target_path and pid == target_path:
                        target_idx = len(file_paths)
                    file_paths.append(pid)
        
        if not file_paths:
            return
            
        dlg = LightboxViewerDialog(file_paths, current_index=target_idx, parent=self)
        dlg.tag_search_requested.connect(self.apply_search_query_from_help)
        dlg.exec()
        self._refresh_tooltips_and_inspector()

    def show_ai_tags_dialog(self, file_path):
        tags = get_file_tags(_mw.DB_FILE, file_path)
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("main.tags_dlg_title"))
        dlg.resize(500, 420)
        
        dlg_layout = QVBoxLayout(dlg)
        dlg_layout.setContentsMargins(16, 16, 16, 16)
        dlg_layout.setSpacing(12)

        lbl_fn = QLabel(f"<b>{tr('main.tags_dlg_file')}</b> {html.escape(os.path.basename(file_path))}")
        lbl_fn.setWordWrap(True)
        dlg_layout.addWidget(lbl_fn)

        text_edit = QTextEdit()
        text_edit.setReadOnly(True)
        text_edit.setStyleSheet("""
            QTextEdit {
                background-color: #121216;
                color: #f3f4f6;
                border: 1px solid #2d2d34;
                border-radius: 6px;
                padding: 8px;
                font-size: 13px;
            }
        """)

        html_content = []
        if tags and (tags.get('all') or tags.get('custom') or tags.get('is_favorite')):
            if tags.get('is_favorite'):
                html_content.append(f"<b style='color: #fbbf24;'>{tr('main.tags_dlg_fav')}</b><br><br>")

            if tags.get('custom'):
                html_content.append(f"<b style='color: #fcd34d;'>{tr('main.tags_dlg_custom')}</b><br>")
                custom_str = ", ".join([f"<b>#{html.escape(str(c[0]))}</b>" for c in tags['custom']])
                html_content.append(f"&nbsp;&nbsp;{custom_str}<br><br>")

            if tags.get('characters'):
                html_content.append(f"<b style='color: #60a5fa;'>{tr('main.tags_dlg_chars')}</b><br>")
                for c, conf in tags['characters']:
                    c_esc = html.escape(str(c))
                    c_title = html.escape(c.replace('_', ' ').title())
                    html_content.append(f"&nbsp;&nbsp;• <b>{c_title}</b> ({c_esc}) — <span style='color:#34d399;'>{int(conf*100)}%</span><br>")
                html_content.append("<br>")
            
            if tags.get('series'):
                html_content.append(f"<b style='color: #a78bfa;'>{tr('main.tags_dlg_series')}</b><br>")
                for s, conf in tags['series']:
                    s_esc = html.escape(str(s))
                    s_title = html.escape(s.replace('_', ' ').title())
                    html_content.append(f"&nbsp;&nbsp;• <b>{s_title}</b> ({s_esc}) — <span style='color:#34d399;'>{int(conf*100)}%</span><br>")
                html_content.append("<br>")

            has_rating = any(cat in (5, 9) for _, cat, _ in tags.get('all', []))
            if has_rating and tags.get('rating'):
                r = str(tags['rating'])
                r_color = "#34d399" if r == "general" else "#f59e0b" if r in ("sensitive", "questionable") else "#ef4444"
                html_content.append(f"<b style='color: #fbbf24;'>{tr('main.tags_dlg_rating')}</b> <span style='color: {r_color}; font-weight: bold;'>{html.escape(r.upper())}</span><br><br>")

            if tags.get('general'):
                html_content.append(f"<b style='color: #9ca3af;'>{tr('main.tags_dlg_general')}</b><br>")
                gen_tags = ", ".join([f"<span style='color:#d1d5db;'>{html.escape(str(g[0]))}</span> ({int(g[1]*100)}%)" for g in tags['general']])
                html_content.append(f"&nbsp;&nbsp;{gen_tags}<br>")
        else:
            html_content.append(f"<p style='color: #9ca3af;'>{tr('main.tags_dlg_none')}</p>")

        text_edit.setHtml("".join(html_content))
        dlg_layout.addWidget(text_edit)

        btn_row = QHBoxLayout()
        btn_copy = QPushButton(tr("main.tags_dlg_copy"))
        def copy_tags():
            all_tag_names = [t[0] for t in (tags.get('all', []) if tags else []) if t[0] not in ('__none__', 'favorite')]
            if all_tag_names:
                QApplication.clipboard().setText(", ".join(all_tag_names))
                btn_copy.setText(tr("main.tags_dlg_copied"))
                safe_single_shot(1500, btn_copy, lambda: btn_copy.setText(tr("main.tags_dlg_copy")))
        btn_copy.clicked.connect(copy_tags)
        btn_row.addWidget(btn_copy)

        btn_close = QPushButton(tr("common.close"))
        btn_close.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_close)
        dlg_layout.addLayout(btn_row)

        dlg.exec()

    def open_relocate_library_dialog(self):
        self.reset_and_kill_all()
        dlg = RelocateLibraryDialog(self, current_root=self.current_folder, db_file=_mw.DB_FILE)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.new_root_selected:
            new_root = dlg.new_root_selected
            self.current_folder = new_root
            self.path_input.setText(new_root)
            self.config['last_folder'] = new_root
            self.save_config()
            if hasattr(self, 'inspector_panel'):
                self.inspector_panel.clear_inspection()
            self.folders_model.update_data([])
            self.folder_item_map.clear()
            self.files_model.update_data([])
            self.file_item_map.clear()
            self.detail_model.update_data([])
            self.detail_item_map.clear()
            self.refresh_character_filters()
            self.current_view_mode = None
            self.refresh_view()

    def open_ai_tag_dialog(self, specific_folder=None, artist_name=None):
        if not specific_folder:
            if hasattr(self, 'stacked_widget') and self.stacked_widget.currentWidget() == self.page_detail:
                specific_folder = self.path_input.text()
                artist_name = os.path.basename(specific_folder)
        dlg = AiTagDialog(self, initial_root_path=specific_folder, target_artist_name=artist_name)
        dlg.exec()
        self.refresh_character_filters()
        self._refresh_tooltips_and_inspector()

    def open_dashboard_dialog(self):
        from pixkura.ui.dialogs.dashboard_dialog import DashboardDialog
        dlg = DashboardDialog(self, on_apply_query=self.apply_search_query_from_help)
        dlg.exec()

    def open_duplicate_finder_dialog(self):
        dlg = DuplicateFinderDialog(self, root_path=self.current_folder or None, db_file=_mw.DB_FILE)
        dlg.exec()
        deleted = getattr(dlg, 'deleted_paths', None)
        if deleted:
            self.files_model.remove_ids(deleted)
            self.detail_model.remove_ids(deleted)
            for p in deleted:
                self.file_item_map.pop(p, None)
                self.detail_item_map.pop(p, None)
                self.file_icon_lru.pop(p, None)
                self.detail_icon_lru.pop(p, None)
            self.sync_after_download(getattr(dlg, 'affected_artists', None), self.current_folder)

    def open_corrupt_checker_dialog(self):
        dlg = CorruptFileDialog(self, root_path=self.current_folder or None)
        dlg.exec()

    def open_dataset_exporter_dialog(self):
        current_paths = self._get_current_view_paths()
        active_view = self._get_active_file_view()
        sel_paths = active_view.selected_paths() if active_view is not None else []

        if sel_paths:
            init_rating = "ALL"
        elif hasattr(self, "btn_sfw_lock") and self.btn_sfw_lock.isChecked():
            init_rating = "SFW"
        elif hasattr(self, "btn_nsfw_lock") and self.btn_nsfw_lock.isChecked():
            init_rating = "NSFW"
        else:
            rf = self.rating_filter.currentData() if hasattr(self, "rating_filter") else None
            if rf in ("QUESTIONABLE", "EXPLICIT"):
                rf = "NSFW"
            init_rating = rf if rf in ("SFW", "GENERAL", "SENSITIVE", "NSFW") else "SFW"

        dlg = DatasetExporterDialog(
            self,
            file_paths=current_paths,
            selected_paths=sel_paths,
            db_file=_mw.DB_FILE,
            initial_mode="DATASET",
            initial_rating=init_rating,
        )
        dlg.exec()

    def open_download_tool(self):
        dlg = PixivDownloadDialog(self, self.current_folder)
        dlg.exec()

    def sync_after_download(self, affected_artist_ids=None, output_dir=None):
        """
        Instantly synchronizes Folders, Artist Detail, All Files/Photos/Animate,
        and Character/Tag search filters after a download (complete, partial, or cancelled)
        without wiping or re-scanning the entire library from scratch.
        """
        self.refresh_character_filters()
        if not self.current_folder:
            return

        # Verify download target matches current library folder (case/slash insensitive on Windows)
        if output_dir:
            norm_cur = os.path.normcase(os.path.normpath(self.current_folder))
            norm_out = os.path.normcase(os.path.normpath(output_dir))
            if norm_out != norm_cur:
                return

        affected = [str(a).strip() for a in (affected_artist_ids or []) if str(a).strip()]

        # 1. Live-patch affected artist folders directly into folders_model & folder_item_map in 0ms
        if affected and self.folders_model.rowCount() > 0:
            new_items = []
            try:
                cur = self.main_db_conn.cursor()
                for aid in affected:
                    cur.execute(
                        """
                        SELECT t.artist_id, a.name, a.profile_blob, t.image_data,
                               t.folder_mtime, t.file_count, t.folder_ctime
                        FROM thumbnails t
                        LEFT JOIN artists a ON t.artist_id = a.artist_id
                        WHERE t.artist_id = ?
                        """,
                        (aid,)
                    )
                    row = cur.fetchone()
                    if not row:
                        continue
                    _, aname, profile_blob, grid_blob, mtime, fcount, ctime = row
                    dname = f"{aname} ({aid})" if aname else aid
                    mtime = mtime or 0.0
                    ctime = ctime or 0.0
                    fcount = fcount or 0

                    if aid in self.folder_item_map:
                        item_dict = self.folder_item_map[aid]
                        item_dict['name'] = dname
                        item_dict['count'] = fcount
                        item_dict['mtime'] = mtime
                        item_dict['ctime'] = ctime
                        if profile_blob:
                            item_dict['profile_blob'] = profile_blob
                        if grid_blob is None:
                            item_dict['grid_blob'] = None
                            item_dict['icon'] = self.default_folder_icon
                            item_dict['icon_loaded'] = False
                            self.folder_icon_lru.pop(aid, None)
                        else:
                            item_dict['grid_blob'] = grid_blob
                            item_dict['icon_loaded'] = False
                            self.folder_icon_lru.pop(aid, None)
                        r_idx = self.folders_model.get_row_by_id(aid)
                        if r_idx >= 0:
                            idx = self.folders_model.index(r_idx, 0)
                            self.folders_model.dataChanged.emit(
                                idx, idx,
                                [
                                    Qt.ItemDataRole.DecorationRole,
                                    Qt.ItemDataRole.DisplayRole,
                                    Qt.ItemDataRole.UserRole + 2,
                                    Qt.ItemDataRole.UserRole + 3,
                                    Qt.ItemDataRole.UserRole + 4,
                                ]
                            )
                    else:
                        item_dict = {
                            'id': aid,
                            'name': dname,
                            'icon': self.default_folder_icon,
                            'type': 'FOLDER',
                            'count': fcount,
                            'mtime': mtime,
                            'ctime': ctime,
                            'grid_blob': grid_blob,
                            'profile_blob': profile_blob,
                            'icon_loaded': False,
                        }
                        self.folder_item_map[aid] = item_dict
                        new_items.append(item_dict)

                    if grid_blob is None and fcount > 0:
                        self._queue_priority_missing_cover(aid)

                if new_items:
                    self.folders_model.append_items(new_items)
            except Exception as e:
                logging.error(f"Error patching folders after download: {e}")

        # 2. Refresh whichever page the user is currently viewing without kicking them out
        cur_page = self.stacked_widget.currentWidget()
        if cur_page == self.page_detail:
            detail_path = self.path_input.text().strip()
            if detail_path and os.path.isdir(detail_path):
                self.load_detail_images(detail_path)
            else:
                self.go_back()
        elif cur_page == self.page_files:
            self.perform_search()
        else:
            if not affected or self.folders_model.rowCount() == 0:
                self.current_view_mode = None
                self.folders_model.update_data([])
                self.folder_item_map.clear()
                self.refresh_view()
            else:
                if self.search_input.text().strip():
                    self.perform_search()
                else:
                    self.apply_sort(self.sort_combo.currentIndex())
                    self.folder_scroll_timer.start(15)
                self.status_bar.showMessage(
                    tr("main.status_library_synced", count=len(affected)),
                    5000,
                )

    def start_name_update(self):
        targets = []
        for item_dict in self.folder_item_map.values():
            aid = str(item_dict.get('id', ''))
            current_name = item_dict.get('name', '')
            if current_name == aid or current_name.startswith(f"{aid} ("):
                targets.append(aid)
                
        if not targets: 
            return QMessageBox.information(self, tr("common.info"), tr("main.update_names_none"))
            
        if len(targets) > 1000:
            reply = QMessageBox.question(self, tr("main.update_names_big_title"),
                                         tr("main.update_names_big_body", count=len(targets)),
                                         QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return
                
        for _nw in getattr(self, "_name_update_workers", []):
            try: _nw.stop()
            except Exception: pass
        if hasattr(self, "_name_update_workers"):
            self._name_update_workers.clear()
        self.status_bar.showMessage(tr("main.status_updating_names", count=len(targets)))
        
        w = BooruNameUpdateWorker(targets)
        w.signals.api_updated.connect(self.handle_api_update)
        w.signals.api_log.connect(self.status_bar.showMessage)
        self.name_update_worker = w
        self._name_update_workers.append(w)
        self.api_pool.start(w)

    @pyqtSlot(str, str, object)
    def handle_api_update(self, aid, name, avatar_blob):
        item_dict = self.folder_item_map.get(aid)
        if item_dict:
            item_dict['name'] = f"{name} ({aid})"
            
            if avatar_blob:
                item_dict['profile_blob'] = avatar_blob
                if aid in self.folder_icon_lru or item_dict.get('icon_loaded'):
                    grid_blob = item_dict.get('grid_blob')
                    if grid_blob:
                        qimg = QImage.fromData(grid_blob)
                        if not qimg.isNull():
                            qimg = overlay_avatar_on_grid(qimg, avatar_blob)
                            item_dict['icon'] = QIcon(QPixmap.fromImage(qimg))
                            self.folder_icon_lru[aid] = True
            
            row = self.folders_model.get_row_by_id(aid)
            if row >= 0:
                idx = self.folders_model.index(row, 0)
                self.folders_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole, Qt.ItemDataRole.DisplayRole])

    def optimize_database(self):
        if getattr(self, "_is_optimizing_db", False):
            return
        msg = QMessageBox.question(self, tr("main.opt_db_title"),
                                   tr("main.opt_db_body"),
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if msg == QMessageBox.StandardButton.Yes:
            self._is_optimizing_db = True
            self.reset_and_kill_all()
            for _pool in (self.bg_pool, self.fg_pool, self.scan_pool, self.api_pool):
                _pool.waitForDone(3000)
            if self.centralWidget():
                self.centralWidget().setEnabled(False)
            self.status_bar.showMessage(tr("main.status_opt_running"))
            self.loading_overlay.start(tr("main.overlay_optimize"))
            
            close_all_thread_local_conns()
            try:
                self.main_db_conn.close()
            except Exception:
                pass
                
            w = DatabaseOptimizerWorker(_mw.DB_FILE)
            w.signals.api_log.connect(self.handle_optimize_finished)
            self.bg_pool.start(w)

    def handle_optimize_finished(self, status):
        try:
            self.main_db_conn = sqlite3.connect(_mw.DB_FILE, check_same_thread=False)
        finally:
            self._is_optimizing_db = False
            if self.centralWidget():
                self.centralWidget().setEnabled(True)
            self.loading_overlay.stop()
        if hasattr(self, 'stacked_widget'):
            cur = self.stacked_widget.currentWidget()
            if cur == self.page_folders:
                self.folder_scroll_timer.start(25)
            elif cur == self.page_files:
                self.scroll_timer.start(25)
            elif cur == self.page_detail:
                self.detail_scroll_timer.start(25)
        if status == "SUCCESS":
            self.status_bar.showMessage(tr("main.status_opt_ok"))
            QMessageBox.information(self, tr("common.success"), tr("main.opt_db_ok"))
        else:
            self.status_bar.showMessage(tr("main.status_opt_fail"))
            QMessageBox.warning(self, tr("common.error"), tr("main.opt_db_fail", status=status))
