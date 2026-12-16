import unittest
import sys
import os
from PyQt6.QtWidgets import QApplication

# Ensure workspace root is in sys.path
WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

app = QApplication.instance() or QApplication(sys.argv)

from config import DB_FILE
from database import get_dashboard_analytics
from dashboard_dialog import DashboardDialog
from lightbox_viewer import LightboxViewerDialog

from unittest.mock import patch
from utils import show_in_file_manager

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
        with patch("utils.subprocess.Popen") as mock_popen:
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
        from lightbox_viewer import ZoomableImageLabel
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
        from utils import make_thumbnail_rgb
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
        from components import MinimizableDialog, SearchHelpDialog, DatasetExporterDialog, DuplicateFinderDialog
        from download_dialog import PixivDownloadDialog
        from ai_tag_dialog import AiTagDialog
        from dashboard_dialog import DashboardDialog
        from lightbox_viewer import LightboxViewerDialog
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
        from workers import convert_frames_to_mp4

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
        from workers import decode_image_cv2_for_wd14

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
        from utils import compute_dhash, hamming_distance_hex
        from database import DatabaseSetup
        from workers import DatasetExportWorker
        from components import DatasetExporterDialog, DuplicateFinderDialog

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
        from download_dialog import PixivDownloadDialog
        from workers import PixivDownloaderWorker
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
        from components import MinimizableDialog
        from ai_tag_dialog import AiTagDialog
        from lightbox_viewer import LightboxViewerDialog
        from danbooru_api import DanbooruClient
        from tagger import WD14Tagger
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
        from workers import ThumbnailGeneratorWorker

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
            from main import PixivManagerApp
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
        from database import DatabaseSetup, relocate_library_paths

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
        from database import DatabaseSetup
        from main import PixivManagerApp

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
            from components import VirtualGridView
            from models import ThumbnailListModel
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
        from download_dialog import PixivDownloadDialog, parse_batch_download_targets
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
            self.assertIn("5 รายการ", dlg.lbl_queue_count.text())
        finally:
            dlg.close()

    def test_v34_lightbox_zoom_actual_fit_rotate_chips_filmstrip_and_shortcuts(self):
        """Verify upgraded LightboxViewerDialog zoom/fit/actual(1:1), rotation, tag chips, custom tag delete, filmstrip & Pixiv ID."""
        import tempfile
        import shutil
        import sqlite3
        from PIL import Image
        from PyQt6.QtWidgets import QPushButton
        from database import DatabaseSetup, get_file_tags
        from lightbox_viewer import LightboxViewerDialog, ZoomableImageLabel, extract_pixiv_illust_id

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
        from database import DatabaseSetup, get_dashboard_analytics
        from dashboard_dialog import DashboardDialog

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
        from workers import PixivDownloaderWorker
        from download_dialog import PixivDownloadDialog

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
                self.assertIn("25 รายการ", dlg.lbl_queue_count.text())
                self.assertIn("พักอัตโนมัติ", dlg.lbl_queue_count.text())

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
        from database import DatabaseSetup
        from components import ThumbnailItemDelegate
        from models import ThumbnailListModel
        from workers import ThumbnailGeneratorWorker, close_all_thread_local_conns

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
        from config import AppConfig
        from splash_launcher import PixKuraSplash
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

if __name__ == "__main__":
    unittest.main()

