import unittest
import sys
import os
from PyQt6.QtWidgets import QApplication

# Ensure workspace root is in sys.path
WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

app = QApplication.instance() or QApplication(sys.argv)

from pixkura.core.config import DB_FILE
from pixkura.data.database import get_dashboard_analytics
from pixkura.ui.dialogs.dashboard_dialog import DashboardDialog
from pixkura.ui.lightbox.dialog import LightboxViewerDialog

from unittest.mock import patch
from pixkura.core.utils import show_in_file_manager

class TestGalleryAndAudits(unittest.TestCase):
    def test_v34_adaptive_folder_covers_1_2_3_4_images(self):
        """Smart Adaptive Folder Covers must fill 240x240 without dark empty quadrants for 1, 2, 3, or 4 images."""
        import io
        import tempfile
        import shutil
        from PIL import Image
        from pixkura.workers import ThumbnailGeneratorWorker

        temp_dir = tempfile.mkdtemp(prefix="pixkura_adaptive_cover_")
        try:
            colors = [(230, 80, 80), (80, 210, 120), (80, 140, 240), (240, 200, 70)]
            filenames = []
            for idx, col in enumerate(colors):
                fn = f"img_{idx}.png"
                Image.new("RGB", (300, 300), col).save(os.path.join(temp_dir, fn))
                filenames.append(fn)

            worker = ThumbnailGeneratorWorker("999", temp_dir, ":memory:", 1, force_update=False)

            for count in (1, 2, 3, 4):
                img = worker.composite(temp_dir, filenames[:count])
                self.assertIsNotNone(img, f"composite failed for count={count}")
                self.assertEqual(img.size, (240, 240))
                # Verify all 4 quadrants are brightly filled (no empty dark ~(30,30,30) quadrant!)
                for qx, qy in ((60, 60), (180, 60), (60, 180), (180, 180)):
                    r, g, b = img.getpixel((qx, qy))
                    self.assertGreater(r + g + b, 200, f"Unexpected dark quadrant at ({qx},{qy}) for count={count}: {(r,g,b)}")

            # Legacy dark-empty-quadrant cover (30,30,30) should be flagged incomplete
            legacy = Image.new("RGB", (240, 240), (30, 30, 30))
            legacy.paste(Image.new("RGB", (120, 120), (220, 100, 100)), (0, 0))
            bio = io.BytesIO()
            legacy.save(bio, "JPEG", quality=85)
            self.assertTrue(worker.check_if_cover_incomplete(bio.getvalue(), stored_file_count=4))

            # Growth from 1 -> 4 files should trigger regeneration
            img_1 = worker.composite(temp_dir, filenames[:1])
            bio1 = io.BytesIO()
            img_1.save(bio1, "JPEG", quality=85)
            self.assertTrue(worker.check_if_cover_incomplete(bio1.getvalue(), stored_file_count=1))

            # Verify fast QImage legacy detector used by live viewport auto-upgrader
            from PyQt6.QtGui import QImage
            from pixkura.ui.main_window import PixivManagerApp
            q_legacy = QImage.fromData(bio.getvalue())
            q_adaptive = QImage.fromData(bio1.getvalue())
            self.assertTrue(PixivManagerApp._is_legacy_empty_quadrant_cover(q_legacy))
            self.assertFalse(PixivManagerApp._is_legacy_empty_quadrant_cover(q_adaptive))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v34_main_window_tools_sfw_zoom_chips_and_inspector(self):
        """Verify V.34 Main Window UX upgrades: Tools menu, SFW Lock, Zoom Slider, Filter Chips, and Quick Inspector."""
        import tempfile
        import shutil
        import sqlite3
        from PIL import Image
        from PyQt6.QtCore import QSize
        from pixkura.data.database import DatabaseSetup
        from pixkura.ui.main_window import PixivManagerApp

        win = PixivManagerApp()
        temp_dir = tempfile.mkdtemp(prefix="pixkura_ui_v34_")
        try:
            # 1. Consolidated Tools dropdown menu
            self.assertIsNotNone(win.btn_tools)
            self.assertIsNotNone(win.tools_menu)
            action_texts = [a.text() for a in win.tools_menu.actions() if not a.isSeparator()]
            self.assertTrue(any("Optimize Database" in t for t in action_texts))
            self.assertTrue(any("Relocate Library" in t for t in action_texts))

            # 2. Thumbnail Zoom Slider (120..320)
            win.thumb_zoom_slider.setValue(240)
            self.assertEqual(win.thumb_size, 240)
            self.assertEqual(win.lbl_zoom_size.text(), "240px")
            self.assertEqual(win.list_files.iconSize(), QSize(240, 240))
            self.assertEqual(win.list_folders.iconSize(), QSize(240, 240))
            self.assertEqual(win.list_detail.iconSize(), QSize(240, 240))

            # 3. 1-Click SFW & NSFW Mutually Exclusive Toggles
            win.current_folder = ""  # Avoid scanning disk during unit test
            win.btn_sfw_lock.setChecked(True)
            self.assertEqual(win.rating_filter.currentData(), "SFW")
            self.assertFalse(win.rating_filter.isEnabled())
            self.assertFalse(win.filter_chips_bar.isHidden())

            # Switching directly to NSFW must auto-unlock SFW and lock rating to NSFW
            win.btn_nsfw_lock.setChecked(True)
            self.assertFalse(win.btn_sfw_lock.isChecked())
            self.assertEqual(win.rating_filter.currentData(), "NSFW")
            self.assertFalse(win.rating_filter.isEnabled())
            self.assertFalse(win.filter_chips_bar.isHidden())

            win.btn_nsfw_lock.setChecked(False)
            self.assertTrue(win.rating_filter.isEnabled())
            self.assertEqual(win.rating_filter.currentData(), "ALL")

            # 4. Active Filter Chips & single-token removal
            win.search_input.setText("char:hatsune_miku -glasses is:fav")
            win.update_active_filter_chips()
            self.assertFalse(win.filter_chips_bar.isHidden())
            self.assertEqual(win.filter_chips_layout.count(), 4)  # 3 tokens + Clear All
            win._remove_search_token(1)  # Remove "-glasses"
            self.assertEqual(win.search_input.text(), "char:hatsune_miku is:fav")

            # 5. Collapsible Quick Inspector Drawer
            self.assertTrue(win.inspector_panel.isHidden())
            win.btn_inspector.setChecked(True)
            self.assertFalse(win.inspector_panel.isHidden())

            temp_db = os.path.join(temp_dir, "inspector.db")
            DatabaseSetup(temp_db)
            sample_img = os.path.join(temp_dir, "12345_p0.png")
            Image.new("RGB", (200, 150), (100, 160, 230)).save(sample_img)
            conn = sqlite3.connect(temp_db)
            conn.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                [
                    (sample_img, "hatsune_miku", 4, 0.99),
                    (sample_img, "vocaloid", 3, 0.99),
                    (sample_img, "general", 9, 0.99),
                    (sample_img, "twintails", 0, 0.95),
                ],
            )
            conn.commit()
            conn.close()

            clicked_queries = []
            win.inspector_panel.tag_clicked.connect(clicked_queries.append)
            win.inspector_panel.inspect_file(sample_img, db_file=temp_db)
            self.assertEqual(win.inspector_panel.lbl_title.text(), "12345_p0.png")
            self.assertIn("SFW", win.inspector_panel.lbl_rating.text())
            self.assertIn("200×150", win.inspector_panel.lbl_meta.text())

            # Click the character tag chip inside inspector
            tag_buttons = win.inspector_panel.tags_container.findChildren(type(win.btn_favorites))
            miku_btns = [b for b in tag_buttons if "hatsune miku" in b.text().lower()]
            self.assertEqual(len(miku_btns), 1)
            miku_btns[0].click()
            self.assertEqual(clicked_queries, ["char:hatsune_miku"])

            # 6. Verify O(1) VirtualGridView continuous zoom performance & scroll anchor on 50,000 items
            import time as _time
            from pixkura.ui.widgets.virtual_grid import VirtualGridView
            from pixkura.ui.models.thumbnail_model import ThumbnailListModel
            from PyQt6.QtCore import QPoint

            gv = VirtualGridView(thumb_size=180)
            gv.resize(1000, 600)
            big_model = ThumbnailListModel([{"id": str(i), "name": f"art_{i}.jpg", "type": "FILE"} for i in range(50000)])
            gv.setModel(big_model)
            gv.scrollTo(big_model.index(10000, 0))
            t0 = _time.perf_counter()
            for sz in range(120, 321, 10):
                gv.set_zoom_size(sz)
            elapsed_ms = (_time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 500.0, f"VirtualGridView 21 continuous zoom steps on 50k items took {elapsed_ms:.1f}ms")
            self.assertEqual(gv.iconSize(), QSize(320, 320))
            self.assertTrue(gv.indexAt(QPoint(40, 40)).isValid())
        finally:
            win.close()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v34_visible_folder_cover_priority_closed_db_retry_and_delegate_safety(self):
        """Verify visible missing covers dispatch immediately on fg_pool, closed-DB retry works silently, and delegate handles QImage safely."""
        import tempfile
        import shutil
        import sqlite3
        from PIL import Image
        from PyQt6.QtGui import QImage, QPainter
        from PyQt6.QtCore import QRect
        from PyQt6.QtWidgets import QStyleOptionViewItem
        from pixkura.data.database import DatabaseSetup
        from pixkura.ui.widgets.virtual_grid import ThumbnailItemDelegate
        from pixkura.ui.models.thumbnail_model import ThumbnailListModel
        from pixkura.workers import ThumbnailGeneratorWorker, close_all_thread_local_conns

        temp_dir = tempfile.mkdtemp(prefix="pixkura_cover_fix_")
        try:
            # 1. Delegate must safely paint QImage / QPixmap / QIcon without AttributeError
            delegate = ThumbnailItemDelegate(thumb_size=160)
            qim = QImage(100, 100, QImage.Format.Format_RGB32)
            qim.fill(0x4488CC)
            mdl = ThumbnailListModel([{"id": "1", "name": "test.png", "type": "FILE", "icon": qim}])
            canvas = QImage(200, 240, QImage.Format.Format_ARGB32)
            painter = QPainter(canvas)
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, 180, 220)
            delegate.paint(painter, opt, mdl.index(0, 0))
            painter.end()

            # 2. ThumbnailGeneratorWorker recovers cleanly if its pooled conn was closed mid-composite
            db_path = os.path.join(temp_dir, "cover_retry.db")
            DatabaseSetup(db_path)
            art_dir = os.path.join(temp_dir, "2284086")
            os.makedirs(art_dir, exist_ok=True)
            Image.new("RGB", (200, 200), (120, 180, 240)).save(os.path.join(art_dir, "12345_p0.png"))

            w = ThumbnailGeneratorWorker("2284086", art_dir, db_path, gen_id=1, force_update=True)
            orig_composite = w.composite
            def composite_and_close_db(path, files):
                res = orig_composite(path, files)
                # Simulate Optimize Database closing all pooled SQLite connections mid-composite
                close_all_thread_local_conns(shutting_down=False)
                return res

            emitted = []
            w.signals.folder_updated.connect(lambda *args: emitted.append(args))
            with patch.object(w, "composite", side_effect=composite_and_close_db):
                w.run()

            self.assertEqual(len(emitted), 1)
            self.assertIsNotNone(emitted[0][3])  # blob generated & emitted
            conn = sqlite3.connect(db_path)
            row = conn.execute("SELECT length(image_data), file_count FROM thumbnails WHERE artist_id='2284086'").fetchone()
            conn.close()
            self.assertIsNotNone(row)
            self.assertGreater(row[0], 500)
            self.assertEqual(row[1], 1)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_virtual_grid_multi_select_and_sort_preservation(self):
        """Verify VirtualGridView multi-select interactions, sort preservation, and checkbox rendering."""
        from PyQt6.QtCore import Qt, QRect, QPoint, QPointF
        from PyQt6.QtGui import QImage, QPainter, QMouseEvent, QKeyEvent
        from PyQt6.QtWidgets import QStyleOptionViewItem
        from pixkura.ui.widgets.virtual_grid import VirtualGridView, ThumbnailItemDelegate
        from pixkura.ui.models.thumbnail_model import ThumbnailListModel

        view = VirtualGridView(thumb_size=140)
        view.resize(700, 400)
        items = [
            {"id": f"C:/fake/art_{i:02d}.png", "name": f"art_{i:02d}.png", "type": "FILE", "count": i * 100}
            for i in range(6)
        ]
        model = ThumbnailListModel(items)
        view.setModel(model)

        # Disabled by default (e.g., Folders view)
        view.select_all()
        self.assertEqual(view.selected_count(), 0)

        # Enable multi-select
        view.set_multi_select_enabled(True)
        counts = []
        view.selection_changed.connect(counts.append)

        # Select Mode single-click toggles item
        view.set_select_mode(True)
        self.assertTrue(view.is_select_mode())
        r0_rect = view._item_rect(0, view._columns(), 0)
        c0 = QPointF(r0_rect.center())
        ev0 = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress, c0, c0,
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        )
        view.mousePressEvent(ev0)
        self.assertEqual(view.selected_rows(), [0])

        # Shift+Click row 3 selects range 0..3
        r3_rect = view._item_rect(3, view._columns(), 0)
        c3 = QPointF(r3_rect.center())
        ev3 = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress, c3, c3,
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier
        )
        view.mousePressEvent(ev3)
        self.assertEqual(view.selected_rows(), [0, 1, 2, 3])

        # Ctrl+Click row 1 unselects row 1 -> [0, 2, 3]
        r1_rect = view._item_rect(1, view._columns(), 0)
        c1 = QPointF(r1_rect.center())
        ev1 = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress, c1, c1,
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier
        )
        view.mousePressEvent(ev1)
        self.assertEqual(view.selected_rows(), [0, 2, 3])
        expected_ids = {"C:/fake/art_00.png", "C:/fake/art_02.png", "C:/fake/art_03.png"}
        self.assertEqual(set(view.selected_paths()), expected_ids)

        # Sort Name (Z-A) -> exact same files must remain selected!
        model.sort(1)
        self.assertEqual(set(view.selected_paths()), expected_ids)

        # Invert selection -> the other 3 files
        view.invert_selection()
        self.assertEqual(view.selected_count(), 3)
        self.assertEqual(
            set(view.selected_paths()),
            {"C:/fake/art_01.png", "C:/fake/art_04.png", "C:/fake/art_05.png"}
        )

        # Ctrl+A selects all 6
        ev_all = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        view.keyPressEvent(ev_all)
        self.assertEqual(view.selected_count(), 6)

        # Esc clears selection
        ev_esc = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        view.keyPressEvent(ev_esc)
        self.assertEqual(view.selected_count(), 0)

        # Model reset clears selection
        view.select_all()
        self.assertEqual(view.selected_count(), 6)
        model.update_data([])
        self.assertEqual(view.selected_count(), 0)

        # Delegate checkbox painting must succeed cleanly
        delegate = ThumbnailItemDelegate(thumb_size=140)
        mdl2 = ThumbnailListModel([{"id": "x.png", "name": "x.png", "type": "FILE"}])
        canvas = QImage(200, 220, QImage.Format.Format_ARGB32)
        painter = QPainter(canvas)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 160, 200)
        delegate.paint(painter, opt, mdl2.index(0, 0), is_checked=True, show_checkbox=True)
        delegate.paint(painter, opt, mdl2.index(0, 0), is_checked=False, show_checkbox=True)
        painter.end()

    def test_v35_batch_favorite_and_selection_bar_wiring(self):
        """Verify batch set_files_favorite and PixivManagerApp selection_bar / btn_select_mode visibility."""
        import tempfile
        import shutil
        from unittest.mock import patch
        from pixkura.data.database import DatabaseSetup, set_files_favorite, is_file_favorite
        from pixkura.ui.main_window import PixivManagerApp

        temp_dir = tempfile.mkdtemp()
        try:
            db_path = os.path.join(temp_dir, "fav_v35.db")
            DatabaseSetup(db_path)
            p1, p2 = os.path.join(temp_dir, "a.png"), os.path.join(temp_dir, "b.png")
            cnt = set_files_favorite(db_path, [p1, p2, p1], fav_state=True)
            self.assertEqual(cnt, 2)
            self.assertTrue(is_file_favorite(db_path, p1))
            self.assertTrue(is_file_favorite(db_path, p2))
            set_files_favorite(db_path, [p1], fav_state=False)
            self.assertFalse(is_file_favorite(db_path, p1))
            self.assertTrue(is_file_favorite(db_path, p2))

            with patch.object(PixivManagerApp, "load_config", lambda self: None):
                win = PixivManagerApp()
            try:
                # Initially on Folders -> btn_select_mode hidden, selection_bar hidden
                self.assertFalse(win.btn_select_mode.isVisibleTo(win))
                self.assertFalse(win.selection_bar.isVisibleTo(win))
                self.assertFalse(win.list_folders._multi_select_enabled)
                self.assertTrue(win.list_files._multi_select_enabled)
                self.assertTrue(win.list_detail._multi_select_enabled)

                # Switch to page_files and populate mock items
                win.stacked_widget.setCurrentWidget(win.page_files)
                win.files_model.update_data([
                    {"id": p1, "name": "a.png", "type": "FILE"},
                    {"id": p2, "name": "b.png", "type": "FILE"},
                ])
                win._sync_selection_ui_for_current_page()
                self.assertTrue(win.btn_select_mode.isVisibleTo(win))
                self.assertFalse(win.selection_bar.isVisibleTo(win))

                # Select all -> selection_bar appears and action buttons enable
                win.select_all_current_view()
                self.assertTrue(win.selection_bar.isVisibleTo(win))
                self.assertIn("2", win.lbl_selection_count.text())
                self.assertTrue(win.btn_sel_copy.isEnabled())
                self.assertTrue(win.btn_sel_export.isEnabled())
                self.assertTrue(win.btn_sel_fav.isEnabled())

                # Clear selection via window-level Escape shortcut -> selection_bar hides without killing workers
                win.handle_escape_shortcut()
                self.assertEqual(win.list_files.selected_count(), 0)
                self.assertFalse(win.selection_bar.isVisibleTo(win))

                # Second Escape when Select Mode is on turns off Select Mode
                win.btn_select_mode.setChecked(True)
                self.assertTrue(win.selection_bar.isVisibleTo(win))
                win.handle_escape_shortcut()
                self.assertFalse(win.btn_select_mode.isChecked())
                self.assertFalse(win.selection_bar.isVisibleTo(win))
            finally:
                win.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_project_wide_audit_fixes(self):
        """Regression tests for project-wide audit fixes across DB, query parser, scanner, config delta, and dialogs."""
        import tempfile
        import shutil
        import sqlite3
        from unittest.mock import patch
        from pixkura.data.database import DatabaseSetup, relocate_library_paths, clear_all_ai_tags
        from pixkura.data.query_parser import parse_search_query, resolve_matching_paths
        from pixkura.workers import FolderCacheScanner
        from pixkura.core.config import update_app_config, load_app_config
        from pixkura.ui.main_window import PixivManagerApp
        from pixkura.ui.widgets.common import MinimizableDialog
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog

        temp_dir = tempfile.mkdtemp(prefix="pixkura_audit_")
        try:
            # 1. FolderCacheScanner deleting folder '123' must NOT touch sibling '1234' in file_index
            lib_root = os.path.join(temp_dir, "Lib")
            os.makedirs(os.path.join(lib_root, "1234"), exist_ok=True)
            db_path = os.path.join(temp_dir, "audit.db")
            DatabaseSetup(db_path)
            p_123 = os.path.join(lib_root, "123", "a.png")
            p_1234 = os.path.join(lib_root, "1234", "b.png")
            with open(p_1234, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")
            conn = sqlite3.connect(db_path)
            conn.executemany(
                "INSERT INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime) VALUES (?, NULL, 1.0, 1, 1.0)",
                [("123",), ("1234",)],
            )
            conn.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 100, 1.0)",
                [(p_123, "a.png", os.path.join(lib_root, "123")), (p_1234, "b.png", os.path.join(lib_root, "1234"))],
            )
            conn.commit()
            conn.close()

            FolderCacheScanner(lib_root, db_path, gen_id=1).run()
            conn = sqlite3.connect(db_path)
            remaining = {r[0] for r in conn.execute("SELECT path FROM file_index").fetchall()}
            conn.close()
            self.assertNotIn(p_123, remaining)
            self.assertIn(p_1234, remaining)

            # 2. relocate_library_paths single-pass subpath & mixed-slash relocation (no double prefixing!)
            db_rel = os.path.join(temp_dir, "reloc_sub.db")
            DatabaseSetup(db_rel)
            conn = sqlite3.connect(db_rel)
            conn.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 10, 1.0)",
                [
                    ("D:/Art/1001/a.png", "a.png", "D:/Art/1001"),
                    ("D:\\Art\\1002\\b.png", "b.png", "D:\\Art\\1002"),
                    ("D:/Art\\1004\\d.png", "d.png", "D:/Art\\1004"),
                    ("D:/Art_Other/1003/c.png", "c.png", "D:/Art_Other/1003"),
                ],
            )
            conn.commit()
            conn.close()
            relocate_library_paths(db_rel, "D:/Art", "D:/Art/Pixiv")
            conn = sqlite3.connect(db_rel)
            rel_paths = {r[0] for r in conn.execute("SELECT path FROM file_index").fetchall()}
            conn.close()
            self.assertIn("D:/Art/Pixiv/1001/a.png", rel_paths)
            self.assertIn("D:\\Art\\Pixiv\\1002\\b.png", rel_paths)
            self.assertIn("D:/Art/Pixiv\\1004\\d.png", rel_paths)
            self.assertIn("D:/Art_Other/1003/c.png", rel_paths)

            # 3. clear_all_ai_tags handles trailing slashes and mixed '/' vs '\\'
            db_clr = os.path.join(temp_dir, "clr.db")
            DatabaseSetup(db_clr)
            conn = sqlite3.connect(db_clr)
            conn.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, 0.99)",
                [
                    ("D:/Pixiv/1/a.png", "solo", 0),
                    ("D:\\Pixiv\\2\\b.png", "solo", 0),
                    ("D:/Pixiv/1/a.png", "favorite", 10),
                    ("D:/Other/3/c.png", "solo", 0),
                ],
            )
            conn.commit()
            conn.close()
            deleted_cnt = clear_all_ai_tags(db_clr, preserve_user_tags=True, root_path="D:\\Pixiv\\")
            self.assertEqual(deleted_cnt, 2)
            conn = sqlite3.connect(db_clr)
            left_tags = {(r[0], r[1]) for r in conn.execute("SELECT path, tag_name FROM file_tags").fetchall()}
            conn.close()
            self.assertEqual(left_tags, {("D:/Pixiv/1/a.png", "favorite"), ("D:/Other/3/c.png", "solo")})

            # 4. query_parser: -series:, series:a OR series:b, -is:fav (keeps untagged!), and literal '_' escaping
            q_neg_s = parse_search_query("-series:touhou")
            self.assertEqual(q_neg_s.include_series, [])
            self.assertIn("touhou", q_neg_s.exclude_tags)

            q_or_s = parse_search_query("series:touhou OR series:vocaloid")
            self.assertEqual(q_or_s.include_series, [])
            self.assertEqual(q_or_s.or_tag_groups, [["touhou", "vocaloid"]])

            q_sz0 = parse_search_query("size:>0")
            self.assertEqual(q_sz0.min_size, 0)

            db_qp = os.path.join(temp_dir, "qp.db")
            DatabaseSetup(db_qp)
            conn = sqlite3.connect(db_qp)
            conn.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 10, 1.0)",
                [
                    ("C:/v/fav.png", "fav.png", "C:/v"),
                    ("C:/v/untagged.png", "untagged.png", "C:/v"),
                    ("C:/v/raiden_exact.png", "raiden_exact.png", "C:/v"),
                    ("C:/v/raiden_fake.png", "raiden_fake.png", "C:/v"),
                ],
            )
            conn.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, 0.99)",
                [
                    ("C:/v/fav.png", "favorite", 10),
                    ("C:/v/raiden_exact.png", "raiden_shogun", 4),
                    ("C:/v/raiden_fake.png", "raidenXshogun", 4),
                ],
            )
            conn.commit()
            not_fav = resolve_matching_paths(conn, parse_search_query("-is:fav"))
            self.assertIn("C:/v/untagged.png", not_fav)
            self.assertNotIn("C:/v/fav.png", not_fav)
            char_res = resolve_matching_paths(conn, parse_search_query("char:raiden_shogun"))
            self.assertEqual(char_res, {"C:/v/raiden_exact.png"})
            conn.close()

            # 5. PixivManagerApp.save_config() persists ONLY delta keys without reverting dialog-saved credentials
            cfg_path = os.path.join(temp_dir, "cfg.json")
            update_app_config({"last_folder": "D:/Old", "thumb_size": 160}, config_path=cfg_path)
            with patch.object(PixivManagerApp, "load_config", lambda self: None):
                win = PixivManagerApp()
            try:
                win.config = {"last_folder": "D:/Old", "thumb_size": 160, "pixiv_cookie": ""}
                update_app_config({"pixiv_cookie": "NEW_SECRET_COOKIE", "gelbooru_api_key": "NEW_GEL_KEY"}, config_path=cfg_path)
                with patch("pixkura.ui.main_window.update_app_config", side_effect=lambda upd: update_app_config(upd, config_path=cfg_path)):
                    win.config["thumb_size"] = 200
                    win.save_config()
                reloaded = load_app_config(config_path=cfg_path)
                self.assertEqual(reloaded.get("thumb_size"), 200)
                self.assertEqual(reloaded.get("pixiv_cookie"), "NEW_SECRET_COOKIE")
                self.assertEqual(reloaded.get("gelbooru_api_key"), "NEW_GEL_KEY")

                # char_filter extraction with nested parentheses
                win.char_filter.addItem(
                    "Raiden Shogun (Genshin Impact) (raiden_shogun_(genshin_impact))",
                    "raiden_shogun_(genshin_impact)",
                )
                win.char_filter.setCurrentIndex(0)
                win.char_filter.setEditText("Raiden Shogun (Genshin Impact) (raiden_shogun_(genshin_impact))")
                self.assertEqual(win._get_selected_character_filter(), "raiden_shogun_(genshin_impact)")
            finally:
                win.close()

            # 6. MinimizableDialog.reject() invokes closeEvent (Escape never bypasses cleanup)
            dlg = PixivDownloadDialog(default_dir=temp_dir)
            closed_flags = []
            orig_ce = dlg.closeEvent
            def _wrapped_ce(ev):
                closed_flags.append(True)
                orig_ce(ev)
            dlg.closeEvent = _wrapped_ce
            dlg.show()
            dlg.reject()
            self.assertEqual(closed_flags, [True])
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_stream_scanner_preserves_hybrid_slash_tags(self):
        """Verify StreamScanner with backslash root preserves hybrid-slash file_index keys and file_tags rows."""
        import tempfile
        import shutil
        import sqlite3
        from PIL import Image
        from pixkura.data.database import DatabaseSetup
        from pixkura.workers import StreamScanner

        temp_dir = tempfile.mkdtemp(prefix="pixkura_hybrid_scan_")
        try:
            db_path = os.path.join(temp_dir, "hybrid.db")
            DatabaseSetup(db_path)
            lib_dir = os.path.join(temp_dir, "Lib")
            art_dir = os.path.join(lib_dir, "123")
            os.makedirs(art_dir, exist_ok=True)
            img_real = os.path.join(art_dir, "img.png")
            Image.new("RGB", (32, 32), (80, 120, 200)).save(img_real)
            st = os.stat(img_real)

            hybrid_root = lib_dir.replace("\\", "/")
            hybrid_path = f"{hybrid_root}\\123\\img.png"
            hybrid_parent = f"{hybrid_root}\\123"

            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, ?, ?, ?)",
                (hybrid_path, "img.png", hybrid_parent, st.st_mtime, st.st_size, st.st_ctime),
            )
            conn.execute(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, 'hatsune_miku', 4, 0.99)",
                (hybrid_path,),
            )
            conn.commit()
            conn.close()

            scanner = StreamScanner(
                root=lib_dir.replace("/", "\\"),
                db_file=db_path,
                gen_id=1,
                use_cache=False,
                sync_disk=True,
            )
            scanner.run()

            conn = sqlite3.connect(db_path)
            fi_rows = conn.execute("SELECT path FROM file_index").fetchall()
            ft_rows = conn.execute("SELECT path, tag_name FROM file_tags").fetchall()
            conn.close()

            self.assertEqual(fi_rows, [(hybrid_path,)])
            self.assertEqual(ft_rows, [(hybrid_path, "hatsune_miku")])
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_round2_full_project_audit_regressions(self):
        """Comprehensive regression tests for all Round-2 full-project audit fixes."""
        import tempfile
        import shutil
        import sqlite3
        import threading
        import numpy as np
        import requests
        from PIL import Image
        from unittest.mock import MagicMock, patch
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from pixkura.ui.models.thumbnail_model import ThumbnailListModel
        from pixkura.ui.dialogs.download_dialog import parse_batch_download_targets
        from pixkura.data.database import (
            DatabaseSetup, build_path_prefix_ranges, relocate_library_paths,
            get_all_characters, invalidate_tag_stats_cache, add_custom_file_tag
        )
        from pixkura.data.query_parser import parse_search_query, resolve_matching_paths
        from pixkura.services.gelbooru_client import GelbooruClient
        from pixkura.services.danbooru_client import DanbooruClient
        from pixkura.services.tagger import WD14Tagger
        from pixkura.core.utils import make_thumbnail_rgb, detect_drive_media_type, get_all_drive_media_types
        from pixkura.core import utils as _utils_mod
        from pixkura.ui.lightbox.dialog import LightboxViewerDialog
        from pixkura.ui.dialogs.dashboard_dialog import DashboardDialog, _quote_query_token

        temp_dir = tempfile.mkdtemp(prefix="pixkura_r2_audit_")
        try:
            # 1. models.py: superscript digits in natural_keys & sort(mode, order) signature
            mdl = ThumbnailListModel([
                {"id": "1", "name": "Persona 3²", "type": "FILE"},
                {"id": "2", "name": "100²", "type": "FILE"},
                {"id": "3", "name": "10", "type": "FILE"},
            ])
            mdl.sort(0, Qt.SortOrder.AscendingOrder)
            self.assertEqual([it["id"] for it in mdl._data], ["3", "2", "1"])

            # 2. download_dialog.py: URLs containing 'artworks/', inline comments, member_illust.php
            raw_urls = """
            https://www.pixiv.net/en/users/12345/artworks/genshin # fav 2024
            https://www.pixiv.net/en/users/67890/bookmarks/artworks/
            https://www.pixiv.net/member_illust.php?id=987654
            """
            parsed_urls = parse_batch_download_targets(raw_urls, default_mode="ILLUST")
            self.assertEqual(
                parsed_urls,
                [("ARTIST", "12345"), ("BOOKMARK", "67890"), ("ARTIST", "987654")],
            )

            # 3. database.py: emoji upper bound in build_path_prefix_ranges + drive-root relocate without hybrid slash
            ranges = build_path_prefix_ranges(r"D:\Pixiv\123")
            emoji_path = "D:\\Pixiv\\123\\🔞art.png"
            self.assertTrue(any(lo <= emoji_path < hi for lo, hi in ranges))

            db_rel = os.path.join(temp_dir, "rel_root.db")
            DatabaseSetup(db_rel)
            conn = sqlite3.connect(db_rel)
            conn.execute(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 10, 1.0)",
                ("D:\\123\\img.png", "img.png", "D:\\"),
            )
            conn.commit()
            conn.close()
            relocate_library_paths(db_rel, "D:\\", "E:\\Pixiv")
            conn = sqlite3.connect(db_rel)
            rel_row = conn.execute("SELECT path, parent_folder FROM file_index").fetchone()
            conn.close()
            self.assertEqual(rel_row, ("E:\\Pixiv\\123\\img.png", "E:\\Pixiv"))

            # Concurrent cache read/invalidate stress test (no KeyError / RuntimeError)
            errs = []
            def _reader():
                try:
                    for _ in range(30):
                        get_all_characters(db_rel, min_count=1)
                except Exception as e:
                    errs.append(e)
            def _invalidator():
                try:
                    for _ in range(30):
                        invalidate_tag_stats_cache(db_rel)
                except Exception as e:
                    errs.append(e)
            threads = [threading.Thread(target=_reader), threading.Thread(target=_invalidator)]
            for t in threads: t.start()
            for t in threads: t.join()
            self.assertEqual(errs, [])

            # 4. query_parser.py: hybrid artist paths, '_' escape, artist OR, negation in OR, -char vs general, wildcard -, rating:all
            db_qp = os.path.join(temp_dir, "qp_r2.db")
            DatabaseSetup(db_qp)
            conn = sqlite3.connect(db_qp)
            conn.executemany(
                "INSERT INTO artists (artist_id, name) VALUES (?, ?)",
                [("art_1", "Alpha_Artist"), ("art_2", "Beta Artist")],
            )
            conn.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 10, 1.0)",
                [
                    ("F:/Vault/art_1\\img1.png", "img1.png", "F:/Vault/art_1"),
                    ("F:/Vault/art_2\\img2.png", "img2.png", "F:/Vault/art_2"),
                    ("F:/Vault/art_9\\sakura_tree.png", "sakura_tree.png", "F:/Vault/art_9"),
                    ("F:/Vault/art_9\\sakura_char.png", "sakura_char.png", "F:/Vault/art_9"),
                    ("F:/Vault/art_9\\swim.png", "swim.png", "F:/Vault/art_9"),
                ],
            )
            conn.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, 0.99)",
                [
                    ("F:/Vault/art_9\\sakura_tree.png", "sakura", 0),
                    ("F:/Vault/art_9\\sakura_char.png", "sakura", 4),
                    ("F:/Vault/art_9\\swim.png", "blue_swimsuit", 0),
                ],
            )
            conn.commit()
            res_art = resolve_matching_paths(conn, parse_search_query("artist:art_1"))
            self.assertEqual(res_art, {"F:/Vault/art_1\\img1.png"})
            res_or_art = resolve_matching_paths(conn, parse_search_query("artist:art_1 OR artist:art_2"))
            self.assertEqual(res_or_art, {"F:/Vault/art_1\\img1.png", "F:/Vault/art_2\\img2.png"})
            res_excl_char = resolve_matching_paths(conn, parse_search_query("-char:sakura"))
            self.assertIn("F:/Vault/art_9\\sakura_tree.png", res_excl_char)
            self.assertNotIn("F:/Vault/art_9\\sakura_char.png", res_excl_char)
            res_wild_excl = resolve_matching_paths(conn, parse_search_query("-*swimsuit*"))
            self.assertNotIn("F:/Vault/art_9\\swim.png", res_wild_excl)
            q_or_not = parse_search_query("solo OR NOT glasses")
            self.assertEqual(q_or_not.or_tag_groups, [])
            self.assertIn("glasses", q_or_not.exclude_tags)
            self.assertEqual(parse_search_query("rating:all").rating, "ALL")
            conn.close()

            # 5. danbooru_api.py: GelbooruClient reuses bounded session pool; DanbooruClient raises on 403
            gc = GelbooruClient(user_id="123", api_key="abc", request_delay=0.0)
            try:
                fake_resp = MagicMock()
                fake_resp.status_code = 200
                fake_resp.json.return_value = {"post": []}
                with patch("requests.Session.get", return_value=fake_resp):
                    for wave in range(5):
                        gc.fetch_posts_by_md5s([f"{wave:032x}", f"{wave+10:032x}", f"{wave+20:032x}"], max_workers=3)
                self.assertLessEqual(len(gc._sessions), 3)
            finally:
                gc.close()

            dc = DanbooruClient(username="u", api_key="k", delay=0.2)
            resp_403 = MagicMock()
            resp_403.status_code = 403
            with patch.object(dc, "_request_with_retry", return_value=resp_403):
                with self.assertRaises(requests.RequestException):
                    dc.fetch_posts_by_pixiv_ids(["12345"])

            # 6. tagger.py: corrupt file ERROR placeholder returns None; all-NaN probs returns None
            corrupt_img = os.path.join(temp_dir, "corrupt.png")
            with open(corrupt_img, "wb") as f:
                f.write(b"not a real png")
            t_inst = WD14Tagger.__new__(WD14Tagger)
            t_inst.is_ensemble = False
            t_inst.rating_indices = [0]
            t_inst.tags_data = [{"index": 0, "id": 0, "name": "general", "category": 5, "count": 1, "ips": []}]
            t_inst.min_char_threshold = 0.0
            t_inst.min_gen_threshold = 0.0
            t_inst.rec_char_threshold = 0.5
            t_inst.rec_gen_threshold = 0.35
            t_inst.strict_char_threshold = 0.85
            t_inst.strict_gen_threshold = 0.45
            t_inst.default_input_size = 448
            t_inst.input_shape = [1, 448, 448, 3]
            self.assertIsNone(t_inst.prepare_media_tensor(corrupt_img))
            self.assertIsNone(t_inst._extract_tags_from_probs(np.array([np.nan, np.nan], dtype=np.float32), 0.5, 0.35))

            # 7. utils.py: make_thumbnail_rgb does not mutate RGB image; detect_drive_media_type doesn't poison get_all_drive_media_types
            big_rgb = Image.new("RGB", (1000, 800), (10, 20, 30))
            thumb_rgb = make_thumbnail_rgb(big_rgb, (240, 240))
            self.assertEqual(big_rgb.size, (1000, 800))
            self.assertLessEqual(thumb_rgb.size[0], 240)
            with _utils_mod._DRIVE_CACHE_LOCK:
                _utils_mod._DRIVE_MEDIA_CACHE.clear()
                _utils_mod._DRIVE_CACHE_TIME = 0.0
                _utils_mod._DRIVE_ALL_SCANNED_TIME = 0.0
            with patch("pixkura.core.utils.get_drive_media_type_win32", return_value="SSD"):
                detect_drive_media_type("C:\\dummy")
                all_drives = get_all_drive_media_types(force_refresh=False)
                self.assertGreaterEqual(len(all_drives), 1)
                self.assertGreater(_utils_mod._DRIVE_ALL_SCANNED_TIME, 0.0)

            # 8. lightbox_viewer.py: Enter in input_custom_tag must NOT toggle Favorite; unscanned custom-tagged shows NOT SCANNED
            db_lb = os.path.join(temp_dir, "lb_r2.db")
            DatabaseSetup(db_lb)
            img_lb = os.path.join(temp_dir, "lb.png")
            Image.new("RGB", (80, 80), (100, 120, 180)).save(img_lb)
            add_custom_file_tag(db_lb, img_lb, "my_tag")
            with patch("pixkura.ui.lightbox.dialog.DB_FILE", db_lb), patch("pixkura.data.database.DB_FILE", db_lb):
                lb = LightboxViewerDialog([img_lb], current_index=0)
                try:
                    lb.db_file = db_lb
                    lb.load_metadata(img_lb)
                    self.assertIn("NOT SCANNED", lb.lbl_rating_badge.text())
                    fav_before = lb.btn_favorite.text()
                    lb.input_custom_tag.setFocus()
                    lb.input_custom_tag.setText("second_tag")
                    QTest.keyClick(lb.input_custom_tag, Qt.Key.Key_Return)
                    self.assertEqual(lb.btn_favorite.text(), fav_before)
                finally:
                    lb.close()

            # 9. dashboard_dialog.py: _quote_query_token + Enter in search box does NOT open DuplicateFinderDialog + accept() calls _cleanup()
            self.assertEqual(_quote_query_token("artist:My Artist"), '"artist:My Artist"')
            self.assertEqual(_quote_query_token("char:jeanne_d'arc"), '"char:jeanne_d\'arc"')
            empty_data = {
                "total_files": 0, "total_size_bytes": 0, "total_folders": 0,
                "tagged_files": 0, "untagged_files": 0, "favorite_count": 0,
                "original_count": 0, "rating_breakdown": {"general": 0, "sensitive": 0, "questionable": 0, "explicit": 0},
                "ext_breakdown": [], "media_breakdown": {"images": (0, 0), "gifs": (0, 0), "videos": (0, 0), "ugoira": (0, 0)},
                "top_characters": [], "top_series": [], "top_artists": [], "top_tags": [], "custom_tags": [],
            }
            with patch("pixkura.ui.dialogs.dashboard_dialog.get_dashboard_analytics", return_value=empty_data):
                dd = DashboardDialog(db_file=db_lb)
                try:
                    dd.on_data_loaded(empty_data)
                    with patch.object(dd, "open_duplicate_finder") as mock_dup:
                        dd.search_chars_input.setFocus()
                        QTest.keyClick(dd.search_chars_input, Qt.Key.Key_Return)
                        self.assertFalse(mock_dup.called)
                    with patch.object(dd, "_cleanup", wraps=dd._cleanup) as mock_clean:
                        dd.accept()
                        self.assertTrue(mock_clean.called)
                finally:
                    dd.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_round3_critical_data_safety_and_ui_regressions(self):
        """Regression tests for Round-3 critical data safety, dialog auto-default, SFW lock, and cover-loop fixes."""
        import tempfile
        import shutil
        import sqlite3
        from unittest.mock import patch
        from PIL import Image
        from PyQt6.QtCore import Qt, QPointF
        from PyQt6.QtGui import QMouseEvent
        from PyQt6.QtWidgets import QLineEdit
        from PyQt6.QtTest import QTest
        from pixkura.data.database import DatabaseSetup, add_custom_file_tag
        from pixkura.workers import FolderCacheScanner, StreamScanner, DuplicateScannerWorker
        from pixkura.ui.dialogs.dataset_exporter import DatasetExporterDialog, _DatasetCountWorker
        from pixkura.ui.widgets.quick_inspector import QuickInspectorPanel
        from pixkura.ui.widgets.virtual_grid import VirtualGridView
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog
        from pixkura.ui.models.thumbnail_model import ThumbnailListModel
        from pixkura.ui.main_window import PixivManagerApp

        temp_dir = tempfile.mkdtemp(prefix="pixkura_r3_audit_")
        try:
            db_path = os.path.join(temp_dir, "r3.db")
            DatabaseSetup(db_path)

            missing_root = os.path.join(temp_dir, "DOES_NOT_EXIST_DRIVE")
            existing_file = os.path.join(temp_dir, "keep_me.png")
            Image.new("RGB", (32, 32), (80, 140, 200)).save(existing_file)
            corrupt_file = os.path.join(temp_dir, "broken.png")
            with open(corrupt_file, "wb") as f:
                f.write(b"not a valid png image")
            nsfw_file = os.path.join(temp_dir, "nsfw_sample.png")
            Image.new("RGB", (32, 32), (200, 50, 50)).save(nsfw_file)

            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime) VALUES ('100', NULL, 1.0, 1, 1.0)"
            )
            conn.execute(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 100, 1.0)",
                (os.path.join(missing_root, "100", "a.png"), "a.png", os.path.join(missing_root, "100")),
            )
            conn.execute(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, 'hatsune_miku', 4, 0.99)",
                (os.path.join(missing_root, "100", "a.png"),),
            )
            conn.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 100, 1.0)",
                [
                    (existing_file, "keep_me.png", temp_dir),
                    (corrupt_file, "broken.png", temp_dir),
                    (nsfw_file, "nsfw_sample.png", temp_dir),
                ],
            )
            conn.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, 0.99)",
                [
                    (existing_file, "general", 9),
                    (nsfw_file, "explicit", 9),
                ],
            )
            conn.commit()
            conn.close()

            # 1. FolderCacheScanner and StreamScanner with missing root must NOT delete DB rows
            FolderCacheScanner(missing_root, db_path, gen_id=1).run()
            StreamScanner(missing_root, db_path, gen_id=1, use_cache=False, sync_disk=True).run()
            conn = sqlite3.connect(db_path)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM thumbnails WHERE artist_id='100'").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM file_index WHERE path=?", (os.path.join(missing_root, "100", "a.png"),)).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM file_tags WHERE path=?", (os.path.join(missing_root, "100", "a.png"),)).fetchone()[0],
                1,
            )
            conn.close()

            # 2. StreamScanner stopped mid-scan leaves conn.in_transaction == False
            sc = StreamScanner(temp_dir, db_path, gen_id=1, use_cache=False, sync_disk=True)
            sc.stop()
            sc.run()
            c_check = sqlite3.connect(db_path)
            self.assertFalse(c_check.in_transaction)
            c_check.close()

            # 3. DuplicateScannerWorker skips 'ERROR' corrupt files (never writes dHash 0000000000000000)
            dup_w = DuplicateScannerWorker(root_path=temp_dir, db_file=db_path, max_hamming_distance=0)
            dup_w.run()
            conn = sqlite3.connect(db_path)
            bad_hash = conn.execute("SELECT dhash FROM file_index WHERE path=?", (corrupt_file,)).fetchone()
            conn.close()
            self.assertIsNone(bad_hash[0] if bad_hash else None)

            # 4. DatasetExporterDialog: ALL -> SFW clears stale _resolved_paths; rating:nsfw cannot bypass SFW; Enter does not open QFileDialog
            conn = sqlite3.connect(db_path)
            sfw_res = _DatasetCountWorker.resolve_dataset_paths(
                conn, [existing_file, nsfw_file], rating_mode="SFW", query_text="rating:nsfw"
            )
            conn.close()
            self.assertEqual(sfw_res, [existing_file])

            exp_dlg = DatasetExporterDialog(
                file_paths=[existing_file, nsfw_file],
                db_file=db_path,
                initial_mode="DATASET",
                initial_rating="ALL",
            )
            try:
                exp_dlg._resolved_paths = [existing_file, nsfw_file]
                exp_dlg._candidates_loaded = True
                idx_sfw = exp_dlg.combo_rating.findData("SFW")
                exp_dlg.combo_rating.setCurrentIndex(idx_sfw)
                self.assertEqual(exp_dlg._resolved_paths, [])
                self.assertFalse(exp_dlg._candidates_loaded)
                with patch("pixkura.ui.dialogs.dataset_exporter.QFileDialog.getExistingDirectory") as mock_fd:
                    exp_dlg.input_filter_query.setFocus()
                    QTest.keyClick(exp_dlg.input_filter_query, Qt.Key.Key_Return)
                    self.assertFalse(mock_fd.called)
            finally:
                exp_dlg.close()

            # 5. PixivDownloadDialog: Enter in cookie_input does NOT toggle btn_toggle_cookie
            with patch("pixkura.ui.dialogs.download_dialog.load_app_config", return_value={}):
                dl_dlg = PixivDownloadDialog(default_dir=temp_dir)
                try:
                    self.assertEqual(dl_dlg.cookie_input.echoMode(), QLineEdit.EchoMode.Password)
                    dl_dlg.cookie_input.setFocus()
                    QTest.keyClick(dl_dlg.cookie_input, Qt.Key.Key_Return)
                    self.assertEqual(dl_dlg.cookie_input.echoMode(), QLineEdit.EchoMode.Password)
                    self.assertFalse(dl_dlg.btn_toggle_cookie.isChecked())
                finally:
                    dl_dlg.close()

            # 6. QuickInspectorPanel: unscanned custom-tagged image does NOT show 'SFW (General)'
            unscanned_img = os.path.join(temp_dir, "unscanned_custom.png")
            Image.new("RGB", (32, 32), (120, 120, 120)).save(unscanned_img)
            add_custom_file_tag(db_path, unscanned_img, "wip")
            insp = QuickInspectorPanel(db_file=db_path)
            insp.inspect_file(unscanned_img, db_file=db_path)
            self.assertFalse(insp.lbl_rating.isVisibleTo(insp))
            self.assertNotIn("SFW", insp.lbl_rating.text())

            # 7. VirtualGridView: rapid double-click on checkbox toggles selection instead of emitting doubleClicked
            gv = VirtualGridView(thumb_size=120)
            gv.resize(400, 400)
            gv.set_multi_select_enabled(True)
            mdl = ThumbnailListModel([{"id": existing_file, "name": "keep_me.png", "type": "FILE"}])
            gv.setModel(mdl)
            dbl_hits = []
            gv.doubleClicked.connect(lambda idx: dbl_hits.append(idx.row()))
            rect0 = gv._item_rect(0, gv._columns(), 0)
            card0 = rect0.adjusted(3, 3, -3, -3)
            cb_pt = QPointF(card0.right() - 12, card0.top() + 14)
            ev = QMouseEvent(
                QMouseEvent.Type.MouseButtonDblClick, cb_pt, cb_pt,
                Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
            )
            gv.mouseDoubleClickEvent(ev)
            self.assertEqual(dbl_hits, [])
            self.assertIn(0, gv._selected_rows)

            # 8. PixivManagerApp: SFW Lock cannot be bypassed by rating:nsfw; handle_cover_generated(None) never re-queues
            with patch.object(PixivManagerApp, "load_config", lambda self: None):
                win = PixivManagerApp()
            try:
                win.current_folder = temp_dir
                win.btn_sfw_lock.blockSignals(True)
                win.btn_sfw_lock.setChecked(True)
                win.btn_sfw_lock.blockSignals(False)
                win.rb_all.blockSignals(True)
                win.rb_all.setChecked(True)
                win.rb_all.blockSignals(False)
                win.search_input.setText("rating:nsfw")
                captured = {}
                def _cap_scan(*args, **kwargs):
                    captured.update(kwargs)
                with patch.object(win, "start_scan_all_files", side_effect=_cap_scan):
                    win.perform_search()
                self.assertEqual(captured.get("rating_filter"), "SFW")
                self.assertEqual(captured["parsed_query"].rating, "SFW")

                win.folder_item_map["555"] = {
                    "id": "555", "name": "555", "type": "FOLDER", "count": 3,
                    "mtime": 1.0, "ctime": 1.0, "grid_blob": None, "icon_loaded": False,
                }
                win.folder_queue.clear()
                win.handle_cover_generated(win.scan_gen_id, "555", "555", None, 3, 1.0, 1.0)
                self.assertNotIn("555", win.folder_queue)
            finally:
                win.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_date_modified_vs_created_display_filter_and_sort_persist(self):
        """Verify get_file_ctime, format_timestamp, COALESCE folder_ctime, StreamScanner date_field, tooltips, Inspector, and sort_mode persistence."""
        import tempfile
        import shutil
        import sqlite3
        import time as _time
        from types import SimpleNamespace
        from unittest.mock import patch
        from PIL import Image
        from PyQt6.QtCore import Qt
        from pixkura.core.utils import get_file_ctime, format_timestamp
        from pixkura.data.database import DatabaseSetup
        from pixkura.core.config import update_app_config, load_app_config
        from pixkura.workers import FolderCacheScanner, StreamScanner
        from pixkura.ui.models.thumbnail_model import ThumbnailListModel
        from pixkura.ui.widgets.quick_inspector import QuickInspectorPanel
        from pixkura.ui.main_window import PixivManagerApp

        # 1. get_file_ctime prefers st_birthtime and falls back to st_ctime
        self.assertEqual(get_file_ctime(SimpleNamespace(st_birthtime=123.5, st_ctime=999.0)), 123.5)
        self.assertEqual(get_file_ctime(SimpleNamespace(st_ctime=456.0)), 456.0)
        self.assertEqual(get_file_ctime(None), 0.0)
        self.assertEqual(format_timestamp(0), "")
        self.assertEqual(format_timestamp(None), "")
        self.assertTrue(len(format_timestamp(1700000000.0)) == 16)  # YYYY-MM-DD HH:MM

        temp_dir = tempfile.mkdtemp(prefix="pixkura_dates_")
        try:
            db_path = os.path.join(temp_dir, "dates.db")
            DatabaseSetup(db_path)

            art_dir = os.path.join(temp_dir, "1001")
            os.makedirs(art_dir, exist_ok=True)
            img_path = os.path.join(art_dir, "sample.png")
            Image.new("RGB", (32, 32), (80, 120, 200)).save(img_path)

            now = _time.time()
            old_ts = now - 60 * 24 * 3600  # 60 days ago
            recent_ts = now - 2 * 3600     # 2 hours ago

            # 2. FolderCacheScanner preserves existing non-zero folder_ctime
            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime) VALUES ('1001', NULL, 100.0, 0, ?)",
                (old_ts,),
            )
            conn.commit()
            conn.close()

            FolderCacheScanner(temp_dir, db_path, gen_id=1, deep_check=True).run()
            conn = sqlite3.connect(db_path)
            stored_ctime = conn.execute("SELECT folder_ctime FROM thumbnails WHERE artist_id='1001'").fetchone()[0]
            conn.close()
            self.assertAlmostEqual(stored_ctime, old_ts, delta=0.5)

            # 3. StreamScanner filters by mtime vs ctime according to date_field
            f_old_m_new_c = os.path.join(art_dir, "old_m_new_c.png")
            f_new_m_old_c = os.path.join(art_dir, "new_m_old_c.png")
            conn = sqlite3.connect(db_path)
            conn.execute("DELETE FROM file_index")
            conn.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, ?, 100, ?)",
                [
                    (f_old_m_new_c, "old_m_new_c.png", art_dir, old_ts, recent_ts),
                    (f_new_m_old_c, "new_m_old_c.png", art_dir, recent_ts, old_ts),
                ],
            )
            conn.commit()
            conn.close()

            cutoff = now - 24 * 3600
            m_hits = []
            sc_m = StreamScanner(temp_dir, db_path, gen_id=1, use_cache=True, min_mtime=cutoff, date_field="mtime")
            sc_m.signals.scan_batch.connect(lambda g, b: m_hits.extend(r[0] for r in b))
            sc_m.run()
            self.assertEqual(m_hits, [f_new_m_old_c])

            c_hits = []
            sc_c = StreamScanner(temp_dir, db_path, gen_id=2, use_cache=True, min_mtime=cutoff, date_field="ctime")
            sc_c.signals.scan_batch.connect(lambda g, b: c_hits.extend(r[0] for r in b))
            sc_c.run()
            self.assertEqual(c_hits, [f_old_m_new_c])

            # 4. ThumbnailListModel tooltips include Modified & Created dates for both FOLDER and FILE
            mdl = ThumbnailListModel([
                {"id": "1001", "name": "Artist", "type": "FOLDER", "count": 2, "mtime": old_ts, "ctime": recent_ts},
                {"id": img_path, "name": "sample.png", "type": "FILE", "count": 100, "mtime": old_ts, "ctime": recent_ts},
            ])
            tip_folder = mdl.data(mdl.index(0, 0), Qt.ItemDataRole.ToolTipRole)
            tip_file = mdl.data(mdl.index(1, 0), Qt.ItemDataRole.ToolTipRole)
            self.assertIn("Modified:", tip_folder)
            self.assertIn("Created:", tip_folder)
            self.assertIn("Modified:", tip_file)
            self.assertIn("Created:", tip_file)

            # 5. QuickInspectorPanel shows Modified & Created for both files and folders
            insp = QuickInspectorPanel(db_file=db_path)
            insp.inspect_file(img_path, db_file=db_path)
            self.assertIn("Modified:", insp.lbl_meta.text())
            self.assertIn("Created:", insp.lbl_meta.text())
            insp.inspect_folder(art_dir, "1001", "Artist (1001)", file_count=1, mtime=old_ts, ctime=recent_ts)
            self.assertIn("Modified:", insp.lbl_meta.text())
            self.assertIn("Created:", insp.lbl_meta.text())

            # 6. PixivManagerApp restores & persists sort_mode delta and passes date_field='ctime'
            cfg_path = os.path.join(temp_dir, "cfg.json")
            update_app_config({"last_folder": "", "thumb_size": 180, "sort_mode": 6}, config_path=cfg_path)
            with patch("pixkura.ui.main_window.load_app_config", side_effect=lambda: load_app_config(config_path=cfg_path)):
                win = PixivManagerApp()
            try:
                self.assertEqual(win.sort_combo.currentIndex(), 6)
                with patch("pixkura.ui.main_window.update_app_config", side_effect=lambda upd: update_app_config(upd, config_path=cfg_path)):
                    win.config["sort_mode"] = 7
                    win.save_config()
                self.assertEqual(load_app_config(config_path=cfg_path).get("sort_mode"), 7)

                win.current_folder = temp_dir
                win.rb_all.blockSignals(True)
                win.rb_all.setChecked(True)
                win.rb_all.blockSignals(False)
                win.date_field_combo.blockSignals(True)
                win.date_field_combo.setCurrentIndex(1)  # Date Created
                win.date_field_combo.blockSignals(False)
                win.date_filter.blockSignals(True)
                win.date_filter.setCurrentIndex(1)  # Today
                win.date_filter.blockSignals(False)
                captured = {}
                with patch.object(win, "start_scan_all_files", side_effect=lambda *a, **kw: captured.update(kw)):
                    win.perform_search()
                self.assertEqual(captured.get("date_field"), "ctime")
                self.assertIsNotNone(captured.get("min_mtime"))
                chip_texts = [
                    win.filter_chips_layout.itemAt(i).widget().text()
                    for i in range(win.filter_chips_layout.count())
                    if win.filter_chips_layout.itemAt(i).widget() is not None
                ]
                self.assertTrue(any("Created:" in t for t in chip_texts))
            finally:
                win.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
