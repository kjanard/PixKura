"""Gallery scanning, thumbnail generation, image loading, and preloading workers."""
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
    is_shutting_down,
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

class FolderCacheScanner(QRunnable):
    def __init__(self, root, db_file, gen_id, force_full=False, deep_check=False):
        super().__init__()
        self.root = root; self.db_file = db_file; self.gen_id = gen_id 
        self.force_full = force_full
        self.deep_check = bool(deep_check)
        self.signals = WorkerSignals(); self.running = True

    @pyqtSlot()
    def run(self):
        # 1. แจ้งเตือนตอนเริ่มอ่านฐานข้อมูล
        _safe_emit(self.signals.api_log, tr("wk.folder_checking_db"))
        
        conn = get_thread_local_conn(self.db_file)
        try:
            cursor = conn.cursor()
            known_names = {}
            try:
                cursor.execute("SELECT artist_id, name FROM artists")
                for row in cursor.fetchall(): known_names[row[0]] = row[1]
            except Exception as e: logging.error(f"Error fetching artists: {e}")

            # Phase 1: Fast Cache Emit - ดึงข้อมูลแคชเดิมขึ้นจอทันที ไม่ให้หน้าจอว่าง
            db_folders_info = {}
            batch = []; batch_size = 200

            if not self.force_full:
                try:
                    cursor.execute('''SELECT t.artist_id, a.name, a.profile_blob, t.image_data, t.folder_mtime, t.file_count, t.folder_ctime 
                                      FROM thumbnails t LEFT JOIN artists a ON t.artist_id = a.artist_id''')
                    rows = cursor.fetchall()
                except sqlite3.OperationalError:
                    cursor.execute('''SELECT t.artist_id, a.name, a.profile_blob, t.image_data, t.folder_mtime, t.file_count, 0 
                                      FROM thumbnails t LEFT JOIN artists a ON t.artist_id = a.artist_id''')
                    rows = cursor.fetchall()

                for row in rows:
                    if not self.running: break
                    aid, name, profile_blob, grid_blob, mtime, fcount, ctime = row

                    db_folders_info[aid] = {
                        'name': name,
                        'profile_blob': profile_blob,
                        'grid_blob': grid_blob,
                        'mtime': mtime or 0.0,
                        'fcount': fcount or 0,
                        'ctime': ctime or 0.0
                    }

                    display_name = f"{name} ({aid})" if name else aid
                    # ส่ง raw blob (JPEG ~10KB) แทน QImage (225KB) เพื่อประหยัด RAM
                    batch.append((aid, display_name, grid_blob, profile_blob, mtime or 0.0, fcount or 0, ctime or 0.0))
                    if len(batch) >= batch_size: 
                        _safe_emit(self.signals.scan_batch, self.gen_id, batch)
                        batch = []

                if batch: 
                    _safe_emit(self.signals.scan_batch, self.gen_id, batch)
                    batch = []

            if not self.running: return

            # Phase 2: ตรวจสอบโฟลเดอร์จริงบนฮาร์ดดิสก์ (Fast stat check ใน <0.05s และสแกนไส้ในเฉพาะโฟลเดอร์ใหม่/เปลี่ยนแปลง หรือเมื่อ deep_check=True)
            _safe_emit(self.signals.api_log, tr("wk.folder_checking_disk"))

            if not self.root or not os.path.isdir(self.root):
                logging.error(f"Root directory inaccessible or missing in FolderCacheScanner: {self.root}")
                _safe_emit(self.signals.api_log, tr("wk.folder_inaccessible_safe", path=self.root))
                _safe_emit(self.signals.scan_finished, self.gen_id, len(db_folders_info))
                return

            root_clean = self.root.rstrip('/\\') if self.root and len(self.root) > 3 else self.root
            real_folder_entries = []
            scan_ok = False
            try:
                with os.scandir(self.root) as it:
                    for f in it:
                        if f.is_dir() and not f.name.startswith('.'):
                            try:
                                fst = f.stat()
                                real_folder_entries.append((f.name, fst.st_mtime, get_file_ctime(fst)))
                            except Exception:
                                real_folder_entries.append((f.name, 0.0, 0.0))
                scan_ok = True
            except Exception as e:
                logging.error(f"Error scanning root dir: {e}")

            if not scan_ok:
                _safe_emit(self.signals.api_log, tr("wk.folder_read_fail_safe", path=self.root))
                _safe_emit(self.signals.scan_finished, self.gen_id, len(db_folders_info))
                return

            real_folders = [x[0] for x in real_folder_entries]
            real_folders_set = set(real_folders)

            # จัดการลบโฟลเดอร์ที่ถูกลบออกจากตาราง thumbnails, file_index, file_thumbnails และ file_tags ทันที
            deleted_aids = [aid for aid in db_folders_info.keys() if aid not in real_folders_set]
            if deleted_aids:
                from pixkura.data.database import build_path_prefix_ranges
                try:
                    for i in range(0, len(deleted_aids), 500):
                        chunk = [(a,) for a in deleted_aids[i:i+500]]
                        cursor.executemany("DELETE FROM thumbnails WHERE artist_id = ?", chunk)
                        for (aid_val,) in chunk:
                            folder_full = os.path.join(root_clean, aid_val)
                            pf_exact_variants = {folder_full, folder_full.replace('\\', '/'), folder_full.replace('/', '\\')}
                            for pf_var in pf_exact_variants:
                                cursor.execute("DELETE FROM file_index WHERE parent_folder = ?", (pf_var,))
                            for p_lo, p_hi in build_path_prefix_ranges(folder_full):
                                cursor.execute(
                                    "DELETE FROM file_index WHERE parent_folder >= ? AND parent_folder < ?",
                                    (p_lo, p_hi)
                                )
                                cursor.execute("DELETE FROM file_thumbnails WHERE path >= ? AND path < ?", (p_lo, p_hi))
                                cursor.execute("DELETE FROM file_tags WHERE path >= ? AND path < ?", (p_lo, p_hi))
                    conn.commit()
                except Exception as e:
                    logging.error(f"Error deleting missing folders: {e}")
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    except Exception:
                        pass
                _safe_emit(self.signals.folders_removed, self.gen_id, deleted_aids)

            # Fast single SQL check to detect any folder whose file_index count drifted from thumbnails.file_count
            file_index_counts = {}
            if not self.force_full and not self.deep_check:
                try:
                    from pixkura.data.database import build_path_prefix_ranges
                    for p_lo, p_hi in build_path_prefix_ranges(self.root):
                        for pf, cnt in cursor.execute(
                            "SELECT parent_folder, COUNT(*) FROM file_index WHERE parent_folder >= ? AND parent_folder < ? GROUP BY parent_folder",
                            (p_lo, p_hi)
                        ):
                            if pf:
                                bname = os.path.basename(pf)
                                file_index_counts[bname] = file_index_counts.get(bname, 0) + cnt
                except Exception:
                    file_index_counts = {}

            new_folders_batch = []
            modified_folders = 0
            new_count = 0
            file_index_inserts = []
            thumbnails_updates = []

            for folder_name, actual_mtime, actual_ctime in real_folder_entries:
                if not self.running: break
                dir_path = os.path.join(root_clean, folder_name)

                # Fast-path skip: if folder exists in DB, mtime unchanged, cover exists, and file_index count matches -> skip opening subdir!
                if (
                    not self.force_full
                    and not self.deep_check
                    and folder_name in db_folders_info
                ):
                    stored_info = db_folders_info[folder_name]
                    stored_fcount = stored_info['fcount']
                    stored_mtime = stored_info['mtime']
                    grid_blob = stored_info['grid_blob']
                    fi_cnt = file_index_counts.get(folder_name, 0) if file_index_counts else stored_fcount
                    if (
                        abs(actual_mtime - stored_mtime) <= 1.0
                        and (grid_blob is not None or stored_fcount == 0)
                        and fi_cnt == stored_fcount
                    ):
                        continue

                # สแกนไฟล์มีเดียภายในโฟลเดอร์นี้ (เฉพาะโฟลเดอร์ใหม่, มีการเปลี่ยนแปลง, ปกหาย, หรือ deep_check)
                media_files = []
                try:
                    with os.scandir(dir_path) as it:
                        for entry in it:
                            if not entry.name.startswith('.'):
                                ext = os.path.splitext(entry.name)[1].lower()
                                if ext in ALL_MEDIA_EXT:
                                    media_files.append(entry)
                except Exception:
                    continue

                actual_fcount = len(media_files)
                dname = f"{known_names[folder_name]} ({folder_name})" if folder_name in known_names else folder_name

                # กรณี A: เป็นโฟลเดอร์ใหม่ (ไม่เคยอยู่ใน DB)
                if folder_name not in db_folders_info:
                    new_count += 1
                    new_folders_batch.append((folder_name, dname, None, None, actual_mtime, actual_fcount, actual_ctime))
                    thumbnails_updates.append((folder_name, None, actual_mtime, actual_fcount, actual_ctime))

                    for entry in media_files:
                        try:
                            est = entry.stat()
                            file_index_inserts.append((entry.path, entry.name, dir_path, est.st_mtime, est.st_size, get_file_ctime(est)))
                        except Exception:
                            pass

                    if len(new_folders_batch) >= batch_size:
                        _safe_emit(self.signals.scan_batch, self.gen_id, new_folders_batch)
                        new_folders_batch = []

                # กรณี B: เป็นโฟลเดอร์เดิม ตรวจสอบว่าไฟล์ภายใน (ไส้ใน) มีการเปลี่ยนแปลงหรือไม่
                else:
                    stored_info = db_folders_info[folder_name]
                    stored_fcount = stored_info['fcount']
                    stored_mtime = stored_info['mtime']
                    grid_blob = stored_info['grid_blob']

                    count_changed = (actual_fcount != stored_fcount)
                    mtime_changed = (abs(actual_mtime - stored_mtime) > 1.0)
                    cover_missing = (grid_blob is None and actual_fcount > 0)
                    fi_drifted = (bool(file_index_counts) and file_index_counts.get(folder_name, 0) != actual_fcount)

                    if count_changed or mtime_changed or cover_missing or fi_drifted:
                        modified_folders += 1

                        # อัปเดตข้อมูลตาราง thumbnails (ถ้า count เปลี่ยน หรือปกหาย ให้เคลียร์ image_data เพื่อให้ ThumbnailGeneratorWorker เจนปกใหม่)
                        new_blob = None if (count_changed or cover_missing) else grid_blob
                        thumbnails_updates.append((folder_name, new_blob, actual_mtime, actual_fcount, actual_ctime))

                        # อัปเดตตาราง file_index ให้ตรงกับไฟล์จริง (ลบทั้งรูปแบบ / และ \ เพื่อไม่ให้เกิดแถวซ้ำ)
                        try:
                            dir_variants = {dir_path, os.path.normpath(dir_path), dir_path.replace('\\', '/')}
                            cursor.executemany("DELETE FROM file_index WHERE parent_folder = ?", [(dv,) for dv in dir_variants])
                            for entry in media_files:
                                try:
                                    est = entry.stat()
                                    file_index_inserts.append((entry.path, entry.name, dir_path, est.st_mtime, est.st_size, get_file_ctime(est)))
                                except Exception:
                                    pass
                        except Exception as e:
                            logging.error(f"Error updating file_index for {dir_path}: {e}")

                        # ส่งสัญญาณแจ้ง UI ให้อัปเดตจำนวนไฟล์และคิวเจนปกทันที (ส่ง new_blob เพื่อไม่ให้โฟลเดอร์ที่มีปกอยู่แล้วถูกส่งเข้าคิวเจนซ้ำ)
                        _safe_emit(self.signals.folder_updated, self.gen_id, folder_name, dname, new_blob, actual_fcount, actual_mtime, actual_ctime)

                # Commit in small chunks (50 folders / 200 files) so switching tabs early never loses synced progress
                if len(thumbnails_updates) >= 50:
                    cursor.executemany(
                        """
                        INSERT INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(artist_id) DO UPDATE SET
                            image_data = CASE
                                WHEN excluded.image_data IS NOT NULL THEN excluded.image_data
                                WHEN thumbnails.image_data IS NOT NULL
                                     AND thumbnails.file_count = excluded.file_count
                                     AND abs(COALESCE(thumbnails.folder_mtime, 0) - COALESCE(excluded.folder_mtime, 0)) <= 1.0
                                     THEN thumbnails.image_data
                                ELSE NULL
                            END,
                            folder_mtime = excluded.folder_mtime,
                            file_count = excluded.file_count,
                            folder_ctime = COALESCE(NULLIF(thumbnails.folder_ctime, 0), excluded.folder_ctime)
                        """,
                        thumbnails_updates
                    )
                    conn.commit()
                    thumbnails_updates = []

                if len(file_index_inserts) >= 200:
                    cursor.executemany("INSERT OR REPLACE INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, ?, ?, ?)", file_index_inserts)
                    conn.commit()
                    file_index_inserts = []

            if new_folders_batch:
                _safe_emit(self.signals.scan_batch, self.gen_id, new_folders_batch)

            if thumbnails_updates:
                cursor.executemany(
                    """
                    INSERT INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(artist_id) DO UPDATE SET
                        image_data = CASE
                            WHEN excluded.image_data IS NOT NULL THEN excluded.image_data
                            WHEN thumbnails.image_data IS NOT NULL
                                 AND thumbnails.file_count = excluded.file_count
                                 AND abs(COALESCE(thumbnails.folder_mtime, 0) - COALESCE(excluded.folder_mtime, 0)) <= 1.0
                                 THEN thumbnails.image_data
                            ELSE NULL
                        END,
                        folder_mtime = excluded.folder_mtime,
                        file_count = excluded.file_count,
                        folder_ctime = COALESCE(NULLIF(thumbnails.folder_ctime, 0), excluded.folder_ctime)
                    """,
                    thumbnails_updates
                )
            if file_index_inserts:
                cursor.executemany("INSERT OR REPLACE INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, ?, ?, ?)", file_index_inserts)
            conn.commit()

            total_folders = len(real_folders)
            _safe_emit(self.signals.scan_finished, self.gen_id, total_folders)
            log_msg = tr("wk.folder_done", total=total_folders, new=new_count, changed=modified_folders, removed=len(deleted_aids))
            _safe_emit(self.signals.api_log, log_msg)

        except Exception as e:
            if not is_shutting_down() and self.running and "closed database" not in str(e).lower() and "interrupted" not in str(e).lower():
                logging.error(f"Error in FolderCacheScanner: {e}")
            try:
                if conn is not None and conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass
        finally:
            try:
                if conn is not None and conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass
        
    def stop(self): self.running = False

