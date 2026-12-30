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

class TestDownloaderAndSync(unittest.TestCase):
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
