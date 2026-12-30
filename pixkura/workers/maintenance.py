"""Maintenance workers: DB optimizer, duplicate finder, dataset exporter, corrupt checker."""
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

class DatabaseOptimizerWorker(QRunnable):
    def __init__(self, db_file):
        super().__init__()
        self.db_file = db_file
        self.signals = WorkerSignals()

    @pyqtSlot()
    def run(self):
        conn = None
        try:
            from pixkura.data.database import cleanup_orphaned_records
            close_all_thread_local_conns()
            cleanup_orphaned_records(self.db_file)
            conn = sqlite3.connect(self.db_file, timeout=60.0)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            _safe_emit(self.signals.api_log, "SUCCESS")
        except Exception as e:
            _safe_emit(self.signals.api_log, f"ERROR: {e}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

class DuplicateScannerSignals(QObject):
    progress = pyqtSignal(int, int, str)
    finished = pyqtSignal(list)

class DuplicateScannerWorker(QRunnable):
    """
    Background Perceptual Hash (dHash) Duplicate & Similar Artwork Scanner.
    Caches 64-bit dHash values in `file_index.dhash` and groups visually identical/similar files.
    """
    def __init__(self, root_path=None, db_file=DB_FILE, max_hamming_distance=4):
        super().__init__()
        self.root_path = root_path
        self.db_file = db_file
        self.max_hamming_distance = max(0, int(max_hamming_distance))
        self.signals = DuplicateScannerSignals()
        self.running = True

    def stop(self):
        self.running = False

    @pyqtSlot()
    def run(self):
        groups = []
        conn = None
        try:
            conn = get_thread_local_conn(self.db_file)
            cursor = conn.cursor()
            files_info = []
            try:
                if self.root_path:
                    from pixkura.data.database import build_path_prefix_ranges
                    ranges = build_path_prefix_ranges(self.root_path)
                    or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
                    params = [v for r in ranges for v in r]
                    cursor.execute(
                        f"SELECT path, size, mtime, dhash FROM file_index WHERE ({or_sql})",
                        params
                    )
                else:
                    cursor.execute("SELECT path, size, mtime, dhash FROM file_index")
                files_info = cursor.fetchall()
            except Exception as e:
                logging.error(f"Error querying file_index for duplicate scan: {e}")

            if not files_info and self.root_path and os.path.exists(self.root_path):
                for dp, _, fns in os.walk(self.root_path):
                    for fn in fns:
                        if not fn.startswith('.') and os.path.splitext(fn)[1].lower() in ALL_MEDIA_EXT:
                            fp = os.path.join(dp, fn)
                            try:
                                st = os.stat(fp)
                                files_info.append((fp, st.st_size, st.st_mtime, None))
                            except OSError:
                                pass

            total = len(files_info)
            if total == 0:
                return

            hashed_items = []
            db_updates = []

            for idx, (path, size, mtime, dhash) in enumerate(files_info):
                if not self.running:
                    break
                if not os.path.exists(path):
                    continue
                if not dhash:
                    pil_img, ftype = load_media_thumbnail(path)
                    if pil_img is not None:
                        try:
                            if ftype != 'ERROR':
                                dhash = compute_dhash(pil_img)
                                if dhash:
                                    db_updates.append((dhash, path))
                        finally:
                            try:
                                pil_img.close()
                            except Exception:
                                pass
                if dhash:
                    hashed_items.append((path, size or 0, mtime or 0.0, dhash))

                if len(db_updates) >= 200:
                    try:
                        cursor.executemany("UPDATE file_index SET dhash = ? WHERE path = ?", db_updates)
                        conn.commit()
                        db_updates = []
                    except Exception:
                        try:
                            if conn.in_transaction:
                                conn.rollback()
                        except Exception:
                            pass

                if (idx + 1) % 25 == 0 or idx + 1 == total:
                    _safe_emit(self.signals.progress, idx + 1, total, os.path.basename(path))

            if db_updates:
                try:
                    cursor.executemany("UPDATE file_index SET dhash = ? WHERE path = ?", db_updates)
                    conn.commit()
                except Exception:
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    except Exception:
                        pass

            if not self.running:
                return

            # Group duplicates
            if self.max_hamming_distance == 0:
                by_hash = {}
                for item in hashed_items:
                    by_hash.setdefault(item[3], []).append(item)
                for h, items in by_hash.items():
                    if len(items) > 1:
                        items.sort(key=lambda x: x[1], reverse=True)
                        groups.append(items)
            else:
                # Bucket first by exact hash, then compare unique hashes
                by_hash = {}
                for item in hashed_items:
                    by_hash.setdefault(item[3], []).append(item)
                unique_hashes = list(by_hash.keys())
                visited = set()
                for i, h1 in enumerate(unique_hashes):
                    if not self.running:
                        break
                    if h1 in visited:
                        continue
                    cluster = list(by_hash[h1])
                    visited.add(h1)
                    for j in range(i + 1, len(unique_hashes)):
                        h2 = unique_hashes[j]
                        if h2 in visited:
                            continue
                        if hamming_distance_hex(h1, h2) <= self.max_hamming_distance:
                            cluster.extend(by_hash[h2])
                            visited.add(h2)
                    if len(cluster) > 1:
                        cluster.sort(key=lambda x: x[1], reverse=True)
                        groups.append(cluster)

            groups.sort(key=lambda g: len(g), reverse=True)
        except Exception as e:
            logging.error(f"Error in DuplicateScannerWorker: {e}")
            groups = []
        finally:
            try:
                if conn is not None and conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass
            _safe_emit(self.signals.finished, groups if self.running else [])

class DatasetExportSignals(QObject):
    progress = pyqtSignal(int, int, str)
    finished = pyqtSignal(int, str)

class DatasetExportWorker(QRunnable):
    """
    Exports selected/filtered artworks to a destination folder:
      - Images + `.txt` Captions (LoRA / Kohya_ss / Colab training)
      - Copy Images Only (`write_captions=False`, untouched `shutil.copy2`)
      - `.txt` Captions Only (`copy_images=False`, `write_captions=True`)
    """
    def __init__(self, file_paths, output_dir, db_file=DB_FILE,
                 min_confidence=0.35, format_spaces=True, prefix_tags="",
                 copy_images=True, include_ratings=False,
                 write_captions=True, exclude_tags=""):
        super().__init__()
        self.file_paths = list(file_paths or [])
        self.output_dir = output_dir
        self.db_file = db_file
        self.min_confidence = float(min_confidence)
        self.format_spaces = bool(format_spaces)
        self.prefix_tags = (prefix_tags or "").strip()
        self.copy_images = bool(copy_images)
        self.include_ratings = bool(include_ratings)
        self.write_captions = bool(write_captions)
        self.exclude_tags = (exclude_tags or "").strip()
        self.signals = DatasetExportSignals()
        self.running = True
        self.was_cancelled = False

    def stop(self):
        self.running = False
        self.was_cancelled = True

    @staticmethod
    def _parse_exclude_set(exclude_tags: str) -> set:
        out = set()
        if not exclude_tags:
            return out
        for tok in exclude_tags.split(","):
            t = tok.strip().lower()
            if not t:
                continue
            out.add(t)
            out.add(t.replace(" ", "_"))
            out.add(t.replace("_", " "))
        return out

    @pyqtSlot()
    def run(self):
        exported = 0
        try:
            if self.copy_images and self.output_dir:
                os.makedirs(self.output_dir, exist_ok=True)
            cursor = None
            if self.write_captions:
                conn = get_thread_local_conn(self.db_file)
                cursor = conn.cursor()

            exclude_set = self._parse_exclude_set(self.exclude_tags)
            total = len(self.file_paths)
            used_names = set()

            for idx, src_path in enumerate(self.file_paths):
                if not self.running:
                    self.was_cancelled = True
                    break
                if not os.path.exists(src_path):
                    continue

                base_name = os.path.basename(src_path)
                stem, ext = os.path.splitext(base_name)
                candidate_stem = stem
                counter = 1
                src_abs_norm = os.path.normcase(os.path.abspath(src_path))
                while True:
                    if candidate_stem.lower() in used_names:
                        candidate_stem = f"{stem}_{counter}"
                        counter += 1
                        continue
                    if self.copy_images:
                        dst_img_cand = os.path.join(self.output_dir, f"{candidate_stem}{ext}")
                        img_collision = (
                            os.path.exists(dst_img_cand)
                            and os.path.normcase(os.path.abspath(dst_img_cand)) != src_abs_norm
                        )
                        txt_collision = (
                            self.write_captions
                            and os.path.exists(os.path.join(self.output_dir, f"{candidate_stem}.txt"))
                        )
                        if img_collision or txt_collision:
                            candidate_stem = f"{stem}_{counter}"
                            counter += 1
                            continue
                    break
                used_names.add(candidate_stem.lower())

                try:
                    if self.copy_images:
                        dst_img_path = os.path.join(self.output_dir, f"{candidate_stem}{ext}")
                        # Preserve original file untouched (non-destructive copy2); skip if source == destination
                        if os.path.normcase(os.path.abspath(dst_img_path)) != src_abs_norm:
                            shutil.copy2(src_path, dst_img_path)
                        txt_path = os.path.join(self.output_dir, f"{candidate_stem}.txt")
                    else:
                        txt_path = os.path.splitext(src_path)[0] + ".txt"

                    if self.write_captions and cursor is not None:
                        cursor.execute(
                            "SELECT tag_name, category, confidence FROM file_tags WHERE path = ? ORDER BY category DESC, confidence DESC",
                            (src_path,)
                        )
                        rows = cursor.fetchall()
                        tags_out = []
                        seen_out = set()
                        if self.prefix_tags:
                            for pt in self.prefix_tags.split(","):
                                p_clean = pt.strip()
                                if p_clean and p_clean.lower() not in seen_out:
                                    seen_out.add(p_clean.lower())
                                    tags_out.append(p_clean)

                        for tag_name, cat, conf in rows:
                            if tag_name in ('__none__', 'favorite') or cat in (10, 99):
                                continue
                            if cat in (5, 9) and not self.include_ratings:
                                continue
                            if conf < self.min_confidence and cat not in (8, 11):
                                continue
                            raw_low = str(tag_name).strip().lower()
                            if exclude_set and (raw_low in exclude_set or raw_low.replace('_', ' ') in exclude_set):
                                continue
                            formatted = tag_name.replace('_', ' ') if self.format_spaces else tag_name
                            fmt_low = formatted.lower()
                            if fmt_low not in seen_out:
                                seen_out.add(fmt_low)
                                tags_out.append(formatted)

                        with open(txt_path, "w", encoding="utf-8") as f:
                            f.write(", ".join(tags_out))

                    exported += 1
                except Exception as e:
                    logging.error(f"Error exporting dataset item {src_path}: {e}")

                _safe_emit(self.signals.progress, idx + 1, total, base_name)
        except Exception as e:
            logging.error(f"Error starting DatasetExportWorker: {e}")
        finally:
            _safe_emit(self.signals.finished, exported, self.output_dir or "")

class CorruptScanSignals(QObject):
    progress = pyqtSignal(int, int, str)   # current, total, filename
    finished = pyqtSignal(list, int)       # [(path, problem), ...], total_checked

class CorruptScannerWorker(QRunnable):
    """
    Read-only media integrity scanner (never modifies, moves, or deletes source files).
    Checks 0-byte files, image header/decode errors (PIL verify + load), ZIP/Ugoira CRC
    integrity (`testzip`), and video first-frame readability (OpenCV).
    """
    def __init__(self, root_path, max_workers=None):
        super().__init__()
        self.root_path = root_path or ""
        self.max_workers = max_workers
        self.signals = CorruptScanSignals()
        self.running = True

    def stop(self):
        self.running = False

    @staticmethod
    def check_file(path: str):
        """Returns a short error description string if `path` appears corrupt/unreadable, else None."""
        try:
            sz = os.path.getsize(path)
            if sz == 0:
                return tr("corrupt.prob_empty")
            ext = os.path.splitext(path)[1].lower()
            if ext in (EXT_IMG | EXT_GIF):
                with Image.open(path) as im:
                    im.verify()
                with Image.open(path) as im:
                    im.load()
            elif ext in EXT_ZIP:
                with zipfile.ZipFile(path, "r") as z:
                    bad_member = z.testzip()
                    if bad_member:
                        return tr("corrupt.prob_zip", member=bad_member)
            elif ext in EXT_VID:
                if _CV2_AVAILABLE and _cv2 is not None:
                    cap = _cv2.VideoCapture(path)
                    try:
                        ok, _ = cap.read()
                    finally:
                        cap.release()
                    if not ok:
                        return tr("corrupt.prob_video")
        except Exception as e:
            return f"{type(e).__name__}: {str(e)[:120]}"
        return None

    @pyqtSlot()
    def run(self):
        bad_files = []
        total_checked = 0
        try:
            if not self.root_path or not os.path.isdir(self.root_path):
                return

            files = []
            for r, d, f in os.walk(self.root_path):
                if not self.running:
                    break
                d[:] = [x for x in d if not x.startswith(".")]
                for name in f:
                    if name.startswith("."):
                        continue
                    if os.path.splitext(name)[1].lower() in ALL_MEDIA_EXT:
                        files.append(os.path.join(r, name))

            total_files = len(files)
            if total_files == 0 or not self.running:
                return

            workers_cnt = self.max_workers
            if not workers_cnt:
                media_type = detect_drive_media_type(self.root_path)
                workers_cnt = 2 if media_type == "HDD" else 4

            lock = threading.Lock()

            def _scan_one(p):
                nonlocal total_checked
                if not self.running:
                    return
                problem = self.check_file(p)
                with lock:
                    total_checked += 1
                    cur = total_checked
                    if problem:
                        bad_files.append((p, problem))
                if cur == 1 or cur % 25 == 0 or cur == total_files:
                    _safe_emit(self.signals.progress, cur, total_files, os.path.basename(p))

            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers_cnt))) as ex:
                list(ex.map(_scan_one, files))
        except Exception as e:
            logging.error(f"CorruptScannerWorker error: {e}")
        finally:
            _safe_emit(self.signals.finished, bad_files, total_checked)