class ThumbnailGeneratorWorker(QRunnable):
    def __init__(self, artist_id, folder_path, db_file, gen_id, force_update=False, quick_randomize=False):
        super().__init__()
        self.artist_id = artist_id; self.folder_path = folder_path; self.db_file = db_file
        self.gen_id = gen_id; self.force_update = force_update; self.quick_randomize = quick_randomize; self.signals = WorkerSignals()

    def check_if_cover_incomplete(self, blob, stored_file_count=None):
        try:
            # 1. Count actual media files in folder
            from pixkura.core.config import ALL_MEDIA_EXT
            all_media = [f for f in os.listdir(self.folder_path) if os.path.splitext(f)[1].lower() in ALL_MEDIA_EXT and not f.startswith('.')]
            total_files = len(all_media)
            if total_files == 0:
                return False

            # If folder previously had < 4 files and now has more, regenerate to upgrade 1/2/3 -> 2x2 mosaic
            if stored_file_count is not None and stored_file_count < 4 and total_files > stored_file_count:
                return True

            # 2. Decode the old blob using PIL
            img = Image.open(io.BytesIO(blob))
            if img.size != (240, 240):
                return True # Incorrect size, regenerate

            # 3. Check the 4 quadrants (detects legacy black-empty quadrants for folders with 1-3 files too!)
            empty_quadrants = 0
            pos_boxes = [
                (0, 0, 120, 120),
                (120, 0, 240, 120),
                (0, 120, 120, 240),
                (120, 120, 240, 240)
            ]
            for box in pos_boxes:
                quad = img.crop(box)
                quad_small = quad.resize((10, 10))
                pixels = list(
                    quad_small.get_flattened_data()
                    if hasattr(quad_small, "get_flattened_data")
                    else quad_small.getdata()
                )
                is_empty = True
                for p in pixels:
                    if isinstance(p, tuple) and len(p) >= 3:
                        if abs(p[0] - 30) > 8 or abs(p[1] - 30) > 8 or abs(p[2] - 30) > 8:
                            is_empty = False
                            break
                    else:
                        is_empty = False
                        break
                if is_empty:
                    empty_quadrants += 1

            # Any legacy empty dark quadrant (from old 2x2 template on 1-3 image folders) should upgrade to adaptive full-bleed!
            if empty_quadrants > 0:
                return True
        except Exception:
            return True # If anything fails, regenerate to be safe
        return False

    @pyqtSlot()
    def run(self):
        try:
            conn = get_thread_local_conn(self.db_file)
            try:
                cursor = conn.cursor()
                cursor.execute('SELECT image_data, folder_mtime, file_count FROM thumbnails WHERE artist_id=?', (self.artist_id,))
                row = cursor.fetchone()
                old_blob = row[0] if row else None
                old_mtime = row[1] if row else 0

                try:
                    st = os.stat(self.folder_path)
                    current_mtime = st.st_mtime
                    current_ctime = get_file_ctime(st)
                except OSError:
                    current_mtime = 0.0
                    current_ctime = 0.0

                cursor.execute('SELECT name FROM artists WHERE artist_id=?',(self.artist_id,))
                res = cursor.fetchone()
                name = f"{res[0]} ({self.artist_id})" if (res and res[0]) else self.artist_id

                blob = None
                file_count = 0

                if old_blob and abs(current_mtime - old_mtime) < 1.0 and not self.force_update:
                    is_incomplete = False
                    if self.quick_randomize:
                        is_incomplete = self.check_if_cover_incomplete(old_blob, stored_file_count=(row[2] if row else None))

                    if not is_incomplete:
                        blob = old_blob; file_count = row[2] if row else 0

                if blob is None:
                    # 1. เข้าไปนับและดึงไฟล์มีเดียทั้งหมดในโฟลเดอร์จริงๆ
                    try: 
                        all_media = [f for f in os.listdir(self.folder_path) if os.path.splitext(f)[1].lower() in ALL_MEDIA_EXT and not f.startswith('.')]
                        file_count = len(all_media)
                    except OSError:
                        all_media = []
                        file_count = 0

                    files = all_media

                    # โยนไฟล์ไปทำรูปปกตามปกติ
                    pil = self.composite(self.folder_path, files)
                    if pil:
                        bio = io.BytesIO(); pil.save(bio, 'JPEG', quality=85); blob = bio.getvalue()
                        if is_shutting_down():
                            return
                        try:
                            cursor.execute(
                                'INSERT OR REPLACE INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime) VALUES(?,?,?,?,?)',
                                (self.artist_id, blob, current_mtime, file_count, current_ctime)
                            )
                            conn.commit()
                        except Exception as e:
                            err_low = str(e).lower()
                            if not is_shutting_down() and "closed database" in err_low:
                                # Re-acquire a fresh connection once if Optimize DB closed the old pooled conn mid-composite
                                try:
                                    conn = get_thread_local_conn(self.db_file)
                                    cursor = conn.cursor()
                                    cursor.execute(
                                        'INSERT OR REPLACE INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime) VALUES(?,?,?,?,?)',
                                        (self.artist_id, blob, current_mtime, file_count, current_ctime)
                                    )
                                    conn.commit()
                                except Exception as e2:
                                    if not is_shutting_down() and "closed database" not in str(e2).lower() and "interrupted" not in str(e2).lower():
                                        logging.error(f"Error saving thumbnail for {self.artist_id}: {e2}")
                            elif not is_shutting_down() and "closed database" not in err_low and "interrupted" not in err_low:
                                logging.error(f"Error saving thumbnail for {self.artist_id}: {e}")

            finally:
                pass
            # Emit blob (ไม่ใช่ QImage) — UI จะ decode เฉพาะตอนแสดงผลจริง
            _safe_emit(self.signals.folder_updated, self.gen_id, self.artist_id, name, blob, file_count, current_mtime, current_ctime)
        except Exception as e:
            if not is_shutting_down() and "closed database" not in str(e).lower() and "interrupted" not in str(e).lower():
                logging.error(f"Error: {e}")

    def composite(self, path, files):
        """
        Smart Adaptive Folder Cover (240x240):
          - 1 image  -> Full-bleed 240x240 cover (no empty dark quadrants!)
          - 2 images -> Crisp 2-column split (119x240 | 119x240)
          - 3 images -> Hero left (119x240) + 2 stacked right (119x119 each)
          - 4+ images -> Clean 2x2 mosaic (119x119 each with 2px dark divider)
        """
        if not files:
            return None
        sample_pool = random.sample(files, min(len(files), 8))
        valid_imgs = []
        for f in sample_pool:
            img, ftype = load_media_thumbnail(os.path.join(path, f))
            if ftype == 'ERROR':
                if img is not None:
                    try: img.close()
                    except Exception: pass
                continue
            if img:
                valid_imgs.append(img)
                if len(valid_imgs) >= 4:
                    break
        if not valid_imgs:
            return None

        canvas = Image.new('RGB', (240, 240), (18, 18, 22))
        n = len(valid_imgs)
        try:
            if n == 1:
                img_rgb = make_thumbnail_rgb(valid_imgs[0], (240, 240))
                canvas.paste(ImageOps.fit(img_rgb, (240, 240), Image.Resampling.LANCZOS), (0, 0))
            elif n == 2:
                slots = [((0, 0), (119, 240)), ((121, 0), (119, 240))]
                for img, (pos, sz) in zip(valid_imgs, slots):
                    img_rgb = make_thumbnail_rgb(img, (240, 240))
                    canvas.paste(ImageOps.fit(img_rgb, sz, Image.Resampling.LANCZOS), pos)
            elif n == 3:
                slots = [((0, 0), (119, 240)), ((121, 0), (119, 119)), ((121, 121), (119, 119))]
                for img, (pos, sz) in zip(valid_imgs, slots):
                    img_rgb = make_thumbnail_rgb(img, (240, 240))
                    canvas.paste(ImageOps.fit(img_rgb, sz, Image.Resampling.LANCZOS), pos)
            else:
                slots = [((0, 0), (119, 119)), ((121, 0), (119, 119)), ((0, 121), (119, 119)), ((121, 121), (119, 119))]
                for img, (pos, sz) in zip(valid_imgs[:4], slots):
                    img_rgb = make_thumbnail_rgb(img, (160, 160))
                    canvas.paste(ImageOps.fit(img_rgb, sz, Image.Resampling.LANCZOS), pos)
        finally:
            for img in valid_imgs:
                try: img.close()
                except Exception: pass
        return canvas

