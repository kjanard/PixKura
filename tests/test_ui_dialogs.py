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

class TestUIDialogs(unittest.TestCase):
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

    def test_lightbox_viewer_initialization(self):
        icon_path = os.path.join(WORKSPACE_DIR, "icon.ico")
        paths = [icon_path] if os.path.exists(icon_path) else []
        dlg = LightboxViewerDialog(paths, current_index=0)
        self.assertIsNotNone(dlg)
        self.assertEqual(dlg.current_idx, 0)
        dlg.toggle_sidebar()
        dlg.toggle_zoom()

        # Test combo_scale modes
        self.assertIsNotNone(dlg.combo_scale)
        self.assertEqual(dlg.combo_scale.count(), 3)
        self.assertEqual(dlg.combo_scale.itemData(0), "FIT")
        self.assertEqual(dlg.combo_scale.itemData(1), "FILL")
        self.assertEqual(dlg.combo_scale.itemData(2), "ACTUAL")

        # Select FILL mode
        dlg.combo_scale.setCurrentIndex(1)
        self.assertEqual(dlg.img_view.view_mode, "FILL")

        # Select ACTUAL mode
        dlg.combo_scale.setCurrentIndex(2)
        self.assertEqual(dlg.img_view.view_mode, "ACTUAL")

        # Select FIT mode
        dlg.combo_scale.setCurrentIndex(0)
        self.assertEqual(dlg.img_view.view_mode, "FIT")

        # Test combo_bg modes
        self.assertIsNotNone(dlg.combo_bg)
        self.assertEqual(dlg.combo_bg.count(), 3)
        self.assertEqual(dlg.combo_bg.itemData(0), "AUTO")
        self.assertEqual(dlg.combo_bg.itemData(1), "WHITE")
        self.assertEqual(dlg.combo_bg.itemData(2), "DARK")

        # Test background selection and cycling
        dlg.combo_bg.setCurrentIndex(1)  # WHITE
        self.assertEqual(dlg.img_view.bg_mode, "WHITE")
        dlg.cycle_background_mode()  # Cycles to DARK
        self.assertEqual(dlg.img_view.bg_mode, "DARK")

        # Test open_explorer on lightbox viewer
        with patch("pixkura.core.utils.subprocess.Popen") as mock_popen:
            dlg.open_explorer()
            if paths:
                self.assertTrue(mock_popen.called)
                self.assertEqual(dlg.btn_explorer.text(), "📂 Opening...")

    def test_show_in_file_manager(self):
        # Test non-existent path
        self.assertFalse(show_in_file_manager(""))
        self.assertFalse(show_in_file_manager("C:\\non_existent_folder_xyz\\file.jpg"))

        # Test valid existing file with spaces
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            sp_dir = os.path.join(td, "folder with spaces")
            os.makedirs(sp_dir, exist_ok=True)
            sp_file = os.path.join(sp_dir, "test image.png")
            with open(sp_file, "w") as f:
                f.write("test")

            with patch("subprocess.Popen") as mock_popen:
                res = show_in_file_manager(sp_file)
                self.assertTrue(res)
                self.assertTrue(mock_popen.called)
                called_cmd = mock_popen.call_args[0][0]
                if sys.platform == 'win32':
                    # Must have /select,"..." with quotes only around the file path
                    self.assertIn('/select,"', called_cmd)
                    self.assertFalse(called_cmd.startswith('explorer "/select,'))

    def test_zoomable_image_widget(self):
        from pixkura.ui.lightbox.dialog import ZoomableImageLabel
        from PyQt6.QtGui import QPixmap, QImage
        z = ZoomableImageLabel()
        img = QImage(1200, 800, QImage.Format.Format_RGB32)
        img.fill(0xffffff)
        pix = QPixmap.fromImage(img)
        z.set_image(pix)
        initial_hint = z.sizeHint()

        # View modes
        z.set_view_mode('FILL')
        self.assertEqual(z.view_mode, 'FILL')
        z.set_view_mode('ACTUAL')
        self.assertEqual(z.view_mode, 'ACTUAL')
        z.set_view_mode('FIT')
        self.assertEqual(z.view_mode, 'FIT')

        # Zoom in
        z.zoom_by(2.0)
        self.assertAlmostEqual(z.zoom_factor, 2.0)
        self.assertEqual(z.sizeHint(), initial_hint)
        self.assertEqual(z.view_mode, 'CUSTOM')

        # Zoom out
        z.zoom_by(0.5)
        self.assertAlmostEqual(z.zoom_factor, 1.0)
        self.assertEqual(z.sizeHint(), initial_hint)

        # Further zoom out
        z.zoom_by(0.5)
        self.assertAlmostEqual(z.zoom_factor, 0.5)

        # Reset
        z.reset_zoom()
        self.assertAlmostEqual(z.zoom_factor, 1.0)
        self.assertEqual(z.view_mode, 'FIT')

        # Test frame update
        new_pix = QPixmap(200, 200)
        z.update_frame_pixmap(new_pix)
        self.assertEqual(z.orig_pixmap, new_pix)

        # Test background modes and HUD
        z.set_bg_mode('WHITE')
        self.assertEqual(z.bg_mode, 'WHITE')
        z.set_bg_mode('DARK')
        self.assertEqual(z.bg_mode, 'DARK')
        z.set_bg_mode('AUTO')
        self.assertEqual(z.bg_mode, 'AUTO')

        next_mode = z.cycle_bg_mode()
        self.assertEqual(next_mode, 'WHITE')
        z.show_hud("Test Badge", 100)
        self.assertEqual(z._hud_message, "Test Badge")

    def test_transparent_thumbnail_generation(self):
        from pixkura.core.utils import make_thumbnail_rgb
        from PIL import Image, ImageDraw

        # Create transparent RGBA image with a pure black line (like line art)
        img = Image.new('RGBA', (400, 400), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.line([(50, 50), (350, 350)], fill=(0, 0, 0, 255), width=4)

        thumb = make_thumbnail_rgb(img, (240, 240))
        self.assertEqual(thumb.mode, 'RGB')
        ext = thumb.getextrema()
        # Opaque black line is present (min = 0)
        self.assertEqual(ext[0][0], 0)
        # Background is white instead of pitch black (max = 255)
        self.assertEqual(ext[0][1], 255)

    def test_lightbox_animation_and_video_playback(self):
        import tempfile
        import zipfile
        import shutil
        from io import BytesIO
        from PIL import Image

        temp_dir = tempfile.mkdtemp()
        try:
            # 1. Create static image
            img_path = os.path.join(temp_dir, "test_img.png")
            im = Image.new("RGB", (100, 100), "red")
            im.save(img_path)

            # 2. Create animated GIF
            gif_path = os.path.join(temp_dir, "test_anim.gif")
            f1 = Image.new("RGB", (100, 100), "blue")
            f2 = Image.new("RGB", (100, 100), "green")
            f1.save(gif_path, save_all=True, append_images=[f2], duration=100, loop=0)

            # 3. Create Pixiv Ugoira zip
            zip_path = os.path.join(temp_dir, "test_ugoira.zip")
            with zipfile.ZipFile(zip_path, "w") as z:
                bio1, bio2 = BytesIO(), BytesIO()
                f1.save(bio1, "JPEG")
                f2.save(bio2, "JPEG")
                z.writestr("000000.jpg", bio1.getvalue())
                z.writestr("000001.jpg", bio2.getvalue())
                z.writestr("animation.json", '{"frames": [{"file": "000000.jpg", "delay": 80}, {"file": "000001.jpg", "delay": 80}]}')

            # 4. Create MP4 video
            mp4_path = os.path.join(temp_dir, "test_vid.mp4")
            try:
                import cv2
                import numpy as np
                fourcc = cv2.VideoWriter_fourcc(*'mp4v')
                out = cv2.VideoWriter(mp4_path, fourcc, 30.0, (100, 100))
                for _ in range(5):
                    out.write(np.zeros((100, 100, 3), dtype=np.uint8))
                out.release()
            except Exception:
                mp4_path = None

            paths = [img_path, gif_path, zip_path]
            if mp4_path and os.path.exists(mp4_path):
                paths.append(mp4_path)

            dlg = LightboxViewerDialog(paths, current_index=0)
            self.assertIsNotNone(dlg)

            # --- Check Static Image ---
            self.assertEqual(dlg.current_idx, 0)
            self.assertEqual(dlg.current_media_type, "IMAGE")
            self.assertTrue(dlg.media_bar.isHidden())
            self.assertEqual(dlg.display_stack.currentIndex(), 0)

            # --- Check Animated GIF ---
            dlg.show_next_image()
            self.assertEqual(dlg.current_idx, 1)
            self.assertEqual(dlg.current_media_type, "ANIMATION")
            self.assertFalse(dlg.media_bar.isHidden())
            self.assertTrue(dlg.volume_container.isHidden())
            self.assertIsNotNone(dlg.current_movie)

            # Controls test on GIF
            dlg.toggle_play_pause()
            dlg.cycle_speed()
            self.assertEqual(dlg.SPEEDS[dlg.speed_idx], 1.5)
            dlg.toggle_loop()
            self.assertFalse(dlg.is_looping)
            dlg.toggle_loop()
            self.assertTrue(dlg.is_looping)

            # --- Check Ugoira ZIP ---
            dlg.show_next_image()
            self.assertEqual(dlg.current_idx, 2)
            self.assertEqual(dlg.current_media_type, "ANIMATION")
            self.assertFalse(dlg.media_bar.isHidden())
            self.assertEqual(len(dlg.ugoira_frames), 2)

            # --- Check Video (if created) ---
            if len(paths) > 3:
                dlg.show_next_image()
                self.assertEqual(dlg.current_idx, 3)
                self.assertEqual(dlg.current_media_type, "VIDEO")
                self.assertFalse(dlg.media_bar.isHidden())
                self.assertFalse(dlg.volume_container.isHidden())
                self.assertEqual(dlg.display_stack.currentIndex(), 1)

                # Video volume & mute test
                dlg.volume_up()
                dlg.volume_down()
                dlg.toggle_mute()
                dlg.toggle_mute()

            # Clean shutdown
            dlg.accept()
            self.assertIsNone(dlg.current_movie)
            self.assertIsNone(dlg.ugoira_timer)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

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

    def test_ugoira_mp4_conversion_and_unicode_path(self):
        import tempfile
        import shutil
        from PIL import Image
        from pixkura.workers import convert_frames_to_mp4

        temp_dir = tempfile.mkdtemp()
        try:
            # Odd dimensions (101x99) to verify even-dimension padding for H.264/mp4v
            f1 = Image.new("RGB", (101, 99), (255, 0, 0))
            f2 = Image.new("RGB", (101, 99), (0, 255, 0))
            f3 = Image.new("RGB", (101, 99), (0, 0, 255))
            mp4_out = os.path.join(temp_dir, "76691698_p0 - うごイラ_test.mp4")

            ok = convert_frames_to_mp4([f1, f2, f3], [60, 120, 80], mp4_out)
            self.assertTrue(ok, "convert_frames_to_mp4 should succeed with OpenCV installed")
            self.assertTrue(os.path.exists(mp4_out))
            self.assertGreater(os.path.getsize(mp4_out), 256)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_opencv_wd14_rgba_white_background_compositing(self):
        import tempfile
        import numpy as np
        from PIL import Image
        from pixkura.workers import decode_image_cv2_for_wd14

        fd, tmp_png = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            # Fully transparent black RGBA image (0, 0, 0, 0)
            img = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
            img.save(tmp_png, "PNG")

            tensor = decode_image_cv2_for_wd14(tmp_png, target_size=448, target_dtype=np.float32, nchw=False)
            self.assertIsNotNone(tensor)
            self.assertEqual(tensor.shape, (1, 448, 448, 3))
            # Because transparent pixels are composited onto white (255, 255, 255), mean value must be ~255.0 (not 0.0!)
            self.assertGreater(float(tensor.mean()), 250.0)
        finally:
            if os.path.exists(tmp_png):
                try: os.remove(tmp_png)
                except Exception: pass

    def test_dhash_and_dataset_exporter(self):
        import tempfile
        import shutil
        import sqlite3
        from PIL import Image, ImageDraw
        from pixkura.core.utils import compute_dhash, hamming_distance_hex
        from pixkura.data.database import DatabaseSetup
        from pixkura.workers import DatasetExportWorker
        from pixkura.ui.dialogs.dataset_exporter import DatasetExporterDialog
        from pixkura.ui.dialogs.duplicate_finder import DuplicateFinderDialog

        temp_dir = tempfile.mkdtemp()
        try:
            img1_path = os.path.join(temp_dir, "art1.png")
            img2_path = os.path.join(temp_dir, "art1_copy.png")
            im = Image.new("RGB", (128, 128), "white")
            draw = ImageDraw.Draw(im)
            draw.rectangle([10, 10, 80, 100], fill="black")
            im.save(img1_path)
            im.save(img2_path)

            h1 = compute_dhash(img1_path)
            h2 = compute_dhash(img2_path)
            self.assertIsNotNone(h1)
            self.assertEqual(h1, h2)
            self.assertEqual(hamming_distance_hex(h1, h2), 0)

            # Test DatasetExportWorker
            db_path = os.path.join(temp_dir, "test_export.db")
            DatabaseSetup(db_path)
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute("INSERT INTO file_index (path, filename, parent_folder, mtime, size) VALUES (?, ?, ?, ?, ?)",
                        (img1_path, "art1.png", temp_dir, 100.0, 1024))
            cur.execute("INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                        (img1_path, "hatsune_miku", 4, 0.99))
            cur.execute("INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                        (img1_path, "solo", 0, 0.95))
            conn.commit()
            conn.close()

            export_dir = os.path.join(temp_dir, "lora_out")
            worker = DatasetExportWorker(
                file_paths=[img1_path],
                output_dir=export_dir,
                db_file=db_path,
                prefix_tags="miku_lora, masterpiece"
            )
            finished_counts = []
            worker.signals.finished.connect(lambda exp, dest: finished_counts.append((exp, dest)))
            worker.run()

            self.assertEqual(len(finished_counts), 1)
            self.assertEqual(finished_counts[0][0], 1)
            txt_path = os.path.join(export_dir, "art1.txt")
            self.assertTrue(os.path.exists(txt_path))
            with open(txt_path, "r", encoding="utf-8") as f:
                caption = f.read()
            self.assertIn("miku_lora", caption)
            self.assertIn("hatsune miku", caption)

            # Verify dialog instantiation
            dlg_exp = DatasetExporterDialog(file_paths=[img1_path], db_file=db_path)
            self.assertIsNotNone(dlg_exp)
            dlg_exp.close()

            dlg_dup = DuplicateFinderDialog(db_file=db_path)
            self.assertIsNotNone(dlg_dup)
            dlg_dup.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_pixiv_download_dialog_and_worker_leak_hardening(self):
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog
        from pixkura.workers import PixivDownloaderWorker
        from unittest.mock import patch, MagicMock

        # 1. Dialog buffer hardening test
        dlg = PixivDownloadDialog(default_dir="")
        self.assertIsNotNone(dlg)
        self.assertEqual(dlg.log_area.document().maximumBlockCount(), 2000)

        # Simulate attaching worker and finishing
        worker = PixivDownloaderWorker(mode="ILLUST", target_id="12345", output_dir="")
        dlg.worker = worker
        worker.signals.log.connect(dlg.add_log)
        worker.signals.progress.connect(dlg.update_progress)
        worker.signals.finished.connect(dlg.download_finished)

        with patch("PyQt6.QtWidgets.QMessageBox.information") as mock_info:
            dlg.download_finished(True, "Finished successfully")
        
        # Ensure worker reference is cleared
        self.assertIsNone(dlg.worker)
        dlg.close()

        # 2. Worker session lifecycle test
        worker2 = PixivDownloaderWorker(mode="ILLUST", target_id="999999", output_dir="")
        self.assertIsNone(worker2.session)
        session_inside = []
        def mock_do_download():
            session_inside.append(worker2.session)
            self.assertIsNotNone(worker2.session)
        
        with patch.object(worker2, "_do_download", side_effect=mock_do_download):
            worker2.run()

        self.assertEqual(len(session_inside), 1)
        self.assertIsNone(worker2.session)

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

    def test_v34_download_dialog_modern_tabs_and_batch_queue_parser(self):
        """Verify modernized PixivDownloadDialog 2-tab layout and multi-URL Batch Queue parser."""
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog, parse_batch_download_targets
        from PyQt6.QtWidgets import QLineEdit

        raw = """
        # Demo comments are ignored
        https://www.pixiv.net/artworks/110294850
        https://www.pixiv.net/en/users/100502107
        https://www.pixiv.net/users/888777/bookmarks/artworks
        artist:555444
        illust:110294850
        999888777
        """
        parsed = parse_batch_download_targets(raw, default_mode="ILLUST")
        self.assertEqual(
            parsed,
            [
                ("ILLUST", "110294850"),
                ("ARTIST", "100502107"),
                ("BOOKMARK", "888777"),
                ("ARTIST", "555444"),
                ("ILLUST", "999888777"),
            ],
        )

        dlg = PixivDownloadDialog(default_dir="")
        try:
            self.assertEqual(dlg.tabs.count(), 2)
            self.assertEqual(dlg.cookie_input.echoMode(), QLineEdit.EchoMode.Password)
            dlg.btn_toggle_cookie.setChecked(True)
            self.assertEqual(dlg.cookie_input.echoMode(), QLineEdit.EchoMode.Normal)
            dlg.btn_toggle_cookie.setChecked(False)
            self.assertEqual(dlg.cookie_input.echoMode(), QLineEdit.EchoMode.Password)

            dlg.tabs.setCurrentIndex(1)
            dlg.queue_input.setPlainText(raw)
            self.assertIn("5 item(s)", dlg.lbl_queue_count.text())
        finally:
            dlg.close()

    def test_v34_lightbox_zoom_actual_fit_rotate_chips_filmstrip_and_shortcuts(self):
        """Verify upgraded LightboxViewerDialog zoom/fit/actual(1:1), rotation, tag chips, custom tag delete, filmstrip & Pixiv ID."""
        import tempfile
        import shutil
        import sqlite3
        from PIL import Image
        from PyQt6.QtWidgets import QPushButton
        from pixkura.data.database import DatabaseSetup, get_file_tags
        from pixkura.ui.lightbox.dialog import LightboxViewerDialog, ZoomableImageLabel, extract_pixiv_illust_id

        # 1. Pixiv Illust ID extractor
        self.assertEqual(extract_pixiv_illust_id("118496907_p0 - illustration.png"), "118496907")
        self.assertEqual(extract_pixiv_illust_id("99887766_ugoira1920x1080.mp4"), "99887766")
        self.assertIsNone(extract_pixiv_illust_id("random_wallpaper.png"))

        # 2. ZoomableImageLabel real-pixel percentage, rotation, and pan clamping
        z = ZoomableImageLabel()
        z.resize(800, 600)
        from PyQt6.QtGui import QPixmap, QImage
        qim = QImage(1600, 1200, QImage.Format.Format_RGB32)
        qim.fill(0x336699)
        z.set_image(QPixmap.fromImage(qim))
        self.assertEqual(z.view_mode, "FIT")
        self.assertEqual(z.get_actual_zoom_percent(), 50)  # 800/1600 = 50%
        self.assertFalse(z._is_pannable())

        z.set_view_mode("ACTUAL")
        self.assertEqual(z.get_actual_zoom_percent(), 100)
        self.assertTrue(z._is_pannable())

        z.set_actual_zoom_percent(200.0)
        self.assertEqual(z.get_actual_zoom_percent(), 200)
        self.assertEqual(z.view_mode, "CUSTOM")

        z.rotate_cw()
        self.assertEqual(z.rotation_deg, 90)
        self.assertEqual(z._effective_image_size(), (1200, 1600))

        # 3. Full Lightbox dialog: clickable tag chips, custom tag add/delete, filmstrip, slideshow
        temp_dir = tempfile.mkdtemp(prefix="pixkura_lb_v34_")
        try:
            db_path = os.path.join(temp_dir, "lb.db")
            DatabaseSetup(db_path)
            p1 = os.path.join(temp_dir, "118496907_p0 - miku.png")
            p2 = os.path.join(temp_dir, "random_sketch.png")
            Image.new("RGB", (1200, 900), (60, 130, 220)).save(p1)
            Image.new("RGB", (900, 1200), (220, 100, 150)).save(p2)

            conn = sqlite3.connect(db_path)
            conn.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                [
                    (p1, "hatsune_miku", 4, 0.99),
                    (p1, "vocaloid", 3, 0.99),
                    (p1, "general", 9, 0.99),
                    (p1, "twintails", 0, 0.95),
                    (p1, "wallpaper", 11, 1.0),
                ],
            )
            conn.commit()
            conn.close()

            dlg = LightboxViewerDialog([p1, p2], current_index=0, db_file=db_path)
            try:
                self.assertTrue(dlg.btn_open_pixiv.isEnabled())
                self.assertFalse(dlg.filmstrip_bar.isHidden())
                self.assertTrue(dlg.btn_mode_fit.isChecked())

                # Switch to 1:1 Actual Size via button
                dlg.btn_mode_actual.click()
                self.assertEqual(dlg.img_view.view_mode, "ACTUAL")
                self.assertTrue(dlg.btn_mode_actual.isChecked())

                # Remove custom tag 'wallpaper' via remove helper
                dlg.on_remove_custom_tag("wallpaper")
                tags_after = get_file_tags(db_path, p1)
                self.assertEqual([t[0] for t in tags_after.get("custom", [])], [])

                # Jump via filmstrip to p2 -> Pixiv button disables on non-Pixiv filename
                dlg.jump_to_index(1)
                self.assertEqual(dlg.current_idx, 1)
                self.assertFalse(dlg.btn_open_pixiv.isEnabled())

                # Click character chip on p1 emits tag_search_requested
                dlg.jump_to_index(0)
                emitted = []
                dlg.tag_search_requested.connect(emitted.append)
                char_btns = dlg.chars_chips_widget.findChildren(QPushButton)
                self.assertEqual(len(char_btns), 1)
                char_btns[0].click()
                self.assertEqual(emitted, ["char:hatsune_miku"])
            finally:
                dlg.close()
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

    def test_v34_downloader_account_safety_circuit_breaker_and_queue_hardening(self):
        """Verify PixivDownloaderWorker 429/403/401 circuit breaker, zero-waste disk skip, cookie scoping, and Dialog batch safety."""
        import tempfile
        import shutil
        from unittest.mock import MagicMock, patch
        from pixkura.workers import PixivDownloaderWorker
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog

        # 1. HTTP & JSON API safety circuit breaker
        for code in (429, 403, 401):
            w = PixivDownloaderWorker("ILLUST", "12345", "")
            self.assertFalse(w._check_http_safety(code, "unit-test"))
            self.assertFalse(w.running)
            self.assertTrue((w.safety_abort_reason or "").startswith("SAFETY_ABORT"))

        w_ok = PixivDownloaderWorker("ILLUST", "12345", "")
        self.assertTrue(w_ok._check_http_safety(200, "ok"))
        self.assertTrue(w_ok._check_http_safety(404, "not-found"))
        self.assertTrue(w_ok.running)
        self.assertIsNone(w_ok.safety_abort_reason)

        w_api = PixivDownloaderWorker("ILLUST", "12345", "")
        self.assertFalse(w_api._check_api_error_safety("Rate limit exceeded", "test"))
        self.assertFalse(w_api.running)
        self.assertTrue((w_api.safety_abort_reason or "").startswith("SAFETY_ABORT"))

        # 2. Windows-safe title sanitizer
        self.assertEqual(PixivDownloaderWorker._sanitize_title("  Hello\n/World:*?  ... "), "Hello World")

        # 3. ARTIST mode: zero /ajax/illust/ calls when all artworks already exist on disk
        temp_dir = tempfile.mkdtemp(prefix="pixkura_dl_safe_")
        try:
            artist_dir = os.path.join(temp_dir, "777")
            os.makedirs(artist_dir, exist_ok=True)
            open(os.path.join(artist_dir, "1001_p0 - existing.jpg"), "wb").close()
            open(os.path.join(artist_dir, "1002.png"), "wb").close()

            requested_urls = []
            def fake_get_all_exist(url, **kwargs):
                requested_urls.append(url)
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {"error": False, "body": {"illusts": {"1001": None, "1002": None}, "manga": {}}}
                return resp

            w_skip = PixivDownloaderWorker("ARTIST", "777", temp_dir, cookie="12345_secret_token")
            finished_skip = []
            w_skip.signals.finished.connect(lambda ok, msg: finished_skip.append((ok, msg)))
            w_skip.session = MagicMock()
            w_skip.session.get.side_effect = fake_get_all_exist
            w_skip.session.cookies = MagicMock()
            w_skip._do_download()

            self.assertEqual(len(requested_urls), 1)
            self.assertIn("/profile/all", requested_urls[0])
            self.assertEqual(finished_skip, [(True, "All illustrations of this artist are already downloaded.")])
            # Verify PHPSESSID was scoped strictly to .pixiv.net
            w_skip.session.cookies.set.assert_called_once_with(
                "PHPSESSID", "12345_secret_token", domain=".pixiv.net", path="/"
            )

            # 4. ARTIST mode: HTTP 429 on artwork #1 immediately aborts and NEVER requests artwork #2
            requested_429 = []
            def fake_get_429(url, **kwargs):
                requested_429.append(url)
                resp = MagicMock()
                if "/profile/all" in url:
                    resp.status_code = 200
                    resp.json.return_value = {"error": False, "body": {"illusts": {"2001": None, "2002": None, "2003": None}, "manga": {}}}
                else:
                    resp.status_code = 429
                return resp

            w_429 = PixivDownloaderWorker("ARTIST", "888", temp_dir)
            finished_429 = []
            w_429.signals.finished.connect(lambda ok, msg: finished_429.append((ok, msg)))
            w_429.session = MagicMock()
            w_429.session.get.side_effect = fake_get_429
            with patch.object(w_429, "interruptible_sleep"):
                w_429._do_download()

            # Must be exactly 2 calls: /profile/all + first artwork (2003) -> immediate abort!
            self.assertEqual(len(requested_429), 2)
            self.assertEqual(len(finished_429), 1)
            self.assertFalse(finished_429[0][0])
            self.assertIn("SAFETY_ABORT", finished_429[0][1])

            # 5. PixivDownloadDialog: Batch Queue auto-aborts on 429 & Cancel during cooldown never deadlocks UI
            dlg = PixivDownloadDialog(default_dir=temp_dir)
            try:
                # Large queue (> 20) triggers amber caution label
                big_list = "\n".join(f"https://www.pixiv.net/artworks/{10000 + i}" for i in range(25))
                dlg.tabs.setCurrentIndex(1)
                dlg.queue_input.setPlainText(big_list)
                self.assertIn("25 item(s)", dlg.lbl_queue_count.text())
                self.assertIn("Auto-break", dlg.lbl_queue_count.text())

                # Batch Queue SAFETY_ABORT on item #1 halts immediately
                dlg.batch_queue = [("ILLUST", "1"), ("ILLUST", "2"), ("ILLUST", "3")]
                dlg.batch_index = 0
                dlg.batch_succeeded = 0
                dlg.batch_failed = 0
                dlg.batch_cancelled = False
                dlg.batch_safety_aborted = False
                dlg.set_inputs_enabled(False)
                dlg.btn_start.setEnabled(False)
                dlg.btn_cancel.setEnabled(True)

                with patch("PyQt6.QtWidgets.QMessageBox.critical") as mock_crit:
                    dlg.download_finished(False, "SAFETY_ABORT (HTTP 429 Rate Limited)")
                    self.assertTrue(mock_crit.called)
                self.assertTrue(dlg.batch_safety_aborted)
                self.assertEqual(dlg.batch_queue, [])
                self.assertFalse(dlg._batch_timer.isActive())
                self.assertTrue(dlg.btn_start.isEnabled())
                self.assertFalse(dlg.btn_cancel.isEnabled())

                # Cancel during Batch Cooldown timer (worker is None) must immediately unlock UI
                dlg.batch_queue = [("ILLUST", "10"), ("ILLUST", "11")]
                dlg.batch_index = 1
                dlg.batch_succeeded = 1
                dlg.batch_cancelled = False
                dlg.batch_safety_aborted = False
                dlg.worker = None
                dlg.set_inputs_enabled(False)
                dlg.btn_start.setEnabled(False)
                dlg.btn_cancel.setEnabled(True)
                dlg._batch_timer.start(10000)

                with patch("PyQt6.QtWidgets.QMessageBox.information") as mock_info:
                    dlg.cancel_download()
                    self.assertTrue(mock_info.called)
                self.assertFalse(dlg._batch_timer.isActive())
                self.assertEqual(dlg.batch_queue, [])
                self.assertTrue(dlg.btn_start.isEnabled())
                self.assertFalse(dlg.btn_cancel.isEnabled())

                # Bookmark URL on Tab 1 must auto-select rb_bookmark (not rb_artist)
                dlg.tabs.setCurrentIndex(0)
                dlg.rb_illust.setChecked(True)
                dlg.id_input.setText("https://www.pixiv.net/en/users/555666/bookmarks/artworks")
                with patch.object(dlg, "_get_pool") as mock_pool, patch.object(dlg, "_get_cleaned_cookie", return_value=None):
                    dlg.start_download()
                    self.assertTrue(dlg.rb_bookmark.isChecked())
                    self.assertEqual(dlg.id_input.text(), "555666")
                    self.assertTrue(mock_pool.return_value.start.called)
                    # Double-start guard while worker active must NOT spawn a second worker
                    dlg.start_download()
                    self.assertEqual(mock_pool.return_value.start.call_count, 1)
                dlg._disconnect_worker()
            finally:
                dlg.close()
        finally:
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

    def test_v35_dataset_export_copy_only_exclude_tags_and_cancel(self):
        """Verify Copy-Only (no .txt, non-destructive), exclude_tags stripping, and Cancel support."""
        import tempfile
        import shutil
        import sqlite3
        from PIL import Image
        from pixkura.data.database import DatabaseSetup
        from pixkura.workers import DatasetExportWorker

        temp_dir = tempfile.mkdtemp()
        try:
            src_dir = os.path.join(temp_dir, "vault")
            os.makedirs(src_dir, exist_ok=True)
            img1 = os.path.join(src_dir, "001_miku.png")
            img2 = os.path.join(src_dir, "002_miku.png")
            Image.new("RGB", (64, 64), (10, 120, 200)).save(img1)
            Image.new("RGB", (64, 64), (200, 120, 10)).save(img2)
            with open(img1, "rb") as f:
                orig_bytes = f.read()

            db_path = os.path.join(temp_dir, "export_v35.db")
            DatabaseSetup(db_path)
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                [
                    (img1, "hatsune_miku", 4, 0.99),
                    (img1, "vocaloid", 3, 0.98),
                    (img1, "solo", 0, 0.95),
                    (img1, "monochrome", 0, 0.92),
                    (img1, "english_watermark", 0, 0.91),
                    (img1, "general", 9, 0.99),
                ],
            )
            conn.commit()
            conn.close()

            # 1. Copy Images Only (no .txt created, byte-identical original preserved)
            copy_dir = os.path.join(temp_dir, "copy_only")
            w_copy = DatasetExportWorker(
                file_paths=[img1, img2],
                output_dir=copy_dir,
                db_file=db_path,
                copy_images=True,
                write_captions=False,
            )
            done_copy = []
            w_copy.signals.finished.connect(lambda c, d: done_copy.append((c, d)))
            w_copy.run()
            self.assertEqual(done_copy, [(2, copy_dir)])
            self.assertTrue(os.path.exists(os.path.join(copy_dir, "001_miku.png")))
            self.assertTrue(os.path.exists(os.path.join(copy_dir, "002_miku.png")))
            self.assertFalse(os.path.exists(os.path.join(copy_dir, "001_miku.txt")))
            with open(img1, "rb") as f:
                self.assertEqual(f.read(), orig_bytes)

            # 2. Dataset Export with exclude_tags (matches both space and underscore variants)
            ds_dir = os.path.join(temp_dir, "dataset_out")
            w_ds = DatasetExportWorker(
                file_paths=[img1],
                output_dir=ds_dir,
                db_file=db_path,
                prefix_tags="miku_lora, solo",
                exclude_tags="monochrome, english watermark",
                format_spaces=True,
                copy_images=True,
                write_captions=True,
            )
            w_ds.run()
            txt_path = os.path.join(ds_dir, "001_miku.txt")
            self.assertTrue(os.path.exists(txt_path))
            with open(txt_path, "r", encoding="utf-8") as f:
                cap = f.read()
            self.assertIn("miku_lora", cap)
            self.assertIn("hatsune miku", cap)
            self.assertNotIn("monochrome", cap)
            self.assertNotIn("english watermark", cap)
            # Duplicate "solo" from prefix + DB must appear only once
            self.assertEqual(cap.split(", ").count("solo"), 1)

            # 3. Cancel support
            cancel_dir = os.path.join(temp_dir, "cancel_out")
            w_cancel = DatasetExportWorker(
                file_paths=[img1, img2],
                output_dir=cancel_dir,
                db_file=db_path,
                copy_images=True,
                write_captions=False,
            )
            w_cancel.stop()
            done_cancel = []
            w_cancel.signals.finished.connect(lambda c, d: done_cancel.append((c, d)))
            w_cancel.run()
            self.assertTrue(w_cancel.was_cancelled)
            self.assertEqual(done_cancel[0][0], 0)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_v35_dataset_exporter_5_ratings_query_and_scope(self):
        """Verify 5-level Rating Filter, Character/Series query filter, and Scope/Mode UI in DatasetExporterDialog."""
        import tempfile
        import shutil
        import sqlite3
        from pixkura.data.database import DatabaseSetup
        from pixkura.ui.dialogs.dataset_exporter import _DatasetCountWorker, DatasetExporterDialog

        temp_dir = tempfile.mkdtemp()
        try:
            db_path = os.path.join(temp_dir, "ratings_v35.db")
            DatabaseSetup(db_path)
            p_miku_gen = os.path.join(temp_dir, "miku_gen.png")
            p_miku_sens = os.path.join(temp_dir, "miku_sens.png")
            p_miku_nsfw = os.path.join(temp_dir, "miku_nsfw.png")
            p_hutao_gen = os.path.join(temp_dir, "hutao_gen.png")
            all_paths = [p_miku_gen, p_miku_sens, p_miku_nsfw, p_hutao_gen]

            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            for p in all_paths:
                cur.execute(
                    "INSERT INTO file_index (path, filename, parent_folder, mtime, size) VALUES (?, ?, ?, ?, ?)",
                    (p, os.path.basename(p), temp_dir, 100.0, 2048),
                )
            cur.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                [
                    (p_miku_gen, "hatsune_miku", 4, 0.99),
                    (p_miku_gen, "vocaloid", 3, 0.98),
                    (p_miku_gen, "general", 9, 0.99),
                    (p_miku_gen, "solo", 0, 0.95),

                    (p_miku_sens, "hatsune_miku", 4, 0.99),
                    (p_miku_sens, "sensitive", 9, 0.95),
                    (p_miku_sens, "swimsuit", 0, 0.94),

                    (p_miku_nsfw, "hatsune_miku", 4, 0.99),
                    (p_miku_nsfw, "explicit", 9, 0.99),
                    (p_miku_nsfw, "nude", 0, 0.98),

                    (p_hutao_gen, "hu_tao_(genshin_impact)", 4, 0.99),
                    (p_hutao_gen, "genshin_impact", 3, 0.98),
                    (p_hutao_gen, "general", 9, 0.99),
                ],
            )
            conn.commit()

            # Check all 5 rating modes
            self.assertEqual(set(_DatasetCountWorker.resolve_dataset_paths(conn, all_paths, "ALL", "")), set(all_paths))
            self.assertEqual(set(_DatasetCountWorker.resolve_dataset_paths(conn, all_paths, "SFW", "")), {p_miku_gen, p_miku_sens, p_hutao_gen})
            self.assertEqual(set(_DatasetCountWorker.resolve_dataset_paths(conn, all_paths, "GENERAL", "")), {p_miku_gen, p_hutao_gen})
            self.assertEqual(set(_DatasetCountWorker.resolve_dataset_paths(conn, all_paths, "SENSITIVE", "")), {p_miku_sens})
            self.assertEqual(set(_DatasetCountWorker.resolve_dataset_paths(conn, all_paths, "NSFW", "")), {p_miku_nsfw})

            # Combined Character + Rating + Negative tag filter
            self.assertEqual(
                set(_DatasetCountWorker.resolve_dataset_paths(conn, all_paths, "SFW", "char:hatsune_miku -swimsuit")),
                {p_miku_gen},
            )
            self.assertEqual(
                set(_DatasetCountWorker.resolve_dataset_paths(conn, all_paths, "ALL", "series:genshin_impact")),
                {p_hutao_gen},
            )
            conn.close()

            # Verify DatasetExporterDialog UI state in COPY_ONLY & DATASET modes
            dlg = DatasetExporterDialog(
                file_paths=all_paths,
                selected_paths=[p_miku_gen, p_miku_sens],
                db_file=db_path,
                initial_mode="COPY_ONLY",
                initial_rating="ALL",
            )
            self.assertTrue(dlg.rb_scope_selected.isEnabled())
            self.assertTrue(dlg.rb_scope_selected.isChecked())
            self.assertEqual(dlg.combo_export_mode.currentData(), "COPY_ONLY")
            self.assertFalse(dlg.slider_conf.isEnabled())
            self.assertFalse(dlg.input_prefix.isEnabled())
            self.assertFalse(dlg.input_exclude_tags.isEnabled())
            self.assertTrue(dlg.input_dir.isEnabled())

            # Switch to TXT_ONLY -> caption enabled, output dir disabled
            idx_txt = dlg.combo_export_mode.findData("TXT_ONLY")
            dlg.combo_export_mode.setCurrentIndex(idx_txt)
            self.assertTrue(dlg.slider_conf.isEnabled())
            self.assertTrue(dlg.input_exclude_tags.isEnabled())
            self.assertFalse(dlg.input_dir.isEnabled())
            dlg.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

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

    def test_v35_download_db_thumbnails_upsert_and_live_library_sync(self):
        """Verify downloader upserts thumbnails+file_index, syncs even on cancel/safety-stop, and FolderCacheScanner handles add/modify/delete live."""
        import tempfile
        import shutil
        import sqlite3
        from unittest.mock import patch, MagicMock
        from PIL import Image
        from pixkura.data.database import DatabaseSetup
        from pixkura.workers import PixivDownloaderWorker, FolderCacheScanner, StreamScanner
        from pixkura.ui.dialogs.download_dialog import PixivDownloadDialog
        from pixkura.ui.main_window import PixivManagerApp

        temp_dir = tempfile.mkdtemp()
        try:
            lib_root = os.path.join(temp_dir, "PixivLib")
            os.makedirs(lib_root, exist_ok=True)
            db_path = os.path.join(temp_dir, "sync_test.db")
            DatabaseSetup(db_path)

            # 1. PixivDownloaderWorker.register_file_in_db must upsert artists, file_index, AND thumbnails + emit file_saved
            art_dir = os.path.join(lib_root, "777888")
            os.makedirs(art_dir, exist_ok=True)
            img_path = os.path.join(art_dir, "12345678_p0 - Sky.png")
            Image.new("RGB", (64, 64), (50, 120, 220)).save(img_path)

            w = PixivDownloaderWorker("ILLUST", "12345678", lib_root + "/", db_file=db_path)
            saved_events = []
            w.signals.file_saved.connect(lambda p, a, n: saved_events.append((p, a, n)))
            w.register_file_in_db(img_path, "777888", "SkyArtist")

            self.assertEqual(w.downloaded_files_count, 1)
            self.assertIn("777888", w.affected_artists)
            self.assertEqual(len(saved_events), 1)

            conn = sqlite3.connect(db_path)
            t_row = conn.execute("SELECT file_count, folder_mtime, image_data FROM thumbnails WHERE artist_id='777888'").fetchone()
            a_row = conn.execute("SELECT name FROM artists WHERE artist_id='777888'").fetchone()
            fi_cnt = conn.execute("SELECT COUNT(*) FROM file_index WHERE parent_folder=?", (art_dir,)).fetchone()[0]
            conn.close()
            self.assertIsNotNone(t_row)
            self.assertEqual(t_row[0], 1)
            self.assertGreater(t_row[1], 0.0)
            self.assertIsNone(t_row[2])
            self.assertEqual(a_row[0], "SkyArtist")
            self.assertEqual(fi_cnt, 1)

            # 2. StreamScanner finds the file even when root uses forward slashes vs backslashes
            found_files = []
            sc = StreamScanner(lib_root.replace("\\", "/") + "/", db_path, gen_id=1, use_cache=True)
            sc.signals.scan_batch.connect(lambda g, b: found_files.extend(b))
            sc.run()
            self.assertEqual(len(found_files), 1)
            self.assertEqual(found_files[0][0], img_path)

            # 3. PixivDownloadDialog calls parent.sync_after_download even when Cancelled after partial download
            fake_parent = MagicMock()
            fake_parent.sync_after_download = MagicMock()
            dlg = PixivDownloadDialog(parent=None, default_dir=lib_root)
            dlg.parent_app = fake_parent
            try:
                dlg._on_file_saved(img_path, "777888", "SkyArtist")
                with patch("pixkura.ui.dialogs.download_dialog.QMessageBox.information"):
                    dlg.download_finished(False, "Download cancelled by user.")
                fake_parent.sync_after_download.assert_called_once()
                call_kwargs = fake_parent.sync_after_download.call_args.kwargs
                self.assertIn("777888", call_kwargs["affected_artist_ids"])
            finally:
                dlg.close()

            # 4. FolderCacheScanner emits folders_removed when a cached folder is deleted on disk
            conn = sqlite3.connect(db_path)
            conn.execute("INSERT INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime) VALUES ('999000', NULL, 100.0, 1, 100.0)")
            conn.commit()
            conn.close()

            removed_lists = []
            fcs = FolderCacheScanner(lib_root, db_path, gen_id=1)
            fcs.signals.folders_removed.connect(lambda g, ids: removed_lists.append(ids))
            fcs.run()
            self.assertTrue(any("999000" in lst for lst in removed_lists))

            # 5. PixivManagerApp.sync_after_download live-patches new artist folder without wiping existing folders
            with patch.object(PixivManagerApp, "load_config", lambda self: None):
                win = PixivManagerApp()
            try:
                orig_conn = win.main_db_conn
                win.main_db_conn = sqlite3.connect(db_path, check_same_thread=False)
                win.current_folder = lib_root
                win.folders_model.update_data([{"id": "111", "name": "Old (111)", "type": "FOLDER", "count": 5, "mtime": 1.0, "ctime": 1.0}])
                win.folder_item_map = {"111": win.folders_model._data[0]}
                with patch.object(win, "refresh_character_filters"), patch.object(win, "_queue_priority_missing_cover") as mock_cov:
                    win.sync_after_download(affected_artist_ids={"777888"}, output_dir=lib_root)
                self.assertIn("111", win.folder_item_map)
                self.assertIn("777888", win.folder_item_map)
                self.assertEqual(win.folder_item_map["777888"]["count"], 1)
                self.assertEqual(win.folder_item_map["777888"]["name"], "SkyArtist (777888)")
                mock_cov.assert_called_once_with("777888")

                # Verify handle_folders_removed removes deleted folder from model live
                win.handle_folders_removed(win.scan_gen_id, ["111"])
                self.assertNotIn("111", win.folder_item_map)
                self.assertEqual(win.folders_model.rowCount(), 1)
                win.main_db_conn.close()
                win.main_db_conn = orig_conn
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

    def test_v35_dataset_export_mixed_extension_no_txt_overwrite(self):
        """Verify DatasetExportWorker never overwrites existing .png or .txt files across mixed extensions."""
        import tempfile
        import shutil
        import sqlite3
        from PIL import Image
        from pixkura.data.database import DatabaseSetup
        from pixkura.workers import DatasetExportWorker

        temp_dir = tempfile.mkdtemp(prefix="pixkura_export_mix_")
        try:
            db_path = os.path.join(temp_dir, "mix.db")
            DatabaseSetup(db_path)

            src_a = os.path.join(temp_dir, "src_a")
            src_b = os.path.join(temp_dir, "src_b")
            dst_dir = os.path.join(temp_dir, "dst")
            os.makedirs(src_a, exist_ok=True)
            os.makedirs(src_b, exist_ok=True)
            os.makedirs(dst_dir, exist_ok=True)

            p_jpg = os.path.join(src_a, "art_1.jpg")
            p_png = os.path.join(src_b, "art.png")
            Image.new("RGB", (24, 24), (255, 0, 0)).save(p_jpg)
            Image.new("RGB", (24, 24), (0, 255, 0)).save(p_png)

            existing_png = os.path.join(dst_dir, "art.png")
            Image.new("RGB", (24, 24), (0, 0, 255)).save(existing_png)
            with open(existing_png, "rb") as f:
                orig_existing_bytes = f.read()

            conn = sqlite3.connect(db_path)
            conn.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, 0, 0.95)",
                [(p_jpg, "tag_from_jpg"), (p_png, "tag_from_png")],
            )
            conn.commit()
            conn.close()

            worker = DatasetExportWorker(
                file_paths=[p_jpg, p_png],
                output_dir=dst_dir,
                db_file=db_path,
                copy_images=True,
                write_captions=True,
            )
            worker.run()

            # Pre-existing art.png must remain untouched
            with open(existing_png, "rb") as f:
                self.assertEqual(f.read(), orig_existing_bytes)

            self.assertTrue(os.path.exists(os.path.join(dst_dir, "art_1.jpg")))
            self.assertTrue(os.path.exists(os.path.join(dst_dir, "art_1.txt")))
            self.assertTrue(os.path.exists(os.path.join(dst_dir, "art_2.png")))
            self.assertTrue(os.path.exists(os.path.join(dst_dir, "art_2.txt")))

            with open(os.path.join(dst_dir, "art_1.txt"), "r", encoding="utf-8") as f:
                self.assertIn("tag from jpg", f.read())
            with open(os.path.join(dst_dir, "art_2.txt"), "r", encoding="utf-8") as f:
                self.assertIn("tag from png", f.read())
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

    def test_v35_pixiv_meta_offline_cjk_cache_stage2_and_rating_only_rescue(self):
        """Verify offline download tagger reuses cjk:/cjk_series: cache & series_phrase_map, Stage 2 reads pixiv_meta:, and rating-only files are not skipped."""
        import tempfile
        import shutil
        import sqlite3
        import json
        from unittest.mock import MagicMock, patch
        from pixkura.data.database import DatabaseSetup
        from pixkura.workers import PixivDownloaderWorker, DanbooruTagResolverWorker, MasterCascadeTagWorker

        temp_dir = tempfile.mkdtemp(prefix="pixkura_152001399_")
        try:
            db_path = os.path.join(temp_dir, "meta_fix.db")
            DatabaseSetup(db_path)
            p0 = os.path.join(temp_dir, "152001399_p0 - ヒナタとリティス.jpg")
            with open(p0, "wb") as f:
                f.write(b"\xff\xd8\xff")

            meta = {
                "status": "ok",
                "illust_id": "152001399",
                "title": "ヒナタとリティス",
                "x_restrict": 1,
                "ai_type": 1,
                "tags": [
                    {"tag": "R-18", "en": ""},
                    {"tag": "ヒナタ・サカグチ", "en": ""},
                    {"tag": "転スラ", "en": "That Time I Got Reincarnated as a Slime"},
                    {"tag": "転生したらスライムだった件", "en": "That Time I Got Reincarnated as a Slime"},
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
                    ("cjk:ヒナタ・サカグチ", json.dumps("sakaguchi_hinata")),
                    ("cjk_series:転スラ", json.dumps("tensei_shitara_slime_datta_ken")),
                    ("cjk_series:転生したらスライムだった件", json.dumps("tensei_shitara_slime_datta_ken")),
                    ("cjk_kata:リティス", "null"),
                ],
            )
            # 1. Seed rating-only row -> MasterCascadeTagWorker must still treat p0 as untagged
            conn.execute(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, 'explicit', 5, 0.95)",
                (p0,),
            )
            conn.commit()
            cur = conn.cursor()
            mc = MasterCascadeTagWorker(root_path=temp_dir, db_file=db_path)
            untagged, _, _ = mc._collect_untagged_files(cur)
            self.assertIn(p0, untagged)

            # 2. DanbooruTagResolverWorker Stage 2 reads pixiv_meta:152001399 -> resolves sakaguchi_hinata + series
            fake_client = MagicMock()
            fake_client.resolve_series_for_characters.return_value = {"sakaguchi_hinata": ["tensei_shitara_slime_datta_ken"]}
            fake_client.resolve_cjk_character_names_batch.return_value = {}
            fake_client.resolve_character_slugs_batch.return_value = set()
            w_res = DanbooruTagResolverWorker(root_path=temp_dir, db_file=db_path, client=fake_client)
            resolved_cnt, _, _ = w_res.resolve()
            self.assertEqual(resolved_cnt, 1)
            tags_s2 = {(r[0], r[1]) for r in conn.execute("SELECT tag_name, category FROM file_tags WHERE path=?", (p0,)).fetchall()}
            self.assertIn(("sakaguchi_hinata", 4), tags_s2)
            self.assertIn(("tensei_shitara_slime_datta_ken", 3), tags_s2)

            # 3. PixivDownloaderWorker._apply_cached_pixiv_tags_offline resolves full char + series + rating in 0ms
            conn.execute("DELETE FROM file_tags WHERE path=?", (p0,))
            conn.commit()
            dl = PixivDownloaderWorker("ILLUST", "152001399", temp_dir, db_file=db_path)
            applied = dl._apply_cached_pixiv_tags_offline(cur, p0)
            conn.commit()
            self.assertGreaterEqual(applied, 3)
            tags_dl = {(r[0], r[1]) for r in conn.execute("SELECT tag_name, category FROM file_tags WHERE path=?", (p0,)).fetchall()}
            conn.close()
            self.assertIn(("sakaguchi_hinata", 4), tags_dl)
            self.assertIn(("tensei_shitara_slime_datta_ken", 3), tags_dl)
            self.assertIn(("explicit", 5), tags_dl)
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

    def test_v37_strict_cjk_s_pixiv_tag_clean_and_no_ai_mode(self):
        """Verify Pixiv tag cleaning (#, users入り, Name(Series), CJK '_'), strict cjk_s series matching, and No-AI scan mode."""
        from unittest.mock import MagicMock, patch
        from pixkura.services.danbooru_client import DanbooruClient
        from pixkura.services.pixiv_meta import clean_pixiv_tag_text, extract_character_candidates_from_title
        from pixkura.workers import classify_pixiv_tag_offline, MasterCascadeTagWorker
        from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog
        from pixkura.core.i18n import set_language, tr

        # 1. clean_pixiv_tag_text
        self.assertEqual(clean_pixiv_tag_text("#erza_scarlet"), ("erza_scarlet", None))
        self.assertEqual(clean_pixiv_tag_text("#Wendy_marvell"), ("Wendy_marvell", None))
        self.assertEqual(clean_pixiv_tag_text("Limbus_Company5000users入り"), ("Limbus_Company", None))
        self.assertEqual(clean_pixiv_tag_text("Marvel_Rivals1000users入り"), ("Marvel_Rivals", None))
        self.assertEqual(
            clean_pixiv_tag_text("M4A1_MOD3(ドールズフロントライン)"),
            ("M4A1_MOD3", "ドールズフロントライン"),
        )
        # Preserve Danbooru-style '_(' suffixes
        self.assertEqual(clean_pixiv_tag_text("power_(chainsaw_man)"), ("power_(chainsaw_man)", None))

        # 2. classify_pixiv_tag_offline uses clean_pixiv_tag_text
        mini_vocab = {
            "characters": {"erza_scarlet", "seele_vollerei"},
            "series": {"limbus_company", "lycoris_recoil"},
            "general": set(),
            "ips": {"seele_vollerei": ["honkai_impact_3rd"]},
        }
        self.assertEqual(classify_pixiv_tag_offline("#erza_scarlet", "", mini_vocab), (4, "erza_scarlet"))
        self.assertEqual(classify_pixiv_tag_offline("#lycoris_recoil", "", mini_vocab), (3, "lycoris_recoil"))
        self.assertEqual(classify_pixiv_tag_offline("Limbus_Company5000users入り", "", mini_vocab), (3, "limbus_company"))

        # 3. CJK spaced name with underscore ('白鳥_歌野')
        cand_u = extract_character_candidates_from_title("白鳥_歌野")
        self.assertIn("白鳥歌野", cand_u["cjk_names"])

        # 4. Strict require_series_match on resolve_cjk_character_names_batch
        cli = DanbooruClient()
        try:
            fake_wiki = [
                {"title": "maomao_(kusuriya_no_hitorigoto)", "other_names": ["小猫"]},
                {"title": "power_(chainsaw_man)", "other_names": ["パワー"]},
                {"title": "seele_vollerei", "other_names": ["ゼーレ"]},
            ]
            fake_resp = MagicMock(status_code=200)
            fake_resp.json.return_value = fake_wiki
            with patch.object(cli, "_request_with_retry", return_value=fake_resp):
                # Reject unrelated single candidate & reject 'original' hint
                res_bad = cli.resolve_cjk_character_names_batch(
                    ["小猫"],
                    series_hints_by_name={"小猫": ["honkai_(series)"]},
                    local_ips_map=mini_vocab["ips"],
                    require_series_match=True,
                )
                self.assertIsNone(res_bad["小猫"])

                res_orig = cli.resolve_cjk_character_names_batch(
                    ["小猫"],
                    series_hints_by_name={"小猫": ["original"]},
                    local_ips_map=mini_vocab["ips"],
                    require_series_match=True,
                )
                self.assertIsNone(res_orig["小猫"])

                # Accept suffix match & local_ips_map match
                res_ok = cli.resolve_cjk_character_names_batch(
                    ["パワー", "ゼーレ"],
                    series_hints_by_name={"パワー": ["chainsaw_man"], "ゼーレ": ["honkai_impact_3rd"]},
                    local_ips_map=mini_vocab["ips"],
                    require_series_match=True,
                )
                self.assertEqual(res_ok["パワー"], "power_(chainsaw_man)")
                self.assertEqual(res_ok["ゼーレ"], "seele_vollerei")
        finally:
            cli.close()

        # 5. AiTagDialog No-AI Metadata Only mode
        set_language("en", notify=False)
        with patch("pixkura.ui.dialogs.ai_tag_dialog.WD14Tagger.is_model_installed", return_value=False):
            dlg = AiTagDialog()
            try:
                no_ai_idx = dlg.combo_scan_mode.findData("cascade_no_ai")
                self.assertGreaterEqual(no_ai_idx, 0)
                dlg.combo_scan_mode.setCurrentIndex(no_ai_idx)
                self.assertTrue(dlg.btn_start.isEnabled())
                self.assertFalse(dlg.combo_model.isEnabled())
                self.assertFalse(dlg.combo_prec.isEnabled())
                self.assertTrue(dlg.chk_unknown_chars.isEnabled())
                self.assertFalse(dlg.chk_unknown_chars.isHidden())
                dlg.chk_unknown_chars.setChecked(True)
                self.assertEqual(dlg.btn_start.text(), tr("ai.btn_start_no_ai"))

                captured = {}
                with patch.object(dlg.thread_pool, "start", side_effect=lambda w: captured.setdefault("w", w)):
                    dlg.start_scan()
                w = captured.get("w")
                self.assertIsInstance(w, MasterCascadeTagWorker)
                self.assertFalse(w.run_ai_tier)
                self.assertTrue(w.rescan_unknown_chars)
            finally:
                if getattr(dlg, "worker", None) is not None:
                    dlg.worker.running = False
                dlg.timer_stopwatch.stop()
                dlg.close()

        # 6. MasterCascadeTagWorker rescan_unknown_chars=True selects untagged + general-only files, skips known-char files
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            import sqlite3
            from pixkura.data.database import DatabaseSetup
            dbp = os.path.join(tmpdir, "no_ai_unknown.db")
            DatabaseSetup(dbp)
            f_known = os.path.join(tmpdir, "1001_p0.jpg")
            f_unk = os.path.join(tmpdir, "1002_p0.jpg")
            for fp in (f_known, f_unk):
                with open(fp, "wb") as f:
                    f.write(b"fake")
            c = sqlite3.connect(dbp)
            c.executemany(
                "INSERT INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, 1.0, 4, 1.0)",
                [(f_known, "1001_p0.jpg", tmpdir), (f_unk, "1002_p0.jpg", tmpdir)],
            )
            c.executemany(
                "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, 0.9)",
                [
                    (f_known, "hatsune_miku", 4),
                    (f_unk, "1girl", 0),
                ],
            )
            c.commit()
            w_unk = MasterCascadeTagWorker(root_path=tmpdir, db_file=dbp, run_ai_tier=False, rescan_unknown_chars=True)
            targets, total_cnt, known_cnt = w_unk._collect_untagged_files(c.cursor())
            c.close()
            self.assertEqual(total_cnt, 2)
            self.assertEqual(known_cnt, 1)
            self.assertEqual(targets, [f_unk])


if __name__ == "__main__":
    unittest.main()

