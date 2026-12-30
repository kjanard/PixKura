import os
import sys
import unittest
import sqlite3
import tempfile
import numpy as np
from PIL import Image

# Ensure workspace root is in sys.path
WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

ICON_JPG = os.path.join(WORKSPACE_DIR, "icon.jpg")

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt

from pixkura.core.config import (
    DB_FILE, DEFAULT_TAGGER_MODEL, DEFAULT_TAGS_CSV,
    DEFAULT_CHARACTER_THRESHOLD, DEFAULT_GENERAL_THRESHOLD
)
from pixkura.data.database import DatabaseSetup, get_file_tags, get_all_characters, get_all_series, get_tag_stats, get_all_search_suggestions
from pixkura.services.tagger import WD14Tagger
from pixkura.workers import AiTaggingWorker, StreamScanner
from pixkura.ui.dialogs.ai_tag_dialog import AiTagDialog
from pixkura.ui.main_window import PixivManagerApp

# Create single QApplication instance for GUI tests
_app = QApplication.instance()
if _app is None:
    _app = QApplication(sys.argv)

class TestWD14Tagger(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tagger = WD14Tagger(use_gpu=True)
        if WD14Tagger.is_model_installed():
            cls.tagger.load_model()

    def test_01_provider_detection(self):
        providers = WD14Tagger.get_available_providers()
        self.assertIn("all_providers", providers)
        self.assertTrue(providers["has_directml"], "DirectML GPU should be supported on this system.")
        self.assertTrue(providers["has_gpu"])

    def test_02_model_installed(self):
        self.assertTrue(WD14Tagger.is_model_installed(), "WD14 model files should be present in models/ directory.")

    def test_03_load_tags(self):
        self.tagger.load_tags()
        self.assertGreater(len(self.tagger.tags_data), 5000, "Should have loaded at least 5,000 tags.")
        self.assertGreater(len(self.tagger.char_indices), 1000, "Should have loaded at least 1,000 character tags.")
        self.assertGreater(len(self.tagger.general_indices), 3000, "Should have loaded general tags.")

    def test_04_preprocess_image_modes(self):
        # 1. RGB
        img_rgb = Image.new("RGB", (600, 800), (255, 0, 0))
        arr_rgb = self.tagger.preprocess_image(img_rgb, target_size=448)
        self.assertEqual(arr_rgb.shape, (1, 448, 448, 3))
        self.assertEqual(arr_rgb.dtype, np.float32)

        # 2. RGBA (with transparency)
        img_rgba = Image.new("RGBA", (800, 600), (0, 255, 0, 128))
        arr_rgba = self.tagger.preprocess_image(img_rgba, target_size=448)
        self.assertEqual(arr_rgba.shape, (1, 448, 448, 3))

        # 3. Grayscale (L)
        img_l = Image.new("L", (448, 448), 128)
        arr_l = self.tagger.preprocess_image(img_l, target_size=448)
        self.assertEqual(arr_l.shape, (1, 448, 448, 3))

    def test_05_predict_real_image(self):
        if not os.path.exists(ICON_JPG):
            self.skipTest("icon.jpg not found for real inference test")

        res = self.tagger.predict(ICON_JPG, char_threshold=0.30, gen_threshold=0.30)
        self.assertIsNotNone(res)
        self.assertIn("characters", res)
        self.assertIn("series", res)
        self.assertIn("general", res)
        self.assertIn("rating", res)

    def test_06_decoupled_tensor_pipeline(self):
        if not os.path.exists(ICON_JPG):
            self.skipTest("icon.jpg not found for real inference test")

        tensor = self.tagger.prepare_media_tensor(ICON_JPG)
        self.assertIsNotNone(tensor)
        self.assertEqual(tensor.shape, (1, 448, 448, 3))
        self.assertEqual(tensor.dtype, np.float32)

        res = self.tagger.predict_tensor(tensor, char_threshold=0.30, gen_threshold=0.30)
        self.assertIsNotNone(res)
        self.assertIn("all_tags", res)
        self.assertGreater(len(res["all_tags"]), 0)
        self.assertIsInstance(res["general"], list)
        self.assertGreater(len(res["general"]), 0, "Should detect at least 1 general tag for icon.jpg")

    def test_07_predict_nonexistent_or_corrupt_file(self):
        res = self.tagger.predict("non_existent_image_12345.png")
        self.assertIsNone(res, "Predicting non-existent file should return None gracefully")

    def test_08_fp16_model_inference(self):
        if not os.path.exists(ICON_JPG):
            self.skipTest("icon.jpg not found for real inference test")
        
        tagger_fp16 = WD14Tagger(use_gpu=True, use_fp16=True)
        tagger_fp16.load_model()
        self.assertTrue(tagger_fp16.use_fp16)
        
        tensor = tagger_fp16.prepare_media_tensor(ICON_JPG)
        self.assertIsNotNone(tensor)
        self.assertEqual(tensor.dtype, np.float16)

        res = tagger_fp16.predict_tensor(tensor, char_threshold=0.30, gen_threshold=0.30)
        self.assertIsNotNone(res)
        self.assertIn("all_tags", res)
        self.assertGreater(len(res["all_tags"]), 0)

    def test_09_multi_model_registry(self):
        from pixkura.services.tagger import get_model_paths
        from pixkura.core.config import AVAILABLE_AI_MODELS
        self.assertIn("wd-v1-4-convnext-v2", AVAILABLE_AI_MODELS)
        self.assertIn("wd-v3-convnext", AVAILABLE_AI_MODELS)
        self.assertIn("wd-v3-vit", AVAILABLE_AI_MODELS)
        self.assertIn("wd-v3-swinv2", AVAILABLE_AI_MODELS)
        self.assertIn("wd-v3-eva02-large", AVAILABLE_AI_MODELS)
        self.assertIn("wd-v3-vit-large", AVAILABLE_AI_MODELS)
        self.assertIn("pixai-tagger-v0.9", AVAILABLE_AI_MODELS)
        self.assertIn("camie-tagger-v2", AVAILABLE_AI_MODELS)
        self.assertIn("wd-v3-ensemble", AVAILABLE_AI_MODELS)
        self.assertIn("wd-v3-ultra-ensemble", AVAILABLE_AI_MODELS)
        
        paths = get_model_paths("wd-v3-convnext")
        self.assertIn("wd_v3_convnext", paths["dir"])
        self.assertTrue(paths["model_fp32"].endswith("model.onnx"))

        paths_eva = get_model_paths("wd-v3-eva02-large")
        self.assertIn("wd_v3_eva02_large", paths_eva["dir"])
        self.assertTrue(paths_eva["model_fp32"].endswith("model.onnx"))

        paths_pixai = get_model_paths("pixai-tagger-v0.9")
        self.assertIn("pixai_tagger_v0_9", paths_pixai["dir"])
        self.assertTrue(paths_pixai["tags_csv"].endswith("selected_tags.csv"))
        self.assertEqual(paths_pixai["meta"]["preprocess_mode"], "pixai")

        paths_camie = get_model_paths("camie-tagger-v2")
        self.assertIn("camie_tagger_v2", paths_camie["dir"])
        self.assertTrue(paths_camie["tags_csv"].endswith("camie-tagger-v2-metadata.json"))
        self.assertEqual(paths_camie["meta"]["preprocess_mode"], "camie")
        self.assertEqual(paths_camie["meta"]["output_index"], 1)

    def test_11_pixai_v09_csv_ips_mapping_and_preprocess(self):
        import json
        from pixkura.workers import decode_image_cv2_for_wd14

        fd, csv_path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        fd_img, img_path = tempfile.mkstemp(suffix=".png")
        os.close(fd_img)
        try:
            with open(csv_path, "w", encoding="utf-8", newline="") as f:
                f.write("id,tag_id,name,category,count,ips\n")
                f.write("0,470575,1girl,0,6893309,[]\n")
                f.write("1,12345,nude,0,500000,[]\n")
                f.write('2,1478495,artoria_pendragon_(fate),4,41941,"[""fate_(series)"", ""fate/stay_night""]"\n')

            tagger = WD14Tagger(model_key="pixai-tagger-v0.9", tags_path=csv_path, use_gpu=False)
            tagger.load_tags()
            self.assertEqual(len(tagger.tags_data), 3)
            self.assertTrue(tagger.has_ips_mapping)
            self.assertEqual(tagger.tags_data[2]["ips"], ["fate_(series)", "fate/stay_night"])

            # Verify allow_fp16=False forces FP32 (preventing EVA02 self-attention FP16 overflow)
            tagger_fp16_req = WD14Tagger(model_key="pixai-tagger-v0.9", tags_path=csv_path, use_gpu=False, use_fp16=True)
            self.assertFalse(tagger_fp16_req.use_fp16)
            self.assertEqual(tagger_fp16_req.input_dtype, np.float32)

            # Verify automatic Series/IP extraction + fallback rating inference
            probs = np.array([0.95, 0.10, 0.88], dtype=np.float32)
            res = tagger._extract_tags_from_probs(probs, char_threshold=0.35, gen_threshold=0.35)
            self.assertEqual(res["characters"][0][0], "artoria_pendragon_(fate)")
            series_names = [s[0] for s in res["series"]]
            self.assertIn("fate_(series)", series_names)
            self.assertIn("fate/stay_night", series_names)
            self.assertEqual(res["rating"], "general")

            # Verify PixAI official character threshold calibration (0.85 floor blocks 0.60 false positives)
            probs_fp = np.array([0.95, 0.10, 0.60], dtype=np.float32)
            res_fp = tagger._extract_tags_from_probs(probs_fp, char_threshold=0.35, gen_threshold=0.35)
            self.assertEqual(res_fp["characters"], [])

            # Verify explicit rating fallback when NSFW general tag fires
            probs_nsfw = np.array([0.95, 0.90, 0.10], dtype=np.float32)
            res_nsfw = tagger._extract_tags_from_probs(probs_nsfw, char_threshold=0.35, gen_threshold=0.35)
            self.assertEqual(res_nsfw["rating"], "explicit")

            # Verify PIL & OpenCV preprocessing match NCHW [1, 3, 448, 448] in [-1, 1]
            img = Image.new("RGB", (300, 200), (255, 0, 128))
            img.save(img_path)
            arr_pil = tagger.preprocess_image(img, target_size=448)
            self.assertEqual(arr_pil.shape, (1, 3, 448, 448))
            self.assertAlmostEqual(float(arr_pil[0, 0, 0, 0]), 1.0, places=3)   # R=255 -> +1.0
            self.assertAlmostEqual(float(arr_pil[0, 1, 0, 0]), -1.0, places=3)  # G=0 -> -1.0

            arr_cv2 = decode_image_cv2_for_wd14(img_path, target_size=448, target_dtype=np.float32, nchw=True, preprocess_mode="pixai")
            self.assertIsNotNone(arr_cv2)
            self.assertEqual(arr_cv2.shape, (1, 3, 448, 448))
            self.assertTrue(np.allclose(arr_pil, arr_cv2, atol=1e-2))
        finally:
            for p in (csv_path, img_path):
                if os.path.exists(p):
                    try: os.remove(p)
                    except OSError: pass

    def test_12_camie_v2_json_metadata_and_preprocess(self):
        import json
        from pixkura.workers import decode_image_cv2_for_wd14

        fd, json_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        fd_img, img_path = tempfile.mkstemp(suffix=".png")
        os.close(fd_img)
        try:
            mock_meta = {
                "model_info": {"img_size": 512},
                "dataset_info": {
                    "total_tags": 5,
                    "tag_mapping": {
                        "idx_to_tag": {
                            "0": "year_2025",
                            "1": "hatsune_miku",
                            "2": "vocaloid",
                            "3": "twintails",
                            "4": "rating_sensitive"
                        },
                        "tag_to_category": {
                            "year_2025": "year",
                            "hatsune_miku": "character",
                            "vocaloid": "copyright",
                            "twintails": "general",
                            "rating_sensitive": "rating"
                        }
                    }
                }
            }
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(mock_meta, f)

            tagger = WD14Tagger(model_key="camie-tagger-v2", tags_path=json_path, use_gpu=False)
            tagger.load_tags()
            self.assertEqual(len(tagger.tags_data), 5)
            self.assertEqual(tagger.char_indices, [1])
            self.assertEqual(tagger.series_indices, [2])
            self.assertEqual(tagger.general_indices, [3])
            self.assertEqual(tagger.rating_indices, [4])
            self.assertEqual(tagger.tags_data[4]["name"], "sensitive")

            # Raw logits (Camie v2 outputs unactivated logits) -> sigmoid applied automatically
            raw_logits = np.array([5.0, 4.0, 3.0, 2.0, 3.5], dtype=np.float32)
            res = tagger._extract_tags_from_probs(raw_logits, char_threshold=0.35, gen_threshold=0.35)
            self.assertEqual(res["characters"][0][0], "hatsune_miku")
            self.assertEqual(res["series"][0][0], "vocaloid")
            self.assertEqual(res["general"][0][0], "twintails")
            self.assertEqual(res["rating"], "sensitive")
            # Ensure 'year_2025' (category -1) is NOT leaked into general/characters/series
            all_names = [t[0] for t in res["all_tags"]]
            self.assertNotIn("year_2025", all_names)

            # Verify Camie v2 calibrated min_char_threshold=0.78 rejects noisy ~0.60 char/series hallucinations
            noisy_logits = np.array([-5.0, 0.4, 0.4, 0.0, 3.5], dtype=np.float32)  # sigmoid(0.4) ~= 0.5987
            res_noisy = tagger._extract_tags_from_probs(noisy_logits, char_threshold=0.35, gen_threshold=0.35)
            self.assertEqual(res_noisy["characters"], [])
            self.assertEqual(res_noisy["series"], [])

            # Verify PIL & OpenCV preprocessing match NCHW [1, 3, 512, 512] ImageNet normalized
            img = Image.new("RGB", (512, 512), (255, 255, 255))
            img.save(img_path)
            arr_pil = tagger.preprocess_image(img, target_size=512)
            self.assertEqual(arr_pil.shape, (1, 3, 512, 512))
            self.assertAlmostEqual(float(arr_pil[0, 0, 0, 0]), (1.0 - 0.485) / 0.229, places=3)

            arr_cv2 = decode_image_cv2_for_wd14(img_path, target_size=512, target_dtype=np.float32, nchw=True, preprocess_mode="camie")
            self.assertIsNotNone(arr_cv2)
            self.assertEqual(arr_cv2.shape, (1, 3, 512, 512))
            self.assertTrue(np.allclose(arr_pil, arr_cv2, atol=1e-2))
        finally:
            for p in (json_path, img_path):
                if os.path.exists(p):
                    try: os.remove(p)
                    except OSError: pass

    def test_10_ensemble_registry_and_check(self):
        from pixkura.services.tagger import get_model_paths, WD14Tagger
        paths = get_model_paths("wd-v3-ensemble")
        self.assertTrue(paths["meta"]["is_ensemble"])
        self.assertEqual(len(paths["meta"]["ensemble_keys"]), 3)
        
        # Test standard ensemble tagger initialization
        tagger = WD14Tagger("wd-v3-ensemble")
        self.assertTrue(tagger.is_ensemble)
        self.assertEqual(tagger.ensemble_keys, ["wd-v3-convnext", "wd-v3-vit", "wd-v3-swinv2"])

        # Test ultra ensemble tagger initialization
        paths_ultra = get_model_paths("wd-v3-ultra-ensemble")
        self.assertTrue(paths_ultra["meta"]["is_ensemble"])
        self.assertEqual(paths_ultra["meta"]["ensemble_keys"], ["wd-v3-eva02-large", "wd-v3-swinv2", "wd-v3-convnext"])
        tagger_ultra = WD14Tagger("wd-v3-ultra-ensemble")
        self.assertTrue(tagger_ultra.is_ensemble)
        self.assertFalse(tagger_ultra.is_heterogeneous)
        self.assertEqual(tagger_ultra.ensemble_keys, ["wd-v3-eva02-large", "wd-v3-swinv2", "wd-v3-convnext"])

        # Test Speed Duo 2-in-1 (heterogeneous: WD v3 ConvNeXt FP16 + Camie v2 FP32)
        paths_duo = get_model_paths("speed-duo-ensemble")
        self.assertTrue(paths_duo["meta"]["is_ensemble"])
        self.assertTrue(paths_duo["meta"]["is_heterogeneous"])
        self.assertEqual(paths_duo["meta"]["ensemble_keys"], ["wd-v3-convnext", "camie-tagger-v2"])
        tagger_duo = WD14Tagger("speed-duo-ensemble", use_gpu=True, use_fp16=True)
        self.assertTrue(tagger_duo.is_ensemble)
        self.assertTrue(tagger_duo.is_heterogeneous)
        duo_specs = tagger_duo.get_sub_preprocess_specs()
        self.assertEqual(len(duo_specs), 2)
        self.assertEqual([s[4] for s in duo_specs], ["wd", "camie"])
        self.assertEqual([s[1] for s in duo_specs], [448, 512])
        # Verify mixed FP16 (WD v3 ConvNeXt) + FP32 safety lock (Camie v2)
        self.assertEqual(duo_specs[0][2], np.float16)
        self.assertEqual(duo_specs[1][2], np.float32)

        # Verify AiTagDialog dynamic calibrated threshold badge for Speed Duo vs All Best
        dlg = AiTagDialog()
        try:
            idx_duo = dlg.combo_model.findData("speed-duo-ensemble")
            self.assertGreaterEqual(idx_duo, 0)
            dlg.combo_model.setCurrentIndex(idx_duo)
            dlg.combo_thresh_mode.setCurrentIndex(dlg.combo_thresh_mode.findData("recommended"))
            self.assertEqual(dlg.lbl_thresh_val.text(), "🔒 0.70 / 0.78")
            dlg.combo_thresh_mode.setCurrentIndex(dlg.combo_thresh_mode.findData("strict"))
            self.assertEqual(dlg.lbl_thresh_val.text(), "🛡️ 0.85 / 0.86")

            idx_all = dlg.combo_model.findData("all-best-ensemble")
            dlg.combo_model.setCurrentIndex(idx_all)
            dlg.combo_thresh_mode.setCurrentIndex(dlg.combo_thresh_mode.findData("recommended"))
            self.assertEqual(dlg.lbl_thresh_val.text(), "🔒 0.70 / 0.85 / 0.78")
        finally:
            dlg.close()

        # Test All Best Model in One (heterogeneous 3-in-1)
        paths_all_best = get_model_paths("all-best-ensemble")
        self.assertTrue(paths_all_best["meta"]["is_ensemble"])
        self.assertTrue(paths_all_best["meta"]["is_heterogeneous"])
        self.assertEqual(
            paths_all_best["meta"]["ensemble_keys"],
            ["wd-v3-eva02-large", "pixai-tagger-v0.9", "camie-tagger-v2"]
        )
        tagger_all_best = WD14Tagger("all-best-ensemble")
        self.assertTrue(tagger_all_best.is_ensemble)
        self.assertTrue(tagger_all_best.is_heterogeneous)
        specs = tagger_all_best.get_sub_preprocess_specs()
        self.assertEqual(len(specs), 3)
        self.assertEqual([s[4] for s in specs], ["wd", "pixai", "camie"])
        self.assertEqual([s[1] for s in specs], [448, 448, 512])

    def test_13_all_best_heterogeneous_fusion_and_multi_decode(self):
        from pixkura.workers import decode_image_cv2_multi

        # 1. Test single-decode OpenCV multi-tensor generation for All Best 3-in-1
        fd_img, img_path = tempfile.mkstemp(suffix=".png")
        os.close(fd_img)
        try:
            img = Image.new("RGB", (600, 400), (200, 100, 50))
            img.save(img_path)

            all_best = WD14Tagger("all-best-ensemble", use_gpu=False)
            specs = all_best.get_sub_preprocess_specs()
            cv2_dict = decode_image_cv2_multi(img_path, specs)
            self.assertIsNotNone(cv2_dict)
            self.assertEqual(cv2_dict["wd-v3-eva02-large"].shape, (1, 448, 448, 3))
            self.assertEqual(cv2_dict["pixai-tagger-v0.9"].shape, (1, 3, 448, 448))
            self.assertEqual(cv2_dict["camie-tagger-v2"].shape, (1, 3, 512, 512))

            pil_dict = all_best.prepare_media_tensor(img_path)
            self.assertIsNotNone(pil_dict)
            self.assertEqual(pil_dict["wd-v3-eva02-large"].shape, (1, 448, 448, 3))
            self.assertEqual(pil_dict["pixai-tagger-v0.9"].shape, (1, 3, 448, 448))
            self.assertEqual(pil_dict["camie-tagger-v2"].shape, (1, 3, 512, 512))
        finally:
            if os.path.exists(img_path):
                try: os.remove(img_path)
                except OSError: pass

        # 2. Test cross-vocabulary fusion (union + consensus boost + explicit rating priority)
        res_eva = {
            "characters": [("hatsune_miku", 0.85)],
            "series": [("vocaloid", 0.90)],
            "general": [("1girl", 0.95), ("twintails", 0.80)],
            "rating": "sensitive",
            "all_tags": [("hatsune_miku", 4, 0.85), ("vocaloid", 3, 0.90), ("1girl", 0, 0.95), ("twintails", 0, 0.80), ("sensitive", 5, 0.88)]
        }
        res_pixai = {
            "characters": [("hatsune_miku", 0.90), ("new_2026_char", 0.89)],
            "series": [("vocaloid", 0.90), ("new_2026_game", 0.89)],
            "general": [("1girl", 0.96)],
            "rating": "general",  # fallback rating (explicit flag=False)
            "all_tags": [("hatsune_miku", 4, 0.90), ("new_2026_char", 4, 0.89), ("vocaloid", 3, 0.90), ("new_2026_game", 3, 0.89), ("1girl", 0, 0.96), ("general", 5, 0.90)]
        }
        res_camie = {
            "characters": [("hatsune_miku", 0.88)],
            "series": [("vocaloid", 0.87)],
            "general": [("1girl", 0.94), ("rare_camie_detail", 0.72)],
            "rating": "sensitive",
            "all_tags": [("hatsune_miku", 4, 0.88), ("vocaloid", 3, 0.87), ("1girl", 0, 0.94), ("rare_camie_detail", 0, 0.72), ("sensitive", 5, 0.82)]
        }
        merged = WD14Tagger._merge_heterogeneous_results(
            [res_eva, res_pixai, res_camie],
            has_explicit_rating_flags=[True, False, True]
        )
        char_map = dict(merged["characters"])
        series_map = dict(merged["series"])
        gen_map = dict(merged["general"])
        # Consensus tag ranks highest (0.90 + 2*0.02 = 0.94)
        self.assertAlmostEqual(char_map["hatsune_miku"], 0.94, places=3)
        # Brand-new character known only to PixAI is preserved with full confidence!
        self.assertAlmostEqual(char_map["new_2026_char"], 0.89, places=3)
        self.assertIn("new_2026_game", series_map)
        # Rare Camie tag is preserved!
        self.assertAlmostEqual(gen_map["rare_camie_detail"], 0.72, places=3)
        # Explicit rating heads (EVA02 + Camie) win over PixAI's fallback rating
        self.assertEqual(merged["rating"], "sensitive")


class TestDatabaseLayer(unittest.TestCase):
    def setUp(self):
        # Use a temporary SQLite database for clean tests
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        self.db_setup = DatabaseSetup(self.temp_db_path)

    def tearDown(self):
        os.close(self.temp_db_fd)
        if os.path.exists(self.temp_db_path):
            try: os.remove(self.temp_db_path)
            except: pass

    def test_01_file_tags_schema_and_indexes(self):
        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='file_tags'")
        self.assertEqual(cur.fetchone()[0], "file_tags")

        cur.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='file_tags'")
        indexes = {row[0] for row in cur.fetchall()}
        self.assertIn("idx_tag_name", indexes)
        self.assertIn("idx_tag_category", indexes)
        self.assertIn("idx_file_tags_path", indexes)
        conn.close()

    def test_02_insert_and_get_file_tags(self):
        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        cur.execute("INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                    ("/images/test1.png", "hatsune_miku", 4, 0.98))
        cur.execute("INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                    ("/images/test1.png", "vocaloid", 3, 0.95))
        cur.execute("INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                    ("/images/test1.png", "twintails", 0, 0.85))
        conn.commit()
        conn.close()

        tags = get_file_tags(self.temp_db_path, "/images/test1.png")
        self.assertEqual(len(tags["characters"]), 1)
        self.assertEqual(tags["characters"][0][0], "hatsune_miku")
        self.assertEqual(tags["characters"][0][1], 0.98)
        self.assertEqual(len(tags["series"]), 1)
        self.assertEqual(tags["series"][0][0], "vocaloid")
        self.assertEqual(len(tags["general"]), 1)
        self.assertEqual(tags["general"][0][0], "twintails")

    def test_03_character_and_series_aggregation(self):
        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        # Insert multiple character tags
        cur.executemany("INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)", [
            ("/img1.jpg", "reimu_hakurei", 4, 0.9),
            ("/img2.jpg", "reimu_hakurei", 4, 0.88),
            ("/img3.jpg", "marisa_kirisame", 4, 0.92),
            ("/img1.jpg", "touhou", 3, 0.95),
            ("/img2.jpg", "touhou", 3, 0.95),
        ])
        conn.commit()
        conn.close()

        chars = get_all_characters(self.temp_db_path)
        self.assertEqual(chars, ["reimu_hakurei", "marisa_kirisame"])

        series = get_all_series(self.temp_db_path)
        self.assertEqual(series, ["touhou"])

        stats = get_tag_stats(self.temp_db_path)
        self.assertEqual(stats["total_tagged_files"], 3)
        self.assertEqual(stats["unique_characters"], 2)
        self.assertEqual(stats["unique_tags"], 3)

class TestAiTaggingWorker(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        self.db_setup = DatabaseSetup(self.temp_db_path)

        # Seed file_index with ICON_JPG
        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        cur.execute("INSERT INTO file_index (path, filename, parent_folder, mtime, size) VALUES (?, ?, ?, ?, ?)",
                    (ICON_JPG, "icon.jpg", WORKSPACE_DIR, 1000.0, 1024))
        conn.commit()
        conn.close()

    def tearDown(self):
        os.close(self.temp_db_fd)
        if os.path.exists(self.temp_db_path):
            try: os.remove(self.temp_db_path)
            except: pass

    def test_worker_tagging_execution(self):
        worker = AiTaggingWorker(
            root_path=None,  # Uses seeded file_index in self.temp_db_path directly
            db_file=self.temp_db_path,
            use_gpu=True,
            char_threshold=0.30,
            gen_threshold=0.30,
            rescan_existing=False
        )

        progress_emitted = []
        worker.signals.progress.connect(lambda cur, tot, fn, fps, eta: progress_emitted.append((cur, tot, fn)))
        
        finished_results = []
        worker.signals.finished.connect(lambda tagged, err, el: finished_results.append((tagged, err, el)))

        # Run synchronously for unit test verification
        worker.run()

        self.assertGreater(len(progress_emitted), 0, "Worker should emit progress signals")
        self.assertEqual(len(finished_results), 1, "Worker should emit finished signal once")
        self.assertGreaterEqual(finished_results[0][0], 1, "Should have tagged at least 1 file")

        # Verify tags were written to temp DB
        tags = get_file_tags(self.temp_db_path, ICON_JPG)
        self.assertGreater(len(tags["all"]), 0, "Tags should be saved in SQLite database")

    def test_worker_pause_resume_stop(self):
        worker = AiTaggingWorker(
            root_path=None,
            db_file=self.temp_db_path,
            use_gpu=True
        )
        self.assertFalse(worker.is_paused)
        worker.pause()
        self.assertTrue(worker.is_paused)
        worker.resume()
        self.assertFalse(worker.is_paused)
        worker.stop()
        self.assertFalse(worker.running)

    def test_worker_rescan_unknown_characters(self):
        worker1 = AiTaggingWorker(
            root_path=None,
            db_file=self.temp_db_path,
            use_gpu=False,
            rescan_existing=False,
            rescan_unknown_chars=False
        )
        self.assertFalse(worker1.rescan_unknown_chars)

        worker2 = AiTaggingWorker(
            root_path=None,
            db_file=self.temp_db_path,
            use_gpu=False,
            rescan_existing=False,
            rescan_unknown_chars=True
        )
        self.assertTrue(worker2.rescan_unknown_chars)


class TestThreadLocalConnLeak(unittest.TestCase):
    """Regression: QThreadPool runnables used to open a brand-new SQLite connection on every run
    (threading.local is wiped on Qt pool threads), leaking handles and commit memory without bound."""

    def setUp(self):
        from pixkura.data import connection_pool as workers
        workers.close_all_thread_local_conns()
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        DatabaseSetup(self.temp_db_path)

    def tearDown(self):
        from pixkura.data import connection_pool as workers
        workers.close_all_thread_local_conns()
        os.close(self.temp_db_fd)
        for suffix in ("", "-wal", "-shm"):
            try: os.remove(self.temp_db_path + suffix)
            except Exception: pass

    def test_qthreadpool_reuses_connections(self):
        import threading
        from pixkura.data import connection_pool as workers
        from PyQt6.QtCore import QRunnable, QThreadPool

        db_path = self.temp_db_path
        seen = []
        lock = threading.Lock()

        class Task(QRunnable):
            def run(self):
                conn = workers.get_thread_local_conn(db_path)
                conn.execute("SELECT 1").fetchone()
                with lock:
                    seen.append(id(conn))

        pool = QThreadPool()
        pool.setMaxThreadCount(3)
        for _ in range(300):
            pool.start(Task())
        pool.waitForDone()

        self.assertEqual(len(seen), 300)
        self.assertLessEqual(len(set(seen)), 3, "Pool threads must reuse one connection each")
        conns_for_db = [c for (t_ident, db), c in workers._conns_by_thread.items() if db == db_path]
        self.assertLessEqual(len(conns_for_db), 3)

    def test_same_thread_gets_same_connection_and_close_all_resets(self):
        from pixkura.data import connection_pool as workers
        c1 = workers.get_thread_local_conn(self.temp_db_path)
        c2 = workers.get_thread_local_conn(self.temp_db_path)
        self.assertIs(c1, c2)
        workers.close_all_thread_local_conns()
        c3 = workers.get_thread_local_conn(self.temp_db_path)
        self.assertIsNot(c1, c3)
        c3.execute("SELECT 1").fetchone()

class TestStreamScannerFiltering(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        self.db_setup = DatabaseSetup(self.temp_db_path)

        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        # Seed files
        cur.execute("INSERT INTO file_index (path, filename, size, mtime) VALUES (?, ?, ?, ?)",
                    ("D:\\art\\miku1.png", "miku1.png", 2000, 1000.0))
        cur.execute("INSERT INTO file_index (path, filename, size, mtime) VALUES (?, ?, ?, ?)",
                    ("D:\\art\\other2.png", "other2.png", 5000, 1000.0))
        cur.execute("INSERT INTO file_index (path, filename, size, mtime) VALUES (?, ?, ?, ?)",
                    ("D:\\art\\miku2.jpg", "miku2.jpg", 10000000, 2000.0))
        
        # Tag miku1.png and miku2.jpg
        cur.execute("INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                    ("D:\\art\\miku1.png", "hatsune_miku", 4, 0.99))
        cur.execute("INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                    ("D:\\art\\miku2.jpg", "hatsune_miku", 4, 0.95))
        conn.commit()
        conn.close()

    def tearDown(self):
        os.close(self.temp_db_fd)
        if os.path.exists(self.temp_db_path):
            try: os.remove(self.temp_db_path)
            except: pass

    def test_tag_filter_matching(self):
        scanner = StreamScanner(
            root="D:\\art",
            db_file=self.temp_db_path,
            gen_id=1,
            use_cache=True,
            tag_filter="hatsune_miku"
        )
        
        results = []
        scanner.signals.scan_batch.connect(lambda gid, batch: results.extend(batch))
        scanner.run()

        # Should only match miku1.png and miku2.jpg
        matched_paths = [r[0] for r in results]
        self.assertIn("D:\\art\\miku1.png", matched_paths)
        self.assertIn("D:\\art\\miku2.jpg", matched_paths)
        self.assertNotIn("D:\\art\\other2.png", matched_paths)

    def test_combined_tag_and_size_filter(self):
        # Filter for tag "hatsune_miku" AND max_size < 10000 bytes -> should only return miku1.png
        scanner = StreamScanner(
            root="D:\\art",
            db_file=self.temp_db_path,
            gen_id=1,
            use_cache=True,
            tag_filter="hatsune_miku",
            max_size=5000
        )
        results = []
        scanner.signals.scan_batch.connect(lambda gid, batch: results.extend(batch))
        scanner.run()

        matched_paths = [r[0] for r in results]
        self.assertIn("D:\\art\\miku1.png", matched_paths)
        self.assertNotIn("D:\\art\\miku2.jpg", matched_paths)
        self.assertNotIn("D:\\art\\other2.png", matched_paths)

    def test_cache_fast_path_and_cancel_never_deletes_index(self):
        # 1. Cache-only unfiltered scan (like clicking Clear) completes immediately without disk walk
        scanner = StreamScanner(
            root="D:\\art",
            db_file=self.temp_db_path,
            gen_id=2,
            use_cache=True,
            sync_disk=False
        )
        results = []
        finished_counts = []
        scanner.signals.scan_batch.connect(lambda gid, batch: results.extend(batch))
        scanner.signals.scan_finished.connect(lambda gid, cnt: finished_counts.append(cnt))
        scanner.run()
        self.assertEqual(len(results), 3)
        self.assertEqual(finished_counts, [3])

        # 2. Cancelled sync_disk scan MUST NOT delete existing DB rows
        scanner_cancel = StreamScanner(
            root="D:\\art",
            db_file=self.temp_db_path,
            gen_id=3,
            use_cache=True,
            sync_disk=True
        )
        scanner_cancel.stop()
        scanner_cancel.run()

        conn = sqlite3.connect(self.temp_db_path)
        cnt_files = conn.execute("SELECT COUNT(*) FROM file_index").fetchone()[0]
        cnt_tags = conn.execute("SELECT COUNT(*) FROM file_tags").fetchone()[0]
        conn.close()
        self.assertEqual(cnt_files, 3)
        self.assertEqual(cnt_tags, 2)

class TestAiTagDialogUI(unittest.TestCase):
    def test_dialog_components(self):
        dialog = AiTagDialog()
        self.assertIsNotNone(dialog.btn_start)
        self.assertIsNotNone(dialog.btn_pause)
        self.assertIsNotNone(dialog.btn_stop)
        self.assertIsNotNone(dialog.combo_provider)
        self.assertIsNotNone(dialog.combo_scan_mode)
        self.assertIsNotNone(dialog.combo_batch)
        self.assertEqual(dialog.combo_scan_mode.itemData(0), False) # Default is Quick Mode (rescan=False)
        self.assertEqual(dialog.combo_scan_mode.itemData(1), True)  # Full Re-scan (rescan=True)
        self.assertIsNotNone(dialog.slider_thresh)
        self.assertIsNotNone(dialog.progress_bar)

        self.assertIsNotNone(dialog.chk_unknown_chars)
        self.assertTrue(dialog.chk_unknown_chars.isEnabled())
        # Changing to Full Re-scan should disable chk_unknown_chars
        dialog.combo_scan_mode.setCurrentIndex(1)
        self.assertFalse(dialog.chk_unknown_chars.isEnabled())
        # Changing back to Quick Mode should re-enable it
        dialog.combo_scan_mode.setCurrentIndex(0)
        self.assertTrue(dialog.chk_unknown_chars.isEnabled())

        # Check default DirectML selection
        self.assertTrue(dialog.combo_provider.count() >= 2)
        self.assertTrue(dialog.combo_provider.itemData(0)) # First item should be GPU

        # Check Calibrated Confidence Preset UI & FP16 lock
        self.assertIsNotNone(dialog.combo_thresh_mode)
        self.assertEqual(dialog.combo_thresh_mode.currentData(), "recommended")
        self.assertFalse(dialog.slider_thresh.isEnabled(), "Slider should be locked in Auto Recommended mode")

        idx_custom = dialog.combo_thresh_mode.findData("custom")
        self.assertGreaterEqual(idx_custom, 0)
        dialog.combo_thresh_mode.setCurrentIndex(idx_custom)
        self.assertTrue(dialog.slider_thresh.isEnabled(), "Slider should unlock in Custom mode")

        idx_strict = dialog.combo_thresh_mode.findData("strict")
        self.assertGreaterEqual(idx_strict, 0)
        dialog.combo_thresh_mode.setCurrentIndex(idx_strict)
        self.assertFalse(dialog.slider_thresh.isEnabled(), "Slider should lock in Strict mode")

        # Selecting PixAI v0.9 should force FP32 and lock combo_prec
        idx_pixai = dialog.combo_model.findData("pixai-tagger-v0.9")
        self.assertGreaterEqual(idx_pixai, 0)
        dialog.combo_model.setCurrentIndex(idx_pixai)
        self.assertFalse(dialog.combo_prec.isEnabled())
        self.assertFalse(dialog.combo_prec.currentData())

        # Danbooru controls should exist and fallback defaults to checked
        self.assertIsNotNone(dialog.chk_danbooru_fallback)
        self.assertTrue(dialog.chk_danbooru_fallback.isChecked())
        self.assertIsNotNone(dialog.btn_danbooru_only)
        self.assertTrue(dialog.btn_danbooru_only.isEnabled())
        self.assertIsNotNone(dialog.btn_backup_clear)

        # 3-Tier Cascade mode should be available at index 2
        self.assertEqual(dialog.combo_scan_mode.itemData(2), "cascade_3tier")
        dialog.combo_scan_mode.setCurrentIndex(2)
        self.assertTrue(dialog.chk_unknown_chars.isEnabled())
        self.assertFalse(dialog.chk_danbooru_fallback.isEnabled())
        self.assertTrue(dialog.chk_fast_pixiv_batch.isEnabled())
        dialog.combo_scan_mode.setCurrentIndex(0)
        self.assertTrue(dialog.chk_unknown_chars.isEnabled())
        self.assertTrue(dialog.chk_danbooru_fallback.isEnabled())
        self.assertFalse(dialog.chk_fast_pixiv_batch.isEnabled())
        dialog.close()


class TestThresholdPresetsAndDanbooruResolver(unittest.TestCase):
    def test_01_calibrated_threshold_presets_and_heterogeneous(self):
        import json

        rec_wd = WD14Tagger.get_recommended_thresholds("wd-v3-eva02-large", "recommended")
        strict_wd = WD14Tagger.get_recommended_thresholds("wd-v3-eva02-large", "strict")
        rec_pixai = WD14Tagger.get_recommended_thresholds("pixai-tagger-v0.9", "recommended")
        rec_camie = WD14Tagger.get_recommended_thresholds("camie-tagger-v2", "recommended")
        self.assertEqual(rec_wd, (0.70, 0.35))
        self.assertEqual(strict_wd, (0.85, 0.45))
        self.assertEqual(rec_pixai, (0.85, 0.35))
        self.assertEqual(rec_camie, (0.78, 0.45))

        # Verify threshold_mode="recommended" blocks 0.37 lookalike hallucination on WD v3,
        # while threshold_mode=None preserves backward-compatible custom char_threshold.
        fd, csv_path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        try:
            with open(csv_path, "w", encoding="utf-8", newline="") as f:
                f.write("tag_id,name,category,count\n")
                f.write("0,general,9,1000\n")
                f.write("1,1girl,0,100000\n")
                f.write("2,kikuchi_makoto,4,5000\n")
                f.write("3,hatsune_miku,4,90000\n")

            tagger = WD14Tagger("wd-v3-eva02-large", tags_path=csv_path, use_gpu=False)
            tagger.load_tags()
            probs = np.array([0.95, 0.90, 0.37, 0.75], dtype=np.float32)

            res_custom = tagger._extract_tags_from_probs(probs, char_threshold=0.30, gen_threshold=0.35, threshold_mode=None)
            self.assertEqual([c[0] for c in res_custom["characters"]], ["hatsune_miku", "kikuchi_makoto"])

            res_rec = tagger._extract_tags_from_probs(probs, char_threshold=0.30, gen_threshold=0.30, threshold_mode="recommended")
            self.assertEqual([c[0] for c in res_rec["characters"]], ["hatsune_miku"])

            res_strict = tagger._extract_tags_from_probs(probs, char_threshold=0.30, gen_threshold=0.30, threshold_mode="strict")
            self.assertEqual(res_strict["characters"], [])
        finally:
            if os.path.exists(csv_path):
                os.remove(csv_path)

        # Verify heterogeneous ensemble propagates threshold_mode per sub-model
        fd_j, json_path = tempfile.mkstemp(suffix=".json")
        os.close(fd_j)
        try:
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump({
                    "model_info": {"img_size": 512},
                    "dataset_info": {
                        "total_tags": 3,
                        "tag_mapping": {
                            "idx_to_tag": {"0": "camie_char_a", "1": "camie_char_b", "2": "rating_general"},
                            "tag_to_category": {"camie_char_a": "character", "camie_char_b": "character", "rating_general": "rating"}
                        }
                    }
                }, f)
            sub_camie = WD14Tagger("camie-tagger-v2", tags_path=json_path, use_gpu=False)
            sub_camie.load_tags()

            class FakeSession:
                def run(self, out_names, feed):
                    # logits giving sigmoid ~= [0.80, 0.88, 0.95]
                    return [np.array([[1.386, 1.992, 2.944]], dtype=np.float32)]

            sub_camie.session = FakeSession()
            sub_camie.input_name = "input"
            sub_camie.output_name = "output"

            ens = WD14Tagger("all-best-ensemble", use_gpu=False)
            ens.sub_taggers = [sub_camie]
            res_rec_ens = ens.predict_tensor_batch({"camie-tagger-v2": np.zeros((1, 3, 512, 512), dtype=np.float32)}, char_threshold=0.30, gen_threshold=0.30, threshold_mode="recommended")
            self.assertEqual(sorted(c[0] for c in res_rec_ens[0]["characters"]), ["camie_char_a", "camie_char_b"])

            res_strict_ens = ens.predict_tensor_batch({"camie-tagger-v2": np.zeros((1, 3, 512, 512), dtype=np.float32)}, char_threshold=0.30, gen_threshold=0.30, threshold_mode="strict")
            # Strict for camie is 0.86 -> blocks 0.80, keeps 0.88
            self.assertEqual([c[0] for c in res_strict_ens[0]["characters"]], ["camie_char_b"])
        finally:
            if os.path.exists(json_path):
                os.remove(json_path)

    def test_02_filename_parsers_and_disambiguation(self):
        from pixkura.services.pixiv_meta import parse_pixiv_filename_info, extract_character_candidates_from_title, collapse_same_character_tags

        p1 = parse_pixiv_filename_info("119405238_p12 - Hinata Sakaguchi 坂口日向.png")
        self.assertEqual(p1, {
            "illust_id": "119405238",
            "page_index": 12,
            "is_ugoira": False,
            "title": "Hinata Sakaguchi 坂口日向",
        })

        p2 = parse_pixiv_filename_info("123456789_ugoira - Loop Anim.mp4")
        self.assertEqual(p2["illust_id"], "123456789")
        self.assertIsNone(p2["page_index"])
        self.assertTrue(p2["is_ugoira"])

        c1 = extract_character_candidates_from_title("Hinata Sakaguchi 坂口日向")
        self.assertIn(["hinata_sakaguchi", "sakaguchi_hinata"], c1["latin_groups"])
        self.assertIn("坂口日向", c1["cjk_names"])

        c2 = extract_character_candidates_from_title("Mini Yaemori 八重森みに, Koronemaru")
        self.assertIn(["mini_yaemori", "yaemori_mini"], c2["latin_groups"])
        self.assertIn("八重森みに", c2["cjk_names"])

        c3 = extract_character_candidates_from_title("三日月閑ちゃん")
        self.assertIn("三日月閑", c3["cjk_names"])

        c4 = extract_character_candidates_from_title("ヒナタ・サカグチ")
        self.assertIn("ヒナタ・サカグチ", c4["cjk_names"])

        # Anti-false-positive negative checks
        for noisy in [
            "なぜかやる気を出すフブキ",
            "Akari calls for the night!",
            "BLUE CURACAO",
            "良秀",
            "マチュとハロ",
            "「私で童貞捨てたクセに」よりも情けないやつ",
        ]:
            cn = extract_character_candidates_from_title(noisy)
            self.assertEqual(cn["latin_groups"], [], f"Should reject latin noise in {noisy!r}")
            self.assertEqual(cn["cjk_names"], [], f"Should reject CJK noise in {noisy!r}")

        self.assertEqual(
            collapse_same_character_tags(["outis_(project_moon)", "outis_(project_moon)_(costume)"]),
            "outis_(project_moon)"
        )
        self.assertIsNone(collapse_same_character_tags(["fubuki_(one-punch_man)", "fubuki_(kamen_no_maid_guy)"]))

    def test_03_danbooru_tag_resolver_worker_and_cache(self):
        import shutil
        from pixkura.workers import DanbooruTagResolverWorker

        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "resolver_test.db")
        DatabaseSetup(temp_db)

        img_dir = os.path.join(temp_dir, "artist1")
        os.makedirs(img_dir, exist_ok=True)
        # 1. Resolved by Stage 1 pixiv post page match
        f_p0 = os.path.join(img_dir, "114437346_p0 - タイトル.png")
        f_p1 = os.path.join(img_dir, "114437346_p1 - タイトル.png")
        # 2. Resolved by Stage 2 title + wiki/series
        f_hinata = os.path.join(img_dir, "119405238_p0 - Hinata Sakaguchi 坂口日向.png")
        # 3. Already has character tag -> must be skipped completely
        f_known = os.path.join(img_dir, "99999999_p0 - Known.png")
        for fp in (f_p0, f_p1, f_hinata, f_known):
            with open(fp, "wb") as f:
                f.write(b"fakeimg")

        conn = sqlite3.connect(temp_db)
        cur = conn.cursor()
        # Preserve general, rating, favorite, and custom tags on existing files
        cur.executemany(
            "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
            [
                (f_p1, "1girl", 0, 0.95),
                (f_p1, "favorite", 10, 1.0),
                (f_p1, "my_custom_tag", 11, 1.0),
                (f_hinata, "1girl", 0, 0.99),
                (f_hinata, "sensitive", 5, 0.85),
                (f_known, "hatsune_miku", 4, 0.99),
            ]
        )
        conn.commit()
        conn.close()

        class MockDanbooruClient:
            def __init__(self):
                self.calls = {"posts": 0, "slugs": 0, "cjk": 0, "series": 0}

            def fetch_posts_by_pixiv_ids(self, illust_ids, cancel_check=None):
                self.calls["posts"] += 1
                out = {iid: [] for iid in illust_ids}
                if "114437346" in out:
                    out["114437346"] = [
                        {"id": 1, "page": 0, "characters": ["dante_(limbus_company)"], "series": ["limbus_company"], "rating": "general"},
                        {"id": 2, "page": 1, "characters": ["outis_(project_moon)"], "series": ["limbus_company"], "rating": "sensitive"},
                    ]
                return out

            def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                self.calls["slugs"] += 1
                return {"sakaguchi_hinata"} & set(slugs)

            def resolve_cjk_character_names_batch(self, cjk_names, cancel_check=None):
                self.calls["cjk"] += 1
                return {n: ("sakaguchi_hinata" if n == "坂口日向" else None) for n in cjk_names}

            def resolve_series_for_characters(self, char_tags, local_ips_map=None, cancel_check=None):
                self.calls["series"] += 1
                return {c: (["tensei_shitara_slime_datta_ken"] if c == "sakaguchi_hinata" else []) for c in char_tags}

        try:
            mock_client = MockDanbooruClient()
            worker = DanbooruTagResolverWorker(root_path=img_dir, db_file=temp_db, client=mock_client)
            resolved_cnt, err_cnt, _ = worker.resolve()
            self.assertEqual(err_cnt, 0)
            self.assertEqual(resolved_cnt, 3)

            # Page-specific isolation verified (p0 got dante, p1 got outis)
            t_p0 = get_file_tags(temp_db, f_p0)
            self.assertEqual([c[0] for c in t_p0["characters"]], ["dante_(limbus_company)"])
            self.assertEqual([s[0] for s in t_p0["series"]], ["limbus_company"])

            t_p1 = get_file_tags(temp_db, f_p1)
            self.assertEqual([c[0] for c in t_p1["characters"]], ["outis_(project_moon)"])
            # Existing tags preserved!
            self.assertTrue(t_p1["is_favorite"])
            self.assertEqual([c[0] for c in t_p1["custom"]], ["my_custom_tag"])
            self.assertIn("1girl", [g[0] for g in t_p1["general"]])

            # Stage 2 resolved sakaguchi_hinata & preserved existing rating 'sensitive'
            t_hinata = get_file_tags(temp_db, f_hinata)
            self.assertEqual([c[0] for c in t_hinata["characters"]], ["sakaguchi_hinata"])
            self.assertEqual([s[0] for s in t_hinata["series"]], ["tensei_shitara_slime_datta_ken"])
            self.assertEqual(t_hinata["rating"], "sensitive")

            # Verify danbooru_tag_cache hit when adding a second unseen file with same negative/positive metadata
            f_hinata_p1 = os.path.join(img_dir, "119405238_p1 - Hinata Sakaguchi 坂口日向.png")
            with open(f_hinata_p1, "wb") as f:
                f.write(b"fakeimg")
            mock_client2 = MockDanbooruClient()
            worker2 = DanbooruTagResolverWorker(root_path=img_dir, db_file=temp_db, client=mock_client2)
            resolved_cnt2, err_cnt2, _ = worker2.resolve()
            self.assertEqual(err_cnt2, 0)
            self.assertEqual(resolved_cnt2, 1)
            self.assertEqual(mock_client2.calls, {"posts": 0, "slugs": 0, "cjk": 0, "series": 0})
            self.assertEqual([c[0] for c in get_file_tags(temp_db, f_hinata_p1)["characters"]], ["sakaguchi_hinata"])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_04_backup_clear_and_master_cascade_3tier(self):
        import shutil
        from pixkura.data.database import backup_database, clear_all_ai_tags
        from pixkura.services.pixiv_meta import normalize_pixiv_tag_to_general
        from pixkura.workers import MasterCascadeTagWorker

        # 1. Verify normalize_pixiv_tag_to_general
        self.assertEqual(normalize_pixiv_tag_to_general("タンクトップ", "tank top"), "tank_top")
        self.assertEqual(normalize_pixiv_tag_to_general("全裸", "completely naked"), "completely_naked")
        self.assertEqual(normalize_pixiv_tag_to_general("1girl", ""), "1girl")
        self.assertIsNone(normalize_pixiv_tag_to_general("R-18", ""))
        self.assertIsNone(normalize_pixiv_tag_to_general("10000users入り", ""))
        self.assertIsNone(normalize_pixiv_tag_to_general("AIイラスト", ""))

        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "cascade_test.db")
        bkp_dir = os.path.join(temp_dir, "backups")
        img_dir = os.path.join(temp_dir, "artist_cascade")
        os.makedirs(img_dir, exist_ok=True)
        DatabaseSetup(temp_db)

        f_dan = os.path.join(img_dir, "114437346_p0 - Danbooru Hit.png")
        f_pxv = os.path.join(img_dir, "119405238_p0 - Hinata Sakaguchi 坂口日向.png")
        f_ai = os.path.join(img_dir, "88888888_p0 - Deleted Everywhere.jpg")
        for fp in (f_dan, f_pxv):
            Image.new("RGB", (64, 64), (200, 100, 100)).save(fp)
        if os.path.exists(ICON_JPG):
            shutil.copy2(ICON_JPG, f_ai)
        else:
            Image.new("RGB", (128, 128), (50, 150, 200)).save(f_ai)

        conn = sqlite3.connect(temp_db)
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
            [
                (f_dan, "old_noisy_tag", 0, 0.50),
                (f_dan, "favorite", 10, 1.0),
                (f_pxv, "my_manual_note", 11, 1.0),
                (f_ai, "old_char", 4, 0.40),
            ]
        )
        conn.commit()
        conn.close()

        event_log = []

        class MockCascadeDanbooru:
            def __init__(self):
                self.calls = {"posts": 0, "cjk_char": 0, "cjk_series": 0, "slugs": 0}

            def fetch_posts_by_pixiv_ids(self, illust_ids, cancel_check=None, include_general=False):
                self.calls["posts"] += 1
                event_log.append(("danbooru", list(illust_ids)))
                out = {iid: [] for iid in illust_ids}
                if "114437346" in out:
                    out["114437346"] = [{
                        "id": 100,
                        "page": 0,
                        "characters": ["outis_(project_moon)"],
                        "series": ["limbus_company"],
                        "general": ["1girl", "solo", "short_hair"],
                        "rating": "sensitive",
                    }]
                return out

            def resolve_cjk_character_names_batch(self, cjk_names, cancel_check=None):
                self.calls["cjk_char"] += 1
                return {n: ("sakaguchi_hinata" if n == "坂口日向" else None) for n in cjk_names}

            def resolve_cjk_copyright_names_batch(self, cjk_names, cancel_check=None):
                self.calls["cjk_series"] += 1
                return {n: ("tensei_shitara_slime_datta_ken" if n == "転生したらスライムだった件" else None) for n in cjk_names}

            def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                self.calls["slugs"] += 1
                return {"sakaguchi_hinata"} & set(slugs)

        pixiv_calls = []
        def mock_pixiv_fetcher(iid, session=None):
            pixiv_calls.append(iid)
            event_log.append(("pixiv", iid))
            if iid == "119405238":
                return {
                    "status": "ok",
                    "illust_id": iid,
                    "title": "Hinata Sakaguchi",
                    "x_restrict": 1,
                    "ai_type": 2,
                    "tags": [
                        {"tag": "R-18", "en": ""},
                        {"tag": "転生したらスライムだった件", "en": "That Time I Got Reincarnated as a Slime"},
                        {"tag": "坂口日向", "en": "Hinata Sakaguchi"},
                        {"tag": "全裸", "en": "completely naked"},
                        {"tag": "おっぱい", "en": "breasts"},
                    ]
                }
            return {"status": "not_found", "illust_id": iid, "tags": []}

        try:
            # 2. Test backup_database & clear_all_ai_tags preserving cat 10 & 11
            bkp_path = backup_database(temp_db, bkp_dir)
            self.assertTrue(os.path.exists(bkp_path))
            conn_b = sqlite3.connect(bkp_path)
            self.assertEqual(conn_b.execute("SELECT COUNT(*) FROM file_tags").fetchone()[0], 4)
            conn_b.close()

            deleted = clear_all_ai_tags(temp_db, preserve_user_tags=True)
            self.assertEqual(deleted, 2)
            self.assertTrue(get_file_tags(temp_db, f_dan)["is_favorite"])
            self.assertEqual([c[0] for c in get_file_tags(temp_db, f_pxv)["custom"]], ["my_manual_note"])
            self.assertEqual(get_file_tags(temp_db, f_ai)["characters"], [])

            # 3. Run Wave-Interleaved 3-Tier Master Cascade with wave_size=2 across 3 IDs
            # Expected order: Wave 1 Danbooru -> Wave 1 Pixiv -> Wave 2 Danbooru -> Wave 2 Pixiv -> Inline AI
            mock_dan = MockCascadeDanbooru()
            worker = MasterCascadeTagWorker(
                root_path=img_dir,
                db_file=temp_db,
                use_gpu=True,
                model_key="wd-v1-4-convnext-v2",
                threshold_mode="recommended",
                danbooru_client=mock_dan,
                gelbooru_client=False,
                pixiv_fetcher=mock_pixiv_fetcher,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=True,
                wave_size=2,
            )
            worker.run_cascade()

            # Verify both Danbooru waves ran and Pixiv only fetched misses (never 114437346)
            self.assertEqual(mock_dan.calls["posts"], 2)
            self.assertNotIn("114437346", pixiv_calls)

            # Tier 1 verified: full Danbooru tags + preserved favorite, NEVER sent to Pixiv!
            t_dan = get_file_tags(temp_db, f_dan)
            self.assertEqual([c[0] for c in t_dan["characters"]], ["outis_(project_moon)"])
            self.assertEqual([s[0] for s in t_dan["series"]], ["limbus_company"])
            self.assertIn("short_hair", [g[0] for g in t_dan["general"]])
            self.assertEqual(t_dan["rating"], "sensitive")
            self.assertTrue(t_dan["is_favorite"])
            self.assertNotIn("114437346", pixiv_calls)

            # Tier 2 verified: Pixiv + Danbooru Wiki normalized + preserved custom tag!
            t_pxv = get_file_tags(temp_db, f_pxv)
            self.assertEqual([c[0] for c in t_pxv["characters"]], ["sakaguchi_hinata"])
            self.assertEqual([s[0] for s in t_pxv["series"]], ["tensei_shitara_slime_datta_ken"])
            self.assertIn("breasts", [g[0] for g in t_pxv["general"]])
            self.assertIn("completely_naked", [g[0] for g in t_pxv["general"]])
            self.assertEqual(t_pxv["rating"], "explicit")
            self.assertEqual([c[0] for c in t_pxv["custom"]], ["my_manual_note"])

            # Tier 3 verified: deleted everywhere -> tagged by AI!
            t_ai = get_file_tags(temp_db, f_ai)
            self.assertGreater(len(t_ai["all"]), 0, "Tier 3 AI should have tagged the remaining image")

            # 4. Re-running cascade skips all tagged files with 0 API calls
            pixiv_calls.clear()
            mock_dan2 = MockCascadeDanbooru()
            worker2 = MasterCascadeTagWorker(
                root_path=img_dir,
                db_file=temp_db,
                use_gpu=False,
                danbooru_client=mock_dan2,
                gelbooru_client=False,
                pixiv_fetcher=mock_pixiv_fetcher,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=True,
            )
            t2_tagged, t2_err, _ = worker2.run_cascade()
            self.assertEqual(t2_tagged, 0)
            self.assertEqual(t2_err, 0)
            self.assertEqual(mock_dan2.calls, {"posts": 0, "cjk_char": 0, "cjk_series": 0, "slugs": 0})
            self.assertEqual(pixiv_calls, [])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_05_parallel_3lane_pixiv_artist_batch_and_fast_mode(self):
        import shutil
        from pixkura.workers import MasterCascadeTagWorker

        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "fast_batch_test.db")
        artist_dir = os.path.join(temp_dir, "73057992")
        os.makedirs(artist_dir, exist_ok=True)
        DatabaseSetup(temp_db)

        f_sfw = os.path.join(artist_dir, "109990299_p0 - 矢澤にこ, Niko Yazawa.png")
        f_r18 = os.path.join(artist_dir, "119405238_p0 - Hinata Sakaguchi 坂口日向.jpg")
        Image.new("RGB", (64, 64), (100, 120, 200)).save(f_sfw)
        if os.path.exists(ICON_JPG):
            shutil.copy2(ICON_JPG, f_r18)
        else:
            Image.new("RGB", (128, 128), (180, 100, 150)).save(f_r18)

        class MockDanFast:
            def fetch_posts_by_pixiv_ids(self, illust_ids, cancel_check=None, include_general=False):
                return {iid: [] for iid in illust_ids}

            def resolve_cjk_character_names_batch(self, cjk_names, cancel_check=None):
                mapping = {"矢澤にこ": "yazawa_nico", "坂口日向": "sakaguchi_hinata"}
                return {n: mapping.get(n) for n in cjk_names}

            def resolve_cjk_copyright_names_batch(self, cjk_names, cancel_check=None):
                mapping = {"ラブライブ!": "love_live!"}
                return {n: mapping.get(n) for n in cjk_names}

            def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                return {"sakaguchi_hinata"} & set(slugs)

            def resolve_series_for_characters(self, char_tags, local_ips_map=None, cancel_check=None):
                return {c: (["tensei_shitara_slime_datta_ken"] if c == "sakaguchi_hinata" else []) for c in char_tags}

        batch_calls = []
        single_calls = []

        def mock_batch_fetcher(artist_id, illust_ids, session=None):
            batch_calls.append((artist_id, list(illust_ids)))
            return {
                "status": "ok",
                "works": {
                    "109990299": {
                        "status": "ok",
                        "illust_id": "109990299",
                        "title": "矢澤にこ",
                        "x_restrict": 0,
                        "ai_type": 2,
                        "tags": [{"tag": "ラブライブ!", "en": ""}, {"tag": "矢澤にこ", "en": ""}],
                    }
                }
            }

        def mock_single_fetcher(iid, session=None):
            single_calls.append(iid)
            return {"status": "not_found", "illust_id": iid, "tags": []}

        try:
            worker = MasterCascadeTagWorker(
                root_path=artist_dir,
                db_file=temp_db,
                use_gpu=True,
                model_key="wd-v1-4-convnext-v2",
                threshold_mode="recommended",
                danbooru_client=MockDanFast(),
                gelbooru_client=False,
                pixiv_fetcher=mock_single_fetcher,
                pixiv_batch_fetcher=mock_batch_fetcher,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=True,
                pixiv_batch_only=True,
            )
            worker.run_cascade()

            # Artist batch called once for 73057992; per-ID Pixiv NEVER called in Fast Batch-Only mode!
            self.assertEqual(len(batch_calls), 1)
            self.assertEqual(batch_calls[0][0], "73057992")
            self.assertEqual(single_calls, [])

            # SFW work resolved by Pixiv Artist Batch + Danbooru Wiki (+ offline PixAI ips enrichment)
            t_sfw = get_file_tags(temp_db, f_sfw)
            self.assertEqual([c[0] for c in t_sfw["characters"]], ["yazawa_nico"])
            self.assertIn("love_live!", [s[0] for s in t_sfw["series"]])

            # R-18 work omitted by anonymous profile batch -> AI general tags + Filename/Wiki char & series!
            t_r18 = get_file_tags(temp_db, f_r18)
            self.assertEqual([c[0] for c in t_r18["characters"]], ["sakaguchi_hinata"])
            self.assertEqual([s[0] for s in t_r18["series"]], ["tensei_shitara_slime_datta_ken"])
            self.assertGreater(len(t_r18["all"]), 2, "Should include AI general/rating tags alongside Filename/Wiki char")
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_06_local_danbooru_vocab_offline_resolution(self):
        import shutil
        from pixkura.workers import load_local_danbooru_vocab, classify_pixiv_tag_offline, MasterCascadeTagWorker

        vocab = load_local_danbooru_vocab()
        self.assertGreater(len(vocab["characters"]), 1000)
        self.assertGreater(len(vocab["general"]), 3000)

        self.assertEqual(classify_pixiv_tag_offline("初音ミク", "Hatsune Miku", vocab), (4, "hatsune_miku"))
        self.assertEqual(classify_pixiv_tag_offline("おっぱい", "breasts", vocab), (0, "breasts"))
        if "blue_archive" in vocab["series"]:
            self.assertEqual(classify_pixiv_tag_offline("ブルーアーカイブ", "Blue Archive", vocab), (3, "blue_archive"))

        # Verify _normalize_pixiv_batch resolves known tags with ZERO Danbooru Wiki/Tag API calls!
        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "offline_vocab_test.db")
        DatabaseSetup(temp_db)

        class ZeroCallDanbooru:
            def __init__(self):
                self.any_called = False
            def resolve_cjk_character_names_batch(self, *a, **kw):
                self.any_called = True
                return {}
            def resolve_cjk_copyright_names_batch(self, *a, **kw):
                self.any_called = True
                return {}
            def resolve_character_slugs_batch(self, *a, **kw):
                self.any_called = True
                return set()

        try:
            conn = sqlite3.connect(temp_db)
            cur = conn.cursor()
            worker = MasterCascadeTagWorker(db_file=temp_db, use_gpu=False)
            zero_dan = ZeroCallDanbooru()
            payloads = {
                "555555": {
                    "status": "ok",
                    "illust_id": "555555",
                    "x_restrict": 0,
                    "tags": [
                        {"tag": "初音ミク", "en": "Hatsune Miku"},
                        {"tag": "おっぱい", "en": "breasts"},
                    ]
                }
            }
            norm = worker._normalize_pixiv_batch(conn, cur, zero_dan, vocab["ips"], payloads, 1000.0, local_vocab=vocab)
            conn.close()
            self.assertFalse(zero_dan.any_called, "Offline 63k Danbooru vocab should resolve known tags with 0 API calls")
            self.assertIn("hatsune_miku", norm["555555"]["characters"])
            self.assertIn("breasts", norm["555555"]["general"])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_07_smart_filename_7_upgrades(self):
        import shutil
        from pixkura.services.danbooru_client import DanbooruClient
        from pixkura.services.pixiv_meta import parse_pixiv_filename_info, extract_character_candidates_from_title, collapse_same_character_tags
        from pixkura.workers import (
            load_local_danbooru_vocab, resolve_single_and_series_latin_offline,
            MasterCascadeTagWorker,
        )

        # 1. Ugoira resolution suffix parsing
        u_info = parse_pixiv_filename_info("100129098_ugoira1920x1080 - 宝多六花.gif")
        self.assertEqual(u_info["illust_id"], "100129098")
        self.assertIsNone(u_info["page_index"])
        self.assertTrue(u_info["is_ugoira"])
        self.assertEqual(u_info["title"], "宝多六花")
        self.assertIn("宝多六花", extract_character_candidates_from_title(u_info["title"])["cjk_names"])

        # 2. Spaced Japanese full names (ASCII space & fullwidth ideographic space)
        for spaced, expected in [
            ("白鳥 歌野", "白鳥歌野"),
            ("武部 沙織", "武部沙織"),
            ("耳郎 響香", "耳郎響香"),
            ("佐脇　凛", "佐脇凛"),
        ]:
            c_sp = extract_character_candidates_from_title(spaced)
            self.assertIn(expected, c_sp["cjk_names"], f"Expected {expected} from {spaced!r}")

        # 3. Series hints + short CJK extraction + noise bracket stripping
        c_yoi = extract_character_candidates_from_title("[リクエスト]原神 - 宵宮 (naked ver) 🔞")
        self.assertIn("genshin_impact", c_yoi["series_hints"])
        self.assertIn("宵宮", c_yoi["short_cjk_hints"])

        c_hot = extract_character_candidates_from_title("原神 蛍")
        self.assertIn("genshin_impact", c_hot["series_hints"])
        self.assertIn("蛍", c_hot["short_cjk_hints"])

        # 4. Unambiguous single-word Latin character offline resolution (0ms)
        vocab = load_local_danbooru_vocab()
        c_widow = extract_character_candidates_from_title("[skeb依頼] 20240501_#37 Widowmaker (Commission) 🔞")
        self.assertIn("widowmaker", c_widow["single_latin_words"])
        if "widowmaker_(overwatch)" in vocab["characters"]:
            self.assertEqual(
                resolve_single_and_series_latin_offline(c_widow["single_latin_words"], c_widow["series_hints"], vocab),
                ["widowmaker_(overwatch)"]
            )
        if "pandemonica_(helltaker)" in vocab["characters"]:
            c_pan = extract_character_candidates_from_title("Pandemonica")
            self.assertEqual(
                resolve_single_and_series_latin_offline(c_pan["single_latin_words"], [], vocab),
                ["pandemonica_(helltaker)"]
            )
        # Ambiguous single names, OC titles, and words inside multi-word phrases MUST NOT mis-resolve
        for ambig in ("Hotaru", "Sakura", "Akari", "Fubuki", "Generic", "OC  Grace"):
            c_amb = extract_character_candidates_from_title(ambig)
            self.assertEqual(
                resolve_single_and_series_latin_offline(c_amb["single_latin_words"], [], vocab),
                [],
                f"Ambiguous/OC single name {ambig!r} must not match without series hint"
            )
        c_mikasa = extract_character_candidates_from_title("b9fe70230d1331d24f937443460e1c2b_p1 - Mikasa Ackerman Attack on Titan")
        self.assertEqual(
            resolve_single_and_series_latin_offline(c_mikasa["single_latin_words"], c_mikasa["series_hints"], vocab),
            [],
            "Words inside multi-word phrase 'Mikasa Ackerman' must not mis-match 'mikasa_(azur_lane)'"
        )
        c_gundam_ff = extract_character_candidates_from_title("キャプテンガンダムFF（女体化版）")
        self.assertNotIn("final_fantasy", c_gundam_ff["series_hints"])

        # 5. Series-scoped Latin disambiguation offline (title series hint & AI-provided series)
        if "generic_(helltaker)" in vocab["characters"]:
            c_gen = extract_character_candidates_from_title("Helltaker - Generic")
            self.assertIn("helltaker", c_gen["series_hints"])
            self.assertEqual(
                resolve_single_and_series_latin_offline(c_gen["single_latin_words"], c_gen["series_hints"], vocab),
                ["generic_(helltaker)"]
            )
        if "fubuki_(blue_archive)" in vocab["characters"]:
            self.assertEqual(
                resolve_single_and_series_latin_offline(["fubuki"], ["blue_archive"], vocab),
                ["fubuki_(blue_archive)"]
            )
        if "yuffie_kisaragi" in vocab["characters"]:
            c_yuf = extract_character_candidates_from_title("【FF】Yuffie defeat 2")
            self.assertIn("final_fantasy", c_yuf["series_hints"])
            self.assertEqual(
                resolve_single_and_series_latin_offline(c_yuf["single_latin_words"], c_yuf["series_hints"], vocab),
                ["yuffie_kisaragi"]
            )

        # 6. Full name hidden inside long Japanese sentence
        c_sent = extract_character_candidates_from_title("【アニメあり】学校帰りの野ションをクラスの男子に見られる橘ありす")
        self.assertIn("橘ありす", c_sent["cjk_names"])

        # 7. Unique Katakana >= 4 (blocklist & short 3-char rejected)
        self.assertIn("エウルア", extract_character_candidates_from_title("エウルア")["katakana_names"])
        self.assertIn("アーニャ", extract_character_candidates_from_title("アーニャ")["katakana_names"])
        self.assertEqual(extract_character_candidates_from_title("スイートデビル")["katakana_names"], [])
        self.assertEqual(extract_character_candidates_from_title("フブキ")["katakana_names"], [])

        # Costume-variant collapse within same franchise suffix
        self.assertEqual(
            collapse_same_character_tags(["skyla_(pokemon)", "skyla_(holiday_2020)_(pokemon)"]),
            "skyla_(pokemon)"
        )
        self.assertEqual(
            collapse_same_character_tags(["outis_(project_moon)", "outis_(seven_association)_(project_moon)"]),
            "outis_(project_moon)"
        )

        # 8. DanbooruClient.resolve_cjk_character_names_batch series disambiguation (mocked HTTP)
        class FakeResp:
            status_code = 200
            def json(self):
                return [
                    {"title": "fubuki_(blue_archive)", "other_names": ["フブキ", "合歓垣フブキ"]},
                    {"title": "fubuki_(kancolle)", "other_names": ["フブキ", "吹雪"]},
                ]
            def close(self):
                pass

        client = DanbooruClient()
        client._request_with_retry = lambda *a, **kw: FakeResp()
        try:
            # Without series hint -> ambiguous -> None
            self.assertIsNone(client.resolve_cjk_character_names_batch(["フブキ"])["フブキ"])
            # With series hint 'blue_archive' -> disambiguated!
            self.assertEqual(
                client.resolve_cjk_character_names_batch(
                    ["フブキ"],
                    series_hints_by_name={"フブキ": ["blue_archive"]},
                    local_ips_map=vocab["ips"],
                )["フブキ"],
                "fubuki_(blue_archive)"
            )
        finally:
            client.close()

        # 9. End-to-end MasterCascadeTagWorker._enrich_unknown_chars_from_title
        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "smart_enrich_test.db")
        DatabaseSetup(temp_db)
        try:
            conn = sqlite3.connect(temp_db)
            cur = conn.cursor()
            worker = MasterCascadeTagWorker(db_file=temp_db, use_gpu=False)

            # 9a. Offline 0ms Widowmaker with danbooru_client=None!
            if "widowmaker_(overwatch)" in vocab["characters"]:
                res_w = {"characters": [], "series": [], "general": [("1girl", 0.99)], "rating": "general", "all_tags": [("1girl", 0, 0.99)]}
                worker._enrich_unknown_chars_from_title(
                    conn, cur, None, vocab["ips"],
                    "100129098_p0 - Widowmaker (Commission).png", res_w, 1000.0
                )
                self.assertEqual([c[0] for c in res_w["characters"]], ["widowmaker_(overwatch)"])

            # 9b. AI-provided series disambiguates short CJK 'フブキ' -> 'fubuki_(blue_archive)'!
            res_fb = {
                "characters": [],
                "series": [("blue_archive", 0.92)],
                "general": [("1girl", 0.99)],
                "rating": "general",
                "all_tags": [("blue_archive", 3, 0.92), ("1girl", 0, 0.99)],
            }
            mock_c = DanbooruClient()
            mock_c._request_with_retry = lambda *a, **kw: FakeResp()
            try:
                worker._enrich_unknown_chars_from_title(
                    conn, cur, mock_c, vocab["ips"],
                    "100129099_p0 - フブキ.png", res_fb, 1000.0
                )
            finally:
                mock_c.close()
            self.assertEqual([c[0] for c in res_fb["characters"]], ["fubuki_(blue_archive)"])
            conn.close()
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_08_series_from_filename_and_oc_original(self):
        import shutil
        from pixkura.services.pixiv_meta import extract_character_candidates_from_title, extract_series_hints_from_title
        from pixkura.workers import (
            load_local_danbooru_vocab, resolve_single_and_series_latin_offline,
            MasterCascadeTagWorker, DanbooruTagResolverWorker,
        )

        vocab = load_local_danbooru_vocab()
        sp_map = vocab.get("series_phrase_to_tag") or {}
        self.assertGreater(len(sp_map), 500, "Local offline multi-word series map should be populated")

        # 1. Offline 0ms series matching + chain-unlocking ambiguous single-word character names
        if "cyberpunk_edgerunners" in vocab["series"]:
            c_reb = extract_character_candidates_from_title("Rebecca (Cyberpunk Edgerunners)", series_phrase_map=sp_map)
            self.assertIn("cyberpunk_edgerunners", c_reb["series_hints"])
            if "rebecca_(cyberpunk)" in vocab["characters"]:
                self.assertEqual(
                    resolve_single_and_series_latin_offline(c_reb["single_latin_words"], c_reb["series_hints"], vocab),
                    ["rebecca_(cyberpunk)"]
                )
            c_lucy = extract_character_candidates_from_title("Lucy _ Cyberpunk_ Edgerunners", series_phrase_map=sp_map)
            self.assertIn("cyberpunk_edgerunners", c_lucy["series_hints"])
            if "lucy_(cyberpunk)" in vocab["characters"]:
                self.assertEqual(
                    resolve_single_and_series_latin_offline(c_lucy["single_latin_words"], c_lucy["series_hints"], vocab),
                    ["lucy_(cyberpunk)"]
                )

        if "lycoris_recoil" in vocab["series"]:
            self.assertIn("lycoris_recoil", extract_series_hints_from_title("《Lycoris Recoil》風景", series_phrase_map=sp_map))
        if "little_witch_academia" in vocab["series"]:
            self.assertIn("little_witch_academia", extract_series_hints_from_title("アッコ _ Little witch Academia", series_phrase_map=sp_map))

        # 2. Generic English phrases MUST NOT false-match as anime series
        self.assertEqual(extract_series_hints_from_title("Together With You", series_phrase_map=sp_map), [])
        self.assertEqual(extract_series_hints_from_title("Do It Yourself Sketch", series_phrase_map=sp_map), [])

        # 3. End-to-end MasterCascadeTagWorker._enrich_unknown_chars_from_title (0 API calls!)
        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "series_enrich_test.db")
        DatabaseSetup(temp_db)
        try:
            conn = sqlite3.connect(temp_db)
            cur = conn.cursor()
            worker = MasterCascadeTagWorker(db_file=temp_db, use_gpu=False)

            # 3a. Series-only rescue when 0 characters found
            if "lycoris_recoil" in vocab["series"]:
                res_so = {"characters": [], "series": [], "general": [("1girl", 0.99)], "rating": "general", "all_tags": [("1girl", 0, 0.99)]}
                worker._enrich_unknown_chars_from_title(conn, cur, None, vocab["ips"], "100001_p0 - Lycoris Recoil 風景.png", res_so, 1000.0)
                self.assertEqual([s[0] for s in res_so["series"]], ["lycoris_recoil"])

            # 3b. Series rescue even when AI ALREADY found a character but missed series
            if "lycoris_recoil" in vocab["series"]:
                res_cs = {
                    "characters": [("nishikigi_chisato", 0.95)],
                    "series": [],
                    "general": [("1girl", 0.99)],
                    "rating": "general",
                    "all_tags": [("nishikigi_chisato", 4, 0.95), ("1girl", 0, 0.99)],
                }
                worker._enrich_unknown_chars_from_title(conn, cur, None, vocab["ips"], "100002_p0 - Lycoris Recoil.png", res_cs, 1000.0)
                self.assertEqual([s[0] for s in res_cs["series"]], ["lycoris_recoil"])

            # 3c. Explicit OC / Original -> 'original' series tag
            res_oc = {"characters": [], "series": [], "general": [("1girl", 0.99)], "rating": "general", "all_tags": [("1girl", 0, 0.99)]}
            worker._enrich_unknown_chars_from_title(conn, cur, None, vocab["ips"], "100003_p0 - オリジナル 女の子.png", res_oc, 1000.0)
            self.assertEqual([s[0] for s in res_oc["series"]], ["original"])
            self.assertEqual(res_oc["characters"], [])

            # 4. DanbooruTagResolverWorker Stage 2 rescues series-only OC & Cyberpunk Edgerunners Rebecca offline
            img_dir = os.path.join(temp_dir, "artist_s")
            os.makedirs(img_dir, exist_ok=True)
            f_reb = os.path.join(img_dir, "200001_p0 - Rebecca (Cyberpunk Edgerunners).png")
            f_oc = os.path.join(img_dir, "200002_p0 - オリジナル 立ち絵.png")
            for fp in (f_reb, f_oc):
                with open(fp, "wb") as f:
                    f.write(b"fake")

            class EmptyDanbooruClient:
                def fetch_posts_by_pixiv_ids(self, ids, cancel_check=None):
                    return {iid: [] for iid in ids}
                def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                    return set()
                def resolve_cjk_character_names_batch(self, names, cancel_check=None, **kw):
                    return {n: None for n in names}
                def resolve_series_for_characters(self, chars, local_ips_map=None, cancel_check=None):
                    return {c: [] for c in chars}

            conn.close()
            resolver = DanbooruTagResolverWorker(root_path=img_dir, db_file=temp_db, client=EmptyDanbooruClient())
            resolver.resolve()

            t_oc = get_file_tags(temp_db, f_oc)
            self.assertEqual([s[0] for s in t_oc["series"]], ["original"])
            if "rebecca_(cyberpunk)" in vocab["characters"] and "cyberpunk_edgerunners" in vocab["series"]:
                t_reb = get_file_tags(temp_db, f_reb)
                self.assertEqual([c[0] for c in t_reb["characters"]], ["rebecca_(cyberpunk)"])
                self.assertIn("cyberpunk_edgerunners", [s[0] for s in t_reb["series"]])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_09_multilingual_korean_chinese_accent_folding(self):
        from pixkura.services.pixiv_meta import extract_character_candidates_from_title, extract_series_hints_from_title
        from pixkura.workers import load_local_danbooru_vocab, resolve_multiword_latin_group_offline

        # 1. Korean series & character extraction (1-syllable surnames, spaced full name, joined + underscored, particle strip)
        c_kr_full = extract_character_candidates_from_title("나나쿠사 나즈나")
        self.assertIn("나나쿠사나즈나", c_kr_full["cjk_names"])
        self.assertIn("나나쿠사_나즈나", c_kr_full["cjk_names"])

        c_kr_1syl = extract_character_candidates_from_title("한 주리")
        self.assertIn("한주리", c_kr_1syl["cjk_names"])
        c_kr_ju = extract_character_candidates_from_title("주 래피드")
        self.assertIn("주래피드", c_kr_ju["cjk_names"])
        # Non-surname 1-syllable word + stopword must NOT false-match
        c_kr_nonsur = extract_character_candidates_from_title("그 만화")
        self.assertEqual(c_kr_nonsur["cjk_names"], [])

        c_kr_cp = extract_character_candidates_from_title("사펑_엣지러너 레베카")
        self.assertIn("cyberpunk_edgerunners", c_kr_cp["series_hints"])
        self.assertIn("레베카", c_kr_cp["short_cjk_hints"])
        self.assertIn("레베카", c_kr_cp["katakana_names"])

        c_kr_ba = extract_character_candidates_from_title("블루아카 호시노의 꿈속 짧 만화")
        self.assertIn("blue_archive", c_kr_ba["series_hints"])
        self.assertIn("호시노", c_kr_ba["short_cjk_hints"])
        self.assertNotIn("만화", c_kr_ba["short_cjk_hints"])

        c_kr_juri = extract_character_candidates_from_title("【R18ver】ハン・ジュリ-Han Juri-한주리")
        self.assertIn("한주리", c_kr_juri["katakana_names"])
        self.assertIn(["han_juri", "juri_han"], c_kr_juri["latin_groups"])

        c_kr_noise = extract_character_candidates_from_title("낙서 무제 자캐")
        self.assertEqual(c_kr_noise["cjk_names"], [])
        self.assertEqual(c_kr_noise["katakana_names"], [])
        self.assertTrue(c_kr_noise["is_original"])

        # 2. Chinese (Simplified & Traditional) series aliases, middle dot · (U+00B7), & OC detection
        self.assertIn("honkai_impact_3rd", extract_series_hints_from_title("崩坏三女武神：帕朵菲莉丝"))
        self.assertIn("blue_archive", extract_series_hints_from_title("蔚蓝档案 爱丽丝"))
        self.assertIn("honkai:_star_rail", extract_series_hints_from_title("崩坏星穹铁道 银狼"))
        self.assertIn("chainsaw_man", extract_series_hints_from_title("電鋸人 三鷹アサ"))
        self.assertIn("米卡莎·阿克曼", extract_character_candidates_from_title("米卡莎·阿克曼")["cjk_names"])
        self.assertTrue(extract_character_candidates_from_title("原创少女")["is_original"])

        # 3. Extended Latin accent folding without breaking Japanese dakuten or ×
        c_vl = extract_character_candidates_from_title("Vladilena Milizé")
        self.assertIn(["vladilena_milize", "milize_vladilena"], c_vl["latin_groups"])
        c_pk = extract_character_candidates_from_title("Pokémon Scarlet")
        self.assertIn("pokemon", c_pk["series_hints"])
        c_jp = extract_character_candidates_from_title("火宮木乃香×競泳水着")
        self.assertIn("火宮木乃香", c_jp["cjk_names"])

        # 4. Offline 0ms multi-word character base resolution with _(series) suffix (e.g. Hu Tao -> hu_tao_(genshin_impact))
        vocab = load_local_danbooru_vocab()
        if "hu_tao_(genshin_impact)" in vocab["characters"]:
            self.assertEqual(
                resolve_multiword_latin_group_offline(["hu_tao", "tao_hu"], [], vocab),
                "hu_tao_(genshin_impact)"
            )
        if "silver_wolf_(honkai:_star_rail)" in vocab["characters"]:
            self.assertEqual(
                resolve_multiword_latin_group_offline(["silver_wolf", "wolf_silver"], [], vocab),
                "silver_wolf_(honkai:_star_rail)"
            )

    def test_10_pixiv_2stage_batch_first_then_r18_per_id(self):
        import shutil
        from pixkura.workers import MasterCascadeTagWorker

        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "two_stage_pixiv.db")
        DatabaseSetup(temp_db)
        a1 = os.path.join(temp_dir, "10001")
        a2 = os.path.join(temp_dir, "10002")
        os.makedirs(a1, exist_ok=True)
        os.makedirs(a2, exist_ok=True)

        f1_sfw = os.path.join(a1, "11111111_p0 - sfw1.png")
        f1_r18 = os.path.join(a1, "11111112_p0 - r18_1.png")
        f2_sfw = os.path.join(a2, "22222221_p0 - sfw2.png")
        f2_r18 = os.path.join(a2, "22222222_p0 - r18_2.png")
        for fp in (f1_sfw, f1_r18, f2_sfw, f2_r18):
            Image.new("RGB", (32, 32), (100, 100, 100)).save(fp)

        # Pre-populate Danbooru cache as empty so both artist groups enter pre_cached_pixiv_groups at t=0
        conn = sqlite3.connect(temp_db)
        cur = conn.cursor()
        from pixkura.workers import DanbooruTagResolverWorker
        DanbooruTagResolverWorker._ensure_cache_table(cur)
        DanbooruTagResolverWorker._save_cache_entries(conn, cur, {
            "danbooru_full:11111111": [],
            "danbooru_full:11111112": [],
            "danbooru_full:22222221": [],
            "danbooru_full:22222222": [],
        })
        conn.close()

        call_order = []

        class MockDanEmpty:
            def fetch_posts_by_pixiv_ids(self, ids, cancel_check=None, include_general=False):
                return {iid: [] for iid in ids}
            def resolve_cjk_character_names_batch(self, names, cancel_check=None, **kw):
                return {n: None for n in names}
            def resolve_cjk_copyright_names_batch(self, names, cancel_check=None):
                return {n: None for n in names}
            def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                return set()

        def mock_batch(aid, ids, session=None):
            call_order.append(("batch", aid))
            if aid == "10001":
                return {"status": "ok", "works": {"11111111": {"status": "ok", "illust_id": "11111111", "x_restrict": 0, "tags": [{"tag": "1girl", "en": "1girl"}]}}}
            return {"status": "ok", "works": {"22222221": {"status": "ok", "illust_id": "22222221", "x_restrict": 0, "tags": [{"tag": "1girl", "en": "1girl"}]}}}

        def mock_single(iid, session=None):
            call_order.append(("single", iid))
            return {"status": "ok", "illust_id": iid, "x_restrict": 1, "tags": [{"tag": "R-18", "en": ""}, {"tag": "breasts", "en": "breasts"}]}

        try:
            worker = MasterCascadeTagWorker(
                root_path=temp_dir,
                db_file=temp_db,
                use_gpu=False,
                danbooru_client=MockDanEmpty(),
                gelbooru_client=False,
                pixiv_fetcher=mock_single,
                pixiv_batch_fetcher=mock_batch,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=False,
                pixiv_batch_only=False,
                pixiv_batch_min_group=2,
            )
            worker.run_cascade()

            # Both artist 48-ID batches MUST complete before ANY single R-18 fetch runs!
            self.assertEqual(call_order[:2], [("batch", "10001"), ("batch", "10002")])
            self.assertEqual(set(call_order[2:]), {("single", "11111112"), ("single", "22222222")})

            # Verify BOTH R-18 files got full Pixiv tags & explicit rating!
            for r18_fp in (f1_r18, f2_r18):
                t = get_file_tags(temp_db, r18_fp)
                self.assertEqual(t["rating"], "explicit")
                self.assertIn("breasts", [g[0] for g in t["general"]])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_11_deleted_artist_404_fast_skip_and_adaptive_429_retry(self):
        import shutil
        from pixkura.services.pixiv_meta import fetch_pixiv_artist_illusts_batch
        from pixkura.workers import MasterCascadeTagWorker, DanbooruTagResolverWorker

        # 1. Verify fetch_pixiv_artist_illusts_batch detects HTTP 404 & "User has left pixiv"
        class FakeSession404:
            def get(self, *a, **kw):
                class R:
                    status_code = 404
                    def close(self): pass
                return R()

        class FakeSessionLeft:
            def get(self, *a, **kw):
                class R:
                    status_code = 200
                    def json(self): return {"error": True, "message": "User has left pixiv or the user ID does not exist."}
                    def close(self): pass
                return R()

        self.assertEqual(fetch_pixiv_artist_illusts_batch("99902", ["1001", "1002"], session=FakeSession404())["status"], "artist_deleted")
        self.assertEqual(fetch_pixiv_artist_illusts_batch("99902", ["1001", "1002"], session=FakeSessionLeft())["status"], "artist_deleted")

        # 2. Verify end-to-end Deleted-Artist Fast-Skip (DB + live 404) & transient 429 retry
        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "fast_skip_test.db")
        DatabaseSetup(temp_db)

        a_db_del = os.path.join(temp_dir, "99901")   # Pre-marked [Deleted User] in DB -> 0 Pixiv calls!
        a_live_404 = os.path.join(temp_dir, "99902") # Live 404 on batch -> 0 per-ID calls!
        a_retry = os.path.join(temp_dir, "99903")    # Active artist with 1 R-18 hitting transient 429 once -> retried!
        for d in (a_db_del, a_live_404, a_retry):
            os.makedirs(d, exist_ok=True)

        for fp in (
            os.path.join(a_db_del, "50000001_p0 - a.png"),
            os.path.join(a_db_del, "50000002_p0 - b.png"),
            os.path.join(a_live_404, "60000001_p0 - c.png"),
            os.path.join(a_live_404, "60000002_p0 - d.png"),
        ):
            Image.new("RGB", (32, 32), (80, 80, 80)).save(fp)

        f_r18_retry = os.path.join(a_retry, "70000001_p0 - r18_retry.png")
        Image.new("RGB", (32, 32), (80, 80, 80)).save(f_r18_retry)

        conn = sqlite3.connect(temp_db)
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO artists (artist_id, name) VALUES (?, ?)", ("99901", "[Deleted User]"))
        conn.commit()
        conn.close()

        batch_called = []
        single_called = []
        retry_attempts = {"70000001": 0}

        class MockDanEmpty:
            def fetch_posts_by_pixiv_ids(self, ids, cancel_check=None, include_general=False):
                return {iid: [] for iid in ids}
            def resolve_cjk_character_names_batch(self, names, cancel_check=None, **kw):
                return {n: None for n in names}
            def resolve_cjk_copyright_names_batch(self, names, cancel_check=None):
                return {n: None for n in names}
            def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                return set()

        def mock_batch(aid, ids, session=None):
            batch_called.append(aid)
            if aid == "99902":
                return {"status": "artist_deleted", "works": {}}
            return {"status": "ok", "works": {}}

        def mock_single(iid, session=None):
            single_called.append(iid)
            if iid == "70000001":
                retry_attempts[iid] += 1
                if retry_attempts[iid] == 1:
                    return {"status": "rate_limited", "http_status": 429, "illust_id": iid, "tags": []}
                return {"status": "ok", "illust_id": iid, "x_restrict": 1, "tags": [{"tag": "R-18", "en": ""}, {"tag": "nude", "en": "nude"}]}
            return {"status": "not_found", "illust_id": iid, "tags": []}

        try:
            worker = MasterCascadeTagWorker(
                root_path=temp_dir,
                db_file=temp_db,
                use_gpu=False,
                danbooru_client=MockDanEmpty(),
                gelbooru_client=False,
                pixiv_fetcher=mock_single,
                pixiv_batch_fetcher=mock_batch,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=False,
                pixiv_batch_only=False,
                pixiv_batch_min_group=2,
            )
            # Bypass 30s sleep in unit test while keeping full AIMD rate-limit retry logic
            worker._interruptible_sleep = lambda s, step=0.2: None
            worker.run_cascade()

            # 99901 ([Deleted User] in DB) must NEVER hit Pixiv batch or single!
            self.assertNotIn("99901", batch_called)
            # 99902 (live 404 on batch) must NEVER hit Pixiv single for 60000001/60000002!
            self.assertIn("99902", batch_called)
            self.assertNotIn("50000001", single_called)
            self.assertNotIn("60000001", single_called)
            self.assertNotIn("60000002", single_called)

            # Verify 99902 persisted as deleted in danbooru_tag_cache
            conn = sqlite3.connect(temp_db)
            cached = DanbooruTagResolverWorker._load_cache_entries(conn.cursor(), ["pixiv_artist_deleted:99902"])
            conn.close()
            self.assertTrue(cached.get("pixiv_artist_deleted:99902", (False, 0))[0])

            # Verify 70000001 recovered after transient 429 and got full R-18 tags!
            self.assertEqual(retry_attempts["70000001"], 2)
            t_r18 = get_file_tags(temp_db, f_r18_retry)
            self.assertEqual(t_r18["rating"], "explicit")
            self.assertIn("nude", [g[0] for g in t_r18["general"]])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_12_downloader_caches_pixiv_meta_zero_extra_requests(self):
        import shutil
        from pixkura.workers import PixivDownloaderWorker, MasterCascadeTagWorker, DanbooruTagResolverWorker

        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "dl_cache_test.db")
        DatabaseSetup(temp_db)
        out_dir = os.path.join(temp_dir, "library")
        os.makedirs(out_dir, exist_ok=True)

        fake_r18_body = {
            "illustId": "88881234",
            "illustTitle": "R18 Sample",
            "illustType": 0,
            "xRestrict": 1,
            "aiType": 1,
            "userId": "777001",
            "userName": "DemoArtist",
            "tags": {
                "tags": [
                    {"tag": "R-18", "translation": {}},
                    {"tag": "初音ミク", "translation": {"en": "Hatsune Miku"}},
                    {"tag": "おっぱい", "translation": {"en": "breasts"}},
                ]
            },
        }

        try:
            # 1. Cache metadata directly from downloaded /ajax/illust/{id}?lang=en payload
            dl_worker = PixivDownloaderWorker("ILLUST", "88881234", out_dir, db_file=temp_db)
            saved_cnt = dl_worker._cache_pixiv_illust_meta("88881234", fake_r18_body)
            self.assertEqual(saved_cnt, 3)

            # Create the downloaded image file on disk & register it just like download_image() does
            artist_dir = os.path.join(out_dir, "777001")
            os.makedirs(artist_dir, exist_ok=True)
            img_fp = os.path.join(artist_dir, "88881234_p0 - R18 Sample.png")
            Image.new("RGB", (32, 32), (120, 90, 150)).save(img_fp)
            dl_worker.register_file_in_db(img_fp, "777001", "DemoArtist")

            # 1b. Verify file_tags is IMMEDIATELY populated right after download (0ms offline, 0 extra requests)
            t_instant = get_file_tags(temp_db, img_fp)
            self.assertEqual(t_instant["rating"], "explicit")
            self.assertIn("hatsune_miku", [c[0] for c in t_instant["characters"]])
            self.assertIn("breasts", [g[0] for g in t_instant["general"]])

            # 1c. Verify raw pixiv_meta:{id} ALSO remains permanently in danbooru_tag_cache!
            conn_chk = sqlite3.connect(temp_db)
            cached_raw = DanbooruTagResolverWorker._load_cache_entries(conn_chk.cursor(), ["pixiv_meta:88881234"])
            conn_chk.close()
            self.assertIn("pixiv_meta:88881234", cached_raw)

            # 2. Even after clearing file_tags, MasterCascadeTagWorker MUST reuse cached pixiv_meta with 0 Pixiv calls!
            from pixkura.data.database import clear_all_ai_tags
            clear_all_ai_tags(temp_db)
            px_called = {"batch": 0, "single": 0}

            class MockDanMiss:
                def fetch_posts_by_pixiv_ids(self, ids, cancel_check=None, include_general=False):
                    return {iid: [] for iid in ids}
                def resolve_cjk_character_names_batch(self, names, cancel_check=None, **kw):
                    return {n: None for n in names}
                def resolve_cjk_copyright_names_batch(self, names, cancel_check=None):
                    return {n: None for n in names}
                def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                    return set()

            def fail_batch(*a, **kw):
                px_called["batch"] += 1
                return {"status": "ok", "works": {}}

            def fail_single(*a, **kw):
                px_called["single"] += 1
                return {"status": "not_found", "tags": []}

            cascade = MasterCascadeTagWorker(
                root_path=out_dir,
                db_file=temp_db,
                use_gpu=False,
                danbooru_client=MockDanMiss(),
                gelbooru_client=False,
                pixiv_fetcher=fail_single,
                pixiv_batch_fetcher=fail_batch,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=False,
                pixiv_batch_only=False,
            )
            cascade.run_cascade()

            self.assertEqual(px_called, {"batch": 0, "single": 0}, "Should hit downloader-cached pixiv_meta with 0 Pixiv calls")
            t_img = get_file_tags(temp_db, img_fp)
            self.assertEqual(t_img["rating"], "explicit")
            self.assertIn("hatsune_miku", [c[0] for c in t_img["characters"]])
            self.assertIn("breasts", [g[0] for g in t_img["general"]])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_13_decoupled_pixiv_norm_lane_non_blocking_http(self):
        import shutil
        import threading
        import time
        from PIL import Image
        from pixkura.workers import MasterCascadeTagWorker

        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "decoupled_norm.db")
        artist_dir = os.path.join(temp_dir, "88887777")
        os.makedirs(artist_dir, exist_ok=True)
        DatabaseSetup(temp_db)

        files = []
        for idx in range(16):
            pid = f"880000{idx:02d}"
            fp = os.path.join(artist_dir, f"{pid}_p0 - r18_sample_{idx}.png")
            Image.new("RGB", (16, 16), (120, 140, 200)).save(fp)
            files.append((pid, fp))

        wiki_threads = []
        wiki_started = threading.Event()
        px_finish_ts = []

        class SlowWikiDanbooru:
            def fetch_posts_by_pixiv_ids(self, ids, cancel_check=None, include_general=False):
                return {iid: [] for iid in ids}
            def resolve_cjk_character_names_batch(self, names, cancel_check=None, **kw):
                wiki_threads.append(threading.current_thread().name)
                wiki_started.set()
                time.sleep(0.35)
                return {n: "hatsune_miku" for n in names}
            def resolve_cjk_copyright_names_batch(self, names, cancel_check=None):
                return {n: None for n in names}
            def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                return set()

        def mock_batch(aid, ids, session=None):
            # Simulate anonymous batch omitting all R-18 works
            return {"status": "ok", "works": {}}

        def mock_single(iid, session=None):
            px_finish_ts.append(time.monotonic())
            return {
                "status": "ok",
                "illust_id": iid,
                "x_restrict": 1,
                "tags": [
                    {"tag": "R-18", "en": ""},
                    {"tag": f"未登録テストキャラ{iid[-2:]}", "en": ""},
                ],
            }

        try:
            worker = MasterCascadeTagWorker(
                root_path=temp_dir,
                db_file=temp_db,
                use_gpu=False,
                danbooru_client=SlowWikiDanbooru(),
                gelbooru_client=False,
                pixiv_fetcher=mock_single,
                pixiv_batch_fetcher=mock_batch,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=False,
                pixiv_batch_only=False,
            )
            total_tagged, err_cnt, _ = worker.run_cascade()

            self.assertEqual(total_tagged, 16, "All 16 R-18 files must be tagged cleanly through Lane 2B")
            self.assertEqual(err_cnt, 0)
            self.assertTrue(wiki_threads, "Wiki normalizer should have been called")
            self.assertTrue(all(t == "Cascade-PixivNorm" for t in wiki_threads), f"Expected Cascade-PixivNorm thread, got {wiki_threads}")
            # All 16 HTTP fetches should finish quickly without waiting for the 0.35s Wiki sleep at item #12!
            http_span = max(px_finish_ts) - min(px_finish_ts)
            self.assertLess(http_span, 0.25, f"Pixiv HTTP thread stalled on Wiki normalizer! span={http_span:.3f}s")

            for _, fp in files:
                t = get_file_tags(temp_db, fp)
                self.assertEqual(t["rating"], "explicit")
                self.assertIn("hatsune_miku", [c[0] for c in t["characters"]])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_14_pixiv_batch_checked_cache_and_min_group_threshold(self):
        import shutil
        from PIL import Image
        from pixkura.workers import MasterCascadeTagWorker, DanbooruTagResolverWorker

        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "batch_checked_cache.db")
        DatabaseSetup(temp_db)

        small_artist = os.path.join(temp_dir, "33330001")  # 3 IDs (< default min_group 4) -> skip Stage 2A
        big_artist = os.path.join(temp_dir, "33330002")    # 5 IDs (>= 4) -> runs Stage 2A once, caches pixiv_batch_checked
        os.makedirs(small_artist, exist_ok=True)
        os.makedirs(big_artist, exist_ok=True)

        for i in range(3):
            Image.new("RGB", (16, 16), (90, 90, 90)).save(os.path.join(small_artist, f"3100000{i}_p0 - s.png"))
        big_ids = []
        for i in range(5):
            pid = f"3200000{i}"
            big_ids.append(pid)
            Image.new("RGB", (16, 16), (90, 90, 90)).save(os.path.join(big_artist, f"{pid}_p0 - b.png"))

        batch_calls = []
        single_calls = []

        class MockDanEmpty:
            def fetch_posts_by_pixiv_ids(self, ids, cancel_check=None, include_general=False):
                return {iid: [] for iid in ids}
            def resolve_cjk_character_names_batch(self, names, cancel_check=None, **kw):
                return {n: None for n in names}
            def resolve_cjk_copyright_names_batch(self, names, cancel_check=None):
                return {n: None for n in names}
            def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                return set()

        def mock_batch(aid, ids, session=None):
            batch_calls.append((aid, list(ids)))
            # Simulate all works being R-18 (omitted from anonymous batch)
            return {"status": "ok", "works": {}}

        def mock_single_stop(iid, session=None):
            single_calls.append(iid)
            # Simulate rate_limited abort before tagging so files remain untagged for resume test
            return {"status": "error", "illust_id": iid, "tags": []}

        try:
            # Run 1: default pixiv_batch_min_group=4 -> ONLY big_artist (5 IDs) calls Stage 2A; small_artist (3 IDs) skips Stage 2A!
            w1 = MasterCascadeTagWorker(
                root_path=temp_dir,
                db_file=temp_db,
                use_gpu=False,
                danbooru_client=MockDanEmpty(),
                gelbooru_client=False,
                pixiv_fetcher=mock_single_stop,
                pixiv_batch_fetcher=mock_batch,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=False,
                pixiv_batch_only=False,
            )
            w1.run_cascade()

            self.assertEqual([aid for aid, _ in batch_calls], ["33330002"], "Only >=4-ID folder should invoke Stage 2A batch")

            # Verify pixiv_batch_checked cached for all 5 omitted R-18 IDs of big_artist
            conn = sqlite3.connect(temp_db)
            chk = DanbooruTagResolverWorker._load_cache_entries(conn.cursor(), [f"pixiv_batch_checked:{pid}" for pid in big_ids])
            conn.close()
            for pid in big_ids:
                self.assertTrue(chk.get(f"pixiv_batch_checked:{pid}", (0, 0))[0], f"Expected pixiv_batch_checked:{pid} cached")

            # Run 2 (Resume): ALL 5 IDs of big_artist are cached as pixiv_batch_checked -> 0 Stage 2A batch calls!
            batch_calls.clear()
            single_calls.clear()
            def mock_single_ok(iid, session=None):
                single_calls.append(iid)
                return {"status": "ok", "illust_id": iid, "x_restrict": 1, "tags": [{"tag": "R-18", "en": ""}, {"tag": "breasts", "en": "breasts"}]}

            w2 = MasterCascadeTagWorker(
                root_path=temp_dir,
                db_file=temp_db,
                use_gpu=False,
                danbooru_client=MockDanEmpty(),
                gelbooru_client=False,
                pixiv_fetcher=mock_single_ok,
                pixiv_batch_fetcher=mock_batch,
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=False,
                pixiv_batch_only=False,
            )
            total_tagged, err_cnt, _ = w2.run_cascade()

            self.assertEqual(batch_calls, [], "Resumed scan must skip Stage 2A in 0ms for pixiv_batch_checked IDs!")
            self.assertEqual(len(single_calls), 8, "All 8 R-18 IDs should go straight to Stage 2C")
            self.assertEqual(total_tagged, 8)
            self.assertEqual(err_cnt, 0)
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_15_gelbooru_dpapi_config_md5_tier_and_dialog_ui(self):
        import json
        import shutil
        from PIL import Image
        from pixkura.core.config import update_app_config, load_app_config
        from pixkura.services.gelbooru_client import GelbooruClient, compute_file_md5, classify_gelbooru_tags
        from pixkura.workers import MasterCascadeTagWorker, DanbooruTagResolverWorker, load_local_danbooru_vocab

        temp_dir = tempfile.mkdtemp()
        temp_cfg = os.path.join(temp_dir, "test_cfg.json")
        temp_db = os.path.join(temp_dir, "gelbooru_tier.db")
        artist_dir = os.path.join(temp_dir, "77771111")
        os.makedirs(artist_dir, exist_ok=True)
        DatabaseSetup(temp_db)

        try:
            # 1. Verify DPAPI encryption & persistence for Danbooru + Gelbooru keys
            update_app_config({
                "danbooru_username": "demo_dan",
                "danbooru_api_key": "secret_dan_key_123",
                "gelbooru_user_id": "998877",
                "gelbooru_api_key": "secret_gel_key_456",
            }, config_path=temp_cfg)

            with open(temp_cfg, "r", encoding="utf-8") as f:
                raw_disk = json.load(f)
            if os.name == "nt":
                self.assertTrue(raw_disk["danbooru_api_key"].startswith("dpapi:"))
                self.assertTrue(raw_disk["gelbooru_api_key"].startswith("dpapi:"))

            loaded_cfg = load_app_config(config_path=temp_cfg)
            self.assertEqual(loaded_cfg["danbooru_username"], "demo_dan")
            self.assertEqual(loaded_cfg["danbooru_api_key"], "secret_dan_key_123")
            self.assertEqual(loaded_cfg["gelbooru_user_id"], "998877")
            self.assertEqual(loaded_cfg["gelbooru_api_key"], "secret_gel_key_456")

            # 2. Verify MD5 computation & 0ms offline Gelbooru tag classification
            fp_gb_hit = os.path.join(artist_dir, "91000001_p0 - gb_r18.png")
            fp_px_fall = os.path.join(artist_dir, "91000002_p0 - px_r18.png")
            Image.new("RGB", (24, 24), (200, 50, 80)).save(fp_gb_hit)
            Image.new("RGB", (24, 24), (40, 180, 120)).save(fp_px_fall)

            md5_hit = compute_file_md5(fp_gb_hit)
            md5_miss = compute_file_md5(fp_px_fall)
            self.assertEqual(len(md5_hit), 32)
            self.assertNotEqual(md5_hit, md5_miss)

            vocab = load_local_danbooru_vocab()
            cls = classify_gelbooru_tags(
                ["1girl", "hatsune_miku", "vocaloid", "breasts", "unknown_artist_xyz_999"],
                vocab,
            )
            self.assertIn("hatsune_miku", cls["characters"])
            self.assertIn("vocaloid", cls["series"])
            self.assertIn("breasts", cls["general"])
            self.assertNotIn("unknown_artist_xyz_999", cls["general"])

            # 3. End-to-end Lane 1B Gelbooru inside MasterCascadeTagWorker
            gb_client = GelbooruClient(user_id="998877", api_key="secret_gel_key_456", request_delay=0.0)
            gb_queried = []

            class FakeResp:
                def __init__(self, payload):
                    self.status_code = 200
                    self._payload = payload
                def json(self):
                    return self._payload
                def close(self):
                    pass

            class FakeSess:
                def get(self, url, params=None, timeout=12):
                    tag_q = (params or {}).get("tags", "")
                    gb_queried.append(tag_q)
                    if tag_q == f"md5:{md5_hit}":
                        return FakeResp({
                            "post": [{
                                "id": 555111,
                                "md5": md5_hit,
                                "rating": "explicit",
                                "tags": "1girl hatsune_miku vocaloid breasts nude unknown_artist_xyz",
                                "source": "https://www.pixiv.net/artworks/91000001",
                            }]
                        })
                    return FakeResp({})

            gb_client._get_session = lambda: FakeSess()

            px_single_calls = []

            class MockDanEmpty:
                def fetch_posts_by_pixiv_ids(self, ids, cancel_check=None, include_general=False):
                    return {iid: [] for iid in ids}
                def resolve_cjk_character_names_batch(self, names, cancel_check=None, **kw):
                    return {n: None for n in names}
                def resolve_cjk_copyright_names_batch(self, names, cancel_check=None):
                    return {n: None for n in names}
                def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                    return set()

            def mock_px_single(iid, session=None):
                px_single_calls.append(iid)
                return {
                    "status": "ok",
                    "illust_id": iid,
                    "x_restrict": 1,
                    "tags": [{"tag": "R-18", "en": ""}, {"tag": "nude", "en": "nude"}],
                }

            worker = MasterCascadeTagWorker(
                root_path=temp_dir,
                db_file=temp_db,
                use_gpu=False,
                danbooru_client=MockDanEmpty(),
                gelbooru_client=gb_client,
                pixiv_fetcher=mock_px_single,
                pixiv_batch_fetcher=lambda aid, ids, session=None: {"status": "ok", "works": {}},
                pixiv_delay_range=(0.0, 0.0),
                run_ai_tier=False,
                pixiv_batch_only=False,
            )
            total_tagged, err_cnt, _ = worker.run_cascade()

            self.assertEqual(total_tagged, 2)
            self.assertEqual(err_cnt, 0)
            self.assertIn(f"md5:{md5_hit}", gb_queried)
            self.assertIn(f"md5:{md5_miss}", gb_queried)
            # Hit file NEVER touched Pixiv; only the Gelbooru miss went to Pixiv!
            self.assertEqual(px_single_calls, ["91000002"])

            t_hit = get_file_tags(temp_db, fp_gb_hit)
            self.assertEqual(t_hit["rating"], "explicit")
            self.assertIn("hatsune_miku", [c[0] for c in t_hit["characters"]])
            self.assertIn("vocaloid", [s[0] for s in t_hit["series"]])
            self.assertIn("breasts", [g[0] for g in t_hit["general"]])

            t_miss = get_file_tags(temp_db, fp_px_fall)
            self.assertEqual(t_miss["rating"], "explicit")
            self.assertIn("nude", [g[0] for g in t_miss["general"]])

            # Verify gelbooru_md5 cache saved
            conn = sqlite3.connect(temp_db)
            gb_cache = DanbooruTagResolverWorker._load_cache_entries(conn.cursor(), [f"gelbooru_md5:{md5_hit}"])
            conn.close()
            self.assertIn(f"gelbooru_md5:{md5_hit}", gb_cache)

            # 4. Verify AiTagDialog exposes Danbooru & Gelbooru API Key UI fields
            dlg = AiTagDialog()
            self.assertTrue(hasattr(dlg, "input_danbooru_user"))
            self.assertTrue(hasattr(dlg, "input_danbooru_key"))
            self.assertTrue(hasattr(dlg, "input_gelbooru_uid"))
            self.assertTrue(hasattr(dlg, "input_gelbooru_key"))
            self.assertTrue(hasattr(dlg, "btn_save_api_keys"))
            dlg.close()

            # 5. Verify Danbooru 401 Unauthorized automatically falls back to anonymous & succeeds
            from pixkura.services.danbooru_client import DanbooruClient
            dan = DanbooruClient(username="bad_user", api_key="bad_key", delay=0.0)
            dan_calls = []

            class FakeDanResp:
                def __init__(self, code, payload):
                    self.status_code = code
                    self._payload = payload
                    self.headers = {}
                def json(self):
                    return self._payload
                def close(self):
                    pass

            def fake_dan_req(method, url, params=None, timeout=12, **kw):
                dan_calls.append(dan.session.auth is not None)
                if dan.session.auth is not None:
                    return FakeDanResp(401, {"success": False, "message": "Access Denied"})
                return FakeDanResp(200, [{
                    "id": 42, "pixiv_id": 123456, "source": "https://i.pximg.net/img-original/img/123456_p0.png",
                    "tag_string_character": "hatsune_miku", "tag_string_copyright": "vocaloid",
                    "tag_string_general": "1girl", "rating": "g"
                }])

            dan.session.request = fake_dan_req
            out = dan.fetch_posts_by_pixiv_ids(["123456"], include_general=True)
            self.assertTrue(dan.auth_failed)
            self.assertIsNone(dan.session.auth)
            self.assertEqual(dan_calls, [True, False], "Should retry anonymously right after 401")
            self.assertEqual(out["123456"][0]["characters"], ["hatsune_miku"])
            dan.close()
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_16_pixiv_oc_original_and_generic_noun_char_guard(self):
        import shutil
        from pixkura.workers import (
            MasterCascadeTagWorker, PixivDownloaderWorker, DanbooruTagResolverWorker,
            is_pixiv_original_tag, is_false_generic_franchise_char, load_local_danbooru_vocab,
        )

        # 1. Verify OC / Original tag variants (including Pixiv bookmark milestones)
        for raw, en in [
            ("OC", ""), ("oc", ""), ("オリジナル", "original"), ("オリキャラ", "Original Character"),
            ("一次創作", "Original"), ("オリジナル50users入り", ""), ("オリジナル1000users入り", ""),
            ("原创", ""), ("자캐", ""),
        ]:
            self.assertTrue(is_pixiv_original_tag(raw, en), f"Expected original tag for ({raw!r}, {en!r})")
        self.assertFalse(is_pixiv_original_tag("初音ミク", "Hatsune Miku"))

        # 2. Verify generic noun & OC franchise-character guard directly
        self.assertTrue(is_false_generic_franchise_char("剣士", "swordsman", "swordsman_(ragnarok_online)", True, set()))
        self.assertTrue(is_false_generic_franchise_char("剣士", "swordsman", "swordsman_(ragnarok_online)", False, set()))
        self.assertTrue(is_false_generic_franchise_char("エペ", "", "epee_(azur_lane)", True, set()))
        self.assertTrue(is_false_generic_franchise_char("エペ", "", "epee_(azur_lane)", False, set()))
        self.assertTrue(is_false_generic_franchise_char("サキュバス", "", "succubus_(ff14)", False, set()))
        self.assertTrue(is_false_generic_franchise_char("ガーターベルト", "", "garterbelt_(psg)", True, set()))
        # Genuine Artist OCs MUST NEVER be rejected even when has_original=True!
        self.assertFalse(is_false_generic_franchise_char("蒼空", "", "aoi_sora_(pairan)", True, {"original"}))
        self.assertFalse(is_false_generic_franchise_char("さやの", "", "sayano_(yakob_labo)", True, {"original"}))
        # Confirmed series MUST still pass!
        self.assertFalse(is_false_generic_franchise_char("剣士", "swordsman", "swordsman_(ragnarok_online)", False, {"ragnarok_online"}))
        self.assertFalse(is_false_generic_franchise_char("エペ", "", "epee_(azur_lane)", False, {"azur_lane"}))
        self.assertFalse(is_false_generic_franchise_char("ワス先輩", "", "wasu_(madoka_magica)", False, {"mahou_shoujo_madoka_magica"}))

        # 3. End-to-end _normalize_pixiv_batch regression test on real folder 100502107 patterns
        temp_dir = tempfile.mkdtemp()
        temp_db = os.path.join(temp_dir, "oc_guard.db")
        DatabaseSetup(temp_db)

        class MockWikiClient:
            def resolve_cjk_character_names_batch(self, names, cancel_check=None, **kw):
                mapping = {
                    "剣士": "swordsman_(ragnarok_online)",
                    "エペ": "epee_(azur_lane)",
                    "ワス先輩": "wasu_(madoka_magica)",
                }
                return {n: mapping.get(n) for n in names}
            def resolve_cjk_copyright_names_batch(self, names, cancel_check=None):
                mapping = {
                    "ラグナロクオンライン": "ragnarok_online",
                    "魔法少女まどか☆マギカ": "mahou_shoujo_madoka_magica",
                }
                return {n: mapping.get(n) for n in names}
            def resolve_character_slugs_batch(self, slugs, cancel_check=None):
                return set()

        try:
            conn = sqlite3.connect(temp_db)
            cur = conn.cursor()
            DanbooruTagResolverWorker._ensure_cache_table(cur)
            conn.commit()
            worker = MasterCascadeTagWorker(db_file=temp_db, use_gpu=False, gelbooru_client=False)
            vocab = load_local_danbooru_vocab()

            payloads = {
                # OC with '剣士' + 'OC' -> MUST be series=['original'], chars=[], general includes 'swordsman'
                "126368653": {
                    "status": "ok", "illust_id": "126368653", "x_restrict": 0,
                    "tags": [{"tag": "剣士", "en": "swordsman"}, {"tag": "騎士", "en": "knight"}, {"tag": "OC", "en": ""}],
                },
                # Aoi 2 remake with '剣士' (no OC tag) -> MUST NOT match swordsman_(ragnarok_online)!
                "126204578": {
                    "status": "ok", "illust_id": "126204578", "x_restrict": 0,
                    "tags": [{"tag": "剣士", "en": "swordsman"}, {"tag": "レイピア", "en": "rapier"}],
                },
                # Fencer OC with 'エペ' + 'oc' -> MUST be series=['original'], chars=[] (NOT epee_(azur_lane)!)
                "128417637": {
                    "status": "ok", "illust_id": "128417637", "x_restrict": 0,
                    "tags": [{"tag": "oc", "en": ""}, {"tag": "エペ", "en": ""}, {"tag": "フェンシング", "en": "fencing"}],
                },
                # Bookmark-milestone OC tag 'オリジナル50users入り' -> MUST set series=['original']!
                "148841605": {
                    "status": "ok", "illust_id": "148841605", "x_restrict": 0,
                    "tags": [{"tag": "青髪", "en": "blue hair"}, {"tag": "オリジナル50users入り", "en": ""}],
                },
                # Genuine Ragnarok Online fanart -> MUST keep swordsman_(ragnarok_online)!
                "99900001": {
                    "status": "ok", "illust_id": "99900001", "x_restrict": 0,
                    "tags": [{"tag": "ラグナロクオンライン", "en": "Ragnarok Online"}, {"tag": "剣士", "en": "swordsman"}],
                },
                # Genuine Madoka Magica fanart -> MUST keep wasu_(madoka_magica)!
                "150146713": {
                    "status": "ok", "illust_id": "150146713", "x_restrict": 0,
                    "tags": [{"tag": "魔法少女まどか☆マギカ", "en": "Puella Magi Madoka Magica"}, {"tag": "ワス先輩", "en": ""}],
                },
            }

            norm = worker._normalize_pixiv_batch(conn, cur, MockWikiClient(), vocab.get("ips", {}), payloads, 1000.0, local_vocab=vocab)
            conn.close()

            self.assertEqual(norm["126368653"]["characters"], [])
            self.assertEqual(norm["126368653"]["series"], ["original"])
            self.assertIn("swordsman", norm["126368653"]["general"])
            self.assertNotIn("oc", norm["126368653"]["general"])

            self.assertEqual(norm["126204578"]["characters"], [])
            self.assertIn("swordsman", norm["126204578"]["general"])

            self.assertEqual(norm["128417637"]["characters"], [])
            self.assertEqual(norm["128417637"]["series"], ["original"])

            self.assertEqual(norm["148841605"]["series"], ["original"])

            self.assertIn("swordsman_(ragnarok_online)", norm["99900001"]["characters"])
            self.assertIn("ragnarok_online", norm["99900001"]["series"])

            self.assertIn("wasu_(madoka_magica)", norm["150146713"]["characters"])
            self.assertIn("mahou_shoujo_madoka_magica", norm["150146713"]["series"])

            # 4. Verify PixivDownloaderWorker instant auto-tagging sets series=['original'] for OC & bookmark-milestone tags
            out_dir = os.path.join(temp_dir, "lib", "100502107")
            os.makedirs(out_dir, exist_ok=True)
            fp_oc = os.path.join(out_dir, "133113584_p0 - Aoi9.png")
            Image.new("RGB", (16, 16), (90, 120, 180)).save(fp_oc)
            dl = PixivDownloaderWorker("ILLUST", "133113584", os.path.join(temp_dir, "lib"), db_file=temp_db)
            dl._cache_pixiv_illust_meta("133113584", {
                "illustId": "133113584", "illustTitle": "Aoi9", "xRestrict": 0, "aiType": 1,
                "tags": {"tags": [
                    {"tag": "oc", "translation": {}},
                    {"tag": "青髪", "translation": {"en": "blue hair"}},
                    {"tag": "鎧", "translation": {"en": "armor"}},
                ]},
            })
            dl.register_file_in_db(fp_oc, "100502107", "yuu")
            t_oc = get_file_tags(temp_db, fp_oc)
            self.assertEqual([s[0] for s in t_oc["series"]], ["original"])
            self.assertEqual(t_oc["characters"], [])
            self.assertIn("blue_hair", [g[0] for g in t_oc["general"]])
            self.assertNotIn("oc", [g[0] for g in t_oc["general"]])
        finally:
            from pixkura.data import connection_pool as workers
            workers.close_all_thread_local_conns()
            shutil.rmtree(temp_dir, ignore_errors=True)