class ImageLoaderWorker(QRunnable):
    def __init__(self, path, db_file, gen_id, get_gen_id_fn=None): 
        super().__init__(); self.path = path; self.db_file = db_file; self.gen_id = gen_id; self.signals = WorkerSignals()
        self.get_gen_id_fn = get_gen_id_fn
        self.file_size = 0 # Default

    @pyqtSlot()
    def run(self):
        # [ดักจับ] ถ้ารุ่นบัตรคิวในเครื่องนี้มันเก่ากว่าของแอปหลักแล้ว แปลว่าผู้ใช้เปลี่ยนหน้าหนีไปแล้ว ให้ทิ้งงานนี้ทันทีเพื่อคืน CPU!
        if self.get_gen_id_fn and self.gen_id != self.get_gen_id_fn():
            return

        blob = None; qimg = None; ftype = None
        ext = os.path.splitext(self.path)[1].lower()
        if ext in EXT_VID: ftype = 'VIDEO'
        elif ext in EXT_GIF: ftype = 'GIF'
        elif ext in EXT_ZIP: ftype = 'UGOIRA'

        # 1. Try to fetch from SQLite cache (resilient to locks)
        try:
            conn = get_thread_local_conn(self.db_file, timeout=10.0)
            cursor = conn.cursor()
            cursor.execute("SELECT image_data FROM file_thumbnails WHERE path=?", (self.path,))
            row = cursor.fetchone()
            if row:
                blob = row[0]
                qimg = QImage.fromData(blob)
        except Exception as e:
            logging.debug(f"[workers.py] SQLite Read Error for {self.path}: {e}")

        # 2. If not found in cache, generate it from disk (images, GIFs, Ugoira, and single-frame video)
        if qimg is None or qimg.isNull():
            pil_img = None
            try:
                pil_img, loaded_ftype = load_media_thumbnail(self.path)
                if pil_img is not None:
                    thumb_img = make_thumbnail_rgb(pil_img, (240, 240))
                    bio = io.BytesIO()
                    thumb_img.save(bio, 'JPEG', quality=80)
                    blob = bio.getvalue()
                    qimg = QImage()
                    qimg.loadFromData(blob)

                    # Never permanently cache transient 'ERROR' placeholders into SQLite
                    if blob and loaded_ftype != 'ERROR':
                        try:
                            conn = get_thread_local_conn(self.db_file, timeout=10.0)
                            cursor = conn.cursor()
                            cursor.execute("INSERT OR REPLACE INTO file_thumbnails (path, image_data) VALUES (?, ?)", (self.path, blob))
                            conn.commit()
                        except Exception as e:
                            logging.debug(f"[workers.py] SQLite Write Error for {self.path}: {e}")
            except Exception as e:
                logging.debug(f"[workers.py] Thumbnail Generation Error for {self.path}: {e}")
            finally:
                if pil_img is not None:
                    try: pil_img.close()
                    except Exception: pass

        # 3. Emit the loaded thumbnail
        if qimg and not qimg.isNull():
            _safe_emit(self.signals.image_loaded, self.gen_id, self.path, qimg, ftype)

