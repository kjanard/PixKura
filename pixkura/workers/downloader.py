"""Pixiv downloader, API fetcher, and booru artist name update workers."""
import ast
import concurrent.futures
import csv
import io
import json
import logging
import os
import queue
import random
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from collections import deque

import numpy as np
import requests
from PIL import Image, ImageOps
from pixivpy3 import AppPixivAPI
from PyQt6.QtCore import QObject, QRunnable, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QImage

from pixkura.core.config import (
    AI_MODELS_DIR,
    ALL_MEDIA_EXT,
    DB_FILE,
    DEFAULT_CHARACTER_THRESHOLD,
    DEFAULT_GENERAL_THRESHOLD,
    EXT_GIF,
    EXT_IMG,
    EXT_VID,
    EXT_ZIP,
    MAX_UGOIRA_FRAME_BYTES,
    MAX_UGOIRA_FRAMES,
    MAX_UGOIRA_TOTAL_BYTES,
    load_app_config,
)
from pixkura.core.i18n import tr
from pixkura.core.utils import (
    compute_dhash,
    detect_drive_media_type,
    get_file_ctime,
    hamming_distance_hex,
    load_media_thumbnail,
    make_thumbnail_rgb,
    overlay_avatar_on_grid,
)
from pixkura.data.connection_pool import (
    close_all_thread_local_conns,
    close_current_thread_conn,
    get_thread_local_conn,
)
from pixkura.data.database import invalidate_tag_stats_cache
from pixkura.services.danbooru_client import DanbooruClient
from pixkura.services.gelbooru_client import (
    GelbooruClient,
    classify_gelbooru_tags,
    compute_file_md5,
)
from pixkura.services.media import (
    _CV2_AVAILABLE,
    _cv2,
    _cv2_bgr_to_tensor,
    _decode_bgr_cv2,
    convert_frames_to_mp4,
    decode_image_cv2_for_wd14,
    decode_image_cv2_multi,
)
from pixkura.services.offline_vocab import (
    _GENERIC_CHAR_BASE_BLOCKLIST,
    _GENERIC_CJK_CHAR_BLOCKLIST,
    _LOCAL_VOCAB_CACHE,
    _LOCAL_VOCAB_LOCK,
    _PIXIV_ORIGINAL_EXACT,
    _PIXIV_ORIGINAL_USERS_RE,
    classify_pixiv_tag_offline,
    is_false_generic_franchise_char,
    is_pixiv_original_tag,
    load_local_danbooru_vocab,
    resolve_multiword_latin_group_offline,
    resolve_single_and_series_latin_offline,
)
from pixkura.services.pixiv_meta import (
    COMMON_AMBIGUOUS_SINGLE_NAMES,
    LATIN_STOPWORDS,
    SERIES_PHRASE_BLOCKLIST,
    SERIES_PHRASE_STOPWORDS,
    clean_pixiv_tag_text,
    collapse_same_character_tags,
    extract_character_candidates_from_title,
    fetch_pixiv_artist_illusts_batch,
    fetch_pixiv_public_illust_tags,
    normalize_pixiv_tag_to_general,
    parse_pixiv_filename_info,
)
from pixkura.workers.base import WorkerSignals, _safe_emit
from pixkura.workers.danbooru_resolver import DanbooruTagResolverWorker

class ApiFetcherWorker(QRunnable):
    def __init__(self, ids, token): 
        super().__init__()
        self.ids = ids; self.token = token
        self.signals = WorkerSignals()
        self.running = True

    def download_image(self, url):
        # Pixiv ต้องการ Referer ไม่งั้น 403
        headers = {'Referer': 'https://app-api.pixiv.net/'}
        r = None
        try:
            r = requests.get(url, headers=headers, stream=True, timeout=5)
            if r.status_code == 200:
                return r.content
        except Exception as e: logging.error(f"Error: {e}")
        finally:
            if r is not None:
                try: r.close()
                except Exception: pass
        return None

    @pyqtSlot()
    def run(self):
        try: 
            api = AppPixivAPI()
            api.auth(refresh_token=self.token)
        except Exception as e: 
            _safe_emit(self.signals.api_log, str(e))
            return

        for i, aid in enumerate(self.ids):
            if not self.running: break
            try:
                res = api.user_detail(int(aid))
                if res.user: 
                    name = res.user.name
                    # ดึง URL รูป profile (เอา medium ก็พอ)
                    avatar_url = res.user.profile_image_urls.medium

                    # ดาวน์โหลดรูป
                    blob = self.download_image(avatar_url)

                    try:
                        conn_write = get_thread_local_conn(DB_FILE, timeout=5.0)
                        cursor_write = conn_write.cursor()
                        if blob:
                            cursor_write.execute('UPDATE artists SET name=?, profile_blob=? WHERE artist_id=?', (name, blob, aid))
                            if cursor_write.rowcount == 0:
                                cursor_write.execute('INSERT INTO artists (artist_id, name, profile_blob) VALUES(?,?,?)', (aid, name, blob))
                        else:
                            cursor_write.execute('UPDATE artists SET name=? WHERE artist_id=?', (name, aid))
                            if cursor_write.rowcount == 0:
                                cursor_write.execute('INSERT INTO artists (artist_id, name) VALUES(?,?)', (aid, name))
                        conn_write.commit()
                    except Exception as e: logging.error(f"Error: {e}")

                    _safe_emit(self.signals.api_updated, aid, name, blob)
                    _safe_emit(self.signals.api_log, f"Updated {aid}: {name}")
                time.sleep(1.5) # ลดความถี่ลงเพื่อหลีกเลี่ยง rate limit
            except Exception as e:
                _safe_emit(self.signals.api_log, f"Error {aid}: {e}")
                time.sleep(2)

        _safe_emit(self.signals.api_log, "Done")

    def stop(self): self.running = False

