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

class TestDatasetAndDuplicates(unittest.TestCase):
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