class StreamScanner(QRunnable):
    def __init__(self, root, db_file, gen_id, use_cache=True, filter_mode='ALL',
                 min_size=None, max_size=None, min_mtime=None, search_keyword=None,
                 tag_filter=None, parsed_query=None, rating_filter='ALL', sync_disk=False,
                 date_field='mtime'):
        super().__init__()
        self.root = root; self.db_file = db_file; self.gen_id = gen_id
        self.use_cache = use_cache; self.filter_mode = filter_mode
        self.sync_disk = bool(sync_disk) or (not use_cache)
        self.min_size = min_size; self.max_size = max_size
        self.min_mtime = min_mtime; self.search_keyword = search_keyword
        self.date_field = 'ctime' if str(date_field).lower() == 'ctime' else 'mtime'
        self.tag_filter = tag_filter
        self.parsed_query = parsed_query
        self.rating_filter = rating_filter or 'ALL'
        self.matched_tag_paths = None
        self.kw_tag_paths = {}
        self.artist_name_map = {}
        self.signals = WorkerSignals(); self.running = True

        if self.parsed_query:
            if self.parsed_query.min_size and (self.min_size is None or self.parsed_query.min_size > self.min_size):
                self.min_size = self.parsed_query.min_size
            if self.parsed_query.max_size and (self.max_size is None or self.parsed_query.max_size < self.max_size):
                self.max_size = self.parsed_query.max_size

    def check_filter(self, filename, filepath=None, fsize=None, fmtime=None, fctime=None):
        ext = os.path.splitext(filename)[1].lower()
        if self.filter_mode == 'PHOTO' and ext not in EXT_IMG: return False
        if self.filter_mode == 'ANIMATE' and ext not in (EXT_GIF | EXT_VID | EXT_ZIP): return False
        if ext not in ALL_MEDIA_EXT: return False

        # Check file type filter from parsed_query (e.g. type:gif, type:png)
        if self.parsed_query and self.parsed_query.file_types:
            clean_ext = ext.lstrip('.')
            if clean_ext not in self.parsed_query.file_types:
                return False

        # Check artist filter from parsed_query (e.g. artist:12345 or artist:ask)
        if self.parsed_query and (self.parsed_query.include_artists or self.parsed_query.exclude_artists) and filepath:
            parent_folder_name = os.path.basename(os.path.dirname(filepath)).lower()
            artist_name = self.artist_name_map.get(parent_folder_name, "")
            for inc_art in self.parsed_query.include_artists:
                art_l = inc_art.lower()
                if not (art_l == parent_folder_name or art_l in parent_folder_name or (artist_name and art_l in artist_name)):
                    return False
            for exc_art in self.parsed_query.exclude_artists:
                art_l = exc_art.lower()
                if art_l == parent_folder_name or art_l in parent_folder_name or (artist_name and art_l in artist_name):
                    return False

        # Check tag/rating/favorite filter (SFW/NSFW, characters, series, tags, is:fav)
        if self.matched_tag_paths is not None and filepath and filepath not in self.matched_tag_paths:
            return False

        # Check text search keyword
        if self.search_keyword and self.search_keyword not in filename.lower():
            return False

        # Check parsed_query keywords (match filename OR tag OR artist name)
        if self.parsed_query and self.parsed_query.keywords:
            fn_lower = filename.lower()
            parent_folder_name = os.path.basename(os.path.dirname(filepath)).lower() if filepath else ""
            artist_name = self.artist_name_map.get(parent_folder_name, "") if parent_folder_name else ""
            for kw in self.parsed_query.keywords:
                matched_in_fn = kw in fn_lower or (artist_name and kw in artist_name)
                matched_in_tags = (filepath is not None and filepath in self.kw_tag_paths.get(kw, set()))
                if not matched_in_fn and not matched_in_tags:
                    return False

        # Get size/date from disk if not provided but filepath is available
        date_val = fctime if self.date_field == 'ctime' else fmtime
        if filepath and (fsize is None or date_val is None):
            need_size = (fsize is None and (self.min_size is not None or self.max_size is not None))
            need_date = (date_val is None and self.min_mtime is not None)
            if need_size or need_date:
                try:
                    st = os.stat(filepath)
                    if need_size: fsize = st.st_size
                    if need_date:
                        date_val = get_file_ctime(st) if self.date_field == 'ctime' else st.st_mtime
                except Exception:
                    return False

        # Apply size filter
        if fsize is not None:
            if self.min_size is not None and fsize < self.min_size: return False
            if self.max_size is not None and fsize > self.max_size: return False
            
        # Apply date filter (mtime or ctime based on self.date_field)
        if date_val is not None:
            if self.min_mtime is not None and date_val < self.min_mtime: return False

        return True

    @pyqtSlot()
    def run(self):
        _safe_emit(self.signals.api_log, tr("wk.stream_scanning"))
        conn = get_thread_local_conn(self.db_file); cursor = conn.cursor()

        # Load artist names for artist: filter and keyword search
        try:
            cursor.execute("SELECT artist_id, name FROM artists WHERE name IS NOT NULL")
            for aid, name in cursor.fetchall():
                if aid and name:
                    self.artist_name_map[str(aid).lower()] = str(name).lower()
        except Exception:
            pass

        # Resolve tag / character / rating / favorite queries via query_parser
        has_query = (
            self.parsed_query is not None or 
            (self.rating_filter and self.rating_filter != 'ALL') or 
            bool(self.tag_filter)
        )
        if has_query:
            try:
                import copy
                from pixkura.data.query_parser import resolve_matching_paths, parse_search_query, SearchQuery
                q = self.parsed_query or SearchQuery()
                if isinstance(q, str):
                    q = parse_search_query(q)
                    self.parsed_query = q

                # Artist filtering is handled directly in check_filter so unindexed disk files also match
                q_for_tags = copy.copy(q)
                q_for_tags.include_artists = []
                q_for_tags.exclude_artists = []

                resolved = resolve_matching_paths(conn, q_for_tags, active_rating=self.rating_filter, active_char=self.tag_filter)
                if resolved is not None:
                    self.matched_tag_paths = resolved

                # Pre-fetch keyword matches from file_tags so user can search tags by plain text
                if q.keywords:
                    for kw in q.keywords:
                        try:
                            cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name = ? OR tag_name LIKE ?",
                                           (kw, f"%{kw}%"))
                            self.kw_tag_paths[kw] = {r[0] for r in cursor.fetchall()}
                        except Exception:
                            pass
            except Exception as e:
                if not is_shutting_down() and self.running and "closed database" not in str(e).lower() and "interrupted" not in str(e).lower():
                    logging.error(f"Error resolving query parser in StreamScanner: {e}")
        elif self.tag_filter:
            try:
                cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name = ? OR tag_name LIKE ?", 
                               (self.tag_filter, f"%{self.tag_filter}%"))
                self.matched_tag_paths = {row[0] for row in cursor.fetchall()}
            except Exception as e:
                logging.error(f"Error filtering by tag: {e}")
                self.matched_tag_paths = set()

        if not self.running:
            return

        # 1. Fetch all files currently in DB under this root (handles drive roots, trailing slashes, emoji, and / vs \)
        db_files = {} # path -> (size, mtime, ctime)
        root_has_index = False
        try:
            from pixkura.data.database import build_path_prefix_ranges
            for search_prefix, search_prefix_upper in build_path_prefix_ranges(self.root):
                try:
                    cursor.execute("SELECT path, size, mtime, ctime FROM file_index WHERE path >= ? AND path < ?", (search_prefix, search_prefix_upper))
                    rows = cursor.fetchall()
                except sqlite3.OperationalError:
                    cursor.execute("SELECT path, size, mtime FROM file_index WHERE path >= ? AND path < ?", (search_prefix, search_prefix_upper))
                    rows = cursor.fetchall()
                if rows:
                    root_has_index = True
                for row in rows:
                    if not self.running:
                        return
                    if self.matched_tag_paths is not None and row[0] not in self.matched_tag_paths:
                        continue
                    db_files[row[0]] = (row[1], row[2], row[3] if len(row) > 3 and row[3] is not None else 0.0)
        except Exception:
            pass

        if not self.running:
            return

        db_norm_map = {os.path.normcase(os.path.normpath(p)): p for p in db_files.keys()}
        seen_on_disk = set()
        new_or_updated = []
        ui_batch = []; batch_size = 500
        emitted_count = 0

        # If using cache and NOT performing a full sync_disk rescan, immediately send cached DB entries
        if self.use_cache and not self.sync_disk:
            db_list = []
            for path, (size, mtime, ctime) in db_files.items():
                if not self.running:
                    return
                if self.check_filter(os.path.basename(path), filepath=path, fsize=size, fmtime=mtime, fctime=ctime):
                    db_list.append((path, size, mtime, ctime))
                    emitted_count += 1
                    if len(db_list) >= batch_size:
                        _safe_emit(self.signals.scan_batch, self.gen_id, db_list)
                        db_list = []
            if db_list and self.running:
                _safe_emit(self.signals.scan_batch, self.gen_id, db_list)

        if not self.running:
            return

        # Fast-path: When searching/filtering/clearing with cache on an already-indexed folder,
        # return immediately from SQLite instead of walking 270k+ files on HDD every time.
        # Disk walk only runs on explicit Rescan (sync_disk=True) or first-time unindexed folder.
        should_walk_disk = self.sync_disk or (not root_has_index)
        if not should_walk_disk:
            _safe_emit(self.signals.scan_finished, self.gen_id, emitted_count)
            _safe_emit(self.signals.api_log, tr("wk.stream_loaded", count=emitted_count))
            return

        # 2. Walk directory to find additions and modifications (single os.stat per file)
        if not self.root or not os.path.isdir(self.root):
            logging.error(f"Root directory inaccessible or missing in StreamScanner: {self.root}")
            _safe_emit(self.signals.api_log, tr("wk.stream_inaccessible_safe", path=self.root))
            _safe_emit(self.signals.scan_finished, self.gen_id, emitted_count)
            return

        try:
            for r, d, f in os.walk(self.root):
                if not self.running: break
                d[:] = [dirname for dirname in d if not dirname.startswith('.')]
                for file in f:
                    if not self.running: break
                    if file.startswith('.'): continue
                    full_path = os.path.join(r, file)
                    ext = os.path.splitext(file)[1].lower()
                    if ext not in ALL_MEDIA_EXT:
                        continue
                    if self.filter_mode == 'PHOTO' and ext not in EXT_IMG:
                        continue
                    if self.filter_mode == 'ANIMATE' and ext not in (EXT_GIF | EXT_VID | EXT_ZIP):
                        continue
                    try:
                        st = os.stat(full_path)
                        fsize = st.st_size
                        fmtime = st.st_mtime
                        fctime = get_file_ctime(st)
                    except Exception:
                        continue

                    norm_fp = os.path.normcase(os.path.normpath(full_path))
                    canonical_path = full_path if full_path in db_files else db_norm_map.get(norm_fp, full_path)

                    if self.check_filter(file, canonical_path, fsize=fsize, fmtime=fmtime, fctime=fctime):
                        seen_on_disk.add(canonical_path)

                        in_db = canonical_path in db_files
                        if not in_db:
                            new_or_updated.append((canonical_path, fsize, fmtime, fctime, r))
                            ui_batch.append((canonical_path, fsize, fmtime, fctime))
                        else:
                            db_size, db_mtime, db_ctime = db_files[canonical_path]
                            if abs(fsize - db_size) > 0.01 or abs(fmtime - db_mtime) > 1.0:
                                new_or_updated.append((canonical_path, fsize, fmtime, fctime, r))
                            if self.sync_disk or not self.use_cache:
                                ui_batch.append((canonical_path, fsize, fmtime, fctime))

                        if len(ui_batch) >= batch_size:
                            _safe_emit(self.signals.scan_batch, self.gen_id, ui_batch)
                            ui_batch = []

                        if len(new_or_updated) >= batch_size:
                            self.save_batch_to_db(conn, cursor, new_or_updated)
                            new_or_updated = []

            # CRITICAL SAFETY GUARD: If cancelled mid-walk or root disappeared, abort immediately without
            # touching Step 3 (otherwise unseen DB rows would be falsely treated as deleted!).
            if not self.running or not os.path.isdir(self.root):
                return

            if ui_batch:
                _safe_emit(self.signals.scan_batch, self.gen_id, ui_batch)
            if new_or_updated:
                self.save_batch_to_db(conn, cursor, new_or_updated)

            # 3. Clean up deleted files from SQLite index (only when full walk completed without cancellation)
            deleted_paths = []
            seen_on_disk_norm = {os.path.normcase(os.path.normpath(p)) for p in seen_on_disk}
            for path in db_files.keys():
                if not self.running:
                    return
                if (
                    path not in seen_on_disk
                    and os.path.normcase(os.path.normpath(path)) not in seen_on_disk_norm
                    and not os.path.exists(path)
                ):
                    deleted_paths.append((path,))

            if deleted_paths and self.running:
                try:
                    for i in range(0, len(deleted_paths), 500):
                        batch_del = deleted_paths[i:i+500]
                        cursor.executemany("DELETE FROM file_index WHERE path = ?", batch_del)
                        cursor.executemany("DELETE FROM file_thumbnails WHERE path = ?", batch_del)
                        cursor.executemany("DELETE FROM file_tags WHERE path = ?", batch_del)
                    conn.commit()
                except Exception:
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    except Exception:
                        pass

            if not self.running:
                return

            conn.commit()
            total_count = len(seen_on_disk)
            _safe_emit(self.signals.scan_finished, self.gen_id, total_count)
            _safe_emit(self.signals.api_log, tr("wk.stream_done", total=total_count, deleted=len(deleted_paths)))
        finally:
            try:
                if conn is not None and conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass

    def save_batch_to_db(self, conn, cursor, data_tuples):
        try:
            db_data = [(p, os.path.basename(p), parent, mt, s, ct) for p, s, mt, ct, parent in data_tuples]
            cursor.executemany("INSERT OR REPLACE INTO file_index (path, filename, parent_folder, mtime, size, ctime) VALUES (?, ?, ?, ?, ?, ?)", db_data)
            conn.commit()
        except Exception as e:
            logging.error(f"Error saving file_index batch: {e}")
            try:
                if conn is not None and conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass
    def stop(self): self.running = False