class BooruNameUpdateWorker(QRunnable):
    def __init__(self, ids):
        super().__init__()
        self.ids = ids
        self.signals = WorkerSignals()
        self.running = True
        self.pixiv_rate_limited = False
        self.danbooru_client = DanbooruClient()

    def fetch_artist(self, aid):
        if not self.running:
            return aid, None, None, "cancelled"
        # Polite pacing: ~1 request/sec per worker thread (3 threads -> ~3 req/s max)
        time.sleep(random.uniform(0.6, 1.0))
        if not self.running:
            return aid, None, None, "cancelled"

        found_name = None
        avatar_blob = None
        is_pixiv_deleted = False

        # --- Source 1: Official Pixiv AJAX API (No login/cookie needed for public profile details) ---
        res = None
        r_img = None
        try:
            pixiv_url = f"https://www.pixiv.net/ajax/user/{aid}?lang=en"
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Referer': f'https://www.pixiv.net/en/users/{aid}'
            }
            res = requests.get(pixiv_url, headers=headers, timeout=5)
            if res.status_code in (429, 403):
                # Circuit breaker: stop hammering Pixiv from the user's IP (run() will emit alert & set running=False)
                self.pixiv_rate_limited = True
                return aid, None, None, "rate_limited"
            if res.status_code == 200:
                data = res.json()
                if not data.get('error'):
                    raw_name = data.get('body', {}).get('name')
                    if raw_name:
                        found_name = raw_name
                        # ดึงภาพ Avatar ประจำตัว (ถ้ามี)
                        img_url = data.get('body', {}).get('imageBig')
                        if img_url:
                            try:
                                r_img = requests.get(img_url, headers={'Referer': 'https://www.pixiv.net/', 'User-Agent': headers['User-Agent']}, timeout=5)
                                if r_img.status_code == 200 and r_img.content:
                                    avatar_blob = r_img.content
                            except Exception:
                                pass
                            finally:
                                if r_img is not None:
                                    try: r_img.close()
                                    except Exception: pass
                else:
                    msg = str(data.get('message', '')).lower()
                    if 'left pixiv' in msg or 'not exist' in msg:
                        is_pixiv_deleted = True
            elif res.status_code == 404:
                is_pixiv_deleted = True
        except Exception as e:
            logging.debug(f"Pixiv fetch error for ID {aid}: {e}")
        finally:
            if res is not None:
                try: res.close()
                except Exception: pass

        # --- Source 2: Danbooru (DanbuDL Engine with Exact URL Verification) ---
        if not found_name and self.running:
            found_name = self.danbooru_client.find_artist_by_pixiv_id(aid)

        # --- Source 3: Safebooru Fallback (queries Booru metadata tags) ---
        if not found_name and self.running:
            found_name = self.danbooru_client.find_artist_on_safebooru(aid)

        if found_name:
            return aid, found_name, avatar_blob, "found"
        elif is_pixiv_deleted:
            # ผู้ใช้ปิด/ลบบัญชีไปแล้วจาก Pixiv และไม่มีบน Booru
            return aid, "[Deleted User]", None, "deleted"
        else:
            return aid, None, None, "not_found"

    @pyqtSlot()
    def run(self):
        # ใช้ ThreadPool แยกร่างทำงานพร้อมกันทีละ 3 คน ในชุดละ 100 รายการเพื่อไม่สร้างคิวล้น RAM
        BATCH_SIZE = 100
        try:
            for i in range(0, len(self.ids), BATCH_SIZE):
                if not self.running:
                    break
                batch = self.ids[i:i + BATCH_SIZE]
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
                    futures = {executor.submit(self.fetch_artist, aid): aid for aid in batch}

                    for future in concurrent.futures.as_completed(futures):
                        if not self.running:
                            executor.shutdown(wait=False, cancel_futures=True)
                            break

                        try:
                            aid, found_name, avatar_blob, status = future.result()
                        except Exception as e:
                            logging.debug(f"Artist update future error: {e}")
                            continue

                        if status == "rate_limited":
                            self.running = False
                            _safe_emit(self.signals.api_log, tr("wk.name_ratelimit"))
                            executor.shutdown(wait=False, cancel_futures=True)
                            break
                        if status == "cancelled":
                            continue

                        if found_name:
                            try:
                                conn_write = get_thread_local_conn(DB_FILE, timeout=5.0)
                                cursor_write = conn_write.cursor()
                                if avatar_blob:
                                    cursor_write.execute('UPDATE artists SET name=?, profile_blob=? WHERE artist_id=?', (found_name, avatar_blob, aid))
                                    if cursor_write.rowcount == 0:
                                        cursor_write.execute('INSERT INTO artists (artist_id, name, profile_blob) VALUES (?, ?, ?)', (aid, found_name, avatar_blob))
                                else:
                                    cursor_write.execute('UPDATE artists SET name=?, profile_blob=COALESCE(?, profile_blob) WHERE artist_id=?', (found_name, None, aid))
                                    if cursor_write.rowcount == 0:
                                        cursor_write.execute('INSERT INTO artists (artist_id, name) VALUES (?, ?)', (aid, found_name))
                                conn_write.commit()
                            except Exception as e:
                                logging.error(f"Error saving artist {aid}: {e}")

                            _safe_emit(self.signals.api_updated, aid, found_name, avatar_blob)
                            if status == "deleted":
                                _safe_emit(self.signals.api_log, tr("wk.name_deleted", aid=aid))
                            else:
                                _safe_emit(self.signals.api_log, tr("wk.name_found", name=found_name))
                        else:
                            _safe_emit(self.signals.api_log, tr("wk.name_not_found", aid=aid))
        finally:
            try:
                self.danbooru_client.close()
            except Exception:
                pass

        _safe_emit(self.signals.api_log, tr("wk.name_done"))

    def stop(self):
        self.running = False

class DownloadSignals(QObject):
    log = pyqtSignal(str)
    progress = pyqtSignal(int, int)
    finished = pyqtSignal(bool, str)
    file_saved = pyqtSignal(str, str, str)

