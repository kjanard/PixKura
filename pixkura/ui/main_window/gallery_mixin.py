"""Folder/file scanning, thumbnail loading, zoom, and view navigation mixin."""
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


class MainWindowGalleryMixin:
    def setup_list(self, lst):
        s = getattr(self, 'thumb_size', 180)
        lst.setIconSize(QSize(s, s)); lst.setViewMode(QListView.ViewMode.IconMode)
        lst.setResizeMode(QListView.ResizeMode.Adjust)
        lst.setSpacing(6)
        lst.setUniformItemSizes(True)
        lst.setGridSize(QSize(s + 20, s + 60))
        lst.setWordWrap(True)
        lst.setMouseTracking(True)
        lst.setItemDelegate(ThumbnailItemDelegate(lst, thumb_size=s))
        if hasattr(lst, 'zoom_wheel_requested'):
            lst.zoom_wheel_requested.connect(self._on_ctrl_wheel_zoom)

    def _on_ctrl_wheel_zoom(self, step):
        if hasattr(self, 'thumb_zoom_slider'):
            new_val = max(
                self.thumb_zoom_slider.minimum(),
                min(self.thumb_zoom_slider.maximum(), self.thumb_zoom_slider.value() + step),
            )
            if new_val != self.thumb_zoom_slider.value():
                self.thumb_zoom_slider.setValue(new_val)

    def _sync_list_zoom(self, lst, s):
        if lst is None:
            return
        if isinstance(lst, VirtualGridView):
            lst.set_zoom_size(s)
            return
        delegate = lst.itemDelegate()
        if isinstance(delegate, ThumbnailItemDelegate):
            delegate.set_thumb_size(s)
        lst.setIconSize(QSize(s, s))
        lst.setGridSize(QSize(s + 20, s + 60))

    def apply_thumbnail_zoom(self, size, persist=True):
        s = max(120, min(320, int(size)))
        self.thumb_size = s
        if hasattr(self, 'lbl_zoom_size'):
            self.lbl_zoom_size.setText(f"{s}px")

        # VirtualGridView zoom is O(1) (<1ms even with 277k items), so update all 3 views live at 60+ FPS!
        for lst in (getattr(self, 'list_folders', None), getattr(self, 'list_files', None), getattr(self, 'list_detail', None)):
            self._sync_list_zoom(lst, s)

        if hasattr(self, 'stacked_widget'):
            cur = self.stacked_widget.currentWidget()
            if cur == self.page_folders:
                self.folder_scroll_timer.start(25)
            elif cur == self.page_files:
                self.scroll_timer.start(25)
            elif cur == self.page_detail:
                self.detail_scroll_timer.start(25)
        if persist and hasattr(self, 'zoom_save_timer'):
            self.zoom_save_timer.start(400)

    def _persist_thumb_size(self):
        if "unittest" in sys.modules:
            return
        self.config["thumb_size"] = self.thumb_size
        self.save_config()

    def get_current_queue(self): return self.folder_queue if self.rb_folders.isChecked() else self.file_queue

    def reset_and_kill_all(self):
        if hasattr(self, 'loading_overlay') and self.loading_overlay:
            self.loading_overlay.stop()
        self.scan_gen_id += 1
        
        self.scan_timer.stop()
        self.scroll_timer.stop()
        self.folder_scroll_timer.stop()
        self.detail_scroll_timer.stop()

        if hasattr(self, 'bg_preloader') and self.bg_preloader:
            self.bg_preloader.stop()
            self.bg_preloader = None
        
        self.bg_pool.clear() 
        self.fg_pool.clear()
        self.scan_pool.clear()
        self.api_pool.clear()
        
        if self.name_update_worker:
            try: self.name_update_worker.stop()
            except Exception: pass
            self.name_update_worker = None
        for _nw in getattr(self, "_name_update_workers", []):
            try: _nw.stop()
            except Exception: pass
        if hasattr(self, "_name_update_workers"):
            self._name_update_workers.clear()

        if self.scan_worker:
            self.scan_worker.stop()
            for sig_name in ("scan_batch", "scan_finished", "folder_updated", "folders_removed", "api_log"):
                try:
                    getattr(self.scan_worker.signals, sig_name).disconnect()
                except Exception:
                    pass
            self.scan_worker = None
        
        # Reset icon_loaded for evicted folder covers so they are cleanly released from RAM
        for aid in list(self.folder_icon_lru.keys()):
            it = self.folder_item_map.get(aid)
            if it is not None:
                it['icon'] = self.default_folder_icon
                it['icon_loaded'] = False
        self.folder_icon_lru.clear()

        # Reset in-flight / evicted flags dropped by fg_pool.clear() so visible items never stay stuck gray
        for p in list(self.file_icon_lru.keys()):
            it = self.file_item_map.get(p)
            if it is not None:
                it['icon'] = self.default_file_icon
                it['loaded'] = False
        for p in list(self.detail_icon_lru.keys()):
            it = self.detail_item_map.get(p)
            if it is not None:
                it['icon'] = self.default_file_icon
                it['loaded'] = False
        for p, it in self.file_item_map.items():
            if it.get('loaded'):
                it['icon'] = self.default_file_icon
                it['loaded'] = False
        for p, it in self.detail_item_map.items():
            if it.get('loaded'):
                it['icon'] = self.default_file_icon
                it['loaded'] = False
        self.file_icon_lru.clear()
        self.detail_icon_lru.clear()
            
        self.folder_queue = []
        self.file_queue = []
        self._priority_cover_inflight.clear()
        self.force_thumbnail_update = False
        self.quick_randomize_covers = False

    def _on_rb_folders_clicked(self):
        if self.stacked_widget.currentWidget() == self.page_detail:
            self.go_back()

    def refresh_view(self):
        if not self.current_folder: return
        if getattr(self, "_is_closing", False) or getattr(self, "_is_optimizing_db", False):
            return
        
        if self.rb_folders.isChecked():
            target_mode = 'folders'
        elif self.rb_all.isChecked():
            target_mode = 'all'
        elif self.rb_photos.isChecked():
            target_mode = 'photos'
        else:
            target_mode = 'anim'
            
        if hasattr(self, 'current_view_mode') and self.current_view_mode == target_mode:
            sender = self.sender()
            if sender is not None and isinstance(sender, QRadioButton):
                return
                
        self.current_view_mode = target_mode
        self.reset_and_kill_all()

        # Always clear artist-detail navigation state when switching views via radio buttons / toggles
        if hasattr(self, 'btn_back'):
            self.btn_back.setVisible(False)
        if hasattr(self, 'path_input'):
            self.path_input.setText(self.current_folder)
        if hasattr(self, 'list_detail'):
            self.list_detail.clear_selection()
        if hasattr(self, 'detail_model') and self.detail_model.rowCount() > 0:
            self.detail_model.update_data([])
            self.detail_item_map.clear()

        self.sort_combo.blockSignals(True)
        current_sort_idx = self.sort_combo.currentIndex()
        if current_sort_idx < 0: current_sort_idx = 0

        if self.rb_folders.isChecked():
            self.stacked_widget.setCurrentWidget(self.page_folders); self.btn_rescan.setText(tr("main.act_rescan_folders"))
            self._sync_list_zoom(self.list_folders, self.thumb_size)
            self.btn_randomize_covers.setVisible(True)
            self.advanced_filter_widget.setVisible(False)
            
            self.sort_combo.clear()
            self.sort_combo.addItems(self._sort_combo_labels(folders=True))
            self.sort_combo.setCurrentIndex(min(current_sort_idx, self.sort_combo.count() - 1))
            self.sort_combo.blockSignals(False)
            
            self.apply_sort(self.sort_combo.currentIndex())
            self._sync_selection_ui_for_current_page()
            
            if self.folders_model.rowCount() == 0 or not self._folder_scan_completed:
                self.start_scan_folders_cached(self.current_folder)
            else:
                if not self.folder_queue:
                    self.folder_queue = [
                        aid for aid, it in self.folder_item_map.items()
                        if it.get('grid_blob') is None and int(it.get('count') or 0) > 0
                    ]
                if self.folder_queue: self.scan_timer.start()
                if self.search_input.text().strip() or self.folders_model.rowCount() != len(self.folder_item_map):
                    raw_text = self.search_input.text().strip()
                    from pixkura.data.query_parser import parse_search_query
                    parsed_q = parse_search_query(raw_text)
                    has_file_filter = (
                        parsed_q.has_tag_or_rating_filter(active_rating=None)
                        or bool(parsed_q.file_types)
                        or parsed_q.min_size is not None
                        or parsed_q.max_size is not None
                    )
                    all_items = list(self.folder_item_map.values())
                    if raw_text and not has_file_filter:
                        kw = raw_text.lower()
                        filtered = [it for it in all_items if kw in it.get('name', '').lower() or kw in str(it.get('id', '')).lower()]
                    else:
                        filtered = all_items
                    self.folders_model.update_data(filtered)
                    self.folders_model.sort(self.sort_combo.currentIndex())
                    self.status_bar.showMessage(tr("main.status_found_folders", count=len(filtered)))
                    self.folder_scroll_timer.start(50)
                else:
                    self.folder_scroll_timer.start(50)
        else:
            self.stacked_widget.setCurrentWidget(self.page_files); self.btn_rescan.setText(tr("main.act_rescan_files"))
            self._sync_list_zoom(self.list_files, self.thumb_size)
            self.btn_randomize_covers.setVisible(False)
            self.advanced_filter_widget.setVisible(True)
            
            self.sort_combo.clear()
            self.sort_combo.addItems(self._sort_combo_labels(folders=False))
            self.sort_combo.setCurrentIndex(min(current_sort_idx, self.sort_combo.count() - 1))
            self.sort_combo.blockSignals(False)
            
            self.apply_sort(self.sort_combo.currentIndex())
            self._sync_selection_ui_for_current_page()
            self.perform_search()

    def start_scan_folders_cached(self, folder, force_full=False, deep_check=False):
        self._folder_scan_completed = False
        self.folders_model.update_data([])
        self.folder_item_map.clear()
        self.status_bar.showMessage(tr("main.status_loading_folders")); self.progress_bar.setVisible(True)
        self.loading_overlay.start(tr("main.overlay_folders"))
        
        self.scan_worker = FolderCacheScanner(folder, _mw.DB_FILE, self.scan_gen_id, force_full=force_full, deep_check=deep_check)
        self.scan_worker.signals.scan_batch.connect(self.handle_folder_cache_batch)
        self.scan_worker.signals.folder_updated.connect(self.handle_folder_updated)
        self.scan_worker.signals.folders_removed.connect(self.handle_folders_removed)
        self.scan_worker.signals.scan_finished.connect(self.handle_new_folder_found)
        self.scan_worker.signals.api_log.connect(self.status_bar.showMessage)
        self.scan_pool.start(self.scan_worker)

    @pyqtSlot(int, list)
    def handle_folder_cache_batch(self, gen_id, batch):
        if gen_id != self.scan_gen_id: return
        new_items = []
        for data in batch:
            aid = data[0]
            name = data[1]
            grid_blob = data[2]
            profile_blob = data[3]
            mtime = data[4] if len(data) > 4 and data[4] is not None else 0.0
            fcount = data[5] if len(data) > 5 and data[5] is not None else 0
            ctime = data[6] if len(data) > 6 and data[6] is not None else 0.0
            item_dict = {
                'id': aid,
                'name': name,
                'icon': self.default_folder_icon,
                'type': 'FOLDER',
                'count': fcount,
                'mtime': mtime,
                'ctime': ctime,
                'grid_blob': grid_blob,
                'profile_blob': profile_blob,
                'icon_loaded': False,
            }
            new_items.append(item_dict)
            self.folder_item_map[aid] = item_dict
            if int(fcount or 0) > 0 and (grid_blob is None or self.force_thumbnail_update or self.quick_randomize_covers):
                self.folder_queue.append(aid)
        self.folders_model.append_items(new_items)
        if self.folder_queue:
            self.total_to_generate = len(self.folder_queue)
            self.generated_count = 0
            self.status_bar.showMessage(tr("main.status_gen_thumbs", count=self.total_to_generate))
            if self.rb_folders.isChecked(): self.scan_timer.start()
        self.folder_scroll_timer.start(50)

    @pyqtSlot(int, str, str, object, int, float, float)
    def handle_cover_generated(self, gen_id, aid, name, blob_data, fcount, mtime=0.0, ctime=0.0):
        """Slot for ThumbnailGeneratorWorker so failed/empty covers never re-queue in an infinite loop."""
        self.handle_folder_updated(gen_id, aid, name, blob_data, fcount, mtime, ctime, allow_requeue=False)

    @pyqtSlot(int, str, str, object, int, float, float)
    def handle_folder_updated(self, gen_id, aid, name, blob_data, fcount, mtime=0.0, ctime=0.0, allow_requeue=True):
        if gen_id != self.scan_gen_id: return
        self._priority_cover_inflight.discard(aid)
        if aid in self.folder_item_map:
            item_dict = self.folder_item_map[aid]
            if blob_data is not None and isinstance(blob_data, (bytes, bytearray)):
                item_dict['grid_blob'] = blob_data
                if aid in self.folder_queue:
                    try:
                        self.folder_queue.remove(aid)
                    except ValueError:
                        pass
                if aid in self.folder_icon_lru or item_dict.get('icon_loaded'):
                    qimg = QImage.fromData(blob_data)
                    if not qimg.isNull():
                        profile_blob = item_dict.get('profile_blob')
                        if profile_blob:
                            qimg = overlay_avatar_on_grid(qimg, profile_blob)
                        item_dict['icon'] = QIcon(QPixmap.fromImage(qimg))
                        item_dict['icon_loaded'] = True
                        self.folder_icon_lru[aid] = True
                        # Refresh Quick Inspector preview live if user is currently inspecting this folder
                        if (
                            hasattr(self, 'inspector_panel')
                            and self.inspector_panel.isVisible()
                            and self.inspector_panel.current_mode == "folder"
                            and self.inspector_panel.current_path
                            and os.path.basename(self.inspector_panel.current_path) == str(aid)
                        ):
                            self.inspector_panel._set_preview_pixmap(item_dict['icon'].pixmap(240, 240))
                else:
                    item_dict['icon_loaded'] = False
            elif blob_data is None:
                # Folder cover was invalidated (e.g. files added/removed) -> clear cached blob so cover worker regenerates it
                item_dict['grid_blob'] = None
                item_dict['icon'] = self.default_folder_icon
                item_dict['icon_loaded'] = False
                self.folder_icon_lru.pop(aid, None)
            item_dict['name'] = name
            item_dict['count'] = fcount
            if mtime: item_dict['mtime'] = mtime
            if ctime: item_dict['ctime'] = ctime
            
            row = self.folders_model.get_row_by_id(aid)
            if row >= 0:
                idx = self.folders_model.index(row, 0)
                self.folders_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole, Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.UserRole + 2, Qt.ItemDataRole.UserRole + 3, Qt.ItemDataRole.UserRole + 4])

            if allow_requeue and blob_data is None and int(fcount or 0) > 0 and aid not in self.folder_queue and aid not in self._priority_cover_inflight:
                self.folder_queue.append(aid)
                if not self.scan_timer.isActive() and self.rb_folders.isChecked():
                    self.scan_timer.start()
                if self.rb_folders.isChecked():
                    self.folder_scroll_timer.start(25)

    @pyqtSlot(int, list)
    def handle_folders_removed(self, gen_id, deleted_aids):
        if gen_id != self.scan_gen_id or not deleted_aids:
            return
        drop_set = set(deleted_aids)
        for aid in drop_set:
            self.folder_item_map.pop(aid, None)
            self.folder_icon_lru.pop(aid, None)
            self._priority_cover_inflight.discard(aid)
        if self.folder_queue:
            self.folder_queue = [a for a in self.folder_queue if a not in drop_set]
        self.folders_model.remove_ids(drop_set)

    @pyqtSlot(int, int)
    def handle_new_folder_found(self, gen_id, count):
        if gen_id != self.scan_gen_id: return
        self._folder_scan_completed = True
        self.progress_bar.setVisible(False); self.status_bar.showMessage(tr("main.status_folders_loaded"))
        idx = self.sort_combo.currentIndex()
        if idx >= 0:
            self.folders_model.sort(idx)
        self.loading_overlay.stop()
        self.folder_scroll_timer.start(50)

    def start_scan_all_files(self, folder, use_cache=True, filter_mode='ALL',
                             min_size=None, max_size=None, min_mtime=None, search_keyword=None,
                             tag_filter=None, parsed_query=None, rating_filter='ALL', sync_disk=False,
                             date_field='mtime'):
        self.files_model.update_data([])
        self.all_scanned_files = []
        self.file_item_map.clear()

        info_parts = [filter_mode]
        if rating_filter and rating_filter != 'ALL':
            info_parts.append(f"Rating: {rating_filter}")
        if tag_filter:
            info_parts.append(f"Tag: {tag_filter}")
        if parsed_query and parsed_query.raw_text:
            info_parts.append(f"Query: {parsed_query.raw_text}")
        elif search_keyword:
            info_parts.append(f"Keyword: {search_keyword}")

        self.status_bar.showMessage(tr("main.status_indexing", info=' | '.join(info_parts))); self.progress_bar.setVisible(True)
        self.loading_overlay.start(tr("main.overlay_files"))
        
        self.scan_worker = StreamScanner(folder, _mw.DB_FILE, self.scan_gen_id, use_cache, filter_mode,
                                         min_size, max_size, min_mtime, search_keyword, tag_filter,
                                         parsed_query=parsed_query, rating_filter=rating_filter,
                                         sync_disk=sync_disk, date_field=date_field)
        self.scan_worker.signals.scan_batch.connect(self.handle_stream_batch); self.scan_worker.signals.scan_finished.connect(self.handle_stream_finished)
        self.scan_pool.start(self.scan_worker); self.scan_timer.start()

    def force_rescan_files(self):
        if getattr(self, "_is_optimizing_db", False):
            return
        msgBox = QMessageBox(self)
        msgBox.setWindowTitle(tr("main.rescan_title"))
        msgBox.setText(tr("main.rescan_body"))
        
        btn_quick = msgBox.addButton(tr("main.rescan_quick"), QMessageBox.ButtonRole.AcceptRole)
        btn_full = msgBox.addButton(tr("main.rescan_full"), QMessageBox.ButtonRole.RejectRole)
        btn_optimize = msgBox.addButton(tr("main.rescan_opt"), QMessageBox.ButtonRole.ActionRole)
        btn_cancel = msgBox.addButton(tr("common.cancel"), QMessageBox.ButtonRole.DestructiveRole)
        msgBox.setEscapeButton(btn_cancel)
        msgBox.setDefaultButton(btn_cancel)
        
        msgBox.exec()
        clicked = msgBox.clickedButton()
        
        if clicked == btn_cancel or clicked is None:
            return
            
        if clicked == btn_optimize:
            self.optimize_database()
            return

        if not self.current_folder or not os.path.isdir(self.current_folder):
            QMessageBox.warning(self, tr("main.invalid_folder_title"), tr("main.invalid_folder_body"))
            return

        self.reset_and_kill_all()

        is_full = (clicked == btn_full)

        if self.stacked_widget.currentWidget() == self.page_detail and not is_full:
            detail_path = self.path_input.text().strip()
            if detail_path and os.path.isdir(detail_path):
                self.load_detail_images(detail_path)
            else:
                self.go_back()
            return

        if self.rb_folders.isChecked():
            self.folders_model.update_data([])
            self.folder_item_map.clear()
            
            if is_full:
                try:
                    c = self.main_db_conn.cursor()
                    c.execute("DELETE FROM thumbnails")
                    c.execute("DELETE FROM file_index")
                    self.main_db_conn.commit()
                except Exception as e:
                    logging.error(f"DB Error: {e}")
            self.start_scan_folders_cached(self.current_folder, force_full=is_full, deep_check=True)
        else:
            if is_full:
                try:
                    c = self.main_db_conn.cursor()
                    c.execute("DELETE FROM file_index")
                    self.main_db_conn.commit()
                except Exception as e:
                    logging.error(f"DB Error: {e}")
            self.files_model.update_data([])
            
            mode = 'ALL'
            if self.rb_photos.isChecked(): mode = 'PHOTO'
            elif self.rb_anim.isChecked(): mode = 'ANIMATE'
            self.last_filter_mode = mode
            
            size_idx = self.size_filter.currentIndex()
            min_size, max_size = None, None
            if size_idx == 1: max_size = 2 * 1024 * 1024
            elif size_idx == 2: min_size, max_size = 2 * 1024 * 1024, 10 * 1024 * 1024
            elif size_idx == 3: min_size, max_size = 10 * 1024 * 1024, 50 * 1024 * 1024
            elif size_idx == 4: min_size = 50 * 1024 * 1024

            date_idx = self.date_filter.currentIndex()
            min_mtime = None
            if date_idx == 1: min_mtime = time.time() - 24 * 60 * 60
            elif date_idx == 2: min_mtime = time.time() - 7 * 24 * 60 * 60
            elif date_idx == 3: min_mtime = time.time() - 30 * 24 * 60 * 60
            elif date_idx == 4: min_mtime = time.time() - 365 * 24 * 60 * 60
            
            from pixkura.data.query_parser import parse_search_query
            parsed_q = parse_search_query(self.search_input.text().strip())
            active_rating = self.rating_filter.currentData() if hasattr(self, 'rating_filter') else 'ALL'
            if hasattr(self, 'btn_sfw_lock') and self.btn_sfw_lock.isChecked():
                active_rating = 'SFW'
                parsed_q.rating = 'SFW'
            elif hasattr(self, 'btn_nsfw_lock') and self.btn_nsfw_lock.isChecked():
                active_rating = 'NSFW'
                parsed_q.rating = 'NSFW'
            elif parsed_q.rating and parsed_q.rating != 'ALL':
                active_rating = parsed_q.rating

            date_field = self.date_field_combo.currentData() if hasattr(self, 'date_field_combo') else 'mtime'
            char_filter_val = self._get_selected_character_filter()
            self.start_scan_all_files(self.current_folder, use_cache=not is_full, filter_mode=mode,
                                      min_size=min_size, max_size=max_size, min_mtime=min_mtime,
                                      search_keyword=None,
                                      tag_filter=char_filter_val,
                                      parsed_query=parsed_q,
                                      rating_filter=active_rating,
                                      sync_disk=True,
                                      date_field=date_field)

    @pyqtSlot(int, list)
    def handle_stream_batch(self, gen_id, batch_files):
        if gen_id != self.scan_gen_id: return
        self.all_scanned_files.extend(batch_files)
        self.status_bar.showMessage(tr("main.status_found_files", count=len(self.all_scanned_files)))

    @pyqtSlot(int, int)
    def handle_stream_finished(self, gen_id, total_count):
        if gen_id != self.scan_gen_id: return
        self.progress_bar.setVisible(False)
        self.status_bar.showMessage(tr("main.status_building_ui", count=total_count))
        QApplication.processEvents()
        if gen_id != self.scan_gen_id:
            return

        # Deduplicate while preserving order
        seen_paths = {}
        for item_data in self.all_scanned_files:
            path = item_data[0] if isinstance(item_data, tuple) else item_data
            seen_paths[path] = item_data

        new_items = []
        for path, item_data in seen_paths.items():
            size = item_data[1] if isinstance(item_data, tuple) and len(item_data) > 1 else 0
            mtime = item_data[2] if isinstance(item_data, tuple) and len(item_data) > 2 else 0.0
            ctime = item_data[3] if isinstance(item_data, tuple) and len(item_data) > 3 else 0.0

            item_dict = {
                'id': path,
                'name': os.path.basename(path),
                'icon': self.default_file_icon,
                'type': 'FILE',
                'count': size,
                'mtime': mtime or 0.0,
                'ctime': ctime or 0.0,
                'loaded': False
            }
            new_items.append(item_dict)
            self.file_item_map[path] = item_dict

        self.files_model.update_data(new_items)
        idx = self.sort_combo.currentIndex()
        if idx >= 0:
            self.files_model.sort(idx)
        self.status_bar.showMessage(tr("main.status_ready_files", count=len(new_items)))

        self.scroll_timer.start(25)

        paths_only = list(seen_paths.keys())
        self.all_scanned_files = []
        
        if hasattr(self, 'bg_preloader') and self.bg_preloader:
            self.bg_preloader.stop()
            self.bg_preloader = None
        from pixkura.workers import BackgroundThumbnailPreloader
        self.bg_preloader = BackgroundThumbnailPreloader(paths_only, _mw.DB_FILE, self.scan_gen_id)
        self.bg_pool.start(self.bg_preloader)
        self.loading_overlay.stop()

    def process_loading_queue(self):
        queue = self.get_current_queue()
        if not queue:
            self.scan_timer.stop()
            self.force_thumbnail_update = False
            self.quick_randomize_covers = False
            return
        if self.bg_pool.activeThreadCount() >= self.bg_pool.maxThreadCount():
            return
        batch = queue[:20]
        if self.rb_folders.isChecked(): self.folder_queue = self.folder_queue[20:]
        else: self.file_queue = self.file_queue[20:]
        
        is_folder_task = isinstance(batch[0], str) 
        if is_folder_task:
            for aid in batch:
                if aid in self._priority_cover_inflight:
                    continue
                item_dict = self.folder_item_map.get(aid)
                if (
                    item_dict is not None
                    and item_dict.get('grid_blob') is not None
                    and not self.force_thumbnail_update
                    and not self.quick_randomize_covers
                ):
                    continue
                w = ThumbnailGeneratorWorker(aid, os.path.join(self.current_folder, aid), _mw.DB_FILE, self.scan_gen_id, force_update=self.force_thumbnail_update, quick_randomize=self.quick_randomize_covers)
                w.signals.folder_updated.connect(self.handle_cover_generated)
                self.bg_pool.start(w, priority=0)

    def handle_main_click(self, index):
        if not index.isValid(): return
        item_data = index.model().get_item_data(index.row())
        if not item_data: return
        data_type = item_data.get('type')
        path_or_id = item_data.get('id')
        if data_type == 'FOLDER': 
            self.open_artist_folder(path_or_id)
        else: 
            self.open_lightbox_viewer(index.row(), index.model())

    def open_artist_folder(self, aid):
        path = os.path.join(self.current_folder, aid)
        if not os.path.exists(path): return
        self.scan_timer.stop()
        self.list_detail.clear_selection()
        self.stacked_widget.setCurrentWidget(self.page_detail)
        self._sync_list_zoom(self.list_detail, self.thumb_size)
        self.btn_back.setVisible(True)
        self.path_input.setText(path)
        self.load_detail_images(path)
        self._sync_selection_ui_for_current_page()

    def load_detail_images(self, path):
        """Loads artist folder images using Viewport Lazy Loading & LRU Cache for instant open and low RAM."""
        self.detail_model.update_data([])
        self.detail_item_map.clear()
        self.detail_icon_lru.clear()
        self.fg_pool.clear()
        self._priority_cover_inflight.clear()
        try:
            files = []
            with os.scandir(path) as it:
                for e in it:
                    if e.is_file() and not e.name.startswith('.') and os.path.splitext(e.name)[1].lower() in ALL_MEDIA_EXT:
                        files.append(e.path)
        except Exception:
            files = []

        new_items = []
        for f in files:
            try:
                st = os.stat(f)
                size = st.st_size
                mtime = st.st_mtime
                ctime = get_file_ctime(st)
            except Exception:
                size = 0
                mtime = 0.0
                ctime = 0.0

            item_dict = {
                'id': f,
                'name': os.path.basename(f),
                'icon': self.default_file_icon,
                'type': 'FILE',
                'count': size,
                'mtime': mtime,
                'ctime': ctime,
                'loaded': False
            }
            new_items.append(item_dict)
            self.detail_item_map[f] = item_dict

        self.detail_model.update_data(new_items)
        self.apply_sort(self.sort_combo.currentIndex())
        self.status_bar.showMessage(tr("main.status_detail_files", count=len(new_items), name=os.path.basename(path)))
        self.detail_scroll_timer.start(15)

        if files:
            if hasattr(self, 'bg_preloader') and self.bg_preloader:
                self.bg_preloader.stop()
                self.bg_preloader = None
            self.bg_preloader = BackgroundThumbnailPreloader(files, _mw.DB_FILE, self.scan_gen_id)
            self.bg_pool.start(self.bg_preloader)

    def load_visible_detail_thumbnails(self):
        try:
            if self.stacked_widget.currentWidget() != self.page_detail:
                return

            total_items = self.detail_model.rowCount()
            if total_items == 0:
                return

            viewport = self.list_detail.viewport()
            w = viewport.width()
            h = viewport.height()
            if w <= 0 or h <= 0:
                min_row, max_row = 0, min(total_items - 1, 40)
            else:
                rows = []
                step_y = max(30, h // 8)
                step_x = max(30, w // 6)
                for y in range(0, h + step_y, step_y):
                    cy = min(y, h - 1)
                    for x in range(0, w + step_x, step_x):
                        cx = min(x, w - 1)
                        idx = self.list_detail.indexAt(QPoint(cx, cy))
                        if idx.isValid():
                            rows.append(idx.row())
                if not rows:
                    min_row, max_row = 0, min(total_items - 1, 40)
                else:
                    min_row, max_row = min(rows), max(rows)

            buf_start = max(0, min_row - 25)
            buf_end = min(total_items, max_row + 60)

            current_active_paths = set()
            for r in range(buf_start, buf_end):
                item_dict = self.detail_model.get_item_data(r)
                if not item_dict:
                    continue
                path = item_dict['id']
                current_active_paths.add(path)

                if not item_dict.get('loaded', False):
                    item_dict['loaded'] = True
                    worker = ImageLoaderWorker(path, _mw.DB_FILE, self.scan_gen_id, lambda: self.scan_gen_id)
                    worker.signals.image_loaded.connect(self.update_single_detail_thumbnail)
                    self.fg_pool.start(worker)
                else:
                    if path in self.detail_icon_lru:
                        self.detail_icon_lru.move_to_end(path)

            while len(self.detail_icon_lru) > self.MAX_DETAIL_CACHE:
                old_path, _ = self.detail_icon_lru.popitem(last=False)
                if old_path not in current_active_paths:
                    item_dict = self.detail_item_map.get(old_path)
                    if item_dict and item_dict.get('loaded'):
                        item_dict['icon'] = self.default_file_icon
                        item_dict['loaded'] = False
                        row = self.detail_model.get_row_by_id(old_path)
                        if row >= 0:
                            idx = self.detail_model.index(row, 0)
                            self.detail_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])
        except Exception as e:
            logging.debug(f"Exception in load_visible_detail_thumbnails: {e}")

    @pyqtSlot(int, str, QImage, str)
    def update_single_detail_thumbnail(self, gen_id, path, qimg, ftype):
        try:
            if gen_id != self.scan_gen_id:
                return
            if path in self.detail_item_map:
                item_dict = self.detail_item_map[path]
                if qimg and not qimg.isNull():
                    pix = QPixmap.fromImage(qimg)
                else:
                    pix = QPixmap(240, 240)
                    pix.fill(QColor(40, 40, 40))
                pix = add_indicator(pix, ftype)
                item_dict['icon'] = QIcon(pix)

                self.detail_icon_lru[path] = True
                self.detail_icon_lru.move_to_end(path)

                row = self.detail_model.get_row_by_id(path)
                if row >= 0:
                    idx = self.detail_model.index(row, 0)
                    self.detail_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])
        except RuntimeError:
            pass

    @pyqtSlot(int, str, QImage, str)
    def add_detail_item(self, gen_id, path, qimg, ftype):
        if path in self.detail_item_map:
            self.update_single_detail_thumbnail(gen_id, path, qimg, ftype)
            return
        if qimg and not qimg.isNull():
            pix = QPixmap.fromImage(qimg)
        else:
            pix = QPixmap(240, 240)
            pix.fill(QColor(40, 40, 40))
            
        pix = add_indicator(pix, ftype)
        icon = QIcon(pix)
        
        try:
            st = os.stat(path)
            size = st.st_size
            mtime = st.st_mtime
            ctime = get_file_ctime(st)
        except Exception:
            size = 0
            mtime = 0.0
            ctime = 0.0

        item_dict = {
            'id': path,
            'name': os.path.basename(path),
            'icon': icon,
            'type': 'FILE',
            'count': size,
            'mtime': mtime,
            'ctime': ctime
        }
        self.detail_item_map[path] = item_dict
        self.detail_model.append_items([item_dict])

    def go_back(self):
        if getattr(self, "_is_optimizing_db", False):
            return
        if self.stacked_widget.currentWidget() != self.page_detail:
            return
        self.detail_scroll_timer.stop()
        if hasattr(self, 'bg_preloader') and self.bg_preloader:
            self.bg_preloader.stop()
            self.bg_preloader = None
        self.fg_pool.clear()
        self._priority_cover_inflight.clear()
        self.list_detail.clear_selection()
        self.detail_model.update_data([])
        self.detail_item_map.clear()
        self.detail_icon_lru.clear()
        if self.rb_folders.isChecked():
            self.stacked_widget.setCurrentWidget(self.page_folders)
            self._sync_list_zoom(self.list_folders, self.thumb_size)
            self.folder_scroll_timer.start(25)
        else:
            self.stacked_widget.setCurrentWidget(self.page_files)
            self._sync_list_zoom(self.list_files, self.thumb_size)
            self.scroll_timer.start(25)
        if self.get_current_queue(): self.scan_timer.start()
        self.btn_back.setVisible(False); self.path_input.setText(self.current_folder)
        self._sync_selection_ui_for_current_page()

    @staticmethod
    def _is_legacy_empty_quadrant_cover(qimg: QImage) -> bool:
        """
        Detects pre-V.34 2x2 folder covers that left empty dark (30,30,30) quadrants
        on folders with 1-3 images by sampling 5 points in the bottom-right quadrant (<0.005ms).
        """
        if qimg is None or qimg.isNull() or qimg.width() < 230 or qimg.height() < 230:
            return False
        for px, py in ((140, 140), (180, 180), (220, 140), (140, 220), (220, 220)):
            c = qimg.pixelColor(px, py)
            if abs(c.red() - 30) > 8 or abs(c.green() - 30) > 8 or abs(c.blue() - 30) > 8:
                return False
        return True

    def _queue_adaptive_cover_upgrade(self, aid: str):
        if not self.current_folder:
            return
        folder_path = os.path.join(self.current_folder, str(aid))
        if not os.path.isdir(folder_path):
            return
        w = ThumbnailGeneratorWorker(
            aid, folder_path, _mw.DB_FILE, self.scan_gen_id, force_update=True
        )
        w.signals.folder_updated.connect(self.handle_cover_generated)
        self.bg_pool.start(w, priority=1)

    def _queue_priority_missing_cover(self, aid: str):
        """Immediately generates a missing cover for a folder currently visible in the viewport on fg_pool."""
        if not self.current_folder or aid in self._priority_cover_inflight:
            return
        folder_path = os.path.join(self.current_folder, str(aid))
        if not os.path.isdir(folder_path):
            return
        self._priority_cover_inflight.add(aid)
        if aid in self.folder_queue:
            try:
                self.folder_queue.remove(aid)
            except ValueError:
                pass
        w = ThumbnailGeneratorWorker(
            aid, folder_path, _mw.DB_FILE, self.scan_gen_id, force_update=False
        )
        w.signals.folder_updated.connect(self.handle_cover_generated)
        self.fg_pool.start(w, priority=2)

    def load_visible_folder_icons(self):
        try:
            if self.stacked_widget.currentWidget() != self.page_folders:
                return

            total_items = self.folders_model.rowCount()
            if total_items == 0:
                return

            viewport = self.list_folders.viewport()
            w = viewport.width()
            h = viewport.height()
            if w <= 0 or h <= 0:
                return

            rows = []
            step_y = max(30, h // 8)
            step_x = max(30, w // 6)
            for y in range(0, h + step_y, step_y):
                cy = min(y, h - 1)
                for x in range(0, w + step_x, step_x):
                    cx = min(x, w - 1)
                    idx = self.list_folders.indexAt(QPoint(cx, cy))
                    if idx.isValid():
                        rows.append(idx.row())

            if not rows:
                min_row = 0
                max_row = min(total_items - 1, 60)
            else:
                min_row = min(rows)
                max_row = max(rows)

            buf_start = max(0, min_row - 50)
            buf_end = min(total_items, max_row + 120)
            upgrade_end = min(total_items, max_row + 16)

            current_active_ids = set()
            changed_rows = []

            for r in range(buf_start, buf_end):
                item_dict = self.folders_model.get_item_data(r)
                if not item_dict:
                    continue
                aid = item_dict['id']
                current_active_ids.add(aid)

                self.folder_icon_lru[aid] = True
                self.folder_icon_lru.move_to_end(aid)

                decoded_qimg = None
                if not item_dict.get('icon_loaded', False):
                    grid_blob = item_dict.get('grid_blob')
                    if grid_blob:
                        qimg = QImage.fromData(grid_blob)
                        if not qimg.isNull():
                            decoded_qimg = qimg
                            profile_blob = item_dict.get('profile_blob')
                            if profile_blob:
                                qimg = overlay_avatar_on_grid(qimg, profile_blob)
                            item_dict['icon'] = QIcon(QPixmap.fromImage(qimg))
                    item_dict['icon_loaded'] = True
                    changed_rows.append(r)

                # Priority visible-first generation: if a visible folder has no cover yet, generate it immediately on fg_pool
                if (
                    min_row <= r < upgrade_end
                    and self.current_folder
                    and item_dict.get('grid_blob') is None
                    and int(item_dict.get('count') or 0) > 0
                    and aid not in self._priority_cover_inflight
                ):
                    self._queue_priority_missing_cover(aid)

                # Seamlessly auto-upgrade visible legacy 1-3 image covers (with empty dark quadrants) in background
                elif (
                    min_row <= r < upgrade_end
                    and self.current_folder
                    and not item_dict.get('adaptive_upgraded', False)
                    and int(item_dict.get('count') or 0) in (1, 2, 3)
                ):
                    item_dict['adaptive_upgraded'] = True
                    check_img = decoded_qimg
                    if check_img is None:
                        grid_blob = item_dict.get('grid_blob')
                        if grid_blob:
                            check_img = QImage.fromData(grid_blob)
                    if check_img is not None and self._is_legacy_empty_quadrant_cover(check_img):
                        self._queue_adaptive_cover_upgrade(aid)

            if changed_rows:
                min_c = min(changed_rows)
                max_c = max(changed_rows)
                top_idx = self.folders_model.index(min_c, 0)
                bottom_idx = self.folders_model.index(max_c, 0)
                self.folders_model.dataChanged.emit(top_idx, bottom_idx, [Qt.ItemDataRole.DecorationRole])

            while len(self.folder_icon_lru) > self.MAX_FOLDER_CACHE:
                old_aid, _ = self.folder_icon_lru.popitem(last=False)
                if old_aid not in current_active_ids:
                    item_dict = self.folder_item_map.get(old_aid)
                    if item_dict and item_dict.get('icon_loaded'):
                        item_dict['icon'] = self.default_folder_icon
                        item_dict['icon_loaded'] = False
                        row = self.folders_model.get_row_by_id(old_aid)
                        if row >= 0:
                            idx = self.folders_model.index(row, 0)
                            self.folders_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])

        except Exception as e:
            logging.debug(f"[main.py] Exception in load_visible_folder_icons: {e}")

    def load_visible_thumbnails(self):
        try:
            if self.stacked_widget.currentWidget() != self.page_files:
                return

            total_items = self.files_model.rowCount()
            if total_items == 0:
                return

            viewport = self.list_files.viewport()
            w = viewport.width()
            h = viewport.height()
            if w <= 0 or h <= 0:
                return

            rows = []
            step_y = max(30, h // 8)
            step_x = max(30, w // 6)
            for y in range(0, h + step_y, step_y):
                cy = min(y, h - 1)
                for x in range(0, w + step_x, step_x):
                    cx = min(x, w - 1)
                    idx = self.list_files.indexAt(QPoint(cx, cy))
                    if idx.isValid():
                        rows.append(idx.row())

            if not rows:
                min_row = 0
                max_row = min(total_items - 1, 40)
            else:
                min_row = min(rows)
                max_row = max(rows)

            buf_start = max(0, min_row - 30)
            buf_end = min(total_items, max_row + 80)

            current_active_paths = set()
            for r in range(buf_start, buf_end):
                item_dict = self.files_model.get_item_data(r)
                if not item_dict:
                    continue
                path = item_dict['id']
                current_active_paths.add(path)

                if not item_dict.get('loaded', False):
                    item_dict['loaded'] = True
                    w = ImageLoaderWorker(path, _mw.DB_FILE, self.scan_gen_id, lambda: self.scan_gen_id)
                    w.signals.image_loaded.connect(self.update_single_file_thumbnail)
                    self.fg_pool.start(w)
                else:
                    if path in self.file_icon_lru:
                        self.file_icon_lru.move_to_end(path)

            while len(self.file_icon_lru) > self.MAX_FILE_CACHE:
                old_path, _ = self.file_icon_lru.popitem(last=False)
                if old_path not in current_active_paths:
                    item_dict = self.file_item_map.get(old_path)
                    if item_dict and item_dict.get('loaded'):
                        item_dict['icon'] = self.default_file_icon
                        item_dict['loaded'] = False
                        row = self.files_model.get_row_by_id(old_path)
                        if row >= 0:
                            idx = self.files_model.index(row, 0)
                            self.files_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])

        except Exception as e:
            logging.debug(f"[main.py] Exception in load_visible_thumbnails: {e}")

    @pyqtSlot(int, str, QImage, str)
    def update_single_file_thumbnail(self, gen_id, path, qimg, ftype):
        try:
            if gen_id != self.scan_gen_id: return
            if path in self.file_item_map:
                item_dict = self.file_item_map[path]
                if qimg and not qimg.isNull():
                    pix = QPixmap.fromImage(qimg)
                else:
                    pix = QPixmap(240, 240)
                    pix.fill(QColor(40, 40, 40))
                pix = add_indicator(pix, ftype)
                item_dict['icon'] = QIcon(pix)
                
                self.file_icon_lru[path] = True
                self.file_icon_lru.move_to_end(path)
                
                row = self.files_model.get_row_by_id(path)
                if row >= 0:
                    idx = self.files_model.index(row, 0)
                    self.files_model.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])
        except RuntimeError:
            pass
        except Exception as e:
            logging.debug(f"[main.py] Exception in update_single_file_thumbnail for {path}: {e}")
