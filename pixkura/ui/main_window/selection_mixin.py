"""Multi-select bar, batch actions, and context menus mixin."""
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


class MainWindowSelectionMixin:
    def _get_active_file_view(self):
        cur = self.stacked_widget.currentWidget()
        if cur == self.page_detail:
            return self.list_detail
        if cur == self.page_files:
            return self.list_files
        return None

    def _get_current_view_paths(self):
        cur = self.stacked_widget.currentWidget()
        if cur == self.page_detail:
            return [it.get('id') for it in self.detail_model._data if it.get('id')]
        if cur == self.page_files:
            return [it.get('id') for it in self.files_model._data if it.get('id')]
        return []

    def toggle_select_mode(self, checked: bool):
        self.list_files.set_select_mode(bool(checked))
        self.list_detail.set_select_mode(bool(checked))
        self.btn_select_mode.setText(tr("main.btn_selecting") if checked else tr("main.btn_select"))
        self._update_selection_bar()

    def _sync_selection_ui_for_current_page(self):
        is_file_page = self._get_active_file_view() is not None
        if hasattr(self, "btn_select_mode"):
            self.btn_select_mode.setVisible(is_file_page)
        if not is_file_page:
            if hasattr(self, "selection_bar"):
                self.selection_bar.setVisible(False)
            return
        self._update_selection_bar()

    def _update_selection_bar(self, _count=None):
        if not hasattr(self, "selection_bar"):
            return
        active_view = self._get_active_file_view()
        if active_view is None:
            self.selection_bar.setVisible(False)
            return
        cnt = active_view.selected_count()
        in_mode = hasattr(self, "btn_select_mode") and self.btn_select_mode.isChecked()
        self.selection_bar.setVisible(cnt > 0 or in_mode)
        if cnt > 0:
            self.lbl_selection_count.setText(tr("main.sel_count", count=cnt))
        else:
            self.lbl_selection_count.setText(tr("main.sel_hint"))
        has_sel = cnt > 0
        self.btn_sel_copy.setEnabled(has_sel)
        self.btn_sel_export.setEnabled(has_sel)
        self.btn_sel_fav.setEnabled(has_sel)
        self.btn_sel_clear.setEnabled(has_sel or in_mode)

    def select_all_current_view(self):
        active_view = self._get_active_file_view()
        if active_view is not None:
            active_view.select_all()

    def invert_selection_current_view(self):
        active_view = self._get_active_file_view()
        if active_view is not None:
            active_view.invert_selection()

    def clear_selection_current_view(self):
        active_view = self._get_active_file_view()
        had_sel = active_view is not None and active_view.selected_count() > 0
        if active_view is not None:
            active_view.clear_selection()
        if not had_sel and hasattr(self, "btn_select_mode") and self.btn_select_mode.isChecked():
            self.btn_select_mode.setChecked(False)

    def copy_selected_files_to_folder(self, explicit_paths=None):
        active_view = self._get_active_file_view()
        sel_paths = list(explicit_paths) if explicit_paths is not None else (
            active_view.selected_paths() if active_view is not None else []
        )
        if not sel_paths:
            return
        dlg = DatasetExporterDialog(
            self,
            file_paths=self._get_current_view_paths(),
            selected_paths=sel_paths,
            db_file=_mw.DB_FILE,
            initial_mode="COPY_ONLY",
            initial_rating="ALL",
        )
        dlg.exec()

    def export_selected_dataset(self, explicit_paths=None):
        active_view = self._get_active_file_view()
        sel_paths = list(explicit_paths) if explicit_paths is not None else (
            active_view.selected_paths() if active_view is not None else []
        )
        if not sel_paths:
            return
        dlg = DatasetExporterDialog(
            self,
            file_paths=self._get_current_view_paths(),
            selected_paths=sel_paths,
            db_file=_mw.DB_FILE,
            initial_mode="DATASET",
            initial_rating="ALL",
        )
        dlg.exec()

    def batch_favorite_selected(self, explicit_paths=None):
        active_view = self._get_active_file_view()
        sel_paths = list(explicit_paths) if explicit_paths is not None else (
            active_view.selected_paths() if active_view is not None else []
        )
        if not sel_paths:
            return
        added = set_files_favorite(_mw.DB_FILE, sel_paths, fav_state=True)
        self._refresh_tooltips_and_inspector()
        self.status_bar.showMessage(tr("main.status_batch_fav", count=added), 4000)

    def toggle_favorite_for_file(self, file_path):
        now_fav = toggle_file_favorite(_mw.DB_FILE, file_path)
        fname = os.path.basename(file_path)
        self.status_bar.showMessage(tr("main.status_fav_added" if now_fav else "main.status_fav_removed", name=fname), 3000)

    def regenerate_file_thumbnail(self, file_path, row_idx, model):
        pil_img = None
        try:
            pil_img, ftype = load_media_thumbnail(file_path)
            if pil_img and ftype != 'ERROR':
                thumb_img = make_thumbnail_rgb(pil_img, (240, 240))
                bio = io.BytesIO()
                thumb_img.save(bio, 'JPEG', quality=85)
                blob = bio.getvalue()

                cursor = self.main_db_conn.cursor()
                cursor.execute("INSERT OR REPLACE INTO file_thumbnails (path, image_data) VALUES (?, ?)", (file_path, blob))
                self.main_db_conn.commit()

                qimg = QImage()
                qimg.loadFromData(blob)
                pix = QPixmap.fromImage(qimg)
                pix = add_indicator(pix, ftype)
                new_icon = QIcon(pix)

                if file_path in self.file_item_map:
                    self.file_item_map[file_path]['icon'] = new_icon
                    self.file_item_map[file_path]['loaded'] = True
                if file_path in self.detail_item_map:
                    self.detail_item_map[file_path]['icon'] = new_icon
                    self.detail_item_map[file_path]['loaded'] = True

                model.update_icon(row_idx, new_icon)
                self.status_bar.showMessage(tr("main.status_thumb_regen", name=os.path.basename(file_path)), 3000)
            elif ftype == 'ERROR':
                self.status_bar.showMessage(tr("main.status_thumb_err", name=os.path.basename(file_path)), 4000)
        except Exception as e:
            logging.error(f"Error regenerating thumbnail for {file_path}: {e}")
        finally:
            if pil_img is not None:
                try: pil_img.close()
                except Exception: pass

    def open_in_explorer(self, file_path):
        show_in_file_manager(file_path)

    def show_folder_context_menu(self, pos):
        index = self.list_folders.indexAt(pos)
        if not index.isValid(): return
        item_data = self.folders_model.get_item_data(index.row())
        if not item_data: return
        aid = item_data.get('id')
        if not aid: return
        
        menu = QMenu(self)
        action_ai_scan = QAction(tr("main.ctx_folder_scan_ai"), self)
        artist_name = item_data.get('name') or aid
        action_ai_scan.triggered.connect(lambda: self.open_ai_tag_dialog(os.path.join(self.current_folder, aid), artist_name))
        menu.addAction(action_ai_scan)

        action_update_name = QAction(tr("main.ctx_folder_update_name"), self)
        action_update_name.triggered.connect(lambda: self.update_single_artist_name(aid))
        menu.addAction(action_update_name)

        action_randomize = QAction(tr("main.ctx_folder_rand_cover"), self)
        action_randomize.triggered.connect(lambda: self.randomize_single_folder_cover(aid))
        menu.addAction(action_randomize)
        menu.exec(self.list_folders.mapToGlobal(pos))

    def show_file_context_menu(self, pos):
        sender_list = self.sender()
        if not sender_list: return
        index = sender_list.indexAt(pos)
        if not index.isValid(): return
        item_data = sender_list.model().get_item_data(index.row())
        if not item_data: return
        file_path = item_data.get('id')
        if not file_path: return

        menu = QMenu(self)

        sel_paths = sender_list.selected_paths() if hasattr(sender_list, "selected_paths") else []
        if sel_paths:
            cnt = len(sel_paths)
            act_batch_copy = QAction(tr("main.ctx_sel_copy", count=cnt), self)
            act_batch_copy.triggered.connect(lambda: self.copy_selected_files_to_folder(sel_paths))
            menu.addAction(act_batch_copy)

            act_batch_export = QAction(tr("main.ctx_sel_export", count=cnt), self)
            act_batch_export.triggered.connect(lambda: self.export_selected_dataset(sel_paths))
            menu.addAction(act_batch_export)

            act_batch_fav = QAction(tr("main.ctx_sel_fav", count=cnt), self)
            act_batch_fav.triggered.connect(lambda: self.batch_favorite_selected(sel_paths))
            menu.addAction(act_batch_fav)

            act_clear_sel = QAction(tr("main.ctx_sel_clear"), self)
            act_clear_sel.triggered.connect(sender_list.clear_selection)
            menu.addAction(act_clear_sel)
            menu.addSeparator()
        
        action_lightbox = QAction(tr("main.ctx_file_lightbox"), self)
        action_lightbox.triggered.connect(lambda: self.open_lightbox_viewer(index.row(), sender_list.model()))
        menu.addAction(action_lightbox)

        is_fav = is_file_favorite(_mw.DB_FILE, file_path)
        fav_label = tr("main.ctx_file_unfav") if is_fav else tr("main.ctx_file_fav")
        action_fav = QAction(fav_label, self)
        action_fav.triggered.connect(lambda: self.toggle_favorite_for_file(file_path))
        menu.addAction(action_fav)

        action_open = QAction(tr("main.ctx_file_external"), self)
        action_open.triggered.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(file_path)))
        menu.addAction(action_open)

        action_show_tags = QAction(tr("main.ctx_file_view_tags"), self)
        action_show_tags.triggered.connect(lambda: self.show_ai_tags_dialog(file_path))
        menu.addAction(action_show_tags)

        if not sel_paths:
            action_copy_single = QAction(tr("main.ctx_file_copy"), self)
            action_copy_single.triggered.connect(lambda: self.copy_selected_files_to_folder([file_path]))
            menu.addAction(action_copy_single)

            action_export_single = QAction(tr("main.ctx_file_export"), self)
            action_export_single.triggered.connect(lambda: self.export_selected_dataset([file_path]))
            menu.addAction(action_export_single)

        action_explorer = QAction(tr("main.ctx_file_explorer"), self)
        action_explorer.triggered.connect(lambda: self.open_in_explorer(file_path))
        menu.addAction(action_explorer)

        action_reload_thumb = QAction(tr("main.ctx_file_regen_thumb"), self)
        action_reload_thumb.triggered.connect(lambda: self.regenerate_file_thumbnail(file_path, index.row(), sender_list.model()))
        menu.addAction(action_reload_thumb)

        menu.exec(sender_list.mapToGlobal(pos))

    def update_single_artist_name(self, aid):
        for _nw in getattr(self, "_name_update_workers", []):
            try: _nw.stop()
            except Exception: pass
        if hasattr(self, "_name_update_workers"):
            self._name_update_workers.clear()
        self.status_bar.showMessage(tr("main.status_lookup_artist", aid=aid))
        w = BooruNameUpdateWorker([aid])
        w.signals.api_updated.connect(self.handle_api_update)
        w.signals.api_log.connect(self.status_bar.showMessage)
        self.name_update_worker = w
        self._name_update_workers.append(w)
        self.api_pool.start(w)

    def randomize_single_folder_cover(self, aid):
        self.status_bar.showMessage(tr("main.status_rand_cover", aid=aid))
        w = ThumbnailGeneratorWorker(aid, os.path.join(self.current_folder, aid), _mw.DB_FILE, self.scan_gen_id, force_update=True)
        w.signals.folder_updated.connect(self.handle_cover_generated)
        self.bg_pool.start(w)

    def randomize_folder_covers(self):
        if not self.current_folder:
            return
        msgBox = QMessageBox(self)
        msgBox.setWindowTitle(tr("main.rand_cover_title"))
        msgBox.setText(tr("main.rand_cover_body"))
        
        btn_quick = msgBox.addButton(tr("main.rand_cover_quick"), QMessageBox.ButtonRole.AcceptRole)
        btn_full = msgBox.addButton(tr("main.rand_cover_full"), QMessageBox.ButtonRole.RejectRole)
        btn_cancel = msgBox.addButton(tr("common.cancel"), QMessageBox.ButtonRole.DestructiveRole)
        msgBox.setEscapeButton(btn_cancel)
        msgBox.setDefaultButton(btn_cancel)
        
        msgBox.exec()
        clicked = msgBox.clickedButton()
        if clicked == btn_cancel or clicked is None:
            return
            
        self.reset_and_kill_all()
        if not self.rb_folders.isChecked():
            self.rb_folders.blockSignals(True)
            self.rb_folders.setChecked(True)
            self.rb_folders.blockSignals(False)
            self.current_view_mode = 'folders'
            self.stacked_widget.setCurrentWidget(self.page_folders)
            self.btn_back.setVisible(False)
            self.path_input.setText(self.current_folder)
            self._sync_selection_ui_for_current_page()
        elif self.stacked_widget.currentWidget() == self.page_detail:
            self.stacked_widget.setCurrentWidget(self.page_folders)
            self.btn_back.setVisible(False)
            self.path_input.setText(self.current_folder)
            self._sync_selection_ui_for_current_page()
        
        self.folders_model.update_data([])
        self.folder_item_map.clear()
        
        if clicked == btn_quick:
            self.force_thumbnail_update = False
            self.quick_randomize_covers = True
        else:
            self.force_thumbnail_update = True
            self.quick_randomize_covers = False
            
        self.start_scan_folders_cached(self.current_folder)