class BackgroundThumbnailPreloader(QRunnable):
    def __init__(self, files, db_file, gen_id):
        super().__init__()
        self.files = files  # รับลิสต์ไฟล์ทั้งหมดมา
        self.db_file = db_file
        self.gen_id = gen_id
        self.running = True

    @pyqtSlot()
    def run(self):
        import concurrent.futures

        # 1. กรองหาไฟล์ที่ยังไม่มีแคชโดยตรวจสอบเป็นชุดๆ (Chunked Batch Query) เพื่อประหยัด RAM
        pending_files = []
        try:
            conn = get_thread_local_conn(self.db_file, timeout=10.0)
            cursor = conn.cursor()
            for i in range(0, len(self.files), 500):
                if not self.running: return
                chunk = self.files[i:i+500]
                placeholders = ','.join(['?'] * len(chunk))
                cursor.execute(f"SELECT path FROM file_thumbnails WHERE path IN ({placeholders})", chunk)
                cached_in_chunk = {row[0] for row in cursor.fetchall()}
                for p in chunk:
                    if p not in cached_in_chunk:
                        pending_files.append(p)
        except Exception as e:
            logging.error(f"[BackgroundThumbnailPreloader] Chunk query error: {e}")
            pending_files = list(self.files)

        if not pending_files or not self.running:
            return

        # 3. ฟังก์ชันแปลงปกแยกบน Thread ต่างหาก (ใช้พลัง CPU หลายคอร์)
        def generate_thumbnail(path):
            pil_img = None
            try:
                pil_img, loaded_ftype = load_media_thumbnail(path)
                if pil_img and loaded_ftype != 'ERROR':
                    thumb_img = make_thumbnail_rgb(pil_img, (240, 240))
                    bio = io.BytesIO()
                    thumb_img.save(bio, 'JPEG', quality=80)
                    return path, bio.getvalue()
            except Exception:
                pass
            finally:
                if pil_img is not None:
                    try: pil_img.close()
                    except Exception: pass
            return path, None

        # ใช้ Thread น้อยลงเพื่อไม่แย่ง RAM และ CPU กับการทำงานหลักของ UI
        num_workers = min(3, os.cpu_count() or 2)
        uncommitted = []

        try:
            conn = get_thread_local_conn(self.db_file, timeout=30.0)
            cursor = conn.cursor()

            executor = concurrent.futures.ThreadPoolExecutor(max_workers=num_workers)
            BATCH_CHUNK = 200
            try:
                for b_idx in range(0, len(pending_files), BATCH_CHUNK):
                    if not self.running:
                        break
                    chunk = pending_files[b_idx:b_idx + BATCH_CHUNK]
                    future_to_path = {executor.submit(generate_thumbnail, p): p for p in chunk}

                    for future in concurrent.futures.as_completed(future_to_path):
                        if not self.running:
                            executor.shutdown(wait=False, cancel_futures=True)
                            break

                        try:
                            path, blob = future.result()
                            if blob:
                                cursor.execute("INSERT OR REPLACE INTO file_thumbnails (path, image_data) VALUES (?, ?)", (path, blob))
                                uncommitted.append(path)

                                if len(uncommitted) >= 50:
                                    conn.commit()
                                    uncommitted = []
                        except Exception:
                            pass
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

        finally:
            if uncommitted:
                try:
                    conn.commit()
                except Exception:
                    pass

    def stop(self):
        self.running = False
