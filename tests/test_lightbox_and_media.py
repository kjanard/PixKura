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

class TestLightboxAndMedia(unittest.TestCase):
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
