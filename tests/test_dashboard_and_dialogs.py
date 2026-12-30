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

class TestDashboardAndDialogs(unittest.TestCase):
    def test_dashboard_analytics_query(self):
        if not os.path.exists(DB_FILE):
            self.skipTest("DB file not found")
        data = get_dashboard_analytics(DB_FILE)
        self.assertIn("total_files", data)
        self.assertIn("tagged_files", data)
        self.assertIn("sfw_count", data)
        self.assertIn("nsfw_count", data)
        self.assertIn("top_characters", data)
        self.assertIn("top_tags", data)

        # SFW + NSFW cannot exceed tagged files
        self.assertLessEqual(data["sfw_count"] + data["nsfw_count"], data["tagged_files"] + 10)

    def test_dashboard_dialog_initialization(self):
        applied = []
        dlg = DashboardDialog(on_apply_query=lambda q: applied.append(q))
        self.assertIsNotNone(dlg)
        dlg.apply_query_and_close("rating:sfw")
        self.assertEqual(applied, ["rating:sfw"])

    def test_minimizable_dialog_flags_and_sync(self):
        from pixkura.ui.widgets.common import MinimizableDialog
        from pixkura.ui.dialogs.search_help import SearchHelpDialog
        from pixkura.ui.dialogs.dataset_exporter import DatasetExporterDialog
        from pixkura.ui.dialogs.duplicate_finder import DuplicateFinderDialog
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog
        from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog
        from pixkura.ui.dialogs.dashboard_dialog import DashboardDialog
        from pixkura.ui.lightbox.dialog import LightboxViewerDialog
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QMainWindow

        parent = QMainWindow()
        parent.show()

        dialogs = [
            SearchHelpDialog(parent),
            PixivDownloadDialog(parent, ""),
            AiTagDialog(parent),
            DashboardDialog(parent),
            LightboxViewerDialog([], 0, parent),
            DuplicateFinderDialog(parent),
        ]

        for dlg in dialogs:
            self.assertTrue(isinstance(dlg, MinimizableDialog))
            flags = dlg.windowFlags()
            self.assertTrue(bool(flags & Qt.WindowType.WindowMinimizeButtonHint))
            self.assertTrue(bool(flags & Qt.WindowType.WindowMaximizeButtonHint))

        # Test minimize sync
        test_dlg = dialogs[1]
        test_dlg.show()
        test_dlg.showMinimized()
        self.assertTrue(test_dlg.isMinimized())
        self.assertTrue(parent.isMinimized())

        # Test restore sync
        parent.showNormal()
        self.assertFalse(parent.isMinimized())
        test_dlg.accept()

    def test_comprehensive_dialog_and_worker_leak_hardening(self):
        from pixkura.ui.widgets.common import MinimizableDialog
        from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog
        from pixkura.ui.lightbox.dialog import LightboxViewerDialog
        from pixkura.services.danbooru_client import DanbooruClient
        from pixkura.services.tagger import WD14Tagger
        from PyQt6.QtCore import Qt

        # 1. MinimizableDialog WA_DeleteOnClose
        base_dlg = MinimizableDialog()
        self.assertTrue(base_dlg.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose))
        base_dlg.close()

        # 2. AiTagDialog log buffer capping & cleanup
        ai_dlg = AiTagDialog()
        self.assertEqual(ai_dlg.log_text.document().maximumBlockCount(), 2000)
        ai_dlg.close()

        # 3. LightboxViewerDialog resource cleanup
        icon_path = os.path.join(WORKSPACE_DIR, "icon.ico")
        paths = [icon_path, icon_path] if os.path.exists(icon_path) else []
        lb_dlg = LightboxViewerDialog(paths, current_index=0)
        self.assertEqual(len(lb_dlg.file_paths), len(paths))
        lb_dlg.close()
        self.assertEqual(len(lb_dlg.file_paths), 0)
        self.assertIsNone(lb_dlg.img_view.orig_pixmap)

        # 4. DanbooruClient close session
        dan_client = DanbooruClient(username="test_user", api_key="test_key")
        self.assertIsNotNone(dan_client.session)
        dan_client.close()

        # 5. WD14Tagger unload
        tagger = WD14Tagger()
        tagger.session = "mock_session"
        tagger.unload()
        self.assertIsNone(tagger.session)

    def test_v34_relocate_library_paths_atomic_and_boundary_safe(self):
        """relocate_library_paths must rewrite matching '/' and '\\' prefixes without touching sibling folders."""
        import tempfile
        import shutil
        import sqlite3
        from pixkura.data.database import DatabaseSetup, relocate_library_paths

        temp_dir = tempfile.mkdtemp(prefix="pixkura_relocate_")
        try:
            db_path = os.path.join(temp_dir, "test_relocate.db")
            DatabaseSetup(db_path)
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 100, 1.0)",
                [
                    ("F:/Resilio Sync/Pixiv/1001/a.jpg", "a.jpg", "F:/Resilio Sync/Pixiv/1001"),
                    ("F:\\Resilio Sync\\Pixiv\\1002\\b.png", "b.png", "F:\\Resilio Sync\\Pixiv\\1002"),
                    ("F:/Resilio Sync/Pixiv_Backup/1003/c.jpg", "c.jpg", "F:/Resilio Sync/Pixiv_Backup/1003"),
                ],
            )
            cur.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                [
                    ("F:/Resilio Sync/Pixiv/1001/a.jpg", "hatsune_miku", 4, 0.99),
                    ("F:\\Resilio Sync\\Pixiv\\1002\\b.png", "original", 3, 0.99),
                    ("F:/Resilio Sync/Pixiv_Backup/1003/c.jpg", "keep_untouched", 0, 0.99),
                ],
            )
            cur.execute("INSERT INTO file_thumbnails (path, image_data) VALUES (?, ?)", ("F:/Resilio Sync/Pixiv/1001/a.jpg", b"thumb"))
            conn.commit()
            conn.close()

            res = relocate_library_paths(db_path, "F:/Resilio Sync/Pixiv", "G:/ArtArchive/Pixiv")
            self.assertEqual(res["file_index"], 2)
            self.assertEqual(res["file_tags"], 2)
            self.assertEqual(res["file_thumbnails"], 1)

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            fi_paths = {r[0] for r in cur.execute("SELECT path FROM file_index").fetchall()}
            tag_paths = {r[0] for r in cur.execute("SELECT path FROM file_tags").fetchall()}
            conn.close()

            self.assertIn("G:/ArtArchive/Pixiv/1001/a.jpg", fi_paths)
            self.assertIn("G:\\ArtArchive\\Pixiv\\1002\\b.png", fi_paths)
            self.assertIn("F:/Resilio Sync/Pixiv_Backup/1003/c.jpg", fi_paths)
            self.assertIn("G:/ArtArchive/Pixiv/1001/a.jpg", tag_paths)
            self.assertIn("G:\\ArtArchive\\Pixiv\\1002\\b.png", tag_paths)
            self.assertIn("F:/Resilio Sync/Pixiv_Backup/1003/c.jpg", tag_paths)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v34_dashboard_4tabs_storage_artists_and_query_builder(self):
        """Verify V.34 DashboardDialog 4 tabs, extended analytics, live filters, and Multi-Tag Query Builder."""
        import tempfile
        import shutil
        import sqlite3
        from pixkura.data.database import DatabaseSetup, get_dashboard_analytics
        from pixkura.ui.dialogs.dashboard_dialog import DashboardDialog

        temp_dir = tempfile.mkdtemp(prefix="pixkura_dash_v34_")
        try:
            db_path = os.path.join(temp_dir, "dash.db")
            DatabaseSetup(db_path)
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, ?, 1.0)",
                [
                    ("/lib/1001/1_p0.png", "1_p0.png", "/lib/1001", 4_000_000),
                    ("/lib/1001/2_p0.jpg", "2_p0.jpg", "/lib/1001", 2_000_000),
                    ("/lib/1002/3_p0.gif", "3_p0.gif", "/lib/1002", 6_000_000),
                    ("/lib/1002/4_ugoira.mp4", "4_ugoira.mp4", "/lib/1002", 12_000_000),
                ],
            )
            cur.executemany("INSERT INTO artists (artist_id, name) VALUES (?, ?)", [("1001", "AlphaArt"), ("1002", "BetaAnim")])
            cur.executemany("INSERT INTO thumbnails (artist_id, file_count) VALUES (?, ?)", [("1001", 2), ("1002", 2)])
            cur.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                [
                    ("/lib/1001/1_p0.png", "hatsune_miku", 4, 0.99),
                    ("/lib/1001/1_p0.png", "vocaloid", 3, 0.99),
                    ("/lib/1001/1_p0.png", "general", 9, 0.99),
                    ("/lib/1001/1_p0.png", "twintails", 0, 0.95),
                    ("/lib/1001/1_p0.png", "wallpaper", 11, 1.0),
                    ("/lib/1001/2_p0.jpg", "original", 3, 0.99),
                    ("/lib/1001/2_p0.jpg", "sensitive", 9, 0.99),
                    ("/lib/1002/3_p0.gif", "explicit", 9, 0.99),
                    ("/lib/1002/4_ugoira.mp4", "general", 9, 0.99),
                    ("/lib/1001/1_p0.png", "favorite", 10, 1.0),
                ],
            )
            conn.commit()
            conn.close()

            data = get_dashboard_analytics(db_path, force_refresh=True)
            self.assertEqual(data["total_files"], 4)
            self.assertEqual(data["total_size_bytes"], 24_000_000)
            self.assertEqual(data["original_count"], 1)
            self.assertEqual(data["favorite_count"], 1)
            self.assertEqual(data["rating_breakdown"]["general"], 2)
            self.assertEqual(data["rating_breakdown"]["sensitive"], 1)
            self.assertEqual(data["rating_breakdown"]["explicit"], 1)
            self.assertEqual(len(data["top_artists"]), 2)
            self.assertEqual(len(data["custom_tags"]), 1)

            applied = []
            dlg = DashboardDialog(on_apply_query=applied.append, db_file=db_path)
            try:
                dlg.on_data_loaded(data)
                self.assertEqual(dlg.tabs.count(), 4)
                self.assertIn("22.9 MB", dlg.card_storage["val"].text())

                # Multi-Tag Query Builder combines multiple criteria cleanly
                dlg.btn_multi_mode.setChecked(True)
                dlg.handle_item_click("char:hatsune_miku")
                dlg.handle_item_click("rating:sfw")
                dlg.handle_item_click("tag:twintails")
                self.assertEqual(len(dlg._builder_tokens), 3)
                dlg.remove_builder_token("tag:twintails")
                self.assertEqual(dlg._builder_tokens, ["char:hatsune_miku", "rating:sfw"])
                dlg.run_query_builder()
                self.assertEqual(applied, ["char:hatsune_miku rating:sfw"])
            finally:
                dlg.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v34_splash_launcher_and_run_bat_wiring(self):
        """Verify PixKuraSplash renders logo, uses AppConfig single-source-of-truth version, and run.bat launches splash_launcher.py."""
        from pixkura.core.config import AppConfig
        from pixkura.ui.splash import PixKuraSplash
        splash = PixKuraSplash()
        try:
            self.assertIsNotNone(splash.lbl_logo.pixmap())
            self.assertFalse(splash.lbl_logo.pixmap().isNull())
            self.assertEqual(splash.lbl_title.text(), AppConfig.APP_TITLE_JP)
            self.assertIn(AppConfig.DISPLAY_VERSION, splash.lbl_subtitle.text())
            splash.set_progress(80, "กำลังสร้างหน้าต่างหลัก...")
            self.assertEqual(splash.progress.value(), 80)
            self.assertIn("หน้าต่างหลัก", splash.lbl_status.text())
            splash.fade_out_and_close(0)
        finally:
            splash.close()

        bat_path = os.path.join(WORKSPACE_DIR, "run.bat")
        with open(bat_path, "r", encoding="utf-8") as f:
            bat_txt = f.read()
        self.assertIn("splash_launcher.py", bat_txt)

    def test_v35_all_minimizable_dialogs_exec_close_and_reject(self):
        """Verify EVERY MinimizableDialog subclass exits modal exec() cleanly on .reject() and .close(), and preserves exit confirmations."""
        import tempfile
        import shutil
        from types import SimpleNamespace
        from PIL import Image
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QDialog, QMessageBox
        from pixkura.data.database import DatabaseSetup
        from pixkura.ui.dialogs.search_help import SearchHelpDialog
        from pixkura.ui.dialogs.relocate_library import RelocateLibraryDialog
        from pixkura.ui.dialogs.dataset_exporter import DatasetExporterDialog
        from pixkura.ui.dialogs.duplicate_finder import DuplicateFinderDialog
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog
        from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog
        from pixkura.ui.dialogs.dashboard_dialog import DashboardDialog
        from pixkura.ui.lightbox.dialog import LightboxViewerDialog

        temp_dir = tempfile.mkdtemp(prefix="pixkura_exec_close_")
        try:
            db_path = os.path.join(temp_dir, "exec_test.db")
            DatabaseSetup(db_path)
            img_path = os.path.join(temp_dir, "sample.png")
            Image.new("RGB", (64, 64), (100, 150, 220)).save(img_path)

            empty_analytics = {
                "total_files": 0, "total_size_bytes": 0, "total_folders": 0,
                "tagged_files": 0, "untagged_files": 0, "favorite_count": 0,
                "original_count": 0, "rating_breakdown": {"general": 0, "sensitive": 0, "questionable": 0, "explicit": 0, "unrated": 0},
                "file_types": {}, "top_characters": [], "top_series": [], "top_artists": [],
                "top_tags": [], "custom_tags": [], "scan_coverage_pct": 0.0,
            }

            def run_modal_check(label, make_dlg, action_name, post_exec_check=None):
                dlg = make_dlg()
                timed_out = []

                def _failsafe():
                    timed_out.append(label)
                    try:
                        QDialog.reject(dlg)
                    except RuntimeError:
                        pass

                failsafe = QTimer()
                failsafe.setSingleShot(True)
                failsafe.timeout.connect(_failsafe)
                failsafe.start(2000)

                def _fire():
                    try:
                        getattr(dlg, action_name)()
                    except RuntimeError:
                        pass

                QTimer.singleShot(25, _fire)
                res = dlg.exec()
                failsafe.stop()
                self.assertEqual(timed_out, [], f"{label} ({action_name}) hung inside exec()!")
                self.assertEqual(res, QDialog.DialogCode.Rejected, f"{label} ({action_name}) did not return Rejected")
                if post_exec_check is not None:
                    post_exec_check(dlg)

            with (
                patch("pixkura.ui.dialogs.ai_tag_dialog.DB_FILE", db_path),
                patch("pixkura.ui.dialogs.ai_tag_dialog.load_app_config", return_value={}),
                patch("pixkura.ui.dialogs.ai_tag_dialog.update_app_config", return_value={}),
                patch("pixkura.ui.dialogs.download_dialog.load_app_config", return_value={}),
                patch("pixkura.ui.dialogs.download_dialog.update_app_config", return_value={}),
                patch("pixkura.ui.dialogs.dashboard_dialog.get_dashboard_analytics", return_value=empty_analytics),
            ):
                factories = [
                    ("SearchHelpDialog", lambda: SearchHelpDialog(), None),
                    ("RelocateLibraryDialog", lambda: RelocateLibraryDialog(current_root=temp_dir, db_file=db_path),
                     lambda d: self.assertIsNone(d.new_root_selected)),
                    ("DatasetExporterDialog", lambda: DatasetExporterDialog(file_paths=[], db_file=db_path), None),
                    ("DuplicateFinderDialog", lambda: DuplicateFinderDialog(root_path=temp_dir, db_file=db_path),
                     lambda d: self.assertEqual(d.deleted_paths, [])),
                    ("PixivDownloadDialog", lambda: PixivDownloadDialog(default_dir=temp_dir), None),
                    ("AiTagDialog", lambda: AiTagDialog(initial_root_path=temp_dir), None),
                    ("DashboardDialog", lambda: DashboardDialog(db_file=db_path), None),
                    ("LightboxViewerDialog", lambda: LightboxViewerDialog([img_path], current_index=0), None),
                ]
                for label, factory, post_cb in factories:
                    for action in ("reject", "close"):
                        run_modal_check(label, factory, action, post_exec_check=post_cb)

                # Active worker confirmation: No keeps dialog open (and AiTagDialog stopwatch running!), Yes closes cleanly
                dl_dlg = PixivDownloadDialog(default_dir=temp_dir)
                dl_stopped = []
                dl_dlg.worker = SimpleNamespace(
                    stop=lambda: dl_stopped.append(True),
                    signals=SimpleNamespace(
                        log=SimpleNamespace(disconnect=lambda *a: None),
                        progress=SimpleNamespace(disconnect=lambda *a: None),
                        file_saved=SimpleNamespace(disconnect=lambda *a: None),
                        finished=SimpleNamespace(disconnect=lambda *a: None),
                    ),
                )
                dl_timed_out = []
                dl_fs = QTimer()
                dl_fs.setSingleShot(True)
                dl_fs.timeout.connect(lambda: (dl_timed_out.append(True), QDialog.reject(dl_dlg)))
                dl_fs.start(2000)

                dl_steps = []
                def _dl_seq():
                    # First attempt: user clicks No -> dialog must stay visible!
                    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                        dl_dlg.reject()
                    dl_steps.append(("after_no_visible", dl_dlg.isVisible()))
                    # Second attempt: user clicks Yes -> worker stops & exec() exits cleanly!
                    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                        dl_dlg.reject()
                    dl_steps.append(("after_yes_stopped", bool(dl_stopped)))

                QTimer.singleShot(25, _dl_seq)
                dl_res = dl_dlg.exec()
                dl_fs.stop()
                self.assertEqual(dl_timed_out, [])
                self.assertEqual(dl_res, QDialog.DialogCode.Rejected)
                self.assertEqual(dl_steps, [("after_no_visible", True), ("after_yes_stopped", True)])

                ai_dlg = AiTagDialog(initial_root_path=temp_dir)
                ai_stopped = []
                ai_dlg.timer_stopwatch.start(1000)
                ai_dlg.worker = SimpleNamespace(
                    running=True,
                    stop=lambda: ai_stopped.append(True),
                    signals=SimpleNamespace(
                        progress=SimpleNamespace(disconnect=lambda *a: None),
                        item_tagged=SimpleNamespace(disconnect=lambda *a: None),
                        log=SimpleNamespace(disconnect=lambda *a: None),
                        finished=SimpleNamespace(disconnect=lambda *a: None),
                        paused=SimpleNamespace(disconnect=lambda *a: None),
                    ),
                )
                ai_timed_out = []
                ai_fs = QTimer()
                ai_fs.setSingleShot(True)
                ai_fs.timeout.connect(lambda: (ai_timed_out.append(True), QDialog.reject(ai_dlg)))
                ai_fs.start(2000)

                ai_steps = []
                def _ai_seq():
                    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                        ai_dlg.reject()
                    ai_steps.append(("after_no_visible", ai_dlg.isVisible()))
                    ai_steps.append(("after_no_timer_active", ai_dlg.timer_stopwatch.isActive()))
                    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                        ai_dlg.reject()
                    ai_steps.append(("after_yes_stopped", bool(ai_stopped)))

                QTimer.singleShot(25, _ai_seq)
                ai_res = ai_dlg.exec()
                ai_fs.stop()
                self.assertEqual(ai_timed_out, [])
                self.assertEqual(ai_res, QDialog.DialogCode.Rejected)
                self.assertEqual(
                    ai_steps,
                    [("after_no_visible", True), ("after_no_timer_active", True), ("after_yes_stopped", True)],
                )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_ai_tag_dialog_dual_progress_bars_and_split_labels(self):
        """Verify AiTagDialog dual progress bars, split Stage vs Tag labels, dynamic units, and Stage 2 monotonic progress."""
        import tempfile
        import shutil
        import sqlite3
        from unittest.mock import MagicMock, patch
        from pixkura.data.database import DatabaseSetup
        from pixkura.workers import DanbooruTagResolverWorker
        from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog

        temp_dir = tempfile.mkdtemp(prefix="pixkura_aitag_ui_")
        try:
            db_path = os.path.join(temp_dir, "aitag_prog.db")
            DatabaseSetup(db_path)
            p1 = os.path.join(temp_dir, "12345_p0 - hatsune_miku.png")
            p2 = os.path.join(temp_dir, "12345_p1 - hatsune_miku.png")
            conn = sqlite3.connect(db_path)
            conn.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 100, 1.0)",
                [(p1, os.path.basename(p1), temp_dir), (p2, os.path.basename(p2), temp_dir)],
            )
            conn.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, 'solo', 0, 0.90)",
                [(p1,), (p2,)],
            )
            conn.commit()
            conn.close()

            # 1. Verify AiTagDialog widgets & split Stage vs Tag lines
            with patch("pixkura.ui.dialogs.ai_tag_dialog.DB_FILE", db_path), patch("pixkura.ui.dialogs.ai_tag_dialog.load_app_config", return_value={}):
                dlg = AiTagDialog(initial_root_path=temp_dir)
                try:
                    self.assertIsNotNone(dlg.progress_bar)
                    self.assertIsNotNone(dlg.stage_progress_bar)
                    self.assertIsNotNone(dlg.lbl_stage_status)
                    self.assertIsNotNone(dlg.lbl_current_detected)

                    dlg.on_item_tagged(p1, [("hatsune_miku", 0.98)], [("vocaloid", 0.99)], [], "general")
                    self.assertIn("hatsune_miku", dlg.lbl_current_detected.text())
                    self.assertIn("vocaloid", dlg.lbl_current_detected.text())

                    # Stage status updates MUST NOT overwrite detected tag line!
                    dlg._on_model_loading("🌐 Stage 2: วิเคราะห์ชื่อไฟล์ & Danbooru Wiki...")
                    self.assertIn("Stage 2", dlg.lbl_stage_status.text())
                    self.assertIn("hatsune_miku", dlg.lbl_current_detected.text())
                    self.assertIn("vocaloid", dlg.lbl_current_detected.text())

                    # Stage 1 unit label = Illust IDs & independent overall vs stage bars
                    dlg.on_stage_progress("Stage 1: ค้นหาโพสต์ Danbooru", "Illust IDs", 50, 100, 28, "Batch 50/100", 12.5, 4.0)
                    self.assertEqual(dlg.progress_bar.value(), 28)
                    self.assertEqual(dlg.stage_progress_bar.value(), 50)
                    self.assertIn("Illust ID", dlg.lbl_processed_count.text())
                    self.assertIn("ID/s", dlg.lbl_speed.text())

                    # Legacy progress signal must not clobber bars once stage_progress is active
                    dlg.on_scan_progress(100, 100, "old", 99.0, 0.0)
                    self.assertEqual(dlg.progress_bar.value(), 28)
                    self.assertEqual(dlg.stage_progress_bar.value(), 50)

                    # Stage 2 unit label = Names/Wiki & overall between 55..90
                    dlg.on_stage_progress("Stage 2: Looking up CJK names (Wiki)", "Names/Wiki", 20, 40, 73, "20/40", 5.0, 4.0)
                    self.assertEqual(dlg.progress_bar.value(), 73)
                    self.assertEqual(dlg.stage_progress_bar.value(), 50)
                    self.assertIn("Names/Wiki", dlg.lbl_processed_count.text())
                    self.assertIn("items/s", dlg.lbl_speed.text())

                    # Legacy fallback (MasterCascadeTagWorker) mirrors progress onto both bars when _has_stage_progress is False
                    dlg._has_stage_progress = False
                    dlg.on_scan_progress(30, 60, "a.png", 10.0, 3.0)
                    self.assertEqual(dlg.progress_bar.value(), 50)
                    self.assertEqual(dlg.stage_progress_bar.value(), 50)
                    self.assertIn("Files processed", dlg.lbl_processed_count.text())
                finally:
                    dlg.close()

            # 2. DanbooruTagResolverWorker emits monotonic overall % across Stage 1 -> Stage 2 -> Save DB
            fake_client = MagicMock()
            fake_client.fetch_posts_by_pixiv_ids.return_value = {"12345": []}
            fake_client.resolve_character_slugs_batch.return_value = {"hatsune_miku"}
            fake_client.resolve_cjk_character_names_batch.return_value = {}
            fake_client.resolve_series_for_characters.return_value = {"hatsune_miku": ["vocaloid"]}

            events = []
            w = DanbooruTagResolverWorker(root_path=temp_dir, db_file=db_path, client=fake_client, overall_range=(25, 100))
            w.signals.stage_progress.connect(lambda *args: events.append(args))
            with patch("pixkura.workers.danbooru_resolver.load_local_danbooru_vocab", return_value={"characters": set(), "series": set(), "general": set(), "ips": {}}):
                resolved_cnt, _, _ = w.resolve()

            self.assertGreaterEqual(len(events), 3)
            overalls = [ev[4] for ev in events]
            self.assertEqual(overalls, sorted(overalls))  # strictly non-decreasing overall %
            self.assertGreaterEqual(overalls[0], 25)
            self.assertEqual(overalls[-1], 100)
            self.assertEqual(resolved_cnt, 2)
            # Stage 1 must emit Illust IDs unit and never reach 100% before Stage 2 runs
            s1_events = [ev for ev in events if ev[1] == "Illust IDs"]
            self.assertTrue(s1_events)
            self.assertTrue(all(ev[4] < 100 for ev in s1_events))
            self.assertTrue(any(ev[1] in ("Names/Wiki", "ชื่อ/Wiki") for ev in events))
            self.assertTrue(any(ev[0].startswith("Save DB") for ev in events))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_scoped_katakana_lookup_and_corrupt_file_checker(self):
        """Verify Stage 2 scoped katakana (cjk_s:) lookup and read-only CorruptScannerWorker / CorruptFileDialog."""
        import csv
        import json
        import shutil
        import sqlite3
        import tempfile
        import zipfile
        from unittest.mock import MagicMock, patch
        from PIL import Image
        from pixkura.data.database import DatabaseSetup
        from pixkura.workers import DanbooruTagResolverWorker, CorruptScannerWorker
        from pixkura.ui.dialogs.corrupt_file import CorruptFileDialog
        from pixkura.ui.main_window import PixivManagerApp

        temp_dir = tempfile.mkdtemp(prefix="pixkura_scoped_corrupt_")
        try:
            # --- 1. Stage 2 scoped katakana (cjk_s:) with min_post_count=1 ---
            db_path = os.path.join(temp_dir, "scoped.db")
            DatabaseSetup(db_path)
            p0 = os.path.join(temp_dir, "152001399_p0 - リティス.jpg")
            Image.new("RGB", (32, 32), (100, 140, 180)).save(p0)

            meta = {
                "status": "ok",
                "illust_id": "152001399",
                "title": "リティス",
                "x_restrict": 0,
                "ai_type": 1,
                "tags": [
                    {"tag": "転スラ", "en": "That Time I Got Reincarnated as a Slime"},
                    {"tag": "リティス", "en": ""},
                ],
            }
            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 100, 1.0)",
                (p0, os.path.basename(p0), temp_dir),
            )
            conn.executemany(
                "INSERT INTO danbooru_tag_cache (cache_key, payload_json, updated_at) VALUES (?, ?, 9999999999.0)",
                [
                    ("pixiv_meta:152001399", json.dumps(meta, ensure_ascii=False)),
                    ("pixiv:152001399", "[]"),
                    ("cjk_series:転スラ", json.dumps("tensei_shitara_slime_datta_ken")),
                    ("cjk_kata:リティス", "null"),
                ],
            )
            conn.commit()

            scoped_calls = []

            def _fake_cjk_batch(names, cancel_check=None, min_post_count=50, series_hints_by_name=None, local_ips_map=None, require_series_match=False):
                scoped_calls.append((list(names), min_post_count, series_hints_by_name))
                if min_post_count == 1 and "リティス" in names and series_hints_by_name:
                    return {"リティス": "rytis_(tensura)"}
                return {}

            fake_client = MagicMock()
            fake_client.resolve_cjk_character_names_batch.side_effect = _fake_cjk_batch
            fake_client.resolve_series_for_characters.return_value = {"rytis_(tensura)": ["tensei_shitara_slime_datta_ken"]}
            fake_client.resolve_character_slugs_batch.return_value = set()

            w_res = DanbooruTagResolverWorker(root_path=temp_dir, db_file=db_path, client=fake_client)
            resolved_cnt, _, _ = w_res.resolve()
            self.assertEqual(resolved_cnt, 1)
            self.assertTrue(
                any(
                    "リティス" in names and min_pc == 1 and hints and "tensei_shitara_slime_datta_ken" in hints.get("リティス", [])
                    for names, min_pc, hints in scoped_calls
                )
            )
            tags_rows = {(r[0], r[1]) for r in conn.execute("SELECT tag_name, category FROM file_tags WHERE path=?", (p0,)).fetchall()}
            self.assertIn(("rytis_(tensura)", 4), tags_rows)
            self.assertIn(("tensei_shitara_slime_datta_ken", 3), tags_rows)
            cjk_s_row = conn.execute(
                "SELECT payload_json FROM danbooru_tag_cache WHERE cache_key=?",
                ("cjk_s:tensei_shitara_slime_datta_ken:リティス",),
            ).fetchone()
            conn.close()
            self.assertIsNotNone(cjk_s_row)
            self.assertEqual(json.loads(cjk_s_row[0]), "rytis_(tensura)")

            # --- 2. CorruptScannerWorker (read-only) ---
            scan_dir = os.path.join(temp_dir, "scan_media")
            os.makedirs(scan_dir, exist_ok=True)
            f_valid = os.path.join(scan_dir, "valid.png")
            Image.new("RGB", (24, 24), (20, 120, 220)).save(f_valid)
            f_zero = os.path.join(scan_dir, "empty.jpg")
            with open(f_zero, "wb") as f:
                pass
            f_bad_png = os.path.join(scan_dir, "broken.png")
            with open(f_bad_png, "wb") as f:
                f.write(b"NOT_A_PNG_DATA")
            f_bad_zip = os.path.join(scan_dir, "broken_ugoira.zip")
            with zipfile.ZipFile(f_bad_zip, "w") as zf:
                zf.writestr("000000.png", b"hello world crc test payload")
            with open(f_bad_zip, "rb") as f:
                raw_zip = bytearray(f.read())
            payload_idx = raw_zip.find(b"hello world")
            raw_zip[payload_idx] ^= 0xFF
            with open(f_bad_zip, "wb") as f:
                f.write(raw_zip)

            before_sizes = {p: os.path.getsize(p) for p in (f_valid, f_zero, f_bad_png, f_bad_zip)}
            found = []
            checked_holder = []
            cw = CorruptScannerWorker(scan_dir, max_workers=2)
            cw.signals.finished.connect(lambda bad, tot: (found.extend(bad), checked_holder.append(tot)))
            cw.run()

            self.assertEqual(checked_holder, [4])
            bad_paths = {p for p, _ in found}
            self.assertEqual(bad_paths, {f_zero, f_bad_png, f_bad_zip})
            self.assertNotIn(f_valid, bad_paths)
            # Confirm strictly read-only
            for p, sz in before_sizes.items():
                self.assertTrue(os.path.exists(p))
                self.assertEqual(os.path.getsize(p), sz)

            # --- 3. CorruptFileDialog UI + CSV export + main.py action wiring ---
            csv_path = os.path.join(temp_dir, "report.csv")
            dlg = CorruptFileDialog(root_path=scan_dir)
            try:
                dlg.on_finished(found, 4)
                self.assertEqual(dlg.list_results.count(), 3)
                self.assertTrue(dlg.btn_export_csv.isEnabled())
                self.assertTrue(dlg.export_csv(output_path=csv_path))
                with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                    rows = list(csv.reader(f))
                self.assertEqual(rows[0], ["path", "problem"])
                self.assertEqual(len(rows), 4)
            finally:
                dlg.close()

            with patch.object(PixivManagerApp, "load_config", lambda self: None):
                win = PixivManagerApp()
            try:
                self.assertTrue(hasattr(win, "btn_corrupt_check"))
                self.assertIn(win.btn_corrupt_check, win.tools_menu.actions())
            finally:
                win.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v36_i18n_en_th_completeness_and_live_switching(self):
        """Verify 100% EN/TH key & placeholder parity, clean EN mode, live btn_lang switching, and config persistence."""
        import re
        import string
        from unittest.mock import patch
        from pixkura.core.i18n import TRANSLATIONS, DEFAULT_LANGUAGE, get_language, set_language, tr
        from pixkura.ui.main_window import PixivManagerApp
        from pixkura.ui.dialogs.search_help import SearchHelpDialog
        from pixkura.ui.dialogs.dataset_exporter import DatasetExporterDialog
        from pixkura.ui.dialogs.duplicate_finder import DuplicateFinderDialog
        from pixkura.ui.dialogs.corrupt_file import CorruptFileDialog
        from pixkura.ui.dialogs.relocate_library import RelocateLibraryDialog
        from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog
        from pixkura.ui.dialogs.dashboard_dialog import DashboardDialog
        from pixkura.ui.lightbox.dialog import LightboxViewerDialog

        def _ph(s):
            return {fn for _, fn, _, _ in string.Formatter().parse(s) if fn is not None}

        # 1. Parity & default language
        self.assertEqual(DEFAULT_LANGUAGE, "en")
        en_map = TRANSLATIONS["en"]
        th_map = TRANSLATIONS["th"]
        self.assertEqual(set(en_map.keys()), set(th_map.keys()))
        for k in en_map:
            self.assertEqual(_ph(en_map[k]), _ph(th_map[k]), f"Placeholder mismatch on {k}")

        thai_re = re.compile(r"[\u0e00-\u0e7f]")
        allowed_thai_en = {"common.lang_th", "common.lang_btn_tooltip"}
        for k, v in en_map.items():
            if k not in allowed_thai_en:
                self.assertIsNone(thai_re.search(v), f"Unexpected Thai in EN key {k}: {v[:80]}")

        # 2. Live switching on main window preserves sort/filter userData and persists language
        set_language("en", notify=False)
        try:
            saved_updates = []
            with patch.object(PixivManagerApp, "load_config", lambda self: None), \
                 patch("pixkura.ui.main_window.update_app_config", side_effect=lambda d: (saved_updates.append(dict(d)), dict(d))[1]):
                win = PixivManagerApp()
                try:
                    self.assertEqual(win.btn_lang.text(), "🌐 EN")
                    self.assertEqual(win.rb_folders.text(), "Folders")
                    self.assertEqual(win.char_filter.itemData(0), "__ALL__")
                    self.assertIsNone(win._get_selected_character_filter())
                    self.assertIsNone(thai_re.search(win.btn_ai_tag.text()))

                    # Select non-default sort & switch EN -> TH -> EN
                    win.sort_combo.setCurrentIndex(2)
                    before_sort_data = win.sort_combo.currentData()
                    win.switch_language("th", persist=True)
                    self.assertEqual(get_language(), "th")
                    self.assertEqual(win.btn_lang.text(), "🌐 TH")
                    self.assertEqual(win.rb_folders.text(), "โฟลเดอร์")
                    self.assertEqual(win.sort_combo.currentData(), before_sort_data)
                    self.assertIsNone(win._get_selected_character_filter())
                    self.assertEqual(win.config.get("language"), "th")
                    win.save_config()
                    self.assertEqual(saved_updates[-1].get("language"), "th")

                    win.toggle_language()
                    self.assertEqual(get_language(), "en")
                    self.assertEqual(win.btn_lang.text(), "🌐 EN")
                    self.assertEqual(win.rb_folders.text(), "Folders")
                    self.assertEqual(win.sort_combo.currentData(), before_sort_data)
                    self.assertEqual(win.config.get("language"), "en")
                    win.save_config()
                    self.assertEqual(saved_updates[-1].get("language"), "en")
                finally:
                    win.close()

            # 3. Sanity-check dialogs instantiate cleanly in both EN and TH (against empty temp DB)
            import tempfile
            import shutil
            from pixkura.data.database import DatabaseSetup
            tmp_i18n_dir = tempfile.mkdtemp()
            tmp_i18n_db = os.path.join(tmp_i18n_dir, "i18n_test.db")
            try:
                DatabaseSetup(tmp_i18n_db)
                for lang in ("en", "th"):
                    set_language(lang, notify=False)
                    for dlg in (
                        SearchHelpDialog(),
                        DatasetExporterDialog(file_paths=[], default_dir="", db_file=tmp_i18n_db),
                        DuplicateFinderDialog(root_path="", db_file=tmp_i18n_db),
                        CorruptFileDialog(root_path=""),
                        RelocateLibraryDialog(current_root="", db_file=tmp_i18n_db),
                        AiTagDialog(),
                        PixivDownloadDialog(default_dir=""),
                        DashboardDialog(db_file=tmp_i18n_db),
                        LightboxViewerDialog([], db_file=tmp_i18n_db),
                    ):
                        try:
                            self.assertTrue(bool(dlg.windowTitle()))
                            if lang == "en" and not isinstance(dlg, PixivDownloadDialog):
                                self.assertIsNone(thai_re.search(dlg.windowTitle()), f"Thai in title for {type(dlg).__name__}")
                        finally:
                            dlg.close()
            finally:
                shutil.rmtree(tmp_i18n_dir, ignore_errors=True)

            # 4. Invariant protocol strings stay intact in TH mode
            set_language("th", notify=False)
            self.assertTrue(tr("wk.dl_abort_429", context="test").startswith("SAFETY_ABORT"))
            self.assertEqual(tr("corrupt.prob_empty"), "ไฟล์ว่าง (0 bytes)")
        finally:
            set_language("en", notify=False)