class TestMainWindowAIIntegration(unittest.TestCase):
    def test_main_window_has_ai_tagger(self):
        window = PixivManagerApp()
        self.assertTrue(hasattr(window, 'btn_ai_tag'), "PixivManagerApp should have btn_ai_tag")
        self.assertTrue(hasattr(window, 'btn_favorites'), "PixivManagerApp should have btn_favorites")
        self.assertTrue(hasattr(window, 'btn_duplicates'), "PixivManagerApp should have btn_duplicates")
        self.assertTrue(hasattr(window, 'btn_export_dataset'), "PixivManagerApp should have btn_export_dataset")
        self.assertTrue(hasattr(window, 'char_filter'), "PixivManagerApp should have char_filter dropdown")
        self.assertTrue(hasattr(window, 'search_completer'), "PixivManagerApp should have search_completer")
        self.assertEqual(window.char_filter.itemText(0), "All Characters")

        # Test refresh_character_filters and search_completer model update
        window.refresh_character_filters()
        self.assertGreaterEqual(window.char_filter.count(), 1)
        self.assertIsNotNone(window.search_completer.model())
        window.close()

    def test_get_all_search_suggestions_helper(self):
        temp_db_fd, temp_db_path = tempfile.mkstemp(suffix=".db")
        DatabaseSetup(temp_db_path)
        conn = sqlite3.connect(temp_db_path)
        cur = conn.cursor()
        cur.execute("INSERT INTO file_tags VALUES ('/p1.png', 'hatsune_miku', 4, 0.99)")
        cur.execute("INSERT INTO file_tags VALUES ('/p1.png', 'blue_hair', 0, 0.95)")
        conn.commit()
        conn.close()

        suggestions = get_all_search_suggestions(temp_db_path)
        self.assertIn("tag:hatsune_miku", suggestions)
        self.assertIn("char:hatsune_miku", suggestions)
        self.assertIn("tag:blue_hair", suggestions)
        
        os.close(temp_db_fd)
        if os.path.exists(temp_db_path):
            try: os.remove(temp_db_path)
            except: pass

if __name__ == "__main__":
    unittest.main()