class PixivDownloaderWorker(QRunnable):
    def __init__(self, mode, target_id, output_dir, cookie=None, bookmark_rest='show', max_limit=None, start_page=None, end_page=None, db_file=DB_FILE):
        super().__init__()
        self.mode = mode  # 'ILLUST', 'ARTIST', or 'BOOKMARK'
        self.target_id = target_id
        self.output_dir = output_dir.rstrip('/\\') if output_dir and len(output_dir) > 3 else output_dir
        self.cookie = cookie
        self.bookmark_rest = bookmark_rest
        self.max_limit = max_limit
        self.start_page = start_page
        self.end_page = end_page
        self.db_file = db_file or DB_FILE
        self.signals = DownloadSignals()
        self.running = True
        self.session = None
        self.safety_abort_reason = None
        self._cached_meta_by_id = {}
        self._local_vocab = None
        self.downloaded_files_count = 0
        self.affected_artists = set()

    def stop(self):
        self.running = False

    def _check_http_safety(self, status_code: int, context: str = "Pixiv API") -> bool:
        """
        Account-protection circuit breaker: immediately halts the download on
        HTTP 429 (Rate Limit), 403 (Forbidden/Anti-bot), or 401 (Cookie Expired)
        so we NEVER keep hammering Pixiv with the user's PHPSESSID cookie.
        Returns True if safe to continue, False if circuit breaker tripped.
        """
        if status_code == 429:
            self.safety_abort_reason = tr("wk.dl_abort_429", context=context)
            self.running = False
            _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
            return False
        if status_code == 403:
            self.safety_abort_reason = tr("wk.dl_abort_403", context=context)
            self.running = False
            _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
            return False
        if status_code == 401:
            self.safety_abort_reason = tr("wk.dl_abort_401", context=context)
            self.running = False
            _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
            return False
        return True

    @staticmethod
    def _extract_existing_illust_id(fname: str):
        if '_' in fname:
            first = fname.split('_', 1)[0]
            if first.isdigit():
                return first
        stem = os.path.splitext(fname)[0]
        if stem.isdigit():
            return stem
        pinfo = parse_pixiv_filename_info(fname)
        return pinfo.get("illust_id")

    def interruptible_sleep(self, seconds, step=0.2):
        elapsed = 0.0
        while self.running and elapsed < seconds:
            time.sleep(min(step, seconds - elapsed))
            elapsed += step

    def _get_requester(self):
        if self.session is not None:
            return self.session
        return requests

    PIXIV_USER_AGENT = (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/131.0.0.0 Safari/537.36'
    )
    MAX_CONSECUTIVE_ERRORS = 5

    @staticmethod
    def _sanitize_title(title: str) -> str:
        if not title:
            return ""
        cleaned = "".join(
            (" " if ord(c) < 32 else c)
            for c in str(title)
            if c not in r'\/:*?"<>|'
        )
        cleaned = " ".join(cleaned.split()).strip(" .")
        return cleaned[:100].strip(" .")

    def _check_api_error_safety(self, message: str, context: str = "Pixiv API") -> bool:
        """Detect Pixiv HTTP-200 JSON rate-limit / auth errors and halt immediately."""
        msg_low = str(message or "").lower()
        if any(k in msg_low for k in ("rate limit", "too many requests", "429", "captcha", "access denied")):
            self.safety_abort_reason = tr("wk.dl_abort_api_limit", context=context, msg=message)
            self.running = False
            _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
            return False
        if any(k in msg_low for k in ("please login", "not logged in", "unauthorized", "invalid session")):
            self.safety_abort_reason = tr("wk.dl_abort_api_auth", context=context, msg=message)
            self.running = False
            _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
            return False
        return True

    def download_image(self, url, filepath):
        headers = {
            'User-Agent': self.PIXIV_USER_AGENT,
            'Referer': 'https://www.pixiv.net/'
        }
        r = None
        try:
            req = self._get_requester()
            r = req.get(url, headers=headers, stream=True, timeout=15)
            if not self._check_http_safety(r.status_code, f"CDN image {os.path.basename(filepath)}"):
                return False
            if r.status_code == 200:
                os.makedirs(os.path.dirname(filepath), exist_ok=True)
                part_path = filepath + ".part"
                expected_len = int(r.headers.get('content-length') or 0)
                written = 0
                with open(part_path, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if not self.running:
                            break
                        f.write(chunk)
                        written += len(chunk)
                if not self.running or (expected_len and written != expected_len) or written == 0:
                    if os.path.exists(part_path):
                        try: os.remove(part_path)
                        except Exception: pass
                    if self.running:
                        _safe_emit(self.signals.log, f"⚠️ Incomplete download discarded: {os.path.basename(filepath)} ({written}/{expected_len} bytes)")
                    return False
                os.replace(part_path, filepath)
                return True
        except Exception as e:
            _safe_emit(self.signals.log, f"❌ Error downloading {os.path.basename(filepath)}: {e}")
            for leftover in (filepath + ".part",):
                if os.path.exists(leftover):
                    try: os.remove(leftover)
                    except Exception: pass
        finally:
            if r is not None:
                try: r.close()
                except Exception: pass
        return False

    def register_file_in_db(self, filepath, artist_id, artist_name):
        try:
            conn = get_thread_local_conn(self.db_file, timeout=15.0)
            cursor = conn.cursor()

            filename = os.path.basename(filepath)
            parent_folder = os.path.dirname(filepath)
            folder_key = str(artist_id or os.path.basename(parent_folder) or "").strip()

            # 1. Register or update artist name
            if folder_key and artist_name:
                cursor.execute('UPDATE artists SET name=? WHERE artist_id=?', (artist_name, folder_key))
                if cursor.rowcount == 0:
                    cursor.execute('INSERT OR IGNORE INTO artists (artist_id, name) VALUES (?, ?)', (folder_key, artist_name))

            # 2. Register file in file_index
            try:
                st = os.stat(filepath)
                size = st.st_size
                mtime = st.st_mtime
                ctime = get_file_ctime(st)
            except Exception:
                size = 0
                mtime = 0.0
                ctime = 0.0

            cursor.execute(
                'INSERT OR REPLACE INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, ?, ?, ?)',
                (filepath, filename, parent_folder, mtime, size, ctime)
            )

            # 3. Upsert artist folder in `thumbnails` immediately so Folders view & startup cache see it in 0ms
            if folder_key and os.path.isdir(parent_folder):
                try:
                    dst = os.stat(parent_folder)
                    dir_mtime = dst.st_mtime
                    dir_ctime = get_file_ctime(dst)
                except Exception:
                    dir_mtime = mtime
                    dir_ctime = ctime

                try:
                    actual_fcount = sum(
                        1 for e in os.scandir(parent_folder)
                        if not e.name.startswith('.') and os.path.splitext(e.name)[1].lower() in ALL_MEDIA_EXT
                    )
                except Exception:
                    actual_fcount = 1

                # Keep existing 2x2 cover if folder already had 4+ files; otherwise clear image_data so a fresh adaptive cover generates
                cursor.execute(
                    """
                    INSERT INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime)
                    VALUES (?, NULL, ?, ?, ?)
                    ON CONFLICT(artist_id) DO UPDATE SET
                        image_data = CASE
                            WHEN thumbnails.image_data IS NOT NULL AND COALESCE(thumbnails.file_count, 0) >= 4
                                THEN thumbnails.image_data
                            ELSE NULL
                        END,
                        folder_mtime = excluded.folder_mtime,
                        file_count = excluded.file_count,
                        folder_ctime = COALESCE(NULLIF(thumbnails.folder_ctime, 0), excluded.folder_ctime)
                    """,
                    (folder_key, dir_mtime, actual_fcount, dir_ctime)
                )

            # 4. Immediately auto-tag downloaded file in 0ms offline using cached Pixiv metadata + 63k Danbooru vocab
            #    (raw pixiv_meta:{id} also remains permanently cached in danbooru_tag_cache!)
            applied_cnt = self._apply_cached_pixiv_tags_offline(cursor, filepath)
            conn.commit()
            if applied_cnt > 0:
                invalidate_tag_stats_cache(self.db_file)

            self.downloaded_files_count += 1
            if folder_key:
                self.affected_artists.add(folder_key)
            _safe_emit(self.signals.file_saved, filepath, folder_key, str(artist_name or ""))
        except Exception as e:
            logging.error(f"Error registering downloaded file {filepath} in DB: {e}")

    def _apply_cached_pixiv_tags_offline(self, cursor, filepath):
        """
        Immediately classifies cached Pixiv tags for `filepath` in 0ms offline using
        the 63k local Danbooru vocabulary + xRestrict rating and writes them to `file_tags`.
        Zero extra HTTP requests; preserves raw `pixiv_meta:{id}` in `danbooru_tag_cache`.
        """
        try:
            pinfo = parse_pixiv_filename_info(os.path.basename(filepath))
            pid = pinfo.get("illust_id")
            if not pid:
                return 0

            meta = self._cached_meta_by_id.get(pid)
            if not isinstance(meta, dict):
                cached = DanbooruTagResolverWorker._load_cache_entries(cursor, [f"pixiv_meta:{pid}"])
                entry = cached.get(f"pixiv_meta:{pid}")
                if entry and isinstance(entry[0], dict):
                    meta = entry[0]
            if not isinstance(meta, dict) or meta.get("status") != "ok":
                return 0

            if self._local_vocab is None:
                self._local_vocab = load_local_danbooru_vocab()
            vocab = self._local_vocab or {"characters": set(), "series": set(), "general": set(), "ips": {}}
            local_ips = vocab.get("ips", {})
            series_phrase_map = vocab.get("series_phrase_to_tag")

            from pixkura.data.query_parser import NSFW_EXPLICIT_TAGS, SENSITIVE_ECCHI_TAGS
            explicit_set = set(NSFW_EXPLICIT_TAGS)
            sensitive_set = set(SENSITIVE_ECCHI_TAGS)

            raw_tags_list = [t for t in (meta.get("tags") or ()) if isinstance(t, dict)]
            # Batch-lookup any cached CJK character / series mappings already in danbooru_tag_cache (0 HTTP, <1ms)
            cache_lookup_keys = []
            for t in raw_tags_list:
                rt = str(t.get("tag") or "").strip()
                if rt and not rt.isascii():
                    cache_lookup_keys.append(f"cjk:{rt}")
                    cache_lookup_keys.append(f"cjk_series:{rt}")
            cjk_cache = (
                DanbooruTagResolverWorker._load_cache_entries(cursor, cache_lookup_keys)
                if cache_lookup_keys else {}
            )

            chars, seen_c = [], set()
            series, seen_s = [], set()
            general, seen_g = [], set()
            has_original = False
            raw_r18 = int(meta.get("x_restrict") or 0) >= 1

            # Pass 1: Pre-scan OC/original markers & series across all tags so tag ordering never matters
            pre_series = set()
            for t in raw_tags_list:
                raw0 = str(t.get("tag") or "").strip()
                en0 = str(t.get("en") or "").strip()
                if is_pixiv_original_tag(raw0, en0):
                    has_original = True
                    continue
                off0 = classify_pixiv_tag_offline(raw0, en0, vocab)
                if off0 is not None and off0[0] == 3:
                    pre_series.add(off0[1])
                elif raw0 and not raw0.isascii():
                    cs0 = cjk_cache.get(f"cjk_series:{raw0}")
                    if cs0 and cs0[0]:
                        pre_series.add(str(cs0[0]))
                    tc0 = extract_character_candidates_from_title(raw0, series_phrase_map=series_phrase_map)
                    for sh0 in tc0.get("series_hints") or ():
                        if sh0:
                            pre_series.add(sh0)

            for t in raw_tags_list:
                raw = str(t.get("tag") or "").strip()
                en = str(t.get("en") or "").strip()
                raw_low = raw.lower()
                if raw_low in ("r-18", "r-18g", "r18", "r18g"):
                    raw_r18 = True
                    continue
                if is_pixiv_original_tag(raw, en):
                    has_original = True
                    continue

                off_hit = classify_pixiv_tag_offline(raw, en, vocab)
                if off_hit is not None:
                    off_cat, off_tag = off_hit
                    if off_cat == 4:
                        if not is_false_generic_franchise_char(raw, en, off_tag, has_original, pre_series, local_ips):
                            if off_tag not in seen_c:
                                seen_c.add(off_tag)
                                chars.append(off_tag)
                            continue
                    elif off_cat == 3 and off_tag not in seen_s:
                        seen_s.add(off_tag)
                        series.append(off_tag)
                        continue
                    elif off_cat == 0 and off_tag not in seen_g:
                        seen_g.add(off_tag)
                        general.append(off_tag)
                        continue

                # Check already-cached CJK series/character entries + offline series phrase map (0ms, 0 HTTP)
                if raw and not raw.isascii():
                    cs_hit = cjk_cache.get(f"cjk_series:{raw}")
                    if cs_hit and cs_hit[0]:
                        s_tag = str(cs_hit[0])
                        if s_tag not in seen_s:
                            seen_s.add(s_tag)
                            series.append(s_tag)
                        continue
                    tc = extract_character_candidates_from_title(raw, series_phrase_map=series_phrase_map)
                    if tc.get("series_hints"):
                        for sh in tc["series_hints"]:
                            if sh and sh not in seen_s:
                                seen_s.add(sh)
                                series.append(sh)
                        continue
                    cc_hit = cjk_cache.get(f"cjk:{raw}")
                    if cc_hit and cc_hit[0]:
                        c_tag = str(cc_hit[0])
                        if not is_false_generic_franchise_char(raw, en, c_tag, has_original, pre_series, local_ips):
                            if c_tag not in seen_c:
                                seen_c.add(c_tag)
                                chars.append(c_tag)
                            continue

                g_tag = normalize_pixiv_tag_to_general(raw, en)
                if g_tag and g_tag not in seen_g:
                    seen_g.add(g_tag)
                    general.append(g_tag)

            # 0ms offline title fallback for series / character hints if Pixiv tags missed them
            title_txt = str(meta.get("title") or pinfo.get("title") or "").strip()
            if title_txt:
                cand = extract_character_candidates_from_title(title_txt, series_phrase_map=series_phrase_map)
                if cand.get("is_original"):
                    has_original = True
                for sh in cand.get("series_hints") or ():
                    if sh and sh not in seen_s:
                        seen_s.add(sh)
                        series.append(sh)
                if not chars:
                    active_s = list(series)
                    for grp in cand.get("latin_groups") or ():
                        mw = resolve_multiword_latin_group_offline(grp, active_s, vocab)
                        if mw and mw not in seen_c:
                            seen_c.add(mw)
                            chars.append(mw)
                    for sc in resolve_single_and_series_latin_offline(cand.get("single_latin_words") or [], active_s, vocab):
                        if sc not in seen_c:
                            seen_c.add(sc)
                            chars.append(sc)

            # Auto-enrich series from local PixAI ips map for matched characters
            for c in chars:
                for ip in local_ips.get(c, ()):
                    if ip and ip not in seen_s:
                        seen_s.add(ip)
                        series.append(ip)

            if has_original and not series:
                seen_s.add("original")
                series.append("original")

            if raw_r18 or any(g in explicit_set for g in general):
                rating = "explicit"
            elif any(g in sensitive_set for g in general):
                rating = "sensitive"
            else:
                rating = "general"

            rows = []
            for c in chars:
                rows.append((filepath, c, 4, 0.98))
            for s in series:
                rows.append((filepath, s, 3, 0.98))
            for g in general:
                rows.append((filepath, g, 0, 0.90))
            rows.append((filepath, rating, 5, 0.95))

            cursor.executemany(
                "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                rows
            )

            parts = []
            if chars:
                parts.append(", ".join(chars[:3]))
            if series:
                parts.append(f"[{', '.join(series[:2])}]")
            parts.append(f"rating:{rating}")
            _safe_emit(
                self.signals.log,
                f"   🏷️ Auto-tagged: {' '.join(parts)} ({len(rows)} tags, 0ms offline)"
            )
            return len(rows)
        except Exception as e:
            logging.debug(f"Could not auto-tag downloaded file {filepath}: {e}")
            return 0

    def _cache_pixiv_illust_meta(self, ill_id, body):
        """
        Zero-extra-request tag cache: extracts tags, English translations, xRestrict (R-18),
        aiType, and title from the /ajax/illust/{id}?lang=en JSON already fetched during download
        and persists it into `danbooru_tag_cache` (`pixiv_meta:{id}`) for instant 0ms reuse
        by MasterCascadeTagWorker without ever querying Pixiv again.
        """
        pid = str(ill_id or "").strip()
        if not pid.isdigit() or not isinstance(body, dict):
            return 0
        try:
            raw_tags = (body.get("tags") or {}).get("tags") or []
            parsed_tags = []
            for t in raw_tags:
                if not isinstance(t, dict):
                    continue
                t_name = str(t.get("tag") or "").strip()
                if not t_name:
                    continue
                en_val = str((t.get("translation") or {}).get("en") or "").strip()
                parsed_tags.append({"tag": t_name, "en": en_val})

            payload = {
                "status": "ok",
                "illust_id": pid,
                "title": str(body.get("illustTitle") or "").strip(),
                "x_restrict": int(body.get("xRestrict") or 0),
                "ai_type": int(body.get("aiType") or 0),
                "tags": parsed_tags,
            }
            self._cached_meta_by_id[pid] = payload
            conn = get_thread_local_conn(self.db_file, timeout=10.0)
            cursor = conn.cursor()
            DanbooruTagResolverWorker._ensure_cache_table(cursor)
            DanbooruTagResolverWorker._save_cache_entries(conn, cursor, {f"pixiv_meta:{pid}": payload})
            return len(parsed_tags)
        except Exception as e:
            logging.debug(f"Could not cache Pixiv tags during download for {pid}: {e}")
            return 0

    def process_ugoira(self, ill_id, headers, dest_dir, filename_prefix, artist_id=None, artist_name=None):
        meta_url = f"https://www.pixiv.net/ajax/illust/{ill_id}/ugoira_meta"
        temp_zip = None
        pil_frames = []
        durations = []
        r = None
        try:
            self.interruptible_sleep(random.uniform(0.4, 0.9))
            if not self.running:
                return False
            req_headers = headers.copy()
            req_headers['Referer'] = f"https://www.pixiv.net/artworks/{ill_id}"
            req = self._get_requester()
            r = req.get(meta_url, headers=req_headers, timeout=15)
            if not self._check_http_safety(r.status_code, f"ugoira_meta {ill_id}"):
                return False
            if r.status_code != 200:
                if r.status_code == 404:
                    if not self.cookie:
                        _safe_emit(self.signals.log, "   ❌ Failed to fetch Ugoira metadata (HTTP 404): This artwork is likely R-18 / restricted. Pixiv requires a valid PHPSESSID cookie to download R-18 works.")
                    else:
                        _safe_emit(self.signals.log, "   ❌ Failed to fetch Ugoira metadata (HTTP 404): Artwork not found or inaccessible. If this is an R-18 work, please verify your PHPSESSID is valid and R-18 display is enabled in Pixiv Settings.")
                else:
                    _safe_emit(self.signals.log, f"   ❌ Failed to fetch Ugoira metadata (HTTP {r.status_code})")
                return False
            data = r.json()
            if data.get('error'):
                msg = data.get('message')
                self._check_api_error_safety(msg, f"ugoira_meta {ill_id}")
                _safe_emit(self.signals.log, f"   ❌ Ugoira API error: {msg}")
                return False
        
            body = data.get('body', {})
            zip_url = body.get('src')
            frames = body.get('frames', [])
            if not zip_url or not frames:
                _safe_emit(self.signals.log, "   ❌ Ugoira metadata is incomplete (missing zip src or frames)")
                return False

            if len(frames) > MAX_UGOIRA_FRAMES:
                _safe_emit(self.signals.log, f"   ⚠️ Ugoira has too many frames ({len(frames)}), truncating to {MAX_UGOIRA_FRAMES}.")
                frames = frames[:MAX_UGOIRA_FRAMES]

            mp4_filename = f"{filename_prefix}.mp4"
            mp4_filepath = os.path.join(dest_dir, mp4_filename)
            gif_filepath = os.path.join(dest_dir, f"{filename_prefix}.gif")
        
            temp_zip = os.path.join(dest_dir, f"temp_{ill_id}.zip")
            _safe_emit(self.signals.log, "   📥 Downloading Ugoira zip file...")
            if not self.download_image(zip_url, temp_zip):
                _safe_emit(self.signals.log, "   ❌ Failed to download Ugoira zip file")
                if os.path.exists(temp_zip): os.remove(temp_zip)
                return False
        
            _safe_emit(self.signals.log, "   🔄 Converting Ugoira ZIP to MP4 video...")
            total_uncompressed = 0
            with zipfile.ZipFile(temp_zip, 'r') as z:
                for frame_info in frames:
                    if not self.running: break
                    frame_file = frame_info.get('file')
                    delay = frame_info.get('delay', 100)
                    try:
                        zinfo = z.getinfo(frame_file)
                        if zinfo.file_size > MAX_UGOIRA_FRAME_BYTES:
                            _safe_emit(self.signals.log, f"   ⚠️ Skipping oversized Ugoira frame ({zinfo.file_size} bytes)")
                            continue
                        total_uncompressed += zinfo.file_size
                        if total_uncompressed > MAX_UGOIRA_TOTAL_BYTES:
                            _safe_emit(self.signals.log, "   ⚠️ Ugoira archive exceeded safe memory limit, stopping frame extraction.")
                            break
                    except KeyError:
                        continue
                    with z.open(frame_file) as f:
                        img = Image.open(io.BytesIO(f.read()))
                        pil_frames.append(img.convert('RGB'))
                        durations.append(delay)
        
            if not self.running:
                if os.path.exists(temp_zip):
                    try: os.remove(temp_zip)
                    except Exception: pass
                return False

            saved_path = None
            if pil_frames:
                os.makedirs(os.path.dirname(mp4_filepath), exist_ok=True)
                if convert_frames_to_mp4(pil_frames, durations, mp4_filepath):
                    saved_path = mp4_filepath
                    _safe_emit(self.signals.log, f"   ✅ Saved Ugoira as MP4: {mp4_filename}")
                else:
                    # Fallback to GIF only if OpenCV MP4 encoding is unavailable
                    pil_frames[0].save(
                        gif_filepath,
                        save_all=True,
                        append_images=pil_frames[1:],
                        duration=durations,
                        loop=0
                    )
                    saved_path = gif_filepath
                    _safe_emit(self.signals.log, f"   ✅ Saved Ugoira as GIF (fallback): {os.path.basename(gif_filepath)}")
                self.register_file_in_db(saved_path, artist_id, artist_name)
            if os.path.exists(temp_zip):
                os.remove(temp_zip)
            return saved_path is not None
        except Exception as e:
            _safe_emit(self.signals.log, f"   ❌ Error processing Ugoira: {e}")
            if temp_zip and os.path.exists(temp_zip):
                try: os.remove(temp_zip)
                except Exception: pass
            return False
        finally:
            if r is not None:
                try: r.close()
                except Exception: pass
            if temp_zip and os.path.exists(temp_zip):
                try: os.remove(temp_zip)
                except Exception: pass
            if pil_frames:
                for f_img in pil_frames:
                    try: f_img.close()
                    except Exception: pass
                pil_frames.clear()
            durations.clear()
            import gc
            gc.collect()

    def get_illust_pages(self, ill_id, headers, ill_body):
        page_count = ill_body.get('pageCount', 1)
        if page_count > 1:
            self.interruptible_sleep(random.uniform(0.4, 0.9))
            if not self.running:
                return []
            pages_url = f"https://www.pixiv.net/ajax/illust/{ill_id}/pages"
            r = None
            try:
                req = self._get_requester()
                r = req.get(pages_url, headers=headers, timeout=15)
                if not self._check_http_safety(r.status_code, f"illust pages {ill_id}"):
                    return []
                if r.status_code == 200:
                    data = r.json()
                    if data.get('error'):
                        self._check_api_error_safety(data.get('message'), f"illust pages {ill_id}")
                        return []
                    pages = data.get('body', [])
                    if pages:
                        return pages
            except Exception as e:
                _safe_emit(self.signals.log, f"   ⚠️ Failed to fetch pages details for Illust {ill_id}: {e}")
            finally:
                if r is not None:
                    try: r.close()
                    except Exception: pass
    
        # Fallback to single page urls.original
        orig_url = ill_body.get('urls', {}).get('original')
        if orig_url:
            return [{"urls": {"original": orig_url}}]
        return []

    @pyqtSlot()
    def run(self):
        import requests.adapters
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=3)
        self.session.mount('https://', adapter)
        self.session.mount('http://', adapter)
        try:
            self._do_download()
        finally:
            if self.session is not None:
                try:
                    self.session.close()
                except Exception:
                    pass
                self.session = None

    def _do_download(self):
        req = self._get_requester()
        headers = {
            'User-Agent': self.PIXIV_USER_AGENT,
            'Referer': 'https://www.pixiv.net/',
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'en-US,en;q=0.9',
        }
        if self.cookie:
            clean_cookie = self.cookie.strip()
            if clean_cookie.lower().startswith("phpsessid="):
                clean_cookie = clean_cookie.split("=", 1)[1].strip()
            clean_cookie = clean_cookie.strip("; \"'")
            if clean_cookie:
                if self.session is not None:
                    # Scope cookie strictly to .pixiv.net so it NEVER leaks to i.pximg.net or external redirects
                    self.session.cookies.set('PHPSESSID', clean_cookie, domain='.pixiv.net', path='/')
                else:
                    headers['Cookie'] = f"PHPSESSID={clean_cookie}"
                _safe_emit(self.signals.log, "🔑 Using PHPSESSID cookie (scoped strictly to .pixiv.net).")
    
        if self.mode == 'ILLUST':
            _safe_emit(self.signals.log, f"🔍 Fetching illust metadata for ID: {self.target_id}...")
            url = f"https://www.pixiv.net/ajax/illust/{self.target_id}?lang=en"
            r = None
            try:
                r = req.get(url, headers=headers, timeout=10)
                if not self._check_http_safety(r.status_code, f"illust {self.target_id}"):
                    _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                    return
                if r.status_code != 200:
                    _safe_emit(self.signals.finished, False, f"HTTP Error {r.status_code} when fetching illust data.")
                    return
                data = r.json()
                if data.get('error'):
                    msg = data.get('message', 'Unknown error')
                    if not self._check_api_error_safety(msg, f"illust {self.target_id}"):
                        _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                        return
                    _safe_emit(self.signals.finished, False, f"Pixiv API Error: {msg}")
                    return
            except Exception as e:
                _safe_emit(self.signals.finished, False, str(e))
                return
            finally:
                if r is not None:
                    try: r.close()
                    except Exception: pass

            try:
            
                body = data.get('body', {})
                cached_tag_cnt = self._cache_pixiv_illust_meta(self.target_id, body)
                if cached_tag_cnt > 0:
                    _safe_emit(self.signals.log, f"🏷️ Cached {cached_tag_cnt} Pixiv tags for ID {self.target_id} (0 extra requests)")
                raw_uid = body.get('userId')
                artist_id = str(raw_uid) if (raw_uid is not None and str(raw_uid).isdigit()) else "unknown"
                artist_name = body.get('userName', 'Unknown Artist')
                artist_folder = artist_id
            
                title = body.get('illustTitle', '')
                clean_title = self._sanitize_title(title)
            
                illust_type = body.get('illustType')
                dest_dir = os.path.join(self.output_dir, artist_folder)
                x_restrict = body.get('xRestrict', 0)
            
                if x_restrict > 0 and not self.cookie:
                    _safe_emit(self.signals.log, "   ⚠️ Warning: This artwork is R-18 / R-18G. Pixiv requires a valid PHPSESSID cookie to download adult content.")
            
                if illust_type == 2:
                    _safe_emit(self.signals.log, f"🎬 Illust ID {self.target_id} is a Ugoira (Animation). Processing...")
                    filename_prefix = f"{self.target_id}_ugoira - {clean_title}" if clean_title else f"{self.target_id}_ugoira"
                    success = self.process_ugoira(self.target_id, headers, dest_dir, filename_prefix, artist_id=artist_id, artist_name=artist_name)
                    if self.safety_abort_reason:
                        _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                        return
                    if not self.running:
                        _safe_emit(self.signals.finished, False, "Download cancelled by user.")
                        return
                    fail_msg = "Ugoira download failed (R-18 works require PHPSESSID cookie)" if (x_restrict > 0 and not self.cookie) else "Ugoira download failed"
                    _safe_emit(self.signals.finished, success, f"Finished downloading Ugoira {self.target_id}" if success else fail_msg)
                    return

                pages = self.get_illust_pages(self.target_id, headers, body)
                if self.safety_abort_reason:
                    _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                    return
                if not self.running:
                    _safe_emit(self.signals.finished, False, "Download cancelled by user.")
                    return
                if not pages and x_restrict > 0 and not self.cookie:
                    _safe_emit(self.signals.log, "   ❌ Cannot download R-18 image files without authentication. Please enter your PHPSESSID cookie in the download dialog.")
                    _safe_emit(self.signals.finished, False, "R-18 work requires PHPSESSID cookie to download.")
                    return
            
                total_pages = len(pages)
                _safe_emit(self.signals.log, f"🎨 Artist: {artist_name} | Found {total_pages} page(s)")
            
                downloaded = 0
                for idx, page in enumerate(pages):
                    if not self.running: break
                    orig_url = page.get('urls', {}).get('original')
                    if not orig_url: continue
                
                    orig_filename = os.path.basename(orig_url)
                    base_name, ext = os.path.splitext(orig_filename)
                    filename = f"{base_name} - {clean_title}{ext}" if clean_title else orig_filename
                    dest_file = os.path.join(dest_dir, filename)
                
                    if os.path.exists(dest_file):
                        _safe_emit(self.signals.log, f"⏭️ File already exists, skipping: {filename}")
                        self.register_file_in_db(dest_file, artist_id, artist_name)
                        downloaded += 1
                        _safe_emit(self.signals.progress, downloaded, total_pages)
                        continue
                
                    _safe_emit(self.signals.log, f"📥 Downloading page {idx+1}/{total_pages}: {filename}...")
                    if self.download_image(orig_url, dest_file):
                        downloaded += 1
                        _safe_emit(self.signals.log, f"✅ Success: {filename}")
                        self.register_file_in_db(dest_file, artist_id, artist_name)
                    _safe_emit(self.signals.progress, downloaded, total_pages)
                
                    if idx < total_pages - 1 and self.running:
                        delay = random.uniform(2.0, 4.0)
                        _safe_emit(self.signals.log, f"💤 Sleeping for {delay:.1f}s (Safe Mode)...")
                        self.interruptible_sleep(delay)
            
                if self.safety_abort_reason:
                    _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                    return
                if not self.running:
                    _safe_emit(self.signals.finished, False, "Download cancelled by user.")
                    return

                _safe_emit(self.signals.finished, True, f"Finished downloading illust {self.target_id}")
            except Exception as e:
                _safe_emit(self.signals.finished, False, str(e))

        elif self.mode == 'ARTIST':
            _safe_emit(self.signals.log, f"🔍 Fetching artist profile for ID: {self.target_id}...")
            url = f"https://www.pixiv.net/ajax/user/{self.target_id}/profile/all"
            r = None
            try:
                r = req.get(url, headers=headers, timeout=15)
                if not self._check_http_safety(r.status_code, f"artist profile {self.target_id}"):
                    _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                    return
                if r.status_code != 200:
                    _safe_emit(self.signals.finished, False, f"HTTP Error {r.status_code} when fetching artist profile.")
                    return
                data = r.json()
                if data.get('error'):
                    msg = data.get('message', 'Unknown error')
                    if not self._check_api_error_safety(msg, f"artist profile {self.target_id}"):
                        _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                        return
                    _safe_emit(self.signals.finished, False, f"Pixiv API Error: {msg}")
                    return
            except Exception as e:
                _safe_emit(self.signals.finished, False, str(e))
                return
            finally:
                if r is not None:
                    try: r.close()
                    except Exception: pass
            
            try:
                body = data.get('body', {})
                illusts = body.get('illusts', {}) or {}
                manga = body.get('manga', {}) or {}
            
                # Sort descending (newest works first)
                illust_ids = sorted(list(illusts.keys()) + list(manga.keys()), key=int, reverse=True)
                total_illusts = len(illust_ids)
            
                if total_illusts == 0:
                    _safe_emit(self.signals.finished, True, "Artist has no illustrations or manga.")
                    return
            
                artist_name = "Artist " + self.target_id
                artist_folder = self.target_id
                dest_dir = os.path.join(self.output_dir, artist_folder)
                _safe_emit(self.signals.log, f"📁 Destination Folder: {dest_dir}")
            
                # Scan destination folder FIRST before making any per-illust API call (0 wasted calls if already synced!)
                downloaded_ids = set()
                if os.path.exists(dest_dir):
                    for fname in os.listdir(dest_dir):
                        ex_id = self._extract_existing_illust_id(fname)
                        if ex_id:
                            downloaded_ids.add(ex_id)
            
                new_illust_ids = [i for i in illust_ids if i not in downloaded_ids]
                total_new = len(new_illust_ids)
            
                _safe_emit(self.signals.log, f"🎨 Found {total_illusts} works total. {total_illusts - total_new} already exist in storage. {total_new} new works to download.")
            
                if total_new == 0:
                    _safe_emit(self.signals.finished, True, "All illustrations of this artist are already downloaded.")
                    return

                # Polite jitter after /profile/all before fetching first artwork metadata
                self.interruptible_sleep(random.uniform(1.5, 2.8))
            
                downloaded_works = 0
                consecutive_errors = 0
            
                for idx, ill_id in enumerate(new_illust_ids):
                    if not self.running: break
                
                    _safe_emit(self.signals.log, f"🖼️ [{idx+1}/{total_new}] Fetching metadata for Illust ID {ill_id}...")
                
                    illust_url = f"https://www.pixiv.net/ajax/illust/{ill_id}?lang=en"
                    r_ill = None
                    try:
                        r_ill = req.get(illust_url, headers=headers, timeout=15)
                        if not self._check_http_safety(r_ill.status_code, f"illust {ill_id}"):
                            break
                        if r_ill.status_code == 200:
                            ill_data = r_ill.json()
                            if ill_data.get('error'):
                                consecutive_errors += 1
                                msg = ill_data.get('message', 'Unknown error')
                                if not self._check_api_error_safety(msg, f"illust {ill_id}"):
                                    break
                                _safe_emit(self.signals.log, f"   ⚠️ Pixiv API error on Illust {ill_id}: {msg}")
                            else:
                                consecutive_errors = 0
                                ill_body = ill_data.get('body', {})
                                if ill_body.get('userName'):
                                    artist_name = ill_body.get('userName')
                                self._cache_pixiv_illust_meta(ill_id, ill_body)
                                illust_type = ill_body.get('illustType')
                                title = ill_body.get('illustTitle', '')
                                clean_title = self._sanitize_title(title)
                                x_restrict = ill_body.get('xRestrict', 0)
                            
                                if illust_type == 2:
                                    filename_prefix = f"{ill_id}_ugoira - {clean_title}" if clean_title else f"{ill_id}_ugoira"
                                    mp4_filepath = os.path.join(dest_dir, f"{filename_prefix}.mp4")
                                    gif_filepath = os.path.join(dest_dir, f"{filename_prefix}.gif")
                                    if os.path.exists(mp4_filepath) or os.path.exists(gif_filepath):
                                        _safe_emit(self.signals.log, f"   ⏭️ Skipping existing Ugoira: {filename_prefix}.mp4")
                                    else:
                                        _safe_emit(self.signals.log, f"   🎬 Illust ID {ill_id} is a Ugoira (Animation). Processing...")
                                        if self.process_ugoira(ill_id, headers, dest_dir, filename_prefix, artist_id=self.target_id, artist_name=artist_name):
                                             downloaded_works += 1
                                        if not self.running:
                                            break
                                
                                    if self.max_limit and downloaded_works >= self.max_limit:
                                        _safe_emit(self.signals.log, f"🛑 Reached download limit of {self.max_limit} works. Stopping.")
                                        _safe_emit(self.signals.finished, True, f"Reached download limit of {self.max_limit} works.")
                                        return
                                else:
                                    pages = self.get_illust_pages(ill_id, headers, ill_body)
                                    if not self.running:
                                        break
                                    if not pages and x_restrict > 0 and not self.cookie:
                                        _safe_emit(self.signals.log, f"   ⚠️ Skipping R-18 Illust ID {ill_id} (Requires PHPSESSID cookie)")
                                    else:
                                        has_downloaded_any_page = False
                                        for p_idx, page in enumerate(pages):
                                            if not self.running: break
                                            orig_url = page.get('urls', {}).get('original')
                                            if not orig_url: continue
                                        
                                            orig_filename = os.path.basename(orig_url)
                                            base_name, ext = os.path.splitext(orig_filename)
                                            filename = f"{base_name} - {clean_title}{ext}" if clean_title else orig_filename
                                            dest_file = os.path.join(dest_dir, filename)

                                            if os.path.exists(dest_file):
                                                 _safe_emit(self.signals.log, f"   ⏭️ Skipping existing: {filename}")
                                                 continue

                                            _safe_emit(self.signals.log, f"   📥 Downloading page {p_idx+1}: {filename}...")
                                            if self.download_image(orig_url, dest_file):
                                                _safe_emit(self.signals.log, f"   ✅ Success: {filename}")
                                                has_downloaded_any_page = True
                                                self.register_file_in_db(dest_file, self.target_id, artist_name)
                                            if not self.running:
                                                break

                                            if p_idx < len(pages) - 1:
                                                self.interruptible_sleep(random.uniform(1.8, 3.5))

                                        if not self.running:
                                            break
                                        if has_downloaded_any_page:
                                            downloaded_works += 1

                                        if self.max_limit and downloaded_works >= self.max_limit:
                                            _safe_emit(self.signals.log, f"🛑 Reached download limit of {self.max_limit} works. Stopping.")
                                            _safe_emit(self.signals.finished, True, f"Reached download limit of {self.max_limit} works.")
                                            return
                        else:
                            consecutive_errors += 1
                            _safe_emit(self.signals.log, f"   ⚠️ HTTP {r_ill.status_code} on Illust {ill_id}")
                    except Exception as e:
                        consecutive_errors += 1
                        _safe_emit(self.signals.log, f"   ❌ Error fetching details for Illust {ill_id}: {e}")
                    finally:
                        if r_ill is not None:
                            try: r_ill.close()
                            except Exception: pass

                    if not self.running:
                        break
                    if consecutive_errors >= self.MAX_CONSECUTIVE_ERRORS:
                        self.safety_abort_reason = tr("wk.dl_abort_consec", count=consecutive_errors)
                        self.running = False
                        _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
                        break
                
                    _safe_emit(self.signals.progress, idx + 1, total_new)
                
                    if idx < total_new - 1 and self.running:
                        if (idx + 1) % 10 == 0:
                            session_delay = random.uniform(15.0, 30.0)
                            _safe_emit(self.signals.log, f"☕ [SESSION BREAK] Sleeping {session_delay:.1f}s to mimic human breaks...")
                            self.interruptible_sleep(session_delay)
                        else:
                            delay = random.uniform(3.0, 5.0)
                            _safe_emit(self.signals.log, f"💤 Sleeping for {delay:.1f}s...")
                            self.interruptible_sleep(delay)
            
                if self.safety_abort_reason:
                    _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                    return
                if not self.running:
                    _safe_emit(self.signals.finished, False, "Download cancelled by user.")
                    return

                _safe_emit(self.signals.finished, True, f"Finished downloading gallery for Artist {self.target_id}")
            except Exception as e:
                _safe_emit(self.signals.finished, False, str(e))

        elif self.mode == 'BOOKMARK':
            limit = 48
            start_p = self.start_page if self.start_page is not None else 1
            offset = (start_p - 1) * limit
            illust_ids = []
            pages_fetched = 0
        
            page_str = f"Page {start_p}"
            if self.end_page is not None:
                page_str += f" to {self.end_page}"
            else:
                page_str += " onwards"
            _safe_emit(self.signals.log, f"🔍 Fetching bookmarks list for User: {self.target_id} ({self.bookmark_rest}) | Range: {page_str}...")
        
            try:
                while self.running:
                    current_page = (offset // limit) + 1
                    if self.end_page is not None and current_page > self.end_page:
                        break
                    
                    url = f"https://www.pixiv.net/ajax/user/{self.target_id}/illusts/bookmarks?tag=&offset={offset}&limit={limit}&rest={self.bookmark_rest}"
                    r = None
                    try:
                        r = req.get(url, headers=headers, timeout=15)
                        if not self._check_http_safety(r.status_code, f"bookmarks page {current_page}"):
                            _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                            return
                        if r.status_code != 200:
                            _safe_emit(self.signals.finished, False, f"HTTP Error {r.status_code} while fetching bookmark offset {offset}")
                            return
                
                        data = r.json()
                        if data.get('error'):
                            msg = data.get('message', 'Unknown error')
                            if not self._check_api_error_safety(msg, f"bookmarks page {current_page}"):
                                _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                                return
                            _safe_emit(self.signals.finished, False, f"Pixiv API Error: {msg}")
                            return
                
                        body = data.get('body', {})
                        works = body.get('works', [])
                        if not works:
                            break  # No more bookmarks
                
                        for work in works:
                            raw_wid = work.get('id')
                            if raw_wid is not None and str(raw_wid).isdigit():
                                illust_ids.append(str(raw_wid))
                    finally:
                        if r is not None:
                            try: r.close()
                            except Exception: pass
                
                    offset += limit
                    pages_fetched += 1
                    _safe_emit(self.signals.log, f"📋 Found {len(illust_ids)} bookmarks so far (Current: Page {current_page})...")
                    if pages_fetched % 15 == 0:
                        b_delay = random.uniform(10.0, 16.0)
                        _safe_emit(self.signals.log, f"☕ [PAGE BREAK] Sleeping {b_delay:.1f}s...")
                        self.interruptible_sleep(b_delay)
                    else:
                        self.interruptible_sleep(random.uniform(2.0, 3.8))
            
                if self.safety_abort_reason:
                    _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                    return
                if not self.running:
                    _safe_emit(self.signals.finished, False, "Download cancelled by user.")
                    return

                total_illusts = len(illust_ids)
                if total_illusts == 0:
                    _safe_emit(self.signals.finished, True, "No bookmarked illustrations found in this range.")
                    return
            
                _safe_emit(self.signals.log, f"🚀 Total bookmarked illustrations collected: {total_illusts}")
            
                # Scan output folders (which are artist folders) to get already downloaded IDs
                downloaded_ids = set()
                if os.path.exists(self.output_dir):
                    for entry in os.listdir(self.output_dir):
                        sub_path = os.path.join(self.output_dir, entry)
                        if os.path.isdir(sub_path) and entry.isdigit():
                            for fname in os.listdir(sub_path):
                                ex_id = self._extract_existing_illust_id(fname)
                                if ex_id:
                                    downloaded_ids.add(ex_id)
            
                # Filter out already downloaded ones BEFORE starting
                new_illust_ids = [i for i in illust_ids if i not in downloaded_ids]
                total_new = len(new_illust_ids)
            
                _safe_emit(self.signals.log, f"🚀 Collected {total_illusts} bookmarks total. {total_illusts - total_new} already exist in storage. {total_new} new works to download.")
            
                if total_new == 0:
                    _safe_emit(self.signals.finished, True, "All bookmarked illustrations are already downloaded.")
                    return
            
                downloaded_works = 0
                consecutive_errors = 0
            
                for idx, ill_id in enumerate(new_illust_ids):
                    if not self.running: break
                
                    _safe_emit(self.signals.log, f"🖼️ [{idx+1}/{total_new}] Fetching metadata for Bookmarked Illust ID {ill_id}...")
                
                    illust_url = f"https://www.pixiv.net/ajax/illust/{ill_id}?lang=en"
                    r_ill = None
                    try:
                        r_ill = req.get(illust_url, headers=headers, timeout=15)
                        if not self._check_http_safety(r_ill.status_code, f"bookmarked illust {ill_id}"):
                            break
                        if r_ill.status_code == 200:
                            ill_data = r_ill.json()
                            if ill_data.get('error'):
                                consecutive_errors += 1
                                msg = ill_data.get('message', 'Unknown error')
                                if not self._check_api_error_safety(msg, f"bookmarked illust {ill_id}"):
                                    break
                                _safe_emit(self.signals.log, f"   ⚠️ Pixiv API error on Bookmarked Illust {ill_id}: {msg}")
                            else:
                                consecutive_errors = 0
                                ill_body = ill_data.get('body', {})
                                self._cache_pixiv_illust_meta(ill_id, ill_body)
                                illust_type = ill_body.get('illustType')
                                raw_uid = ill_body.get('userId')
                                artist_id = str(raw_uid) if (raw_uid is not None and str(raw_uid).isdigit()) else "unknown"
                                artist_name = ill_body.get('userName', 'Unknown Artist')
                                artist_dir = os.path.join(self.output_dir, artist_id)
                            
                                title = ill_body.get('illustTitle', '')
                                clean_title = self._sanitize_title(title)
                                x_restrict = ill_body.get('xRestrict', 0)
                            
                                if illust_type == 2:
                                    filename_prefix = f"{ill_id}_ugoira - {clean_title}" if clean_title else f"{ill_id}_ugoira"
                                    mp4_filepath = os.path.join(artist_dir, f"{filename_prefix}.mp4")
                                    gif_filepath = os.path.join(artist_dir, f"{filename_prefix}.gif")
                                    if os.path.exists(mp4_filepath) or os.path.exists(gif_filepath):
                                        _safe_emit(self.signals.log, f"   ⏭️ Skipping existing Ugoira: {filename_prefix}.mp4")
                                    else:
                                        _safe_emit(self.signals.log, f"   🎬 Bookmarked Illust ID {ill_id} is a Ugoira (Animation). Processing...")
                                        if self.process_ugoira(ill_id, headers, artist_dir, filename_prefix, artist_id=artist_id, artist_name=artist_name):
                                            downloaded_works += 1
                                        if not self.running:
                                            break
                                
                                    if self.max_limit and downloaded_works >= self.max_limit:
                                        _safe_emit(self.signals.log, f"🛑 Reached download limit of {self.max_limit} works. Stopping.")
                                        _safe_emit(self.signals.finished, True, f"Reached download limit of {self.max_limit} works.")
                                        return
                                else:
                                    pages = self.get_illust_pages(ill_id, headers, ill_body)
                                    if not self.running:
                                        break
                                    if not pages and x_restrict > 0 and not self.cookie:
                                        _safe_emit(self.signals.log, f"   ⚠️ Skipping R-18 Bookmarked Illust ID {ill_id} (Requires PHPSESSID cookie)")
                                    else:
                                        has_downloaded_any_page = False
                                        for p_idx, page in enumerate(pages):
                                            if not self.running: break
                                            orig_url = page.get('urls', {}).get('original')
                                            if not orig_url: continue
                                        
                                            orig_filename = os.path.basename(orig_url)
                                            base_name, ext = os.path.splitext(orig_filename)
                                            filename = f"{base_name} - {clean_title}{ext}" if clean_title else orig_filename
                                            dest_file = os.path.join(artist_dir, filename)

                                            if os.path.exists(dest_file):
                                                _safe_emit(self.signals.log, f"   ⏭️ Skipping existing: {filename}")
                                                continue

                                            _safe_emit(self.signals.log, f"   📥 Downloading page {p_idx+1}: {filename}...")
                                            if self.download_image(orig_url, dest_file):
                                                _safe_emit(self.signals.log, f"   ✅ Success: {filename}")
                                                has_downloaded_any_page = True
                                                self.register_file_in_db(dest_file, artist_id, artist_name)
                                            if not self.running:
                                                break

                                            if p_idx < len(pages) - 1:
                                                self.interruptible_sleep(random.uniform(1.8, 3.5))

                                        if not self.running:
                                            break
                                        if has_downloaded_any_page:
                                            downloaded_works += 1

                                        if self.max_limit and downloaded_works >= self.max_limit:
                                            _safe_emit(self.signals.log, f"🛑 Reached download limit of {self.max_limit} works. Stopping.")
                                            _safe_emit(self.signals.finished, True, f"Reached download limit of {self.max_limit} works.")
                                            return
                        else:
                            consecutive_errors += 1
                            _safe_emit(self.signals.log, f"   ⚠️ HTTP {r_ill.status_code} on Bookmarked Illust {ill_id}")
                    except Exception as e:
                        consecutive_errors += 1
                        _safe_emit(self.signals.log, f"   ❌ Error fetching details for Illust {ill_id}: {e}")
                    finally:
                        if r_ill is not None:
                            try: r_ill.close()
                            except Exception: pass

                    if not self.running:
                        break
                    if consecutive_errors >= self.MAX_CONSECUTIVE_ERRORS:
                        self.safety_abort_reason = tr("wk.dl_abort_consec", count=consecutive_errors)
                        self.running = False
                        _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
                        break
                
                    _safe_emit(self.signals.progress, idx + 1, total_new)
                
                    if idx < total_new - 1 and self.running:
                        if (idx + 1) % 10 == 0:
                            session_delay = random.uniform(15.0, 30.0)
                            _safe_emit(self.signals.log, f"☕ [SESSION BREAK] Sleeping {session_delay:.1f}s to mimic human breaks...")
                            self.interruptible_sleep(session_delay)
                        else:
                            delay = random.uniform(3.0, 5.0)
                            _safe_emit(self.signals.log, f"💤 Sleeping for {delay:.1f}s...")
                            self.interruptible_sleep(delay)
            
                if self.safety_abort_reason:
                    _safe_emit(self.signals.finished, False, self.safety_abort_reason)
                    return
                if not self.running:
                    _safe_emit(self.signals.finished, False, "Download cancelled by user.")
                    return

                _safe_emit(self.signals.finished, True, f"Finished downloading bookmarks for User {self.target_id}")
            except Exception as e:
                _safe_emit(self.signals.finished, False, str(e))
