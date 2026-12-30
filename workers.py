import os
import re
import csv
import json
import ast
import shutil
import tempfile
import sqlite3
import logging
import time
import random
import io
import queue
from collections import deque
import zipfile
import requests
import concurrent.futures
import numpy as np
from PIL import Image, ImageOps
try:
    import cv2 as _cv2  # Fast C++ decode — releases GIL, enables true thread parallelism
    import cv2.utils.logging as _cvlog
    _cvlog.setLogLevel(_cvlog.LOG_LEVEL_SILENT)
    _CV2_AVAILABLE = True
except Exception:
    _cv2 = None
    _CV2_AVAILABLE = False
from PyQt6.QtCore import QObject, QRunnable, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QImage, QColor
from pixivpy3 import AppPixivAPI

from config import (
    DB_FILE, ALL_MEDIA_EXT, EXT_IMG, EXT_GIF, EXT_VID, EXT_ZIP,
    AI_MODELS_DIR, DEFAULT_CHARACTER_THRESHOLD, DEFAULT_GENERAL_THRESHOLD,
    MAX_UGOIRA_FRAME_BYTES, MAX_UGOIRA_TOTAL_BYTES, MAX_UGOIRA_FRAMES,
    load_app_config
)
from utils import (
    load_media_thumbnail, make_thumbnail_rgb, overlay_avatar_on_grid,
    detect_drive_media_type, compute_dhash, hamming_distance_hex, get_file_ctime
)
from danbooru_api import (
    DanbooruClient, GelbooruClient, compute_file_md5, classify_gelbooru_tags,
    parse_pixiv_filename_info,
    extract_character_candidates_from_title, collapse_same_character_tags,
    normalize_pixiv_tag_to_general, fetch_pixiv_public_illust_tags,
    fetch_pixiv_artist_illusts_batch, LATIN_STOPWORDS,
    COMMON_AMBIGUOUS_SINGLE_NAMES, SERIES_PHRASE_STOPWORDS,
    SERIES_PHRASE_BLOCKLIST
)
from database import invalidate_tag_stats_cache

import threading
_thread_local = threading.local()
_conn_lock = threading.Lock()
_all_thread_conns = set()
_conns_by_thread = {}   # (os thread ident, db_file) -> sqlite3.Connection
_CONN_WARN_THRESHOLD = 64
_shutting_down = False


def _safe_emit(signal, *args):
    """Safely emits a Qt signal, ignoring RuntimeError if the underlying QObject was deleted."""
    try:
        signal.emit(*args)
    except RuntimeError:
        pass


def get_thread_local_conn(db_file, timeout=30.0):
    """
    Returns one reusable SQLite connection per (OS thread, db_file).

    NOTE: connections are keyed by `threading.get_ident()` instead of `threading.local()`.
    On Qt QThreadPool threads PyQt creates and destroys the Python thread state on every
    QRunnable.run() call, which wipes every `threading.local` value. A thread-local cache
    therefore never hits there, and each task opened a brand new connection that
    `_all_thread_conns` kept alive forever (3 handles + ~0.4 MB commit per connection,
    ~16 connections/s -> tens of GB of commit charge and 300k+ handles after a few hours).
    The OS thread id is stable across those calls, so pool threads now reuse one connection.
    """
    if _shutting_down:
        raise sqlite3.OperationalError("Application is shutting down")
    key = (threading.get_ident(), db_file)

    with _conn_lock:
        conn = _conns_by_thread.get(key)

    if conn is not None:
        try:
            if not conn.in_transaction:
                conn.execute("SELECT 1")
            return conn
        except sqlite3.Error:
            # Connection was closed or interrupted underneath us (e.g. close_all_thread_local_conns)
            with _conn_lock:
                if _conns_by_thread.get(key) is conn:
                    del _conns_by_thread[key]
                _all_thread_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass
            conn = None

    conn = sqlite3.connect(db_file, timeout=timeout, check_same_thread=False)
    try:
        conn.execute('PRAGMA journal_mode = WAL;')
        conn.execute('PRAGMA synchronous = NORMAL;')
        conn.execute('PRAGMA cache_size = -4000;')
        conn.execute('PRAGMA temp_store = MEMORY;')
        conn.execute('PRAGMA mmap_size = 134217728;')
    except Exception:
        pass
    with _conn_lock:
        if _shutting_down:
            try:
                conn.close()
            except Exception:
                pass
            raise sqlite3.OperationalError("Application is shutting down")
        _conns_by_thread[key] = conn
        _all_thread_conns.add(conn)
        if len(_conns_by_thread) == _CONN_WARN_THRESHOLD:
            logging.warning(
                f"[get_thread_local_conn] {_CONN_WARN_THRESHOLD} cached SQLite connections - possible connection leak"
            )
    return conn


def close_current_thread_conn(db_file):
    """Closes and removes the current OS thread's cached SQLite connection (safe for ephemeral threads)."""
    key = (threading.get_ident(), db_file)
    with _conn_lock:
        conn = _conns_by_thread.pop(key, None)
        if conn is not None:
            _all_thread_conns.discard(conn)
    if conn is not None:
        try:
            if conn.in_transaction:
                conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def close_all_thread_local_conns(shutting_down=False):
    """
    Interrupts and closes all tracked thread-local SQLite connections immediately.
    Calling c.interrupt() aborts any in-flight SQLite query in <1ms so shutdown never hangs.
    """
    global _shutting_down
    if shutting_down:
        _shutting_down = True
    with _conn_lock:
        conns = list(_all_thread_conns)
        _all_thread_conns.clear()
        _conns_by_thread.clear()
    for c in conns:
        try:
            c.interrupt()
        except Exception:
            pass
    for c in conns:
        try:
            c.close()
        except Exception:
            pass
    try:
        if hasattr(_thread_local, "conn"):
            _thread_local.conn = None
    except Exception:
        pass


def convert_frames_to_mp4(pil_frames, durations, mp4_filepath):
    """
    Converts a list of PIL Images and frame durations (in ms) into an MP4 video using OpenCV.
    Handles odd dimensions by padding/resizing to even numbers and preserves variable frame timing.
    Writes to an ASCII temp file first to support Unicode paths on Windows.
    """
    if not _CV2_AVAILABLE or _cv2 is None or not pil_frames:
        return False

    try:
        w, h = pil_frames[0].size
        if w <= 0 or h <= 0:
            return False
        w_even = w + (w % 2)
        h_even = h + (h % 2)

        clean_delays = [max(10, int(d) if d else 100) for d in (durations or [100] * len(pil_frames))]
        if len(clean_delays) < len(pil_frames):
            clean_delays.extend([100] * (len(pil_frames) - len(clean_delays)))

        min_delay = min(clean_delays) if clean_delays else 100
        max_delay = max(clean_delays) if clean_delays else 100

        if max_delay - min_delay <= 5:
            avg_delay = sum(clean_delays) / len(clean_delays)
            fps = min(60.0, max(1.0, 1000.0 / avg_delay))
            frame_repeats = [1] * len(pil_frames)
        else:
            fps = min(60.0, max(10.0, round(1000.0 / min_delay)))
            frame_interval_ms = 1000.0 / fps
            frame_repeats = []
            acc_ms = 0.0
            for d in clean_delays[:len(pil_frames)]:
                acc_ms += d
                rep = max(1, int(round(acc_ms / frame_interval_ms)))
                acc_ms -= rep * frame_interval_ms
                frame_repeats.append(min(rep, 300))

        os.makedirs(os.path.dirname(os.path.abspath(mp4_filepath)), exist_ok=True)
        tmp_mp4 = None
        fd, tmp_mp4 = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)

        writer = None
        for fourcc_str in ('mp4v', 'avc1'):
            try:
                fourcc = _cv2.VideoWriter_fourcc(*fourcc_str)
                vw = _cv2.VideoWriter(tmp_mp4, fourcc, float(fps), (w_even, h_even))
                if vw is not None and vw.isOpened():
                    writer = vw
                    break
            except Exception:
                continue

        if writer is None:
            if os.path.exists(tmp_mp4):
                try:
                    os.remove(tmp_mp4)
                except OSError:
                    pass
            return False

        try:
            for img, rep in zip(pil_frames, frame_repeats):
                if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in getattr(img, 'info', {})):
                    canvas = Image.new('RGB', img.size, (255, 255, 255))
                    rgba = img.convert('RGBA')
                    canvas.paste(rgba, mask=rgba.split()[3])
                    img_rgb = canvas
                else:
                    img_rgb = img.convert('RGB')

                if img_rgb.size != (w_even, h_even):
                    img_rgb = img_rgb.resize((w_even, h_even), Image.Resampling.BILINEAR)

                bgr = np.asarray(img_rgb, dtype=np.uint8)[:, :, ::-1].copy()
                for _ in range(rep):
                    writer.write(bgr)
        finally:
            writer.release()

        if os.path.exists(tmp_mp4) and os.path.getsize(tmp_mp4) > 0:
            if os.path.exists(mp4_filepath):
                try:
                    os.remove(mp4_filepath)
                except OSError:
                    pass
            shutil.move(tmp_mp4, mp4_filepath)
            return True
        else:
            if os.path.exists(tmp_mp4):
                try:
                    os.remove(tmp_mp4)
                except OSError:
                    pass
            return False
    except Exception as e:
        logging.error(f"Error converting Ugoira frames to MP4: {e}")
        _tmp = locals().get("tmp_mp4")
        if _tmp and os.path.exists(_tmp):
            try:
                os.remove(_tmp)
            except OSError:
                pass
        return False


def _cv2_bgr_to_tensor(img, target_size=448, target_dtype=np.float32, nchw=False, preprocess_mode="wd"):
    """Converts an already-decoded 3-channel uint8 BGR image into an AI tagger input tensor."""
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return None

    if preprocess_mode == "pixai":
        rgb = _cv2.cvtColor(img, _cv2.COLOR_BGR2RGB)
        resized = _cv2.resize(rgb, (target_size, target_size), interpolation=_cv2.INTER_LINEAR)
        arr = (resized.astype(np.float32) * (1.0 / 127.5) - 1.0).astype(target_dtype)
        arr = np.transpose(arr, (2, 0, 1))
        return np.expand_dims(arr, axis=0)

    if preprocess_mode == "camie":
        rgb = _cv2.cvtColor(img, _cv2.COLOR_BGR2RGB)
        scale = target_size / max(h, w)
        nw = max(1, int(w * scale))
        nh = max(1, int(h * scale))
        interp = _cv2.INTER_AREA if scale < 1.0 else _cv2.INTER_CUBIC
        resized = _cv2.resize(rgb, (nw, nh), interpolation=interp)
        padded = np.empty((target_size, target_size, 3), dtype=np.uint8)
        padded[:, :] = (124, 116, 104)
        px = (target_size - nw) // 2
        py = (target_size - nh) // 2
        padded[py:py+nh, px:px+nw] = resized
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        arr = ((padded.astype(np.float32) / 255.0 - mean) / std).astype(target_dtype)
        arr = np.transpose(arr, (2, 0, 1))
        return np.expand_dims(arr, axis=0)

    scale = target_size / max(h, w)
    nw = max(1, int(w * scale))
    nh = max(1, int(h * scale))
    resized = _cv2.resize(img, (nw, nh), interpolation=_cv2.INTER_LINEAR)
    padded = np.full((target_size, target_size, 3), 255, dtype=target_dtype)
    px = (target_size - nw) // 2
    py = (target_size - nh) // 2
    padded[py:py+nh, px:px+nw] = resized.astype(target_dtype)

    if nchw:
        padded = np.transpose(padded, (2, 0, 1))
    return np.expand_dims(padded, axis=0)


def _decode_bgr_cv2(path):
    """Decodes an image file via OpenCV with RGBA white-background compositing and grayscale handling."""
    if not _CV2_AVAILABLE or _cv2 is None:
        return None
    raw = np.fromfile(path, dtype=np.uint8)
    img = _cv2.imdecode(raw, _cv2.IMREAD_UNCHANGED)
    if img is None:
        return None

    if img.ndim == 2:
        img = _cv2.cvtColor(img, _cv2.COLOR_GRAY2BGR)
    elif img.ndim == 3 and img.shape[2] == 4:
        if img.dtype == np.uint16:
            img = (img / 256).astype(np.uint8)
        b_ch, g_ch, r_ch, a_ch = _cv2.split(img)
        alpha = a_ch.astype(np.float32) / 255.0
        inv_alpha = 1.0 - alpha
        b = (b_ch.astype(np.float32) * alpha + 255.0 * inv_alpha).astype(np.uint8)
        g = (g_ch.astype(np.float32) * alpha + 255.0 * inv_alpha).astype(np.uint8)
        r = (r_ch.astype(np.float32) * alpha + 255.0 * inv_alpha).astype(np.uint8)
        img = _cv2.merge((b, g, r))
    elif img.ndim == 3 and img.shape[2] > 3:
        img = img[:, :, :3]

    if img.dtype == np.uint16:
        img = (img / 256).astype(np.uint8)
    return img


def decode_image_cv2_for_wd14(path, target_size=448, target_dtype=np.float32, nchw=False, preprocess_mode="wd"):
    """
    Fast C++ OpenCV image decoder & preprocessor for AI Taggers (WD14 / WD v3, PixAI v0.9, Camie v2).
    Properly handles 4-channel RGBA/BGRA transparency (compositing onto a white background)
    and 2D grayscale images, matching WD14Tagger.preprocess_image.
    """
    img = _decode_bgr_cv2(path)
    if img is None:
        return None
    return _cv2_bgr_to_tensor(img, target_size=target_size, target_dtype=target_dtype, nchw=nchw, preprocess_mode=preprocess_mode)


def decode_image_cv2_multi(path, sub_specs):
    """
    Single-decode OpenCV fast-path for heterogeneous ensembles (e.g. All Best 3-in-1):
    Reads and decodes the image from disk ONCE, then produces each sub-model's exact input tensor.
    sub_specs: list of (model_key, target_size, target_dtype, nchw, preprocess_mode).
    Returns dict {model_key: tensor} or None.
    """
    img = _decode_bgr_cv2(path)
    if img is None:
        return None
    result = {}
    for model_key, t_size, t_dtype, is_nchw, p_mode in sub_specs:
        t = _cv2_bgr_to_tensor(img, target_size=t_size, target_dtype=t_dtype, nchw=is_nchw, preprocess_mode=p_mode)
        if t is None:
            return None
        result[model_key] = t
    return result


class WorkerSignals(QObject):
    result = pyqtSignal(int, object) 
    image_loaded = pyqtSignal(int, str, QImage, str)
    api_log = pyqtSignal(str)
    # อัปเกรด Signal นี้ให้ส่งรูป (QImage) กลับมาด้วย
    api_updated = pyqtSignal(str, str, object) 
    scan_batch = pyqtSignal(int, list)
    scan_finished = pyqtSignal(int, int)
    folder_updated = pyqtSignal(int, str, str, object, int, float, float)
    folders_removed = pyqtSignal(int, list)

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
        _safe_emit(self.signals.api_log, "🔍 กำลังตรวจสอบข้อมูลโฟลเดอร์จาก Database...")
        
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
            _safe_emit(self.signals.api_log, "📂 กำลังตรวจสอบการเปลี่ยนแปลงของโฟลเดอร์และไฟล์...")

            if not self.root or not os.path.isdir(self.root):
                logging.error(f"Root directory inaccessible or missing in FolderCacheScanner: {self.root}")
                _safe_emit(self.signals.api_log, f"⚠️ ไม่สามารถเข้าถึงโฟลเดอร์คลังไฟล์ได้: {self.root} (ข้ามการลบข้อมูลเพื่อความปลอดภัย)")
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
                _safe_emit(self.signals.api_log, f"⚠️ อ่านโฟลเดอร์คลังไฟล์ไม่สำเร็จ: {self.root} (ข้ามการลบข้อมูลเพื่อความปลอดภัย)")
                _safe_emit(self.signals.scan_finished, self.gen_id, len(db_folders_info))
                return

            real_folders = [x[0] for x in real_folder_entries]
            real_folders_set = set(real_folders)

            # จัดการลบโฟลเดอร์ที่ถูกลบออกจากตาราง thumbnails, file_index, file_thumbnails และ file_tags ทันที
            deleted_aids = [aid for aid in db_folders_info.keys() if aid not in real_folders_set]
            if deleted_aids:
                from database import build_path_prefix_ranges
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
                    from database import build_path_prefix_ranges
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
            log_msg = f"✅ ตรวจสอบเสร็จสิ้น: {total_folders} โฟลเดอร์ (พบใหม่ {new_count}, มีไฟล์เพิ่ม/ลด {modified_folders}, ลบออก {len(deleted_aids)})"
            _safe_emit(self.signals.api_log, log_msg)

        except Exception as e:
            if not _shutting_down and self.running and "closed database" not in str(e).lower() and "interrupted" not in str(e).lower():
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
            from config import ALL_MEDIA_EXT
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
                except:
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
                    except: 
                        all_media = []
                        file_count = 0

                    files = all_media

                    # โยนไฟล์ไปทำรูปปกตามปกติ
                    pil = self.composite(self.folder_path, files)
                    if pil:
                        bio = io.BytesIO(); pil.save(bio, 'JPEG', quality=85); blob = bio.getvalue()
                        if _shutting_down:
                            return
                        try:
                            cursor.execute(
                                'INSERT OR REPLACE INTO thumbnails (artist_id, image_data, folder_mtime, file_count, folder_ctime) VALUES(?,?,?,?,?)',
                                (self.artist_id, blob, current_mtime, file_count, current_ctime)
                            )
                            conn.commit()
                        except Exception as e:
                            err_low = str(e).lower()
                            if not _shutting_down and "closed database" in err_low:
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
                                    if not _shutting_down and "closed database" not in str(e2).lower() and "interrupted" not in str(e2).lower():
                                        logging.error(f"Error saving thumbnail for {self.artist_id}: {e2}")
                            elif not _shutting_down and "closed database" not in err_low and "interrupted" not in err_low:
                                logging.error(f"Error saving thumbnail for {self.artist_id}: {e}")

            finally:
                pass
            # Emit blob (ไม่ใช่ QImage) — UI จะ decode เฉพาะตอนแสดงผลจริง
            _safe_emit(self.signals.folder_updated, self.gen_id, self.artist_id, name, blob, file_count, current_mtime, current_ctime)
        except Exception as e:
            if not _shutting_down and "closed database" not in str(e).lower() and "interrupted" not in str(e).lower():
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
        _safe_emit(self.signals.api_log, "กำลังสแกนหาไฟล์รูปภาพ/วิดีโอทั้งหมด...")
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
                from query_parser import resolve_matching_paths, parse_search_query, SearchQuery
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
                if not _shutting_down and self.running and "closed database" not in str(e).lower() and "interrupted" not in str(e).lower():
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
            from database import build_path_prefix_ranges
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
            _safe_emit(self.signals.api_log, f"โหลดรายการเสร็จสิ้น พบไฟล์ทั้งหมด {emitted_count:,} ไฟล์")
            return

        # 2. Walk directory to find additions and modifications (single os.stat per file)
        if not self.root or not os.path.isdir(self.root):
            logging.error(f"Root directory inaccessible or missing in StreamScanner: {self.root}")
            _safe_emit(self.signals.api_log, f"⚠️ ไม่สามารถเข้าถึงโฟลเดอร์คลังไฟล์ได้: {self.root} (ข้ามการลบข้อมูลเพื่อความปลอดภัย)")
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
            _safe_emit(self.signals.api_log, f"สแกนเสร็จสิ้น พบไฟล์ทั้งหมด {total_count} ไฟล์ (ลบไฟล์ที่หายไป {len(deleted_paths)} ไฟล์)")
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

# ApiFetcherWorker ไม่ต้องแก้เยอะ เพราะมันทำงานแยกอิสระ แต่เพื่อความเข้ากันได้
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
                            _safe_emit(self.signals.api_log, "🛡️ Pixiv ตอบ HTTP 429/403 — หยุดอัปเดตชื่อทันทีเพื่อป้องกัน IP/บัญชี กรุณาพัก 15–30 นาที")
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
                                _safe_emit(self.signals.api_log, f"ID {aid}: บัญชีถูกลบ/ปิดไปแล้วจาก Pixiv -> บันทึกเป็น [Deleted User]")
                            else:
                                _safe_emit(self.signals.api_log, f"Found: {found_name}")
                        else:
                            _safe_emit(self.signals.api_log, f"ID {aid} not found in Pixiv/Danbooru/Safebooru")
        finally:
            try:
                self.danbooru_client.close()
            except Exception:
                pass

        _safe_emit(self.signals.api_log, "Name Update Finished")

    def stop(self):
        self.running = False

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
            self.safety_abort_reason = (
                f"SAFETY_ABORT (HTTP 429 Rate Limited at {context}): "
                "Pixiv จำกัดความถี่ชั่วคราว — ระบบหยุดทันทีเพื่อป้องกันบัญชีโดนแบน กรุณาพักอย่างน้อย 15–30 นาทีก่อนลองใหม่"
            )
            self.running = False
            _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
            return False
        if status_code == 403:
            self.safety_abort_reason = (
                f"SAFETY_ABORT (HTTP 403 Forbidden at {context}): "
                "Pixiv ปฏิเสธคำขอ (อาจติด Anti-Bot / Cookie ไม่ถูกต้อง) — ระบบหยุดทันทีเพื่อความปลอดภัยของบัญชี"
            )
            self.running = False
            _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
            return False
        if status_code == 401:
            self.safety_abort_reason = (
                f"SAFETY_ABORT (HTTP 401 Unauthorized at {context}): "
                "PHPSESSID Cookie หมดอายุหรือไม่ถูกต้อง — ระบบหยุดทันที กรุณาอัปเดต Cookie ใหม่"
            )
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
            self.safety_abort_reason = (
                f"SAFETY_ABORT (Pixiv API Limit at {context}): {message} — "
                "ระบบหยุดทันทีเพื่อป้องกันบัญชีโดนแบน กรุณาพักอย่างน้อย 15–30 นาทีก่อนลองใหม่"
            )
            self.running = False
            _safe_emit(self.signals.log, f"🛑 {self.safety_abort_reason}")
            return False
        if any(k in msg_low for k in ("please login", "not logged in", "unauthorized", "invalid session")):
            self.safety_abort_reason = (
                f"SAFETY_ABORT (Auth Required at {context}): {message} — "
                "PHPSESSID Cookie หมดอายุหรือไม่ถูกต้อง กรุณาอัปเดต Cookie ใหม่"
            )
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

            from query_parser import NSFW_EXPLICIT_TAGS, SENSITIVE_ECCHI_TAGS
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
                        self.safety_abort_reason = (
                            f"SAFETY_ABORT (Consecutive Errors ×{consecutive_errors}): "
                            "พบข้อผิดพลาดติดต่อกันหลายครั้ง — ระบบหยุดอัตโนมัติเพื่อป้องกันการยิงคำขอซ้ำใส่เซิร์ฟเวอร์ Pixiv"
                        )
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
                        self.safety_abort_reason = (
                            f"SAFETY_ABORT (Consecutive Errors ×{consecutive_errors}): "
                            "พบข้อผิดพลาดติดต่อกันหลายครั้ง — ระบบหยุดอัตโนมัติเพื่อป้องกันการยิงคำขอซ้ำใส่เซิร์ฟเวอร์ Pixiv"
                        )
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

class DatabaseOptimizerWorker(QRunnable):
    def __init__(self, db_file):
        super().__init__()
        self.db_file = db_file
        self.signals = WorkerSignals()

    @pyqtSlot()
    def run(self):
        conn = None
        try:
            from database import cleanup_orphaned_records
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

class AiTagWorkerSignals(QObject):
    progress = pyqtSignal(int, int, str, float, float)  # current, total, filename, fps, eta_seconds
    stage_progress = pyqtSignal(str, str, int, int, int, str, float, float)  # stage_label, unit_label, stage_cur, stage_tot, overall_pct, detail, rate, eta_sec
    item_tagged = pyqtSignal(str, list, list, list, str) # path, chars, series, general, rating
    batch_saved = pyqtSignal(int)                        # total items committed to db
    log = pyqtSignal(str)                                # text log message
    finished = pyqtSignal(int, int, float)               # total_tagged, errors, elapsed_seconds
    paused = pyqtSignal(bool)
    model_loading = pyqtSignal(str)


class AiTaggingWorker(QRunnable):
    """
    High-Performance Multi-threaded Asynchronous AI Tagging Worker (DirectML / CUDA / NPU Accelerated):
    - Producer-Consumer Architecture: Parallel CPU prefetchers decode images and scale tensors in advance
    - DirectML/CUDA/NPU consumer executes back-to-back inference with zero disk I/O idle time
    - Chunked SQLite commits for minimal write lock overhead
    """
    def __init__(self, root_path=None, db_file=DB_FILE, use_gpu=True,
                 use_fp16=True,
                 model_key="wd-v1-4-convnext-v2",
                 storage_mode="auto",
                 char_threshold=DEFAULT_CHARACTER_THRESHOLD,
                 gen_threshold=DEFAULT_GENERAL_THRESHOLD,
                 rescan_existing=False,
                 rescan_unknown_chars=False,
                 batch_size=50, throttle=0.0,
                 inference_batch=16,
                 threshold_mode=None,
                 use_danbooru_fallback=False):
        super().__init__()
        self.root_path = root_path
        self.db_file = db_file
        self.use_gpu = use_gpu
        self.use_fp16 = use_fp16
        self.model_key = model_key or "wd-v1-4-convnext-v2"
        self.storage_mode = storage_mode.lower() if storage_mode else "auto"
        self.char_threshold = char_threshold
        self.gen_threshold = gen_threshold
        self.threshold_mode = threshold_mode
        self.use_danbooru_fallback = bool(use_danbooru_fallback)
        self.rescan_existing = rescan_existing
        self.rescan_unknown_chars = rescan_unknown_chars
        self.batch_size = batch_size
        self.throttle = throttle
        self.inference_batch = max(1, int(inference_batch or 16))
        self.signals = AiTagWorkerSignals()
        self.running = True
        self._user_stopped = False
        self.is_paused = False
        self._pause_cond = threading.Condition()
        self.tagger = None
        self._active_fallback_worker = None
        self._emit_finished = True

    def _cleanup_tagger(self):
        if getattr(self, 'tagger', None) is not None:
            try:
                self.tagger.unload()
            except Exception:
                pass
            self.tagger = None

    def pause(self):
        with self._pause_cond:
            self.is_paused = True
            _safe_emit(self.signals.paused, True)
        if self._active_fallback_worker is not None:
            self._active_fallback_worker.pause()

    def resume(self):
        with self._pause_cond:
            self.is_paused = False
            self._pause_cond.notify_all()
            _safe_emit(self.signals.paused, False)
        if self._active_fallback_worker is not None:
            self._active_fallback_worker.resume()

    def stop(self):
        self._user_stopped = True
        self.running = False
        with self._pause_cond:
            self.is_paused = False
            self._pause_cond.notify_all()
        if self._active_fallback_worker is not None:
            self._active_fallback_worker.stop()

    @pyqtSlot()
    def run(self):
        from tagger import WD14Tagger, get_model_paths
        if not WD14Tagger.is_model_installed(self.model_key):
            _safe_emit(self.signals.log, "⚠️ ไม่พบไฟล์โมเดล AI กรุณาดาวน์โหลดโมเดลก่อนเริ่มสแกน")
            _safe_emit(self.signals.finished, 0, 0, 0.0)
            return

        model_meta = get_model_paths(self.model_key)["meta"]
        precision_label = "FP16 (Turbo)" if (self.use_gpu and self.use_fp16) else "FP32 Standard"
        _safe_emit(self.signals.model_loading, f"กำลังโหลด {model_meta['short_name']} ({precision_label}) เข้า GPU...")
        try:
            tagger = WD14Tagger(model_key=self.model_key, use_gpu=self.use_gpu, use_fp16=self.use_fp16 if self.use_gpu else False)
            tagger.load_model()
            self.tagger = tagger
            _safe_emit(self.signals.log, f"✅ โหลดโมเดล {model_meta['short_name']} สำเร็จ (ทำงานบน: {tagger.active_provider} | {precision_label})")
            if self.threshold_mode in ("recommended", "strict"):
                mode_label = "แนะนำอัตโนมัติ (Recommended)" if self.threshold_mode == "recommended" else "เข้มงวดพิเศษ (Strict)"
                if getattr(tagger, "is_heterogeneous", False):
                    _safe_emit(self.signals.log, f"🎯 เกณฑ์ความมั่นใจ: {mode_label} [ปรับจูนแยกตามแต่ละโมเดลอัตโนมัติ]")
                else:
                    rec_c, rec_g = WD14Tagger.get_recommended_thresholds(self.model_key, mode=self.threshold_mode)
                    _safe_emit(self.signals.log, f"🎯 เกณฑ์ความมั่นใจ: {mode_label} (Character ≥ {rec_c:.2f}, General ≥ {rec_g:.2f})")
            else:
                _safe_emit(self.signals.log, f"🎯 เกณฑ์ความมั่นใจ: กำหนดเอง (Custom ≥ {self.char_threshold:.2f})")
        except Exception as e:
            _safe_emit(self.signals.log, f"❌ โหลดโมเดลไม่สำเร็จ: {e}")
            _safe_emit(self.signals.finished, 0, 1, 0.0)
            return

        conn = get_thread_local_conn(self.db_file)
        cursor = conn.cursor()

        _safe_emit(self.signals.log, "🔍 กำลังค้นหาไฟล์ที่ต้องสแกนแท็ก (Direct Disk Walk)...")
        target_files = []
        try:
            # 1. Determine search folder on disk
            search_folder = self.root_path
            if not search_folder and self.db_file == DB_FILE:
                try:
                    search_folder = load_app_config().get('last_folder')
                except Exception:
                    pass

            # 2. Fast direct disk walk to find all physical media files
            disk_files = []
            if search_folder and os.path.exists(search_folder):
                for dirpath, dirnames, filenames in os.walk(search_folder):
                    for fn in filenames:
                        if not fn.startswith('.') and os.path.splitext(fn)[1].lower() in ALL_MEDIA_EXT:
                            disk_files.append(os.path.join(dirpath, fn))

            # Fallback to file_index table if disk walk found nothing
            if not disk_files:
                if self.root_path:
                    from database import build_path_prefix_ranges
                    ranges = build_path_prefix_ranges(self.root_path)
                    or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
                    params = [v for r in ranges for v in r]
                    cursor.execute(f"SELECT path FROM file_index WHERE ({or_sql}) ORDER BY mtime DESC", params)
                else:
                    cursor.execute("SELECT path FROM file_index ORDER BY mtime DESC")
                disk_files = [row[0] for row in cursor.fetchall()]

            # 3. Filter target files
            if self.rescan_existing:
                target_files = disk_files
                _safe_emit(self.signals.log, f"🔄 โหมดสแกนใหม่ทั้งหมด (Full Re-scan): เตรียมสแกนทับทั้งหมด {len(target_files):,} ไฟล์...")
            elif self.rescan_unknown_chars:
                if self.root_path:
                    from database import build_path_prefix_ranges
                    ranges = build_path_prefix_ranges(self.root_path)
                    or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
                    params = [v for r in ranges for v in r]
                    cursor.execute(
                        f"SELECT DISTINCT path FROM file_tags WHERE ({or_sql}) AND tag_name != '__none__' AND category NOT IN (10, 11, 99)",
                        params
                    )
                    already_tagged_set = {row[0] for row in cursor.fetchall()}
                    cursor.execute(
                        f"SELECT DISTINCT path FROM file_tags WHERE ({or_sql}) AND category = 4 AND tag_name != '__none__'",
                        params
                    )
                    known_char_set = {row[0] for row in cursor.fetchall()}
                else:
                    cursor.execute(
                        "SELECT DISTINCT path FROM file_tags WHERE tag_name != '__none__' AND category NOT IN (10, 11, 99)"
                    )
                    already_tagged_set = {row[0] for row in cursor.fetchall()}
                    cursor.execute(
                        "SELECT DISTINCT path FROM file_tags WHERE category = 4 AND tag_name != '__none__'"
                    )
                    known_char_set = {row[0] for row in cursor.fetchall()}

                known_char_norm = {os.path.normcase(os.path.normpath(p)) for p in known_char_set}
                already_tagged_norm = {os.path.normcase(os.path.normpath(p)) for p in already_tagged_set}
                target_files = [
                    f for f in disk_files
                    if f not in known_char_set and os.path.normcase(os.path.normpath(f)) not in known_char_norm
                ]
                unknown_count = sum(
                    1 for f in target_files
                    if f in already_tagged_set or os.path.normcase(os.path.normpath(f)) in already_tagged_norm
                )
                new_count = len(target_files) - unknown_count
                skipped_count = len(disk_files) - len(target_files)
                _safe_emit(
                    self.signals.log,
                    f"🔍 โหมดทวนหาตัวละคร (Unknown Character Re-scan): เตรียมสแกนทั้งหมด {len(target_files):,} ไฟล์ "
                    f"(ไฟล์ใหม่ {new_count:,} + ภาพที่ไม่ทราบตัวละคร {unknown_count:,} ไฟล์ | "
                    f"ข้าม {skipped_count:,} ภาพที่รู้จักตัวละครอยู่แล้ว)..."
                )
            else:
                if self.root_path:
                    from database import build_path_prefix_ranges
                    ranges = build_path_prefix_ranges(self.root_path)
                    or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
                    params = [v for r in ranges for v in r]
                    cursor.execute(
                        f"SELECT DISTINCT path FROM file_tags WHERE ({or_sql}) AND tag_name != '__none__' AND category NOT IN (5, 9, 10, 11, 99)",
                        params
                    )
                else:
                    cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name != '__none__' AND category NOT IN (5, 9, 10, 11, 99)")
                already_tagged_set = {row[0] for row in cursor.fetchall()}
                already_tagged_norm = {os.path.normcase(os.path.normpath(p)) for p in already_tagged_set}
                target_files = [
                    f for f in disk_files
                    if f not in already_tagged_set and os.path.normcase(os.path.normpath(f)) not in already_tagged_norm
                ]
                skipped_count = len(disk_files) - len(target_files)
                _safe_emit(
                    self.signals.log,
                    f"⚡ โหมดด่วน (Quick Mode): พบไฟล์ใหม่ที่ยังไม่มีแท็ก {len(target_files):,} ไฟล์ "
                    f"(ข้าม {skipped_count:,} ไฟล์ที่มีแท็กแล้ว จากทั้งหมด {len(disk_files):,} ไฟล์)..."
                )

        except Exception as e:
            _safe_emit(self.signals.log, f"❌ เกิดข้อผิดพลาดในการค้นหาไฟล์: {e}")
            _safe_emit(self.signals.finished, 0, 1, 0.0)
            self._cleanup_tagger()
            return

        total_files = len(target_files)
        if total_files == 0:
            _safe_emit(self.signals.log, "✨ ไม่มีไฟล์ใหม่ที่ต้องสแกนแท็กด้วย AI (ไฟล์ทั้งหมดมีแท็กแล้ว)")
            self._cleanup_tagger()
            if self.use_danbooru_fallback and not self._user_stopped:
                _safe_emit(self.signals.log, "🌐 กำลังส่งต่อภาพ Unknown Character ให้ Danbooru Tag Resolver ตรวจสอบ...")
                resolver = DanbooruTagResolverWorker(
                    root_path=self.root_path,
                    db_file=self.db_file,
                    external_signals=self.signals,
                    overall_range=(0, 100),
                )
                self._active_fallback_worker = resolver
                resolved_cnt, err_cnt, elapsed_db = resolver.resolve()
                self._active_fallback_worker = None
                _safe_emit(self.signals.finished, resolved_cnt, err_cnt, elapsed_db)
            elif self._emit_finished:
                _safe_emit(self.signals.finished, 0, 0, 0.0)
            return

        # Storage profile determination & Auto-detect
        sample_path = search_folder or (target_files[0] if target_files else self.root_path)
        detected_media = detect_drive_media_type(sample_path) if sample_path else "UNKNOWN"

        if self.storage_mode == "hdd":
            is_hdd = True
            profile_label = "HDD จานหมุน (Low I/O)"
        elif self.storage_mode == "ssd":
            is_hdd = False
            profile_label = "SSD/NVMe (High Concurrency)"
        else:  # auto
            is_hdd = (detected_media == "HDD")
            profile_label = f"Auto ({'ตรวจพบ HDD จานหมุน' if is_hdd else ('ตรวจพบ SSD' if detected_media == 'SSD' else 'ความเร็วสูง')})"

        if is_hdd:
            # Files in same folder are physically adjacent on HDD → reduces random I/O dramatically
            target_files.sort(key=lambda p: (os.path.dirname(p), p))
            num_prefetchers = min(4, max(2, (os.cpu_count() or 4) // 2))
        else:
            num_prefetchers = min(16, max(8, (os.cpu_count() or 8) * 2))

        # Auto-cap effective batch size for heterogeneous ensembles to prevent VRAM spillover into Shared RAM
        # (Lightweight 2-model Speed Duo allows Batch up to 8; heavy 3-model All Best caps at 4)
        is_heterogeneous = getattr(tagger, "is_heterogeneous", False)
        sub_specs = tagger.get_sub_preprocess_specs() if is_heterogeneous else []
        het_cap = 8 if len(sub_specs) <= 2 else 4
        INFERENCE_BATCH = min(self.inference_batch, het_cap) if is_heterogeneous else self.inference_batch

        _safe_emit(
            self.signals.log,
            f"🚀 เริ่มการสแกน Turbo Batch Pipeline ทั้งหมด {total_files:,} ไฟล์ "
            f"(GPU Batch={INFERENCE_BATCH}{f' [Auto-VRAM Cap {len(sub_specs)} ค่าย]' if is_heterogeneous and self.inference_batch > het_cap else ''} | Storage: {profile_label} [{num_prefetchers} I/O Threads])..."
        )

        start_time = time.time()
        processed_count = 0
        error_count = 0
        batch_tags = []

        # Determine model input size, dtype, preprocess_mode, and NCHW flag dynamically
        preprocess_mode = getattr(tagger, "preprocess_mode", "wd")
        target_size = getattr(tagger, "default_input_size", 448)
        is_nchw = preprocess_mode in ("pixai", "camie")
        if not is_heterogeneous and len(tagger.input_shape) == 4:
            if tagger.input_shape[1] == 3:
                is_nchw = True
                if isinstance(tagger.input_shape[2], int) and tagger.input_shape[2] > 3:
                    target_size = tagger.input_shape[2]
            elif isinstance(tagger.input_shape[1], int) and tagger.input_shape[1] > 3:
                target_size = tagger.input_shape[1]
        target_dtype = tagger.input_dtype

        # Multi-threaded Producer-Consumer Prefetch Pipeline
        prefetch_queue = queue.Queue(maxsize=INFERENCE_BATCH * (2 if is_heterogeneous else 8))
        idx_queue = queue.Queue()
        for idx, fp in enumerate(target_files):
            idx_queue.put((idx, fp))

        def prefetch_worker():
            while self.running and not idx_queue.empty():
                with self._pause_cond:
                    while self.is_paused and self.running:
                        self._pause_cond.wait(0.2)
                if not self.running:
                    break
                try:
                    i, path = idx_queue.get_nowait()
                except queue.Empty:
                    break

                tensor = None
                try:
                    if not os.path.exists(path):
                        pass  # tensor stays None
                    elif _CV2_AVAILABLE:
                        ext = os.path.splitext(path)[1].lower()
                        if ext in ('.jpg', '.jpeg', '.png', '.webp', '.bmp'):
                            if is_heterogeneous:
                                tensor = decode_image_cv2_multi(path, sub_specs)
                            else:
                                tensor = decode_image_cv2_for_wd14(
                                    path,
                                    target_size=target_size,
                                    target_dtype=target_dtype,
                                    nchw=is_nchw,
                                    preprocess_mode=preprocess_mode
                                )
                            if tensor is None:
                                tensor = tagger.prepare_media_tensor(path)
                        else:
                            # PIL fallback for GIF / ZIP / MP4 / other formats
                            tensor = tagger.prepare_media_tensor(path)
                    else:
                        # PIL fallback when cv2 not available
                        tensor = tagger.prepare_media_tensor(path)
                except Exception:
                    tensor = None

                while self.running:
                    try:
                        prefetch_queue.put((i, path, tensor), timeout=0.1)
                        idx_queue.task_done()
                        break
                    except queue.Full:
                        continue

        # Spawn parallel prefetch threads
        prefetch_threads = []
        for _ in range(num_prefetchers):
            t = threading.Thread(target=prefetch_worker, daemon=True)
            t.start()
            prefetch_threads.append(t)

        items_processed = 0

        while items_processed < total_files and self.running:
            with self._pause_cond:
                while self.is_paused and self.running:
                    self._pause_cond.wait(0.2)
            if not self.running:
                _safe_emit(self.signals.log, "🛑 การสแกนถูกหยุดโดยผู้ใช้")
                break

            # Collect up to INFERENCE_BATCH items from prefetch queue
            current_batch = []
            target_batch_size = min(INFERENCE_BATCH, total_files - items_processed)

            while len(current_batch) < target_batch_size and self.running:
                try:
                    item = prefetch_queue.get(timeout=0.2)
                    prefetch_queue.task_done()
                    current_batch.append(item)
                except queue.Empty:
                    # If all prefetchers are done and queue is empty, stop waiting
                    if not any(t.is_alive() for t in prefetch_threads):
                        break

            if not current_batch:
                if not any(t.is_alive() for t in prefetch_threads):
                    break
                continue

            t0 = time.time()

            # Separate valid tensors from failed/missing files
            valid_items = [(fp, t) for _, fp, t in current_batch if t is not None]
            per_file_results = {}  # file_path -> result dict

            if valid_items:
                try:
                    fps_list, tensors = zip(*valid_items)
                    if isinstance(tensors[0], dict):
                        stacked = {
                            k: np.concatenate([td[k] for td in tensors], axis=0)
                            for k in tensors[0].keys()
                        }
                    else:
                        stacked = np.concatenate(tensors, axis=0)
                    batch_results = tagger.predict_tensor_batch(
                        stacked,
                        char_threshold=self.char_threshold,
                        gen_threshold=self.gen_threshold,
                        threshold_mode=self.threshold_mode
                    )
                    for fp, res in zip(fps_list, batch_results):
                        per_file_results[fp] = res
                except Exception as e:
                    logging.error(f"Batch inference error: {e}")
                    for fp, _ in valid_items:
                        per_file_results[fp] = None

            # Process each item's result and emit progress
            for _, file_path, tensor in current_batch:
                filename = os.path.basename(file_path)
                res = per_file_results.get(file_path)

                if tensor is None:
                    error_count += 1
                elif res and res.get("all_tags"):
                    for tag_name, category, conf in res["all_tags"]:
                        batch_tags.append((file_path, tag_name, category, conf))
                    _safe_emit(
                        self.signals.item_tagged,
                        file_path,
                        res.get("characters", []),
                        res.get("series", []),
                        res.get("general", [])[:8],
                        res.get("rating", "general")
                    )
                    processed_count += 1
                else:
                    if res is None and file_path in per_file_results:
                        error_count += 1
                    else:
                        processed_count += 1

                items_processed += 1

                wall_elapsed = time.time() - start_time
                fps = items_processed / wall_elapsed if wall_elapsed > 0 else 0.0
                eta_sec = (total_files - items_processed) / fps if fps > 0 else 0.0
                ai_span = 25 if self.use_danbooru_fallback else 100
                overall_pct = int((items_processed / max(1, total_files)) * ai_span)
                _safe_emit(self.signals.progress, items_processed, total_files, filename, fps, eta_sec)
                _safe_emit(self.signals.stage_progress, "AI Scan (GPU/NPU)", "ไฟล์", items_processed, total_files, overall_pct, filename, fps, eta_sec)

            # Batched commit to SQLite
            if len(batch_tags) >= self.batch_size * 5 or items_processed >= total_files:
                try:
                    if self.rescan_existing or self.rescan_unknown_chars:
                        batch_paths = list({t[0] for t in batch_tags})
                        cursor.executemany("DELETE FROM file_tags WHERE path = ? AND category NOT IN (10, 11)", [(p,) for p in batch_paths])
                    cursor.executemany("""
                        INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence)
                        VALUES (?, ?, ?, ?)
                    """, batch_tags)
                    conn.commit()
                    batch_tags = []
                    _safe_emit(self.signals.batch_saved, processed_count)
                except Exception as e:
                    logging.error(f"Error committing tags batch: {e}")
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    except Exception:
                        pass

        # Signal prefetch workers to finish
        was_stopped = self._user_stopped or (not self.running)
        self.running = False
        while not idx_queue.empty():
            try: idx_queue.get_nowait(); idx_queue.task_done()
            except: break
        while not prefetch_queue.empty():
            try: prefetch_queue.get_nowait(); prefetch_queue.task_done()
            except: break
        for _pt in prefetch_threads:
            try:
                _pt.join(timeout=2.0)
            except Exception:
                pass

        # Commit any leftover batch
        if batch_tags:
            try:
                if self.rescan_existing or self.rescan_unknown_chars:
                    batch_paths = list({t[0] for t in batch_tags})
                    cursor.executemany("DELETE FROM file_tags WHERE path = ? AND category NOT IN (10, 11)", [(p,) for p in batch_paths])
                cursor.executemany("""
                    INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence)
                    VALUES (?, ?, ?, ?)
                """, batch_tags)
                conn.commit()
            except Exception as e:
                logging.error(f"Error committing final tags batch: {e}")
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except Exception:
                    pass

        if processed_count > 0:
            invalidate_tag_stats_cache(self.db_file)

        total_elapsed = time.time() - start_time
        _safe_emit(self.signals.log, f"🎉 สแกน AI เสร็จสิ้น: สำเร็จ {processed_count:,} ไฟล์, ข้อผิดพลาด {error_count} (เวลา {total_elapsed:.1f} วินาที)")
        self._cleanup_tagger()

        if self.use_danbooru_fallback and not was_stopped:
            _safe_emit(self.signals.log, "🌐 เริ่มขั้นตอนที่ 2: ค้นหาตัวละครที่ยังเป็น Unknown Character ผ่าน Danbooru API (ไม่แตะ Pixiv)...")
            resolver = DanbooruTagResolverWorker(
                root_path=self.root_path,
                db_file=self.db_file,
                external_signals=self.signals,
                overall_range=(25, 100),
            )
            self._active_fallback_worker = resolver
            fb_resolved, fb_err, fb_elapsed = resolver.resolve()
            self._active_fallback_worker = None
            processed_count += fb_resolved
            error_count += fb_err
            total_elapsed += fb_elapsed

        if self._emit_finished:
            _safe_emit(self.signals.finished, processed_count, error_count, total_elapsed)


_LOCAL_VOCAB_LOCK = threading.Lock()
_LOCAL_VOCAB_CACHE = {}


def load_local_danbooru_vocab(models_dir=AI_MODELS_DIR) -> dict:
    """
    Loads and caches the offline Danbooru tag vocabulary (~63,000+ official tags across
    Characters, Series/Copyright, General, plus PixAI Character->Series `ips`) from installed
    local AI model metadata files (`camie-tagger-v2-metadata.json`, `selected_tags.csv`).
    Eliminates unnecessary Danbooru /tags.json and /wiki_pages.json requests for known tags.
    """
    key = os.path.abspath(models_dir or AI_MODELS_DIR)
    with _LOCAL_VOCAB_LOCK:
        if key in _LOCAL_VOCAB_CACHE:
            return _LOCAL_VOCAB_CACHE[key]

    chars = set()
    series = set()
    general = set()
    ips_map = {}

    # 1. Camie v2 JSON metadata (~70,527 Danbooru tags)
    camie_json = os.path.join(key, "camie_tagger_v2", "camie-tagger-v2-metadata.json")
    if os.path.exists(camie_json):
        try:
            with open(camie_json, "r", encoding="utf-8") as f:
                meta = json.load(f)
            t2c = (meta.get("dataset_info") or {}).get("tag_mapping", {}).get("tag_to_category") or {}
            for tag_name, cat_name in t2c.items():
                if not tag_name:
                    continue
                if cat_name == "character":
                    chars.add(tag_name)
                elif cat_name == "copyright":
                    series.add(tag_name)
                elif cat_name == "general":
                    general.add(tag_name)
        except Exception as e:
            logging.debug(f"Could not read local Camie metadata for offline vocab: {e}")

    # 2. PixAI v0.9 & WD14/WD v3 CSV tag files (+ PixAI Character->Series `ips`)
    csv_candidates = [
        os.path.join(key, "pixai_tagger_v0_9", "selected_tags.csv"),
        os.path.join(key, "wd_v3_eva02_large", "selected_tags.csv"),
        os.path.join(key, "wd_v3_convnext", "selected_tags.csv"),
        os.path.join(key, "wd_v3_swinv2", "selected_tags.csv"),
        os.path.join(key, "wd_v3_vit", "selected_tags.csv"),
        os.path.join(key, "wd_v3_vit_large", "selected_tags.csv"),
        os.path.join(key, "selected_tags.csv"),
    ]
    for csv_path in csv_candidates:
        if not os.path.exists(csv_path):
            continue
        try:
            with open(csv_path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                has_ips_col = "ips" in (reader.fieldnames or [])
                for row in reader:
                    cat = str(row.get("category") or "").strip()
                    name = (row.get("name") or "").strip()
                    if not name:
                        continue
                    if cat == "4":
                        chars.add(name)
                        if has_ips_col and name not in ips_map:
                            raw_ips = (row.get("ips") or "").strip()
                            if raw_ips and raw_ips != "[]":
                                try:
                                    parsed = json.loads(raw_ips)
                                except Exception:
                                    try:
                                        parsed = ast.literal_eval(raw_ips)
                                    except Exception:
                                        parsed = []
                                if isinstance(parsed, (list, tuple)) and parsed:
                                    ips_map[name] = [str(x).strip() for x in parsed if str(x).strip()]
                    elif cat == "3":
                        series.add(name)
                    elif cat == "0":
                        general.add(name)
        except Exception as e:
            logging.debug(f"Could not read local CSV vocab {csv_path}: {e}")

    # Build 0ms offline single-word, multi-word-base & series-scoped Latin character lookup indices
    base_to_char_tags = {}
    multiword_base_to_char_tags = {}
    first_token_to_char_tags = {}
    multiword_char_tokens = set()
    for c in chars:
        base = c.split("_(", 1)[0]
        if len(base) >= 4 and base.isalpha():
            base_to_char_tags.setdefault(base, []).append(c)
        elif "_" in base:
            multiword_base_to_char_tags.setdefault(base, []).append(c)
            parts = base.split("_")
            tok0 = parts[0]
            if len(tok0) >= 5 and tok0.isalpha():
                first_token_to_char_tags.setdefault(tok0, []).append(c)
            if (
                len(parts) == 2
                and parts[0].isalpha()
                and parts[1].isalpha()
                and parts[0] not in general
                and parts[0] not in LATIN_STOPWORDS
            ):
                for p in parts:
                    if len(p) >= 5:
                        multiword_char_tokens.add(p)

    single_unambig_chars = {}
    for base, tag_list in base_to_char_tags.items():
        if (
            len(base) < 5
            or base in general
            or base in series
            or base in LATIN_STOPWORDS
            or base in COMMON_AMBIGUOUS_SINGLE_NAMES
            or base in multiword_char_tokens
        ):
            continue
        collapsed = collapse_same_character_tags(tag_list)
        if collapsed:
            single_unambig_chars[base] = collapsed

    # Build 0ms offline multi-word series/copyright phrase lookup map (~4,000+ Danbooru series)
    series_phrase_to_tag = {}
    for s in series:
        if "_" not in s or len(s) < 6 or "(" in s or s in general or s in chars:
            continue
        s_words = re.findall(r"[a-z0-9']+", s.lower())
        if len(s_words) < 2 or all(w in SERIES_PHRASE_STOPWORDS for w in s_words):
            continue
        p_key = "_".join(s_words)
        if len(p_key) < 6 or p_key in SERIES_PHRASE_BLOCKLIST or p_key in general or p_key in chars:
            continue
        if p_key not in series_phrase_to_tag or s == p_key:
            series_phrase_to_tag[p_key] = s

    vocab = {
        "characters": chars,
        "series": series,
        "general": general,
        "ips": ips_map,
        "base_to_char_tags": base_to_char_tags,
        "multiword_base_to_char_tags": multiword_base_to_char_tags,
        "first_token_to_char_tags": first_token_to_char_tags,
        "single_unambig_chars": single_unambig_chars,
        "series_phrase_to_tag": series_phrase_to_tag,
    }
    with _LOCAL_VOCAB_LOCK:
        _LOCAL_VOCAB_CACHE[key] = vocab
    return vocab


def resolve_multiword_latin_group_offline(grp, series_hints, vocab):
    """
    0ms offline resolution of a multi-word Latin candidate group (e.g. ['hu_tao', 'tao_hu'])
    against local 63k Danbooru vocab, including tags with franchise qualifiers
    (e.g. 'hu_tao' -> 'hu_tao_(genshin_impact)', 'silver_wolf' -> 'silver_wolf_(honkai:_star_rail)').
    Returns canonical character tag or None.
    """
    if not grp or not vocab:
        return None
    local_chars = vocab.get("characters") or ()
    mw_map = vocab.get("multiword_base_to_char_tags") or {}
    ips_map = vocab.get("ips") or {}
    hints = [str(h).strip().lower() for h in (series_hints or ()) if str(h).strip()]

    # 1. Exact tag match first
    exact_hits = [s for s in grp if s in local_chars]
    if exact_hits:
        return collapse_same_character_tags(exact_hits)

    # 2. Multi-word base match with franchise suffix (e.g. 'hu_tao' -> 'hu_tao_(genshin_impact)')
    cand_tags = []
    for s in grp:
        for t in mw_map.get(s, ()):
            if t not in cand_tags:
                cand_tags.append(t)
    if not cand_tags:
        return None

    if hints and len(cand_tags) > 1:
        scoped = []
        for t in cand_tags:
            t_ips = ips_map.get(t, ())
            if any(
                (h in t) or (h.replace(":", "") in t) or any((h in ip or h.replace(":", "") in ip) for ip in t_ips)
                for h in hints
            ):
                scoped.append(t)
        if scoped:
            cand_tags = scoped

    return collapse_same_character_tags(cand_tags)


def resolve_single_and_series_latin_offline(single_words, series_hints, vocab) -> list:
    """
    0ms offline resolution of standalone single Latin character tokens using the local 63k Danbooru vocab:
      1) Series-scoped disambiguation (when series_hints is non-empty, len >= 4):
         e.g. 'generic' + ['helltaker'] -> 'generic_(helltaker)',
              'fubuki' + ['blue_archive'] -> 'fubuki_(blue_archive)',
              'yuffie' + ['final_fantasy'] -> 'yuffie_kisaragi'.
      2) Context-free unambiguous single-word character (len >= 5):
         e.g. 'widowmaker' -> 'widowmaker_(overwatch)',
              'pandemonica' -> 'pandemonica_(helltaker)',
              'skyla' -> 'skyla_(pokemon)'.
    """
    if not single_words or not vocab:
        return []
    base_map = vocab.get("base_to_char_tags") or {}
    first_tok_map = vocab.get("first_token_to_char_tags") or {}
    unambig_map = vocab.get("single_unambig_chars") or {}
    ips_map = vocab.get("ips") or {}
    local_general = vocab.get("general") or ()
    local_series = vocab.get("series") or ()
    hints = [str(h).strip().lower() for h in (series_hints or ()) if str(h).strip()]

    def _matches_series(tag: str) -> bool:
        tag_ips = ips_map.get(tag, ())
        for h in hints:
            h_norm = h.replace(":", "")
            if h in tag or h_norm in tag or any((h in ip or h_norm in ip) for ip in tag_ips):
                return True
        return False

    found = []
    seen = set()
    for raw_w in single_words:
        w = str(raw_w or "").strip().lower()
        if not w or not w.isalpha() or w in LATIN_STOPWORDS:
            continue
        resolved = None

        # 1. Series-scoped disambiguation (works even for ambiguous single names like 'fubuki', 'generic', 'yuffie')
        if hints and len(w) >= 4:
            base_cands = base_map.get(w)
            if base_cands:
                scoped = [t for t in base_cands if _matches_series(t)]
                resolved = collapse_same_character_tags(scoped)
            if not resolved and len(w) >= 5 and w not in local_general and w not in local_series:
                tok_cands = first_tok_map.get(w)
                if tok_cands:
                    scoped_tok = [t for t in tok_cands if _matches_series(t)]
                    resolved = collapse_same_character_tags(scoped_tok)

        # 2. Context-free unambiguous single-word character (strict len >= 5)
        if not resolved and len(w) >= 5:
            resolved = unambig_map.get(w)

        if resolved and resolved not in seen:
            seen.add(resolved)
            found.append(resolved)
    return found


def classify_pixiv_tag_offline(raw_tag: str, en_trans: str, vocab: dict):
    """
    Attempts 0ms offline classification of a Pixiv (raw_tag, en_trans) pair against the
    local Danbooru vocabulary (`characters`, `series`, `general`).
    Returns (category_int, canonical_danbooru_tag) or None if not found locally.
    """
    if not vocab:
        return None
    local_chars = vocab.get("characters") or ()
    local_series = vocab.get("series") or ()
    local_general = vocab.get("general") or ()

    candidates = []
    for src in (en_trans, raw_tag if (raw_tag and raw_tag.isascii()) else ""):
        txt = str(src or "").strip().lower()
        if not txt:
            continue
        primary = "_".join(txt.split())
        if primary and primary not in candidates:
            candidates.append(primary)
        # Also try cleaned punctuation variant (e.g., "Blue Archive" -> "blue_archive")
        parts = [p for p in txt.replace("_", " ").split() if p]
        if len(parts) == 2:
            rev = f"{parts[1]}_{parts[0]}"
            if rev not in candidates:
                candidates.append(rev)

    if not candidates:
        return None

    for c in candidates:
        if c in local_chars:
            return (4, c)
    # Only check primary non-reversed slugs for series & general
    primary_cands = []
    for src in (en_trans, raw_tag if (raw_tag and raw_tag.isascii()) else ""):
        txt = str(src or "").strip().lower()
        if txt:
            p = "_".join(txt.split())
            if p and p not in primary_cands:
                primary_cands.append(p)
    for p in primary_cands:
        if p in local_series:
            return (3, p)
    for p in primary_cands:
        if p in local_general:
            return (0, p)
    return None


_PIXIV_ORIGINAL_EXACT = {
    "original", "oc", "original_character", "original character", "original work",
    "オリジナル", "オリキャラ", "オリジナルキャラクター", "オリジナルキャラ",
    "一次創作", "創作", "創作男女", "創作百合", "創作bl", "オリジナル漫画",
    "原创", "原創", "오리지널", "자캐", "창작",
}
_PIXIV_ORIGINAL_USERS_RE = re.compile(r'^(?:オリジナル|創作|一次創作)\d+users入り$', re.IGNORECASE)

_GENERIC_CHAR_BASE_BLOCKLIST = {
    # RPG classes, occupations, fantasy archetypes & generic titles
    "swordsman", "swordswoman", "knight", "female_knight", "archer", "mage", "wizard",
    "witch", "priest", "priestess", "cleric", "healer", "paladin", "warrior", "fighter",
    "monk", "thief", "rogue", "assassin", "ninja", "samurai", "lancer", "rider", "caster",
    "berserker", "saber", "shielder", "ruler", "avenger", "gunner", "sniper", "ranger",
    "hunter", "bard", "dancer", "alchemist", "merchant", "blacksmith", "summoner",
    "necromancer", "valkyrie", "hero", "heroine", "princess", "prince", "queen", "king",
    "maid", "butler", "nurse", "doctor", "teacher", "student", "sister", "nun", "shrine_maiden",
    "miko", "idol", "angel", "demon", "devil", "vampire", "dragon", "elf", "dark_elf",
    "fairy", "goblin", "slime", "ghost", "zombie", "pirate", "soldier", "commander",
    "captain", "admiral", "fencer", "gladiator", "crusader", "templar", "druid", "shaman",
    "warlock", "sorcerer", "succubus", "incubus", "sage", "picnicker", "trainer",
    "producer", "master", "sensei", "monster", "gothic",
    # Clothing, weapons, fencing terms & everyday nouns colliding with game/anime characters
    "garterbelt", "garter_belt", "brief", "briefs",
    "epee", "fleuret", "sabre", "foil", "rapier", "katana", "sword", "spear", "lance", "bow",
    "dagger", "axe", "hammer", "staff", "wand", "shield", "rifle", "pistol", "revolver",
    "shotgun", "cannon", "anchor", "crown", "rose", "lily", "iris", "sakura",
    "usagi", "bunny", "cat", "neko", "dog", "inu", "wolf", "fox", "kitsune", "bear", "orc", "oni",
}

_GENERIC_CJK_CHAR_BLOCKLIST = {
    "剣士", "女剣士", "騎士", "女騎士", "エペ", "サーブル", "サーベル", "フルーレ", "レイピア",
    "魔法使い", "魔女", "勇者", "魔王", "聖職者", "僧侶", "司祭", "神官", "弓兵", "弓使い",
    "忍者", "侍", "武士", "メイド", "執事", "シスター", "修道女", "巫女", "天使", "悪魔",
    "吸血鬼", "エルフ", "ダークエルフ", "妖精", "姫", "王女", "王子", "女王", "アイドル",
    "生徒", "先生", "医者", "看護師", "ナース", "海賊", "兵士", "司令官", "提督", "艦長",
    "指揮官", "フェンサー", "冒険者", "狩人", "ハンター", "暗殺者", "アサシン", "ランサー",
    "アーチャー", "セイバー", "ライダー", "キャスター", "バーサーカー", "パラディン",
    "クルセイダー", "モンク", "シーフ", "サキュバス", "スライム", "ガーターベルト",
    "ブリーフ", "賢者", "うさぎ", "猫", "ゴシック", "モンスター", "リボルバー",
}


def is_pixiv_original_tag(raw_tag: str, en_trans: str = "") -> bool:
    """
    Returns True if a Pixiv tag indicates an Original / OC illustration
    (e.g. `OC`, `オリジナル`, `オリキャラ`, `一次創作`, `オリジナル50users入り`, `原创`, `자캐`).
    """
    raw = str(raw_tag or "").strip()
    en = str(en_trans or "").strip().lower()
    raw_low = raw.lower()
    if raw_low in _PIXIV_ORIGINAL_EXACT or en in _PIXIV_ORIGINAL_EXACT:
        return True
    if raw and _PIXIV_ORIGINAL_USERS_RE.match(raw):
        return True
    if en.startswith("original") and ("bookmark" in en or "character" in en or "work" in en):
        return True
    return False


def is_false_generic_franchise_char(
    raw_tag: str,
    en_trans: str,
    matched_char: str,
    has_original: bool,
    detected_series: set,
    local_ips_map: dict = None,
) -> bool:
    """
    Guards against false-positive franchise character matches from generic Pixiv words
    (e.g. `剣士` -> `swordsman_(ragnarok_online)`, `エペ` -> `epee_(azur_lane)`,
    `サキュバス` -> `succubus_(ff14)`, `ガーターベルト` -> `garterbelt_(psg)`).
    Always preserves genuine Artist OCs (`aoi_sora_(pairan)`, `sayano_(yakob_labo)`)
    and genuine franchise characters when the matching series is present.
    Returns True if `matched_char` should be REJECTED as a false positive.
    """
    mc = str(matched_char or "").strip().lower()
    if not mc or "_(" not in mc or not mc.endswith(")"):
        return False

    idx_p = mc.rfind("_(")
    base_name = mc[:idx_p]
    series_suf = mc[idx_p + 2:-1]
    series_suf_norm = re.sub(r'[^a-z0-9_]+', '', series_suf)

    # Never reject known Artist OCs whose canonical series is `original`
    char_ips = [str(x).strip().lower() for x in ((local_ips_map or {}).get(mc) or ()) if x]
    if char_ips and all(x == "original" for x in char_ips):
        return False

    # Check if the artwork's detected series actually confirms this franchise (via suffix or ips)
    for s in detected_series or ():
        sl = str(s or "").strip().lower()
        if not sl or sl == "original":
            continue
        sl_norm = re.sub(r'[^a-z0-9_]+', '', sl)
        if sl == series_suf or series_suf in sl or sl in series_suf or (series_suf_norm and (sl_norm == series_suf_norm or series_suf_norm in sl_norm)):
            return False
        for ip in char_ips:
            if ip == "original":
                continue
            ip_norm = re.sub(r'[^a-z0-9_]+', '', ip)
            if sl == ip or ip in sl or sl in ip or (ip_norm and (sl_norm == ip_norm or ip_norm in sl_norm)):
                return False

    # Reject generic RPG class / occupation / clothing / weapon nouns when franchise is NOT confirmed!
    raw_clean = str(raw_tag or "").strip()
    en_slug = "_".join(str(en_trans or "").strip().lower().split())
    if (
        base_name in _GENERIC_CHAR_BASE_BLOCKLIST
        or raw_clean in _GENERIC_CJK_CHAR_BLOCKLIST
        or en_slug in _GENERIC_CHAR_BASE_BLOCKLIST
    ):
        return True

    return False


class DanbooruTagResolverWorker(QRunnable):
    """
    Safe Danbooru-only resolver for Unknown Character images (zero Pixiv API requests):
      Stage 1: Batch `pixiv:id1,id2,...` post lookup matching exact page numbers or uniform albums.
      Stage 2: Strict title/filename full-name & CJK wiki `other_names` lookup verified as category=4.
    Results are cached persistently in `danbooru_tag_cache` and merged additively into `file_tags`.
    """
    NEGATIVE_CACHE_TTL = 14 * 86400  # Re-check uncached/missing items only after 14 days

    def __init__(self, root_path=None, db_file=DB_FILE, client=None, external_signals=None, overall_range=(0, 100)):
        super().__init__()
        self.root_path = root_path
        self.db_file = db_file
        self._external_client = client
        self.signals = external_signals if external_signals is not None else AiTagWorkerSignals()
        self.overall_start = int(overall_range[0])
        self.overall_end = int(overall_range[1])
        self.running = True
        self.is_paused = False
        self._pause_cond = threading.Condition()

    def _calc_overall(self, frac: float) -> int:
        f = max(0.0, min(1.0, float(frac)))
        return int(round(self.overall_start + (self.overall_end - self.overall_start) * f))

    def pause(self):
        with self._pause_cond:
            self.is_paused = True
            _safe_emit(self.signals.paused, True)

    def resume(self):
        with self._pause_cond:
            self.is_paused = False
            self._pause_cond.notify_all()
            _safe_emit(self.signals.paused, False)

    def stop(self):
        self.running = False
        with self._pause_cond:
            self.is_paused = False
            self._pause_cond.notify_all()

    def _wait_if_paused(self):
        with self._pause_cond:
            while self.is_paused and self.running:
                self._pause_cond.wait(0.2)

    @staticmethod
    def _ensure_cache_table(cursor):
        cursor.execute('''CREATE TABLE IF NOT EXISTS danbooru_tag_cache (
            cache_key TEXT PRIMARY KEY,
            payload_json TEXT,
            updated_at REAL
        )''')

    @staticmethod
    def _load_local_pixai_ips() -> dict:
        return load_local_danbooru_vocab().get("ips", {})

    @staticmethod
    def _load_cache_entries(cursor, keys) -> dict:
        cached = {}
        key_list = list(keys)
        for i in range(0, len(key_list), 500):
            chunk = key_list[i:i + 500]
            placeholders = ",".join(["?"] * len(chunk))
            cursor.execute(
                f"SELECT cache_key, payload_json, updated_at FROM danbooru_tag_cache WHERE cache_key IN ({placeholders})",
                chunk
            )
            for ck, pj, ts in cursor.fetchall():
                try:
                    cached[ck] = (json.loads(pj), float(ts or 0.0))
                except Exception:
                    pass
        return cached

    @staticmethod
    def _save_cache_entries(conn, cursor, entries: dict):
        if not entries:
            return
        now = time.time()
        rows = [(k, json.dumps(v, ensure_ascii=False), now) for k, v in entries.items()]
        cursor.executemany(
            "INSERT OR REPLACE INTO danbooru_tag_cache (cache_key, payload_json, updated_at) VALUES (?, ?, ?)",
            rows
        )
        conn.commit()

    def _collect_unknown_char_files(self, cursor):
        search_folder = self.root_path
        if not search_folder and self.db_file == DB_FILE:
            try:
                search_folder = load_app_config().get('last_folder')
            except Exception:
                pass

        disk_files = []
        if search_folder and os.path.exists(search_folder):
            for dirpath, _, filenames in os.walk(search_folder):
                if not self.running:
                    break
                for fn in filenames:
                    if not fn.startswith('.') and os.path.splitext(fn)[1].lower() in ALL_MEDIA_EXT:
                        disk_files.append(os.path.join(dirpath, fn))

        if not disk_files:
            if self.root_path:
                from database import build_path_prefix_ranges
                ranges = build_path_prefix_ranges(self.root_path)
                or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
                params = [v for r in ranges for v in r]
                cursor.execute(f"SELECT path FROM file_index WHERE ({or_sql}) ORDER BY mtime DESC", params)
            else:
                cursor.execute("SELECT path FROM file_index ORDER BY mtime DESC")
            disk_files = [row[0] for row in cursor.fetchall()]

        if self.root_path:
            from database import build_path_prefix_ranges
            ranges = build_path_prefix_ranges(self.root_path)
            or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
            params = [v for r in ranges for v in r]
            cursor.execute(
                f"SELECT DISTINCT path FROM file_tags WHERE ({or_sql}) AND category = 4 AND tag_name != '__none__'",
                params
            )
        else:
            cursor.execute("SELECT DISTINCT path FROM file_tags WHERE category = 4 AND tag_name != '__none__'")
        known_char_set = {row[0] for row in cursor.fetchall()}
        known_char_norm = {os.path.normcase(os.path.normpath(p)) for p in known_char_set}

        unknown_files = [
            f for f in disk_files
            if f not in known_char_set and os.path.normcase(os.path.normpath(f)) not in known_char_norm
        ]
        return unknown_files, len(disk_files), len(known_char_set)

    @staticmethod
    def _match_post_for_file(posts, page_index):
        if not posts:
            return None

        # 1. Exact _p<N> page match
        if page_index is not None:
            for p in posts:
                if p.get("page") == page_index and p.get("characters"):
                    return {
                        "characters": list(p["characters"]),
                        "series": list(p.get("series") or []),
                        "rating": p.get("rating"),
                    }

        # 2. Single-post / unnumbered source match for standalone artwork or p0
        if page_index in (None, 0):
            for p in posts:
                if p.get("page") is None and p.get("characters"):
                    return {
                        "characters": list(p["characters"]),
                        "series": list(p.get("series") or []),
                        "rating": p.get("rating"),
                    }

        # 3. Uniform-character album fallback (all character-bearing posts agree on identical cast)
        char_posts = [p for p in posts if p.get("characters")]
        if char_posts:
            casts = {tuple(sorted(set(p["characters"]))) for p in char_posts}
            if len(casts) == 1:
                chars = sorted(set(char_posts[0]["characters"]))
                series = []
                seen_s = set()
                for p in char_posts:
                    for s in p.get("series") or []:
                        if s not in seen_s:
                            seen_s.add(s)
                            series.append(s)
                return {
                    "characters": chars,
                    "series": series,
                    "rating": char_posts[0].get("rating"),
                }

        return None

    def _lookup_series_from_db(self, cursor, char_tags) -> dict:
        found = {}
        for c in char_tags:
            cursor.execute(
                """
                SELECT s.tag_name, COUNT(*) as cnt
                FROM file_tags c
                JOIN file_tags s ON c.path = s.path
                WHERE c.tag_name = ? AND c.category = 4 AND s.category = 3
                GROUP BY s.tag_name
                ORDER BY cnt DESC
                LIMIT 3
                """,
                (c,)
            )
            rows = [r[0] for r in cursor.fetchall() if r[0]]
            if rows:
                found[c] = rows
        return found

    def resolve(self):
        start_time = time.time()
        conn = get_thread_local_conn(self.db_file, timeout=30.0)
        cursor = conn.cursor()
        self._ensure_cache_table(cursor)
        conn.commit()

        _safe_emit(self.signals.model_loading, "🌐 กำลังรวบรวมภาพ Unknown Character เพื่อค้นหาบน Danbooru...")
        unknown_files, total_scanned, known_count = self._collect_unknown_char_files(cursor)
        if not self.running:
            return 0, 0, 0.0

        total_unknown = len(unknown_files)
        _safe_emit(
            self.signals.log,
            f"🌐 พบภาพที่ยังไม่ทราบชื่อตัวละคร {total_unknown:,} ไฟล์ (ข้าม {known_count:,} ไฟล์ที่มีตัวละครแล้ว จาก {total_scanned:,} ไฟล์)"
        )
        if total_unknown == 0:
            _safe_emit(self.signals.log, "✨ ไม่มีภาพ Unknown Character ที่ต้องค้นหาเพิ่มเติม")
            return 0, 0, 0.0

        own_client = self._external_client is None
        client = self._external_client if self._external_client is not None else DanbooruClient()
        resolved_records = []  # (path, chars, series, rating, confidence, source_label)
        errors = 0
        now = time.time()

        try:
            # Parse filenames once
            parsed_info = {}
            unique_ids = []
            seen_ids = set()
            for fp in unknown_files:
                info = parse_pixiv_filename_info(os.path.basename(fp))
                parsed_info[fp] = info
                iid = info.get("illust_id")
                if iid and iid not in seen_ids:
                    seen_ids.add(iid)
                    unique_ids.append(iid)

            # --- Stage 1: Batch Pixiv ID post lookup on Danbooru ---
            _safe_emit(self.signals.model_loading, f"🌐 Stage 1: ค้นหาโพสต์บน Danbooru ({len(unique_ids):,} Illust IDs)...")
            _safe_emit(self.signals.log, f"📡 Stage 1: กำลังตรวจ {len(unique_ids):,} Illust ID บน Danbooru (Cache + Batch `pixiv:` API, ไม่แตะ Pixiv)...")

            post_cache_keys = [f"pixiv:{iid}" for iid in unique_ids]
            cached_posts = self._load_cache_entries(cursor, post_cache_keys)

            posts_by_id = {}
            ids_to_query = []
            for iid in unique_ids:
                ck = f"pixiv:{iid}"
                if ck in cached_posts:
                    payload, ts = cached_posts[ck]
                    if payload or (now - ts < self.NEGATIVE_CACHE_TTL):
                        posts_by_id[iid] = payload
                        continue
                ids_to_query.append(iid)

            cached_hit_ids = len(unique_ids) - len(ids_to_query)
            if cached_hit_ids > 0:
                _safe_emit(self.signals.log, f"⚡ Stage 1 Cache Hit: ใช้ผลลัพธ์เดิมในเครื่อง {cached_hit_ids:,} IDs (เหลือยิง API {len(ids_to_query):,} IDs)")

            if not ids_to_query:
                _safe_emit(
                    self.signals.stage_progress,
                    "Stage 1: ค้นหาโพสต์ Danbooru (Cache)",
                    "Illust IDs",
                    len(unique_ids),
                    max(1, len(unique_ids)),
                    self._calc_overall(0.55),
                    "Cache Hit 100%",
                    0.0,
                    0.0,
                )

            batch_chunk = 40
            s1_start_time = time.time()
            for idx in range(0, len(ids_to_query), batch_chunk):
                self._wait_if_paused()
                if not self.running:
                    break
                chunk = ids_to_query[idx:idx + batch_chunk]
                try:
                    fetched = client.fetch_posts_by_pixiv_ids(chunk, cancel_check=lambda: not self.running)
                    to_save = {}
                    for iid in chunk:
                        plist = fetched.get(iid, [])
                        posts_by_id[iid] = plist
                        to_save[f"pixiv:{iid}"] = plist
                    self._save_cache_entries(conn, cursor, to_save)
                except Exception as e:
                    errors += 1
                    logging.warning(f"Danbooru Stage 1 batch error: {e}")

                done_ids = min(len(ids_to_query), idx + batch_chunk)
                elapsed_now = max(0.001, time.time() - s1_start_time)
                rate = done_ids / elapsed_now
                eta = (len(ids_to_query) - done_ids) / rate if rate > 0 else 0.0
                ov_pct = self._calc_overall(0.55 * (done_ids / max(1, len(ids_to_query))))
                _safe_emit(
                    self.signals.progress,
                    done_ids,
                    max(1, len(ids_to_query)),
                    f"Danbooru Posts Batch {done_ids:,}/{len(ids_to_query):,}",
                    rate,
                    eta
                )
                _safe_emit(
                    self.signals.stage_progress,
                    "Stage 1: ค้นหาโพสต์ Danbooru",
                    "Illust IDs",
                    done_ids,
                    len(ids_to_query),
                    ov_pct,
                    f"Batch {done_ids:,}/{len(ids_to_query):,}",
                    rate,
                    eta,
                )

            stage1_resolved_paths = set()
            for fp in unknown_files:
                info = parsed_info[fp]
                iid = info.get("illust_id")
                if not iid:
                    continue
                match = self._match_post_for_file(posts_by_id.get(iid, []), info.get("page_index"))
                if match and match.get("characters"):
                    stage1_resolved_paths.add(fp)
                    resolved_records.append((
                        fp,
                        match["characters"],
                        match.get("series") or [],
                        match.get("rating"),
                        1.0,
                        "Danbooru Post"
                    ))

            _safe_emit(self.signals.log, f"✅ Stage 1 จับคู่จากโพสต์ Danbooru ได้ {len(stage1_resolved_paths):,} ไฟล์")

            # --- Stage 2: Strict Title / Wiki other_names Lookup ---
            remaining_files = [fp for fp in unknown_files if fp not in stage1_resolved_paths]
            if self.running and remaining_files:
                _safe_emit(self.signals.model_loading, f"🌐 Stage 2: วิเคราะห์ชื่อไฟล์ & Danbooru Wiki ({len(remaining_files):,} ไฟล์)...")
                local_vocab = load_local_danbooru_vocab()
                local_chars = local_vocab["characters"]
                local_non_chars = local_vocab["series"] | local_vocab["general"]
                local_ips_map = local_vocab.get("ips", {})
                series_phrase_map = local_vocab.get("series_phrase_to_tag")

                # Load any cached official Pixiv metadata (`pixiv_meta:{id}`) so Stage 2 uses real Pixiv tags too (0 extra Pixiv HTTP)
                rem_iids = list({
                    parsed_info[fp].get("illust_id")
                    for fp in remaining_files
                    if parsed_info[fp].get("illust_id")
                })
                cached_pixiv_meta = (
                    self._load_cache_entries(cursor, [f"pixiv_meta:{iid}" for iid in rem_iids])
                    if rem_iids else {}
                )

                title_candidates_memo = {}
                file_candidates = {}
                all_slugs = []
                seen_slugs = set()
                all_cjk = []
                seen_cjk = set()
                all_kata = []
                seen_kata = set()
                all_scoped_cjk = []  # (c_name, hints_tuple)
                seen_scoped_cjk = set()

                for fp in remaining_files:
                    info_fp = parsed_info[fp]
                    title = info_fp.get("title", "")
                    iid = info_fp.get("illust_id")
                    meta_entry = cached_pixiv_meta.get(f"pixiv_meta:{iid}") if iid else None
                    meta_obj = meta_entry[0] if (meta_entry and isinstance(meta_entry[0], dict) and meta_entry[0].get("status") == "ok") else None

                    if title:
                        if title not in title_candidates_memo:
                            title_candidates_memo[title] = extract_character_candidates_from_title(
                                title, series_phrase_map=series_phrase_map
                            )
                        base_c = title_candidates_memo[title]
                        cand = {
                            "latin_groups": list(base_c["latin_groups"]),
                            "single_latin_words": list(base_c.get("single_latin_words") or ()),
                            "cjk_names": list(base_c["cjk_names"]),
                            "katakana_names": list(base_c.get("katakana_names") or ()),
                            "series_hints": list(base_c.get("series_hints") or ()),
                            "short_cjk_hints": list(base_c.get("short_cjk_hints") or ()),
                            "is_original": bool(base_c.get("is_original")),
                            "direct_chars": [],
                        }
                    else:
                        cand = {
                            "latin_groups": [],
                            "single_latin_words": [],
                            "cjk_names": [],
                            "katakana_names": [],
                            "series_hints": [],
                            "short_cjk_hints": [],
                            "is_original": False,
                            "direct_chars": [],
                        }

                    if meta_obj:
                        for t in meta_obj.get("tags") or ():
                            if not isinstance(t, dict):
                                continue
                            raw_t = str(t.get("tag") or "").strip()
                            en_t = str(t.get("en") or "").strip()
                            if not raw_t or raw_t.lower() in ("r-18", "r-18g", "r18", "r18g"):
                                continue
                            if is_pixiv_original_tag(raw_t, en_t):
                                cand["is_original"] = True
                                continue
                            off_hit = classify_pixiv_tag_offline(raw_t, en_t, local_vocab)
                            if off_hit is not None:
                                off_cat, off_tag = off_hit
                                if off_cat == 4 and off_tag not in cand["direct_chars"]:
                                    cand["direct_chars"].append(off_tag)
                                    continue
                                if off_cat == 3 and off_tag not in cand["series_hints"]:
                                    cand["series_hints"].append(off_tag)
                                    continue
                                if off_cat == 0:
                                    continue
                            tc = extract_character_candidates_from_title(raw_t, series_phrase_map=series_phrase_map)
                            if tc.get("is_original"):
                                cand["is_original"] = True
                            for k in ("series_hints", "cjk_names", "katakana_names", "short_cjk_hints", "single_latin_words"):
                                for v in tc.get(k) or ():
                                    if v and v not in cand[k]:
                                        cand[k].append(v)
                            for grp in tc.get("latin_groups") or ():
                                if grp not in cand["latin_groups"]:
                                    cand["latin_groups"].append(grp)
                        # Guard direct_chars against generic franchise names
                        if cand["direct_chars"]:
                            pre_s = set(cand["series_hints"])
                            cand["direct_chars"] = [
                                dc for dc in cand["direct_chars"]
                                if not is_false_generic_franchise_char(dc, dc, dc, cand["is_original"], pre_s, local_ips_map)
                            ]

                    has_scoped = bool(cand.get("series_hints") and (cand.get("short_cjk_hints") or cand.get("katakana_names")))
                    if (
                        cand["latin_groups"]
                        or cand.get("single_latin_words")
                        or cand["cjk_names"]
                        or cand.get("katakana_names")
                        or cand.get("series_hints")
                        or cand.get("is_original")
                        or cand.get("direct_chars")
                        or has_scoped
                    ):
                        file_candidates[fp] = cand
                        for grp in cand["latin_groups"]:
                            if resolve_multiword_latin_group_offline(grp, cand.get("series_hints"), local_vocab):
                                continue
                            for s in grp:
                                if s not in seen_slugs:
                                    seen_slugs.add(s)
                                    all_slugs.append(s)
                        for c_name in cand["cjk_names"]:
                            if c_name not in seen_cjk:
                                seen_cjk.add(c_name)
                                all_cjk.append(c_name)
                        for k_name in cand.get("katakana_names") or ():
                            if k_name not in seen_kata and k_name not in seen_cjk:
                                seen_kata.add(k_name)
                                all_kata.append(k_name)
                        if has_scoped:
                            hints_tuple = tuple(sorted(cand["series_hints"]))
                            cjk_set_for_title = set(cand["cjk_names"])
                            scoped_pool = list(cand.get("short_cjk_hints") or ()) + list(cand.get("katakana_names") or ())
                            for sc_name in scoped_pool:
                                if sc_name in cjk_set_for_title:
                                    continue
                                skey = (sc_name, hints_tuple)
                                if skey not in seen_scoped_cjk:
                                    seen_scoped_cjk.add(skey)
                                    all_scoped_cjk.append(skey)

                _safe_emit(
                    self.signals.log,
                    f"📝 Stage 2: สกัดชื่อตัวละครที่เข้าเกณฑ์ได้ {len(all_slugs):,} ชื่ออังกฤษ + "
                    f"{len(all_cjk):,} ชื่อญี่ปุ่น/CJK + {len(all_kata):,} คาตาคานะ + "
                    f"{len(all_scoped_cjk):,} ชื่ออ้างอิงเรื่อง จาก {len(file_candidates):,} ไฟล์"
                )

                # Pre-load Stage 2 caches so we know the exact Stage 2 total before issuing Wiki/Tag API requests
                slug_keys = [f"slug:{s}" for s in all_slugs]
                cached_slugs = self._load_cache_entries(cursor, slug_keys)
                slug_valid = {}
                slugs_to_query = []
                for s in all_slugs:
                    if s in local_chars:
                        slug_valid[s] = True
                        continue
                    if s in local_non_chars:
                        slug_valid[s] = False
                        continue
                    ck = f"slug:{s}"
                    if ck in cached_slugs:
                        val, ts = cached_slugs[ck]
                        if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                            slug_valid[s] = bool(val)
                            continue
                    slugs_to_query.append(s)

                cjk_keys = [f"cjk:{n}" for n in all_cjk]
                cached_cjk = self._load_cache_entries(cursor, cjk_keys)
                cjk_resolved = {}
                cjk_to_query = []
                for n in all_cjk:
                    ck = f"cjk:{n}"
                    if ck in cached_cjk:
                        val, ts = cached_cjk[ck]
                        if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                            cjk_resolved[n] = val
                            continue
                    cjk_to_query.append(n)

                kata_resolved = {}
                kata_to_query = []
                if all_kata:
                    kata_keys = [f"cjk_kata:{n}" for n in all_kata]
                    cached_kata = self._load_cache_entries(cursor, kata_keys)
                    for n in all_kata:
                        ck = f"cjk_kata:{n}"
                        if ck in cached_kata:
                            val, ts = cached_kata[ck]
                            if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                                kata_resolved[n] = val
                                continue
                        kata_to_query.append(n)

                scoped_cjk_resolved = {}
                scoped_by_hints = {}
                if all_scoped_cjk:
                    scoped_keys = [f"cjk_s:{','.join(ht)}:{n}" for n, ht in all_scoped_cjk]
                    cached_scoped = self._load_cache_entries(cursor, scoped_keys)
                    for n, ht in all_scoped_cjk:
                        ck = f"cjk_s:{','.join(ht)}:{n}"
                        if ck in cached_scoped:
                            val, ts = cached_scoped[ck]
                            if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                                scoped_cjk_resolved[(n, ht)] = val
                                continue
                        scoped_by_hints.setdefault(ht, []).append(n)

                s2_total = (
                    len(slugs_to_query)
                    + len(cjk_to_query)
                    + len(kata_to_query)
                    + sum(len(v) for v in scoped_by_hints.values())
                )
                s2_done = 0
                s2_start_time = time.time()

                def _emit_s2(label, detail=""):
                    nonlocal s2_done
                    elapsed_s2 = max(0.001, time.time() - s2_start_time)
                    rate_s2 = s2_done / elapsed_s2 if s2_done > 0 else 0.0
                    eta_s2 = (s2_total - s2_done) / rate_s2 if rate_s2 > 0 else 0.0
                    ov_s2 = self._calc_overall(0.55 + 0.35 * (s2_done / max(1, s2_total)))
                    _safe_emit(
                        self.signals.stage_progress,
                        label,
                        "ชื่อ/Wiki",
                        s2_done,
                        max(1, s2_total),
                        ov_s2,
                        detail,
                        rate_s2,
                        eta_s2,
                    )

                if s2_total == 0:
                    _emit_s2("Stage 2: วิเคราะห์ชื่อไฟล์ & Wiki (Cache)", "Cache Hit 100%")
                else:
                    _emit_s2("Stage 2: วิเคราะห์ชื่อไฟล์ & Wiki", f"เตรียมค้นหา {s2_total:,} ชื่อ...")

                for i in range(0, len(slugs_to_query), 60):
                    self._wait_if_paused()
                    if not self.running:
                        break
                    chunk = slugs_to_query[i:i + 60]
                    try:
                        matched = client.resolve_character_slugs_batch(chunk, cancel_check=lambda: not self.running)
                        to_save = {}
                        for s in chunk:
                            ok = s in matched
                            slug_valid[s] = ok
                            to_save[f"slug:{s}"] = 1 if ok else 0
                        self._save_cache_entries(conn, cursor, to_save)
                    except Exception as e:
                        errors += 1
                        logging.warning(f"Danbooru Stage 2 slug batch error: {e}")
                    s2_done += len(chunk)
                    _emit_s2("Stage 2: ตรวจชื่ออังกฤษ (Danbooru)", f"{s2_done:,}/{s2_total:,}")

                for i in range(0, len(cjk_to_query), 20):
                    self._wait_if_paused()
                    if not self.running:
                        break
                    chunk = cjk_to_query[i:i + 20]
                    try:
                        matched_map = client.resolve_cjk_character_names_batch(chunk, cancel_check=lambda: not self.running)
                        to_save = {}
                        for n in chunk:
                            res_tag = matched_map.get(n)
                            cjk_resolved[n] = res_tag
                            to_save[f"cjk:{n}"] = res_tag
                        self._save_cache_entries(conn, cursor, to_save)
                    except Exception as e:
                        errors += 1
                        logging.warning(f"Danbooru Stage 2 wiki batch error: {e}")
                    s2_done += len(chunk)
                    _emit_s2("Stage 2: ค้นหาชื่อญี่ปุ่น/CJK (Wiki)", f"{s2_done:,}/{s2_total:,}")

                if kata_to_query and self.running:
                    for i in range(0, len(kata_to_query), 20):
                        self._wait_if_paused()
                        if not self.running:
                            break
                        chunk = kata_to_query[i:i + 20]
                        try:
                            matched_map = client.resolve_cjk_character_names_batch(
                                chunk,
                                cancel_check=lambda: not self.running,
                                min_post_count=50,
                                local_ips_map=local_ips_map,
                            )
                            to_save = {}
                            for n in chunk:
                                res_tag = matched_map.get(n)
                                kata_resolved[n] = res_tag
                                to_save[f"cjk_kata:{n}"] = res_tag
                            self._save_cache_entries(conn, cursor, to_save)
                        except TypeError:
                            s2_done += len(kata_to_query) - i
                            _emit_s2("Stage 2: ค้นหาชื่อคาตาคานะ (Wiki)", f"{s2_done:,}/{s2_total:,}")
                            break
                        except Exception as e:
                            errors += 1
                            logging.warning(f"Danbooru Stage 2 katakana wiki batch error: {e}")
                        s2_done += len(chunk)
                        _emit_s2("Stage 2: ค้นหาชื่อคาตาคานะ (Wiki)", f"{s2_done:,}/{s2_total:,}")

                if scoped_by_hints and self.running:
                    for ht, names_list in scoped_by_hints.items():
                        hints_list = list(ht)
                        hints_str = ",".join(ht)
                        for i in range(0, len(names_list), 20):
                            self._wait_if_paused()
                            if not self.running:
                                break
                            chunk = names_list[i:i + 20]
                            try:
                                matched_map = client.resolve_cjk_character_names_batch(
                                    chunk,
                                    cancel_check=lambda: not self.running,
                                    min_post_count=1,
                                    series_hints_by_name={n: hints_list for n in chunk},
                                    local_ips_map=local_ips_map,
                                )
                                to_save = {}
                                for n in chunk:
                                    res_tag = matched_map.get(n)
                                    scoped_cjk_resolved[(n, ht)] = res_tag
                                    to_save[f"cjk_s:{hints_str}:{n}"] = res_tag
                                self._save_cache_entries(conn, cursor, to_save)
                            except TypeError:
                                s2_done += len(names_list) - i
                                _emit_s2("Stage 2: ค้นหาชื่ออ้างอิงเรื่อง (Wiki)", f"{s2_done:,}/{s2_total:,}")
                                break
                            except Exception as e:
                                errors += 1
                                logging.warning(f"Danbooru Stage 2 series-scoped CJK wiki batch error: {e}")
                            s2_done += len(chunk)
                            _emit_s2("Stage 2: ค้นหาชื่ออ้างอิงเรื่อง (Wiki)", f"{s2_done:,}/{s2_total:,}")

                # Collect matched characters per file & resolve Series/Copyright
                stage2_matches = []  # (fp, char_list, cand)
                stage2_series_only = []  # (fp, title_series_list)
                chars_needing_series = []
                seen_new_chars = set()
                title_resolved_memo = {}

                for fp, cand in file_candidates.items():
                    title = parsed_info[fp].get("title", "")
                    iid_fp = parsed_info[fp].get("illust_id") or ""
                    memo_key = (title, iid_fp) if (iid_fp and f"pixiv_meta:{iid_fp}" in cached_pixiv_meta) else (title, "")
                    if memo_key in title_resolved_memo:
                        char_list = title_resolved_memo[memo_key]
                    else:
                        found_chars = []
                        seen_fc = set()
                        for dc in cand.get("direct_chars") or ():
                            if dc and dc not in seen_fc:
                                seen_fc.add(dc)
                                found_chars.append(dc)
                        for grp in cand["latin_groups"]:
                            off_mw = resolve_multiword_latin_group_offline(grp, cand.get("series_hints"), local_vocab)
                            if off_mw:
                                if off_mw not in seen_fc:
                                    seen_fc.add(off_mw)
                                    found_chars.append(off_mw)
                                continue
                            valid_in_grp = [s for s in grp if slug_valid.get(s)]
                            collapsed = collapse_same_character_tags(valid_in_grp)
                            if collapsed and collapsed not in seen_fc:
                                seen_fc.add(collapsed)
                                found_chars.append(collapsed)
                        # 0ms offline single-word & series-scoped Latin character resolution
                        for sl_tag in resolve_single_and_series_latin_offline(
                            cand.get("single_latin_words"), cand.get("series_hints"), local_vocab
                        ):
                            if sl_tag not in seen_fc:
                                seen_fc.add(sl_tag)
                                found_chars.append(sl_tag)
                        for c_name in cand["cjk_names"]:
                            res_tag = cjk_resolved.get(c_name)
                            if res_tag and res_tag not in seen_fc:
                                seen_fc.add(res_tag)
                                found_chars.append(res_tag)
                        for k_name in cand.get("katakana_names") or ():
                            res_tag = kata_resolved.get(k_name)
                            if not res_tag and cand.get("series_hints"):
                                ht = tuple(sorted(cand["series_hints"]))
                                res_tag = scoped_cjk_resolved.get((k_name, ht))
                            if res_tag and res_tag not in seen_fc:
                                seen_fc.add(res_tag)
                                found_chars.append(res_tag)
                        if cand.get("series_hints") and cand.get("short_cjk_hints"):
                            ht = tuple(sorted(cand["series_hints"]))
                            for sc_name in cand["short_cjk_hints"]:
                                res_tag = scoped_cjk_resolved.get((sc_name, ht))
                                if res_tag and res_tag not in seen_fc:
                                    seen_fc.add(res_tag)
                                    found_chars.append(res_tag)
                        title_resolved_memo[memo_key] = found_chars
                        char_list = found_chars

                    if char_list:
                        stage2_matches.append((fp, char_list, cand))
                        for c in char_list:
                            if c not in seen_new_chars:
                                seen_new_chars.add(c)
                                chars_needing_series.append(c)
                    else:
                        t_series = list(cand.get("series_hints") or ())
                        if not t_series and cand.get("is_original"):
                            t_series = ["original"]
                        if t_series:
                            stage2_series_only.append((fp, t_series))

                series_by_char = {}
                if chars_needing_series and self.running:
                    local_ips_map = self._load_local_pixai_ips()
                    cs_keys = [f"char_series:{c}" for c in chars_needing_series]
                    cached_cs = self._load_cache_entries(cursor, cs_keys)
                    uncached_for_series = []
                    for c in chars_needing_series:
                        ck = f"char_series:{c}"
                        if ck in cached_cs:
                            val, ts = cached_cs[ck]
                            if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                                series_by_char[c] = list(val or [])
                                continue
                        if c in local_ips_map:
                            series_by_char[c] = list(local_ips_map[c])
                        else:
                            uncached_for_series.append(c)

                    if uncached_for_series:
                        db_series = self._lookup_series_from_db(cursor, uncached_for_series)
                        to_api = []
                        to_save_series = {}
                        for c in uncached_for_series:
                            if c in db_series:
                                series_by_char[c] = db_series[c]
                                to_save_series[f"char_series:{c}"] = db_series[c]
                            else:
                                to_api.append(c)
                        if to_api and self.running:
                            _safe_emit(self.signals.model_loading, f"🌐 Stage 2: ดึงชื่อเรื่อง (Series) จาก Danbooru สำหรับ {len(to_api):,} ตัวละคร...")
                            api_series = client.resolve_series_for_characters(
                                to_api,
                                local_ips_map=local_ips_map,
                                cancel_check=lambda: not self.running
                            )
                            for c in to_api:
                                if c in api_series:
                                    s_list = api_series[c]
                                    series_by_char[c] = s_list
                                    to_save_series[f"char_series:{c}"] = s_list
                        if self.running and to_save_series:
                            self._save_cache_entries(conn, cursor, to_save_series)

                for fp, char_list, cand in stage2_matches:
                    merged_series = []
                    seen_s = set()
                    for c in char_list:
                        for s_tag in series_by_char.get(c, []):
                            if s_tag not in seen_s:
                                seen_s.add(s_tag)
                                merged_series.append(s_tag)
                    if not merged_series:
                        for s_tag in cand.get("series_hints") or ():
                            if s_tag not in seen_s:
                                seen_s.add(s_tag)
                                merged_series.append(s_tag)
                    resolved_records.append((
                        fp,
                        char_list,
                        merged_series,
                        None,
                        0.95,
                        "Danbooru Wiki"
                    ))

                # Also rescue Unknown Series files whose title explicitly names the series or OC/Original
                series_only_added = 0
                if stage2_series_only and self.running:
                    so_paths = [fp for fp, _ in stage2_series_only]
                    paths_with_series = set()
                    for i in range(0, len(so_paths), 500):
                        chunk_p = so_paths[i:i + 500]
                        placeholders = ",".join(["?"] * len(chunk_p))
                        cursor.execute(
                            f"SELECT DISTINCT path FROM file_tags WHERE path IN ({placeholders}) AND category = 3 AND tag_name != '__none__'",
                            chunk_p
                        )
                        paths_with_series.update(r[0] for r in cursor.fetchall())
                    for fp, t_series in stage2_series_only:
                        if fp not in paths_with_series:
                            resolved_records.append((fp, [], t_series, None, 0.95, "Title Series"))
                            series_only_added += 1

                _safe_emit(
                    self.signals.log,
                    f"✅ Stage 2 จับคู่จากชื่อไฟล์ & Danbooru Wiki ได้อีก {len(stage2_matches):,} ไฟล์"
                    + (f" (+เติมชื่อเรื่องให้ไฟล์ Unknown Series อีก {series_only_added:,} ไฟล์)" if series_only_added else "")
                )

            # --- Additive Safe Database Commit ---
            total_resolved = len(resolved_records)
            if total_resolved > 0 and self.running:
                _safe_emit(self.signals.model_loading, f"💾 กำลังบันทึกผลลัพธ์จาก Danbooru ลงฐานข้อมูล ({total_resolved:,} ไฟล์)...")
                resolved_paths = [r[0] for r in resolved_records]
                paths_with_rating = set()
                for i in range(0, len(resolved_paths), 500):
                    chunk_p = resolved_paths[i:i + 500]
                    placeholders = ",".join(["?"] * len(chunk_p))
                    cursor.execute(
                        f"SELECT DISTINCT path FROM file_tags WHERE path IN ({placeholders}) AND category IN (5, 9)",
                        chunk_p
                    )
                    paths_with_rating.update(r[0] for r in cursor.fetchall())

                insert_rows = []
                committed_count = 0
                save_start_time = time.time()
                for idx, (fp, chars, series, rating, conf, src_label) in enumerate(resolved_records):
                    if not self.running:
                        break
                    for c in chars:
                        insert_rows.append((fp, c, 4, conf))
                    for s in series:
                        insert_rows.append((fp, s, 3, conf))
                    if rating and fp not in paths_with_rating:
                        insert_rows.append((fp, rating, 5, 0.90))
                        paths_with_rating.add(fp)

                    _safe_emit(
                        self.signals.item_tagged,
                        fp,
                        [(c, conf) for c in chars],
                        [(s, conf) for s in series],
                        [],
                        rating or "general"
                    )
                    done = idx + 1
                    elapsed_save = max(0.001, time.time() - save_start_time)
                    fps = done / elapsed_save
                    eta = (total_resolved - done) / fps if fps > 0 else 0.0
                    _safe_emit(self.signals.progress, done, total_resolved, os.path.basename(fp), fps, eta)
                    _safe_emit(
                        self.signals.stage_progress,
                        "Save DB: บันทึกผลลงฐานข้อมูล",
                        "ไฟล์",
                        done,
                        total_resolved,
                        self._calc_overall(0.90 + 0.10 * (done / max(1, total_resolved))),
                        os.path.basename(fp),
                        fps,
                        eta,
                    )

                    if len(insert_rows) >= 500 or done == total_resolved:
                        cursor.executemany(
                            "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                            insert_rows
                        )
                        conn.commit()
                        insert_rows = []
                        committed_count = done
                        _safe_emit(self.signals.batch_saved, committed_count)

                invalidate_tag_stats_cache(self.db_file)
            else:
                _safe_emit(self.signals.log, "ℹ️ ไม่พบชื่อตัวละครเพิ่มเติมจาก Danbooru สำหรับไฟล์ชุดนี้")
                if self.running:
                    _safe_emit(
                        self.signals.stage_progress,
                        "เสร็จสมบูรณ์",
                        "ไฟล์",
                        total_unknown,
                        total_unknown,
                        self._calc_overall(1.0),
                        "",
                        0.0,
                        0.0,
                    )

            total_elapsed = time.time() - start_time
            _safe_emit(
                self.signals.log,
                f"🎉 Danbooru Tag Resolver เสร็จสิ้น: ระบุตัวละครได้ {total_resolved:,} / {total_unknown:,} ไฟล์ (ใช้เวลา {total_elapsed:.1f} วินาที)"
            )
            return total_resolved, errors, total_elapsed

        except Exception as e:
            logging.error(f"DanbooruTagResolverWorker error: {e}")
            _safe_emit(self.signals.log, f"❌ เกิดข้อผิดพลาดในการค้นหาผ่าน Danbooru: {e}")
            return len(resolved_records), errors + 1, time.time() - start_time
        finally:
            if own_client:
                try:
                    client.close()
                except Exception:
                    pass

    @pyqtSlot()
    def run(self):
        resolved_count, error_count, total_elapsed = self.resolve()
        _safe_emit(self.signals.finished, resolved_count, error_count, total_elapsed)


class MasterCascadeTagWorker(QRunnable):
    """
    Resumable Wave-Interleaved 3-Tier Master Tagging Cascade:
      Processes artworks in rolling waves (default 40 Illust IDs per wave, ordered by artist folder):
        1) Tier 1 (Danbooru Full Tags): 1 batch `pixiv:` request per wave -> full human-curated tags.
        2) Tier 2 (Anonymous Pixiv Public API + Danbooru Wiki): Only IDs missed by Danbooru in this wave.
        3) Tier 3 (Local AI All Best 3-in-1 Ensemble): Runs inline immediately on files missed by both
           Danbooru & Pixiv (overlapping GPU inference time with Pixiv rate-limit cooldown!), then
           returns to Danbooru for the next wave.
      This naturally spaces out API traffic to both Danbooru & Pixiv, eliminates idle cooldown waits,
      keeps AI models warm in VRAM (lazy-loaded once), and completes artist folders end-to-end.
    """
    NEGATIVE_CACHE_TTL = 14 * 86400

    def __init__(
        self,
        root_path=None,
        db_file=DB_FILE,
        use_gpu=True,
        use_fp16=True,
        model_key="speed-duo-ensemble",
        storage_mode="auto",
        char_threshold=DEFAULT_CHARACTER_THRESHOLD,
        gen_threshold=DEFAULT_GENERAL_THRESHOLD,
        threshold_mode="recommended",
        inference_batch=16,
        danbooru_client=None,
        gelbooru_client=None,
        pixiv_fetcher=None,
        pixiv_batch_fetcher=None,
        pixiv_delay_range=(1.05, 1.45),
        run_ai_tier=True,
        wave_size=60,
        pixiv_batch_only=False,
        pixiv_batch_min_group=4,
    ):
        super().__init__()
        self.root_path = root_path
        self.db_file = db_file
        self.use_gpu = use_gpu
        self.use_fp16 = use_fp16
        self.model_key = model_key or "speed-duo-ensemble"
        self.storage_mode = storage_mode
        self.char_threshold = char_threshold
        self.gen_threshold = gen_threshold
        self.threshold_mode = threshold_mode
        self.inference_batch = max(1, int(inference_batch or 16))
        self._external_danbooru_client = danbooru_client
        self._external_gelbooru_client = gelbooru_client
        self._pixiv_fetcher = pixiv_fetcher
        self._pixiv_batch_fetcher = pixiv_batch_fetcher
        self.pixiv_delay_range = pixiv_delay_range
        self.run_ai_tier = bool(run_ai_tier)
        self.wave_size = max(1, min(60, int(wave_size or 60)))
        self.pixiv_batch_only = bool(pixiv_batch_only)
        self.pixiv_batch_min_group = max(2, int(pixiv_batch_min_group or 4))

        self.signals = AiTagWorkerSignals()
        self.running = True
        self._user_stopped = False
        self.is_paused = False
        self._pause_cond = threading.Condition()
        self._db_lock = threading.Lock()
        self._stat_lock = threading.Lock()
        self._mem_cjk_char = {}
        self._mem_cjk_kata = {}
        self._mem_cjk_scoped = {}
        self._mem_cjk_series = {}
        self._mem_slug = {}
        self._mem_char_series = {}
        self._ai_tagger = None
        self._ai_tagger_init_attempted = False
        self._ai_is_heterogeneous = False
        self._ai_sub_specs = []
        self._ai_preprocess_mode = "wd"
        self._ai_target_size = 448
        self._ai_is_nchw = False
        self._ai_target_dtype = np.float32
        self._ai_batch_cap = self.inference_batch

    def _cleanup_ai_tagger(self):
        if getattr(self, "_ai_tagger", None) is not None:
            try:
                self._ai_tagger.unload()
            except Exception:
                pass
            self._ai_tagger = None

    def _ensure_ai_tagger(self):
        """Lazy-loads Tier 3 AI tagger once on first miss and keeps it warm across all waves."""
        if self._ai_tagger is not None:
            return self._ai_tagger
        if self._ai_tagger_init_attempted or not self.run_ai_tier:
            return None
        self._ai_tagger_init_attempted = True

        from tagger import WD14Tagger, get_model_paths
        chosen_model = self.model_key
        if not WD14Tagger.is_model_installed(chosen_model):
            for fallback_key in ("speed-duo-ensemble", "all-best-ensemble", "camie-tagger-v2", "wd-v3-eva02-large", "pixai-tagger-v0.9", "wd-v3-convnext", "wd-v1-4-convnext-v2"):
                if WD14Tagger.is_model_installed(fallback_key):
                    chosen_model = fallback_key
                    break

        if not WD14Tagger.is_model_installed(chosen_model):
            _safe_emit(self.signals.log, "⚠️ [Tier 3 AI] ไม่พบโมเดล AI ในเครื่อง กรุณาดาวน์โหลดโมเดลก่อนใช้งาน")
            return None

        meta = get_model_paths(chosen_model)["meta"]
        _safe_emit(self.signals.model_loading, f"🤖 กำลังโหลด {meta['short_name']} เข้า GPU สำหรับ Tier 3 (โหลดครั้งเดียวใช้ทุก Wave)...")
        try:
            tagger = WD14Tagger(model_key=chosen_model, use_gpu=self.use_gpu, use_fp16=self.use_fp16 if self.use_gpu else False)
            tagger.load_model()
            self._ai_tagger = tagger
            self._ai_is_heterogeneous = getattr(tagger, "is_heterogeneous", False)
            self._ai_sub_specs = tagger.get_sub_preprocess_specs() if self._ai_is_heterogeneous else []
            self._ai_preprocess_mode = getattr(tagger, "preprocess_mode", "wd")
            self._ai_target_size = getattr(tagger, "default_input_size", 448)
            self._ai_is_nchw = self._ai_preprocess_mode in ("pixai", "camie")
            if not self._ai_is_heterogeneous and len(tagger.input_shape) == 4:
                if tagger.input_shape[1] == 3:
                    self._ai_is_nchw = True
                    if isinstance(tagger.input_shape[2], int) and tagger.input_shape[2] > 3:
                        self._ai_target_size = tagger.input_shape[2]
                elif isinstance(tagger.input_shape[1], int) and tagger.input_shape[1] > 3:
                    self._ai_target_size = tagger.input_shape[1]
            self._ai_target_dtype = tagger.input_dtype
            het_cap = 8 if len(self._ai_sub_specs) <= 2 else 4
            self._ai_batch_cap = min(self.inference_batch, het_cap) if self._ai_is_heterogeneous else self.inference_batch
            _safe_emit(self.signals.log, f"✅ [Tier 3 AI] โหลด {meta['short_name']} สำเร็จ ({tagger.active_provider}) — พร้อมสลับทำงานทันทีในทุก Wave")
            return tagger
        except Exception as e:
            _safe_emit(self.signals.log, f"❌ [Tier 3 AI] โหลดโมเดลไม่สำเร็จ: {e}")
            return None

    def _enrich_unknown_chars_from_title(self, conn, cursor, danbooru_client, local_ips_map, fp, res, now):
        """
        When Tier 3 AI misses characters OR series on a file (e.g. rare/new character, cropped art, or OC),
        checks filename title strictly against:
          1) Local 63k Danbooru vocab (0ms offline: 5,364 series phrases, multi-word character slugs,
             unambiguous single Latin names, and series-scoped Latin disambiguation using both
             title series hints and AI-detected series)
          2) Danbooru Tags & Wiki (cached in RAM + SQLite: full CJK names, spaced/sentence-extracted CJK,
             unique Katakana >= 4 with min_post_count=50, and series-scoped short CJK names)
          3) Explicit OC / Original markers ('オリジナル' / 'OC' / 'Original') -> 'original' series tag
        and adds verified character (cat 4) + series (cat 3) alongside AI's general/rating tags.
        """
        if not res:
            return
        need_chars = not res.get("characters")
        need_series = not res.get("series")
        if not need_chars and not need_series:
            return
        info = parse_pixiv_filename_info(os.path.basename(fp))
        title = info.get("title", "")
        if not title:
            return

        local_vocab = load_local_danbooru_vocab()
        cand = extract_character_candidates_from_title(
            title, series_phrase_map=local_vocab.get("series_phrase_to_tag")
        )
        title_series_hints = cand.get("series_hints") or []
        is_original_title = bool(cand.get("is_original"))
        latin_groups = cand.get("latin_groups") or []
        single_latin = cand.get("single_latin_words") or []
        cjk_names = cand.get("cjk_names") or []
        katakana_names = cand.get("katakana_names") or []
        short_cjk_hints = cand.get("short_cjk_hints") or []
        active_series_hints = list(dict.fromkeys(
            title_series_hints + [s[0] for s in (res.get("series") or []) if s and s[0]]
        ))

        has_char_cands = need_chars and bool(
            latin_groups or single_latin or cjk_names or katakana_names or (active_series_hints and short_cjk_hints)
        )
        has_series_cands = need_series and bool(title_series_hints or is_original_title)
        if not has_char_cands and not has_series_cands:
            return

        local_chars = local_vocab["characters"]
        local_non_chars = local_vocab["series"] | local_vocab["general"]
        eff_ips_map = local_ips_map if local_ips_map else local_vocab.get("ips", {})

        found_chars = []
        if has_char_cands:
            # Resolve Latin slugs (Local 63k Danbooru vocab incl. multiword _(series) -> RAM -> SQLite -> Danbooru)
            offline_mw_hits = {}
            all_slugs = []
            seen_mw_s = set()
            for grp in latin_groups:
                off_mw = resolve_multiword_latin_group_offline(grp, active_series_hints, local_vocab)
                if off_mw:
                    offline_mw_hits[tuple(grp)] = off_mw
                    continue
                for s in grp:
                    if s not in seen_mw_s:
                        seen_mw_s.add(s)
                        all_slugs.append(s)
            slugs_missing_ram = []
            for s in all_slugs:
                if s in self._mem_slug:
                    continue
                if s in local_chars:
                    self._mem_slug[s] = True
                    continue
                if s in local_non_chars:
                    self._mem_slug[s] = False
                    continue
                slugs_missing_ram.append(s)
            if slugs_missing_ram:
                db_c = DanbooruTagResolverWorker._load_cache_entries(cursor, [f"slug:{s}" for s in slugs_missing_ram])
                slugs_api = []
                for s in slugs_missing_ram:
                    ck = f"slug:{s}"
                    if ck in db_c:
                        val, ts = db_c[ck]
                        if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                            self._mem_slug[s] = bool(val)
                            continue
                    slugs_api.append(s)
                if slugs_api and danbooru_client is not None and self.running:
                    try:
                        matched = danbooru_client.resolve_character_slugs_batch(slugs_api, cancel_check=lambda: not self.running)
                        to_save = {}
                        for s in slugs_api:
                            ok = s in matched
                            self._mem_slug[s] = ok
                            to_save[f"slug:{s}"] = 1 if ok else 0
                        with self._db_lock:
                            DanbooruTagResolverWorker._save_cache_entries(conn, cursor, to_save)
                    except Exception as e:
                        logging.debug(f"Danbooru slug batch lookup skipped (transient error): {e}")

            # Resolve strict CJK full names (RAM -> SQLite -> Danbooru Wiki)
            cjk_missing_ram = [n for n in cjk_names if n not in self._mem_cjk_char]
            if cjk_missing_ram:
                db_c = DanbooruTagResolverWorker._load_cache_entries(cursor, [f"cjk:{n}" for n in cjk_missing_ram])
                cjk_api = []
                for n in cjk_missing_ram:
                    ck = f"cjk:{n}"
                    if ck in db_c:
                        val, ts = db_c[ck]
                        if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                            self._mem_cjk_char[n] = val
                            continue
                    cjk_api.append(n)
                if cjk_api and danbooru_client is not None and self.running:
                    try:
                        matched_map = danbooru_client.resolve_cjk_character_names_batch(cjk_api, cancel_check=lambda: not self.running)
                        to_save = {}
                        for n in cjk_api:
                            v = matched_map.get(n)
                            self._mem_cjk_char[n] = v
                            to_save[f"cjk:{n}"] = v
                        with self._db_lock:
                            DanbooruTagResolverWorker._save_cache_entries(conn, cursor, to_save)
                    except Exception as e:
                        logging.debug(f"Danbooru CJK char batch lookup skipped (transient error): {e}")

            # Resolve unique Katakana >= 4 (RAM -> SQLite cjk_kata: -> Danbooru Wiki min_post_count=50)
            kata_missing_ram = [n for n in katakana_names if n not in self._mem_cjk_kata]
            if kata_missing_ram:
                db_k = DanbooruTagResolverWorker._load_cache_entries(cursor, [f"cjk_kata:{n}" for n in kata_missing_ram])
                kata_api = []
                for n in kata_missing_ram:
                    ck = f"cjk_kata:{n}"
                    if ck in db_k:
                        val, ts = db_k[ck]
                        if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                            self._mem_cjk_kata[n] = val
                            continue
                    kata_api.append(n)
                if kata_api and danbooru_client is not None and self.running:
                    try:
                        matched_k = danbooru_client.resolve_cjk_character_names_batch(
                            kata_api,
                            cancel_check=lambda: not self.running,
                            min_post_count=50,
                            local_ips_map=eff_ips_map,
                        )
                        to_save = {}
                        for n in kata_api:
                            v = matched_k.get(n)
                            self._mem_cjk_kata[n] = v
                            to_save[f"cjk_kata:{n}"] = v
                        with self._db_lock:
                            DanbooruTagResolverWorker._save_cache_entries(conn, cursor, to_save)
                    except TypeError:
                        pass

            # Resolve series-scoped short CJK names when title OR AI gave a series hint
            scoped_hints_tuple = tuple(sorted(active_series_hints)) if active_series_hints else ()
            scoped_hints_str = ",".join(scoped_hints_tuple)
            if scoped_hints_tuple and short_cjk_hints:
                already_found_cjk = {n for n in cjk_names if self._mem_cjk_char.get(n)} | {
                    n for n in katakana_names if self._mem_cjk_kata.get(n)
                }
                scoped_cands = [n for n in short_cjk_hints if n not in already_found_cjk]
                scoped_missing_ram = [n for n in scoped_cands if (n, scoped_hints_tuple) not in self._mem_cjk_scoped]
                if scoped_missing_ram:
                    db_sc = DanbooruTagResolverWorker._load_cache_entries(
                        cursor, [f"cjk_s:{scoped_hints_str}:{n}" for n in scoped_missing_ram]
                    )
                    scoped_api = []
                    for n in scoped_missing_ram:
                        ck = f"cjk_s:{scoped_hints_str}:{n}"
                        if ck in db_sc:
                            val, ts = db_sc[ck]
                            if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                                self._mem_cjk_scoped[(n, scoped_hints_tuple)] = val
                                continue
                        scoped_api.append(n)
                    if scoped_api and danbooru_client is not None and self.running:
                        try:
                            matched_sc = danbooru_client.resolve_cjk_character_names_batch(
                                scoped_api,
                                cancel_check=lambda: not self.running,
                                min_post_count=1,
                                series_hints_by_name={n: list(scoped_hints_tuple) for n in scoped_api},
                                local_ips_map=eff_ips_map,
                            )
                            to_save = {}
                            for n in scoped_api:
                                v = matched_sc.get(n)
                                self._mem_cjk_scoped[(n, scoped_hints_tuple)] = v
                                to_save[f"cjk_s:{scoped_hints_str}:{n}"] = v
                            with self._db_lock:
                                DanbooruTagResolverWorker._save_cache_entries(conn, cursor, to_save)
                        except TypeError:
                            pass

            seen_fc = set()
            for grp in latin_groups:
                off_mw = offline_mw_hits.get(tuple(grp))
                if off_mw:
                    if off_mw not in seen_fc:
                        seen_fc.add(off_mw)
                        found_chars.append(off_mw)
                    continue
                collapsed = collapse_same_character_tags([s for s in grp if self._mem_slug.get(s)])
                if collapsed and collapsed not in seen_fc:
                    seen_fc.add(collapsed)
                    found_chars.append(collapsed)
            for sl_tag in resolve_single_and_series_latin_offline(single_latin, active_series_hints, local_vocab):
                if sl_tag not in seen_fc:
                    seen_fc.add(sl_tag)
                    found_chars.append(sl_tag)
            for n in cjk_names:
                v = self._mem_cjk_char.get(n)
                if v and v not in seen_fc:
                    seen_fc.add(v)
                    found_chars.append(v)
            for n in katakana_names:
                v = self._mem_cjk_kata.get(n)
                if v and v not in seen_fc:
                    seen_fc.add(v)
                    found_chars.append(v)
            if scoped_hints_tuple and short_cjk_hints:
                for n in short_cjk_hints:
                    v = self._mem_cjk_scoped.get((n, scoped_hints_tuple))
                    if v and v not in seen_fc:
                        seen_fc.add(v)
                        found_chars.append(v)

        # Resolve series for found characters + fallback to verified title series hints / OC original
        existing_series = {s[0] for s in res.get("series", [])}
        series_to_add = []
        chars_api_series = []
        for c in found_chars:
            if c in self._mem_char_series:
                for s_tag in self._mem_char_series[c]:
                    if s_tag not in existing_series:
                        existing_series.add(s_tag)
                        series_to_add.append(s_tag)
            elif c in eff_ips_map:
                self._mem_char_series[c] = list(eff_ips_map[c])
                for s_tag in self._mem_char_series[c]:
                    if s_tag not in existing_series:
                        existing_series.add(s_tag)
                        series_to_add.append(s_tag)
            else:
                chars_api_series.append(c)

        if chars_api_series and self.running:
            db_cs = DanbooruTagResolverWorker._load_cache_entries(cursor, [f"char_series:{c}" for c in chars_api_series])
            still_api = []
            for c in chars_api_series:
                ck = f"char_series:{c}"
                if ck in db_cs:
                    val, ts = db_cs[ck]
                    if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                        self._mem_char_series[c] = list(val or [])
                        continue
                still_api.append(c)
            if still_api and danbooru_client is not None and self.running:
                api_s = danbooru_client.resolve_series_for_characters(
                    still_api, local_ips_map=eff_ips_map, cancel_check=lambda: not self.running
                )
                to_save = {}
                for c in still_api:
                    s_list = api_s.get(c, [])
                    self._mem_char_series[c] = s_list
                    to_save[f"char_series:{c}"] = s_list
                with self._db_lock:
                    DanbooruTagResolverWorker._save_cache_entries(conn, cursor, to_save)
            for c in chars_api_series:
                for s_tag in self._mem_char_series.get(c, []):
                    if s_tag not in existing_series:
                        existing_series.add(s_tag)
                        series_to_add.append(s_tag)

        # Fill Unknown Series directly from verified title series hints (0ms offline)
        if not existing_series and title_series_hints:
            for s_tag in title_series_hints:
                if s_tag not in existing_series:
                    existing_series.add(s_tag)
                    series_to_add.append(s_tag)

        # Tag explicit OC / Original titles as 'original' when no character or other series matched
        if not existing_series and is_original_title and not res.get("characters") and not found_chars:
            existing_series.add("original")
            series_to_add.append("original")

        if not found_chars and not series_to_add:
            return

        for c in found_chars:
            res["characters"].append((c, 0.95))
            res["all_tags"].append((c, 4, 0.95))
        for s_tag in series_to_add:
            res["series"].append((s_tag, 0.95))
            res["all_tags"].append((s_tag, 3, 0.95))

    def _tag_files_with_ai(self, conn, cursor, file_paths, on_tagged_cb, danbooru_client=None, local_ips_map=None):
        """Runs Tier 3 AI inference on missed files (+ optional Filename/Wiki character assist) and commits thread-safely."""
        if not file_paths or not self.running or not self.run_ai_tier:
            return 0, 0
        tagger = self._ensure_ai_tagger()
        if tagger is None:
            for fp in file_paths:
                on_tagged_cb(fp, None)
            return 0, len(file_paths)

        tagged_cnt = 0
        err_cnt = 0
        b_size = self._ai_batch_cap
        now = time.time()
        ips_map = local_ips_map if local_ips_map is not None else {}

        for start_i in range(0, len(file_paths), b_size):
            self._wait_if_paused()
            if not self.running:
                break
            chunk_paths = file_paths[start_i:start_i + b_size]
            valid_items = []
            for fp in chunk_paths:
                tensor = None
                try:
                    if os.path.exists(fp):
                        ext = os.path.splitext(fp)[1].lower()
                        if _CV2_AVAILABLE and ext in ('.jpg', '.jpeg', '.png', '.webp', '.bmp'):
                            if self._ai_is_heterogeneous:
                                tensor = decode_image_cv2_multi(fp, self._ai_sub_specs)
                            else:
                                tensor = decode_image_cv2_for_wd14(
                                    fp,
                                    target_size=self._ai_target_size,
                                    target_dtype=self._ai_target_dtype,
                                    nchw=self._ai_is_nchw,
                                    preprocess_mode=self._ai_preprocess_mode,
                                )
                            if tensor is None:
                                tensor = tagger.prepare_media_tensor(fp)
                        else:
                            tensor = tagger.prepare_media_tensor(fp)
                except Exception:
                    tensor = None

                if tensor is not None:
                    valid_items.append((fp, tensor))
                else:
                    err_cnt += 1
                    on_tagged_cb(fp, None)

            if not valid_items:
                continue

            try:
                fps_list, tensors = zip(*valid_items)
                if isinstance(tensors[0], dict):
                    stacked = {k: np.concatenate([td[k] for td in tensors], axis=0) for k in tensors[0].keys()}
                else:
                    stacked = np.concatenate(tensors, axis=0)

                batch_results = tagger.predict_tensor_batch(
                    stacked,
                    char_threshold=self.char_threshold,
                    gen_threshold=self.gen_threshold,
                    threshold_mode=self.threshold_mode,
                )
                insert_rows = []
                for fp, res in zip(fps_list, batch_results):
                    if res and res.get("all_tags"):
                        if not res.get("characters") or not res.get("series"):
                            try:
                                self._enrich_unknown_chars_from_title(conn, cursor, danbooru_client, ips_map, fp, res, now)
                            except Exception:
                                pass
                        for tag_name, cat_id, conf in res["all_tags"]:
                            insert_rows.append((fp, tag_name, cat_id, conf))
                        tagged_cnt += 1
                    else:
                        err_cnt += 1
                    on_tagged_cb(fp, res)

                if insert_rows:
                    with self._db_lock:
                        cursor.executemany(
                            "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                            insert_rows
                        )
                        conn.commit()
            except Exception as e:
                logging.error(f"[Tier 3 AI Inline] Batch inference error: {e}")
                err_cnt += len(valid_items)
                for fp, _ in valid_items:
                    on_tagged_cb(fp, None)

        return tagged_cnt, err_cnt

    def pause(self):
        with self._pause_cond:
            self.is_paused = True
            _safe_emit(self.signals.paused, True)

    def resume(self):
        with self._pause_cond:
            self.is_paused = False
            self._pause_cond.notify_all()
            _safe_emit(self.signals.paused, False)

    def stop(self):
        self._user_stopped = True
        self.running = False
        with self._pause_cond:
            self.is_paused = False
            self._pause_cond.notify_all()

    def _wait_if_paused(self):
        with self._pause_cond:
            while self.is_paused and self.running:
                self._pause_cond.wait(0.2)

    def _interruptible_sleep(self, seconds, step=0.2):
        elapsed = 0.0
        while self.running and elapsed < seconds:
            self._wait_if_paused()
            if not self.running:
                break
            time.sleep(min(step, seconds - elapsed))
            elapsed += step

    def _collect_untagged_files(self, cursor):
        search_folder = self.root_path
        if not search_folder and self.db_file == DB_FILE:
            try:
                search_folder = load_app_config().get('last_folder')
            except Exception:
                pass

        disk_files = []
        if search_folder and os.path.exists(search_folder):
            for dirpath, _, filenames in os.walk(search_folder):
                if not self.running:
                    break
                for fn in filenames:
                    if not fn.startswith('.') and os.path.splitext(fn)[1].lower() in ALL_MEDIA_EXT:
                        disk_files.append(os.path.join(dirpath, fn))

        if not disk_files:
            if self.root_path:
                from database import build_path_prefix_ranges
                ranges = build_path_prefix_ranges(self.root_path)
                or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
                params = [v for r in ranges for v in r]
                cursor.execute(f"SELECT path FROM file_index WHERE ({or_sql}) ORDER BY mtime DESC", params)
            else:
                cursor.execute("SELECT path FROM file_index ORDER BY mtime DESC")
            disk_files = [row[0] for row in cursor.fetchall()]

        if self.root_path:
            from database import build_path_prefix_ranges
            ranges = build_path_prefix_ranges(self.root_path)
            or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
            params = [v for r in ranges for v in r]
            cursor.execute(
                f"SELECT DISTINCT path FROM file_tags WHERE ({or_sql}) AND tag_name != '__none__' AND category NOT IN (5, 9, 10, 11, 99)",
                params
            )
        else:
            cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name != '__none__' AND category NOT IN (5, 9, 10, 11, 99)")
        tagged_set = {row[0] for row in cursor.fetchall()}
        tagged_norm = {os.path.normcase(os.path.normpath(p)) for p in tagged_set}

        untagged = [
            f for f in disk_files
            if f not in tagged_set and os.path.normcase(os.path.normpath(f)) not in tagged_norm
        ]
        return untagged, len(disk_files), len(tagged_set)

    @staticmethod
    def _match_full_danbooru_post(posts, page_index):
        """
        Matches a Danbooru post with FULL tags (character/series/general/rating) to a local file.
        Strictly avoids copying page-specific general tags from _p0 onto a different page _pK.
        """
        if not posts:
            return None

        def _has_tags(p):
            return bool(p.get("characters") or p.get("series") or p.get("general"))

        # 1. Exact _p<N> match
        if page_index is not None:
            for p in posts:
                if p.get("page") == page_index and _has_tags(p):
                    return p

        # 2. Standalone file (no _pN suffix or ugoira) -> match unnumbered or page 0 post
        if page_index is None:
            for p in posts:
                if p.get("page") is None and _has_tags(p):
                    return p
            for p in posts:
                if p.get("page") == 0 and _has_tags(p):
                    return p

        # 3. _p0 matching an unnumbered Danbooru source URL (e.g. pixiv.net/artworks/ID)
        if page_index == 0:
            for p in posts:
                if p.get("page") is None and _has_tags(p):
                    return p

        return None

    def _normalize_pixiv_batch(self, conn, cursor, client, local_ips_map, pixiv_payloads_by_id, now, local_vocab=None):
        """
        Normalizes a batch of Pixiv public API payloads into Danbooru-compatible
        (characters, series, general, rating) using:
          1) Local offline Danbooru vocabulary (~63k official tags in RAM — 0ms, 0 API calls)
          2) In-memory + SQLite persistent Danbooru Wiki & Tag cache
          3) Danbooru Wiki / Tags API ONLY for remaining uncached rare/Japanese terms
        """
        vocab = local_vocab if local_vocab is not None else load_local_danbooru_vocab()
        local_chars = vocab.get("characters") or set()
        local_non_chars = (vocab.get("series") or set()) | (vocab.get("general") or set())

        all_cjk_terms = []
        seen_cjk = set()
        all_latin_slugs = []
        seen_slugs = set()
        offline_hits = {}  # (raw, en) -> (cat, tag)

        for pid, payload in pixiv_payloads_by_id.items():
            if not payload or payload.get("status") != "ok":
                continue
            for t in payload.get("tags") or []:
                raw = str(t.get("tag") or "").strip()
                en = str(t.get("en") or "").strip()
                raw_low = raw.lower()
                if not raw or raw_low in ("r-18", "r-18g", "r18", "r18g") or is_pixiv_original_tag(raw, en):
                    continue

                pair_key = (raw, en)
                if pair_key not in offline_hits:
                    offline_hits[pair_key] = classify_pixiv_tag_offline(raw, en, vocab)

                # If already classified offline via 63k Danbooru vocab, skip Danbooru Wiki/Tags API completely!
                if offline_hits[pair_key] is not None:
                    continue

                if not raw.isascii() and len(raw) >= 2 and raw not in seen_cjk:
                    seen_cjk.add(raw)
                    all_cjk_terms.append(raw)
                if en:
                    cand = extract_character_candidates_from_title(en)
                    for grp in cand["latin_groups"]:
                        for s in grp:
                            if s not in seen_slugs and s not in local_chars and s not in local_non_chars:
                                seen_slugs.add(s)
                                all_latin_slugs.append(s)

        # 1. Resolve CJK -> Character (cat 4) via RAM -> SQLite -> Danbooru Wiki
        cjk_char_map = {}
        cjk_missing_ram = []
        for term in all_cjk_terms:
            if term in self._mem_cjk_char:
                cjk_char_map[term] = self._mem_cjk_char[term]
            else:
                cjk_missing_ram.append(term)
        cjk_char_cached = DanbooruTagResolverWorker._load_cache_entries(cursor, [f"cjk:{t}" for t in cjk_missing_ram]) if cjk_missing_ram else {}
        cjk_char_query = []
        for term in cjk_missing_ram:
            ck = f"cjk:{term}"
            if ck in cjk_char_cached:
                val, ts = cjk_char_cached[ck]
                if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                    cjk_char_map[term] = val
                    self._mem_cjk_char[term] = val
                    continue
            cjk_char_query.append(term)
        if cjk_char_query and self.running:
            try:
                fetched_cjk_char = client.resolve_cjk_character_names_batch(cjk_char_query, cancel_check=lambda: not self.running)
                to_save = {}
                for term in cjk_char_query:
                    v = fetched_cjk_char.get(term)
                    cjk_char_map[term] = v
                    self._mem_cjk_char[term] = v
                    to_save[f"cjk:{term}"] = v
                with self._db_lock:
                    DanbooruTagResolverWorker._save_cache_entries(conn, cursor, to_save)
            except Exception as e:
                logging.debug(f"Danbooru CJK char normalization batch skipped (transient error): {e}")

        # 2. Resolve remaining CJK -> Copyright/Series (cat 3) via RAM -> SQLite -> Danbooru Wiki
        remaining_cjk_for_series = [t for t in all_cjk_terms if not cjk_char_map.get(t)]
        cjk_series_map = {}
        cjk_ser_missing_ram = []
        for term in remaining_cjk_for_series:
            if term in self._mem_cjk_series:
                cjk_series_map[term] = self._mem_cjk_series[term]
            else:
                cjk_ser_missing_ram.append(term)
        cjk_ser_cached = DanbooruTagResolverWorker._load_cache_entries(cursor, [f"cjk_series:{t}" for t in cjk_ser_missing_ram]) if cjk_ser_missing_ram else {}
        cjk_ser_query = []
        for term in cjk_ser_missing_ram:
            ck = f"cjk_series:{term}"
            if ck in cjk_ser_cached:
                val, ts = cjk_ser_cached[ck]
                if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                    cjk_series_map[term] = val
                    self._mem_cjk_series[term] = val
                    continue
            cjk_ser_query.append(term)
        if cjk_ser_query and self.running:
            try:
                fetched_cjk_ser = client.resolve_cjk_copyright_names_batch(cjk_ser_query, cancel_check=lambda: not self.running)
                to_save = {}
                for term in cjk_ser_query:
                    v = fetched_cjk_ser.get(term)
                    cjk_series_map[term] = v
                    self._mem_cjk_series[term] = v
                    to_save[f"cjk_series:{term}"] = v
                with self._db_lock:
                    DanbooruTagResolverWorker._save_cache_entries(conn, cursor, to_save)
            except Exception as e:
                logging.debug(f"Danbooru CJK copyright normalization batch skipped (transient error): {e}")

        # 3. Resolve Latin character slugs from Pixiv English translations
        slug_valid = {}
        slug_missing_ram = []
        for s in all_latin_slugs:
            if s in self._mem_slug:
                slug_valid[s] = self._mem_slug[s]
            else:
                slug_missing_ram.append(s)
        slug_cached = DanbooruTagResolverWorker._load_cache_entries(cursor, [f"slug:{s}" for s in slug_missing_ram]) if slug_missing_ram else {}
        slug_query = []
        for s in slug_missing_ram:
            ck = f"slug:{s}"
            if ck in slug_cached:
                val, ts = slug_cached[ck]
                if val or (now - ts < self.NEGATIVE_CACHE_TTL):
                    slug_valid[s] = bool(val)
                    self._mem_slug[s] = bool(val)
                    continue
            slug_query.append(s)
        if slug_query and self.running:
            try:
                matched_slugs = client.resolve_character_slugs_batch(slug_query, cancel_check=lambda: not self.running)
                to_save = {}
                for s in slug_query:
                    ok = s in matched_slugs
                    slug_valid[s] = ok
                    self._mem_slug[s] = ok
                    to_save[f"slug:{s}"] = 1 if ok else 0
                with self._db_lock:
                    DanbooruTagResolverWorker._save_cache_entries(conn, cursor, to_save)
            except Exception as e:
                logging.debug(f"Danbooru slug normalization batch skipped (transient error): {e}")

        # 4. Assemble normalized tag sets per Illust ID
        from query_parser import NSFW_EXPLICIT_TAGS, SENSITIVE_ECCHI_TAGS
        explicit_set = set(NSFW_EXPLICIT_TAGS)
        sensitive_set = set(SENSITIVE_ECCHI_TAGS)

        normalized_by_id = {}
        for pid, payload in pixiv_payloads_by_id.items():
            if not payload or payload.get("status") != "ok":
                continue
            chars, seen_c = [], set()
            series, seen_s = [], set()
            general, seen_g = [], set()
            has_original = False
            raw_r18 = int(payload.get("x_restrict") or 0) >= 1

            # Pass 1 (0ms pre-scan): detect OC/Original markers and series hints across ALL tags
            # before classifying characters so generic nouns (`剣士`, `エペ`) never mis-match franchises!
            pre_series = set()
            for t in payload.get("tags") or []:
                raw0 = str(t.get("tag") or "").strip()
                en0 = str(t.get("en") or "").strip()
                if is_pixiv_original_tag(raw0, en0):
                    has_original = True
                    continue
                off0 = offline_hits.get((raw0, en0))
                if off0 is not None and off0[0] == 3:
                    pre_series.add(off0[1])
                ser0 = cjk_series_map.get(raw0)
                if ser0:
                    pre_series.add(ser0)
                for hint_txt in (raw0, en0):
                    if hint_txt:
                        for sh in extract_character_candidates_from_title(hint_txt).get("series_hints") or ():
                            pre_series.add(sh)

            # Pass 2: Full classification with OC & generic-noun franchise guard active
            for t in payload.get("tags") or []:
                raw = str(t.get("tag") or "").strip()
                en = str(t.get("en") or "").strip()
                raw_low = raw.lower()
                if raw_low in ("r-18", "r-18g", "r18", "r18g"):
                    raw_r18 = True
                    continue
                if is_pixiv_original_tag(raw, en):
                    has_original = True
                    continue

                # 0ms Offline local Danbooru vocabulary classification
                off_hit = offline_hits.get((raw, en))
                if off_hit is not None:
                    off_cat, off_tag = off_hit
                    if off_cat == 4:
                        if not is_false_generic_franchise_char(raw, en, off_tag, has_original, pre_series, local_ips_map):
                            if off_tag not in seen_c:
                                seen_c.add(off_tag)
                                chars.append(off_tag)
                                for ip_s in local_ips_map.get(off_tag, ()):
                                    if ip_s not in seen_s:
                                        seen_s.add(ip_s)
                                        series.append(ip_s)
                            continue
                    elif off_cat == 3:
                        if off_tag not in seen_s:
                            seen_s.add(off_tag)
                            series.append(off_tag)
                        continue
                    elif off_cat == 0:
                        if off_tag not in seen_g:
                            seen_g.add(off_tag)
                            general.append(off_tag)
                        continue

                matched_char = cjk_char_map.get(raw)
                if not matched_char and en:
                    cand = extract_character_candidates_from_title(en)
                    for grp in cand["latin_groups"]:
                        valid_in_grp = [s for s in grp if slug_valid.get(s)]
                        collapsed = collapse_same_character_tags(valid_in_grp)
                        if collapsed:
                            matched_char = collapsed
                            break

                if matched_char and is_false_generic_franchise_char(raw, en, matched_char, has_original, pre_series, local_ips_map):
                    matched_char = None

                if matched_char:
                    if matched_char not in seen_c:
                        seen_c.add(matched_char)
                        chars.append(matched_char)
                        for ip_s in local_ips_map.get(matched_char, ()):
                            if ip_s not in seen_s:
                                seen_s.add(ip_s)
                                series.append(ip_s)
                    continue

                matched_series = cjk_series_map.get(raw)
                if matched_series:
                    if matched_series not in seen_s:
                        seen_s.add(matched_series)
                        series.append(matched_series)
                    continue

                gen_tag = normalize_pixiv_tag_to_general(raw, en)
                if gen_tag and gen_tag not in seen_g:
                    seen_g.add(gen_tag)
                    general.append(gen_tag)

            if has_original and not series:
                series.append("original")

            if not (chars or series or general):
                continue

            if raw_r18 or (seen_g & explicit_set):
                rating = "explicit"
            elif seen_g & sensitive_set:
                rating = "sensitive"
            else:
                rating = "general"

            normalized_by_id[pid] = {
                "characters": chars,
                "series": series,
                "general": general,
                "rating": rating,
            }

        return normalized_by_id

    def run_cascade(self):
        """
        True 3-Lane Parallel Pipeline:
          - Lane 1 (Danbooru Thread): Prioritizes uncached Danbooru folders (60 IDs/req) while
            immediately routing cached-empty IDs to Lane 2 so Danbooru pulls ~48% of the library fast.
          - Lane 2 (Pixiv Thread): Sweeps artist folders via 48-ID anonymous `profile/illusts` batch
            first; remaining IDs either go to polite per-ID `/ajax/illust/{id}` (Standard) or jump
            directly to Lane 3 (Fast Batch-Only mode).
          - Lane 3 (GPU AI + Filename/Wiki Thread): Runs All Best 3-in-1 + strict Filename/Wiki
            character matcher continuously in parallel with Danbooru & Pixiv.
        """
        start_time = time.time()
        conn_main = get_thread_local_conn(self.db_file, timeout=30.0)
        cursor_main = conn_main.cursor()
        with self._db_lock:
            DanbooruTagResolverWorker._ensure_cache_table(cursor_main)
            conn_main.commit()

        mode_desc = "⚡ โหมดเร่งสปีด (3-Lane ขนาน + Pixiv Batch 48 + Wiki/AI)" if self.pixiv_batch_only else "🚀 โหมด 3-Lane ขนานเต็มรูปแบบ (Danbooru || Pixiv Batch 48 + เก็บตก || AI)"
        _safe_emit(self.signals.model_loading, f"{mode_desc}...")
        untagged_files, total_files, already_tagged = self._collect_untagged_files(cursor_main)
        if not self.running:
            return 0, 0, 0.0

        total_target_files = len(untagged_files)
        _safe_emit(
            self.signals.log,
            f"{mode_desc}: พบไฟล์ที่ยังไม่มีแท็ก {total_target_files:,} ไฟล์ "
            f"(ข้าม {already_tagged:,} ไฟล์ที่มีแท็กแล้ว จากทั้งหมด {total_files:,} ไฟล์)"
        )
        if total_target_files == 0:
            _safe_emit(self.signals.log, "✨ ไฟล์ทั้งหมดในขอบเขตมีแท็กครบถ้วนแล้ว!")
            return 0, 0, 0.0

        untagged_files.sort(key=lambda p: (os.path.dirname(p), p))

        own_danbooru = self._external_danbooru_client is None
        danbooru_client = self._external_danbooru_client if self._external_danbooru_client is not None else DanbooruClient()
        own_gelbooru = self._external_gelbooru_client is None
        if self._external_gelbooru_client is False:
            gelbooru_client = None
        elif self._external_gelbooru_client is not None:
            gelbooru_client = self._external_gelbooru_client
        else:
            gelbooru_client = GelbooruClient()
        gelbooru_active = bool(gelbooru_client and gelbooru_client.is_configured)
        local_vocab = load_local_danbooru_vocab()
        local_ips_map = local_vocab.get("ips", {})
        if local_vocab["characters"] or local_vocab["general"]:
            _safe_emit(
                self.signals.log,
                f"📚 โหลดคลังคำศัพท์ Danbooru ในเครื่องแล้ว: ตัวละคร {len(local_vocab['characters']):,} | "
                f"เรื่อง {len(local_vocab['series']):,} | แท็กทั่วไป {len(local_vocab['general']):,} รายการ (เช็กออฟไลน์ 0ms)"
            )
        if gelbooru_active:
            _safe_emit(
                self.signals.log,
                "🟦 [Tier 1B Gelbooru] ตรวจพบ Gelbooru API Key — เปิดใช้งานสายค้นหา MD5 ความเร็วสูง (~7 req/s) ดักจับภาพ R-18 ก่อนส่งต่อ Pixiv!"
            )
        fetch_single_fn = self._pixiv_fetcher if self._pixiv_fetcher is not None else fetch_pixiv_public_illust_tags
        fetch_batch_fn = self._pixiv_batch_fetcher if self._pixiv_batch_fetcher is not None else fetch_pixiv_artist_illusts_batch
        d_min, d_max = self.pixiv_delay_range

        counters = {
            "t1": 0, "t1b": 0, "t2": 0, "t3": 0,
            "errors": 0, "processed": 0,
            "px_batch_hits": 0, "px_deleted_artist_skipped": 0,
            "px_ratelimited": False,
        }
        now = time.time()

        # Pre-load known deleted Pixiv artist IDs (from `artists` table + `danbooru_tag_cache`)
        # so we NEVER waste per-ID Pixiv requests on accounts that have left Pixiv!
        deleted_artist_ids = set()
        try:
            cursor_main.execute("SELECT artist_id FROM artists WHERE name = '[Deleted User]'")
            for (daid,) in cursor_main.fetchall():
                if daid and str(daid).isdigit():
                    deleted_artist_ids.add(str(daid))
        except Exception:
            pass
        try:
            cursor_main.execute(
                "SELECT cache_key, payload_json, updated_at FROM danbooru_tag_cache WHERE cache_key LIKE 'pixiv_artist_deleted:%'"
            )
            for ck, pj, ts in cursor_main.fetchall():
                try:
                    if json.loads(pj) and (now - float(ts or 0.0) < self.NEGATIVE_CACHE_TTL):
                        deleted_artist_ids.add(ck.split(":", 1)[1])
                except Exception:
                    pass
        except Exception:
            pass

        def _advance_progress(fp_or_label):
            with self._stat_lock:
                counters["processed"] += 1
                done = counters["processed"]
            elapsed_now = max(0.001, time.time() - start_time)
            fps = done / elapsed_now
            eta = max(0.0, (total_target_files - done) / fps) if fps > 0 else 0.0
            _safe_emit(
                self.signals.progress,
                min(done, total_target_files),
                total_target_files,
                os.path.basename(fp_or_label),
                fps,
                eta
            )

        ai_stopped = threading.Event()

        def _put_safe(q_obj, item):
            while self.running:
                if q_obj is ai_queue and ai_stopped.is_set():
                    return False
                try:
                    q_obj.put(item, timeout=0.2)
                    return True
                except queue.Full:
                    continue
            return False

        def _group_missed_by_artist(missed_pairs):
            """Groups [(iid, fps)] into [(artist_id, [(iid, fps), ...])] chunks of <= 48 IDs."""
            by_artist = {}
            order = []
            for iid, fps in missed_pairs:
                parent_name = os.path.basename(os.path.dirname(fps[0])) if fps else ""
                aid = parent_name if parent_name.isdigit() else ""
                if aid not in by_artist:
                    by_artist[aid] = []
                    order.append(aid)
                by_artist[aid].append((iid, fps))
            out = []
            for aid in order:
                items = by_artist[aid]
                for i in range(0, len(items), 48):
                    out.append((aid, items[i:i + 48]))
            return out

        def _commit_danbooru_matches(conn, cursor, iid_list, posts_by_id_map):
            dan_rows = []
            missed_pairs = []
            matched_cnt = 0
            for iid in iid_list:
                plist = posts_by_id_map.get(iid, [])
                missed_fps = []
                for fp in files_by_id.get(iid, []):
                    match = self._match_full_danbooru_post(plist, parsed_info[fp].get("page_index")) if plist else None
                    if match:
                        chars = match.get("characters") or []
                        series = match.get("series") or []
                        general = match.get("general") or []
                        rating = match.get("rating") or "general"
                        for c in chars:
                            dan_rows.append((fp, c, 4, 1.0))
                        for s in series:
                            dan_rows.append((fp, s, 3, 1.0))
                        for g in general:
                            dan_rows.append((fp, g, 0, 1.0))
                        dan_rows.append((fp, rating, 5, 1.0))
                        matched_cnt += 1
                        with self._stat_lock:
                            counters["t1"] += 1
                        _safe_emit(
                            self.signals.item_tagged,
                            fp,
                            [(c, 1.0) for c in chars],
                            [(s, 1.0) for s in series],
                            [(g, 1.0) for g in general[:8]],
                            rating
                        )
                        _advance_progress(fp)
                    else:
                        missed_fps.append(fp)
                if missed_fps:
                    missed_pairs.append((iid, missed_fps))
            if dan_rows:
                with self._db_lock:
                    cursor.executemany(
                        "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                        dan_rows
                    )
                    conn.commit()
            return matched_cnt, missed_pairs

        try:
            # Parse filenames once & group by Illust ID
            parsed_info = {}
            files_by_id = {}
            unique_ids = []
            non_pixiv_files = []
            for fp in untagged_files:
                info = parse_pixiv_filename_info(os.path.basename(fp))
                parsed_info[fp] = info
                iid = info.get("illust_id")
                if iid:
                    if iid not in files_by_id:
                        files_by_id[iid] = []
                        unique_ids.append(iid)
                    files_by_id[iid].append(fp)
                else:
                    non_pixiv_files.append(fp)

            # Smart Danbooru Priority Split:
            # - Cached positive hits -> commit immediately
            # - Cached empty ([]) -> route straight to Lane 2 (Pixiv) at t=0
            # - Uncached IDs -> Lane 1 (Danbooru) fetches immediately without waiting behind cached misses!
            cached_dan_all = DanbooruTagResolverWorker._load_cache_entries(
                cursor_main, [f"danbooru_full:{iid}" for iid in unique_ids]
            ) if unique_ids else {}

            cached_hit_posts = {}
            cached_hit_ids = []
            cached_empty_missed = []
            uncached_dan_ids = []

            for iid in unique_ids:
                ck = f"danbooru_full:{iid}"
                if ck in cached_dan_all:
                    payload, ts = cached_dan_all[ck]
                    if payload:
                        cached_hit_posts[iid] = payload
                        cached_hit_ids.append(iid)
                        continue
                    if now - ts < self.NEGATIVE_CACHE_TTL:
                        cached_empty_missed.append((iid, files_by_id[iid]))
                        continue
                uncached_dan_ids.append(iid)

            if cached_hit_ids:
                _, leftover_from_hits = _commit_danbooru_matches(conn_main, cursor_main, cached_hit_ids, cached_hit_posts)
                cached_empty_missed.extend(leftover_from_hits)
                invalidate_tag_stats_cache(self.db_file)

            pre_cached_pixiv_groups = _group_missed_by_artist(cached_empty_missed)
            _safe_emit(
                self.signals.log,
                f"⚡ แยกคิวขนาน 3 สาย: Danbooru ใหม่ {len(uncached_dan_ids):,} IDs || "
                f"คิว Pixiv รอเก็บตกทันที {len(cached_empty_missed):,} IDs || ไฟล์ไม่มีเลข Pixiv {len(non_pixiv_files):,} ไฟล์"
            )

            # Unbounded queues ensure upstream lanes NEVER stall behind downstream pacing
            gelbooru_queue = queue.Queue() if gelbooru_active else None
            pixiv_queue = queue.Queue()
            norm_queue = queue.Queue()
            ai_queue = queue.Queue(maxsize=256)
            dan_downstream_queue = gelbooru_queue if gelbooru_active else pixiv_queue
            gelbooru_pre_groups = list(pre_cached_pixiv_groups) if gelbooru_active else []
            pixiv_pre_groups = [] if gelbooru_active else list(pre_cached_pixiv_groups)

            # -----------------------------------------------------------------
            # LANE 1: DANBOORU FULL TAGS THREAD (60 IDs/Req, Runs Independently)
            # -----------------------------------------------------------------
            def _danbooru_lane():
                total_batches = (len(uncached_dan_ids) + self.wave_size - 1) // self.wave_size if uncached_dan_ids else 0
                try:
                    conn_d = get_thread_local_conn(self.db_file, timeout=30.0)
                    cur_d = conn_d.cursor()
                    for b_idx, start_i in enumerate(range(0, len(uncached_dan_ids), self.wave_size), start=1):
                        self._wait_if_paused()
                        if not self.running:
                            break
                        chunk = uncached_dan_ids[start_i:start_i + self.wave_size]
                        fetched = {}
                        try:
                            fetched = danbooru_client.fetch_posts_by_pixiv_ids(
                                chunk,
                                cancel_check=lambda: not self.running,
                                include_general=True
                            )
                            if self.running:
                                to_cache = {f"danbooru_full:{iid}": fetched.get(iid, []) for iid in chunk}
                                with self._db_lock:
                                    DanbooruTagResolverWorker._save_cache_entries(conn_d, cur_d, to_cache)
                        except Exception as e:
                            with self._stat_lock:
                                counters["errors"] += 1
                            logging.warning(f"[Lane 1 Danbooru] Batch {b_idx} error: {e}")
                            fetched = {iid: [] for iid in chunk}

                        _, missed_pairs = _commit_danbooru_matches(conn_d, cur_d, chunk, fetched)
                        for grp in _group_missed_by_artist(missed_pairs):
                            if not _put_safe(dan_downstream_queue, grp):
                                break

                        if b_idx % 5 == 0 or b_idx == total_batches:
                            invalidate_tag_stats_cache(self.db_file)
                            with self._stat_lock:
                                t1, t1b, t2, t3, proc = counters["t1"], counters["t1b"], counters["t2"], counters["t3"], counters["processed"]
                            gb_part = f" | Gelbooru: {t1b:,}" if gelbooru_active else ""
                            _safe_emit(
                                self.signals.log,
                                f"🌐 [Lane 1 Danbooru] ชุด {b_idx}/{total_batches} | Danbooru: {t1:,}{gb_part} | Pixiv: {t2:,} | AI: {t3:,} ({min(proc, total_target_files):,}/{total_target_files:,})"
                            )
                except Exception as e:
                    with self._stat_lock:
                        counters["errors"] += 1
                    logging.error(f"[Lane 1 Danbooru] Fatal lane error: {e}")
                finally:
                    close_current_thread_conn(self.db_file)
                    while True:
                        try:
                            dan_downstream_queue.put(None, timeout=0.2)
                            break
                        except queue.Full:
                            if not self.running:
                                try: dan_downstream_queue.get_nowait()
                                except queue.Empty: pass

            # -----------------------------------------------------------------
            # LANE 1B: GELBOORU MD5 THREAD (Optional, ~7 req/s when API Key configured)
            # Intercepts Danbooru misses (especially R-18!) by exact file MD5 hash,
            # classifies tags in 0ms via 63k offline Danbooru vocab, and forwards only
            # unmatched files to Lane 2 (Pixiv) so Pixiv workload shrinks drastically!
            # -----------------------------------------------------------------
            def _gelbooru_lane():
                conn_g = None
                cur_g = None
                gb_checked = 0
                gb_auth_warned = False
                image_exts = set(EXT_IMG) | set(EXT_GIF)

                def _process_gelbooru_group(aid, items_list):
                    nonlocal gb_checked, gb_auth_warned
                    if not items_list or not self.running:
                        return
                    if not gelbooru_client.is_configured:
                        if gelbooru_client.auth_failed and not gb_auth_warned:
                            gb_auth_warned = True
                            _safe_emit(
                                self.signals.log,
                                f"⚠️ [Lane 1B Gelbooru] {gelbooru_client.auth_error_msg or 'API Key ไม่ถูกต้อง'} — ส่งต่อสาย Pixiv/AI อัตโนมัติ"
                            )
                        _put_safe(pixiv_queue, (aid, items_list))
                        return

                    # 1. Compute MD5 for eligible image/GIF files
                    fp_to_md5 = {}
                    all_md5s = []
                    seen_m = set()
                    for iid, fps in items_list:
                        for fp in fps:
                            ext = os.path.splitext(fp)[1].lower()
                            if ext not in image_exts:
                                continue
                            m = compute_file_md5(fp)
                            if m:
                                fp_to_md5[fp] = m
                                if m not in seen_m:
                                    seen_m.add(m)
                                    all_md5s.append(m)

                    if not all_md5s:
                        _put_safe(pixiv_queue, (aid, items_list))
                        return

                    # 2. Check persistent SQLite cache (gelbooru_md5:{md5})
                    cached_gb = DanbooruTagResolverWorker._load_cache_entries(
                        cur_g, [f"gelbooru_md5:{m}" for m in all_md5s]
                    )
                    posts_by_md5 = {}
                    uncached_md5s = []
                    for m in all_md5s:
                        ck = f"gelbooru_md5:{m}"
                        if ck in cached_gb:
                            payload, ts = cached_gb[ck]
                            if isinstance(payload, dict) and payload.get("tags"):
                                posts_by_md5[m] = payload
                                continue
                            if payload is None and (now - ts < self.NEGATIVE_CACHE_TTL):
                                posts_by_md5[m] = None
                                continue
                        uncached_md5s.append(m)

                    # 3. Fetch uncached MD5s concurrently (~7 req/s shared rate lock)
                    if uncached_md5s and self.running and gelbooru_client.is_configured:
                        self._wait_if_paused()
                        if not self.running:
                            return
                        fetched_gb = gelbooru_client.fetch_posts_by_md5s(
                            uncached_md5s,
                            cancel_check=lambda: not self.running,
                            max_workers=3,
                        )
                        if gelbooru_client.auth_failed and not gb_auth_warned:
                            gb_auth_warned = True
                            _safe_emit(
                                self.signals.log,
                                f"⚠️ [Lane 1B Gelbooru] {gelbooru_client.auth_error_msg or 'API Key ไม่ถูกต้อง'} — ส่งต่อสาย Pixiv/AI อัตโนมัติ"
                            )
                        to_save_gb = {}
                        for m in uncached_md5s:
                            if m in fetched_gb:
                                posts_by_md5[m] = fetched_gb[m]
                                if not gelbooru_client.auth_failed:
                                    to_save_gb[f"gelbooru_md5:{m}"] = fetched_gb[m]
                        if to_save_gb:
                            with self._db_lock:
                                DanbooruTagResolverWorker._save_cache_entries(conn_g, cur_g, to_save_gb)

                    # 4. Classify hits in 0ms via 63k offline Danbooru vocab & commit; forward only misses to Pixiv!
                    gb_rows = []
                    leftover_items = []
                    for iid, fps in items_list:
                        missed_fps = []
                        for fp in fps:
                            gb_checked += 1
                            m = fp_to_md5.get(fp)
                            post = posts_by_md5.get(m) if m else None
                            if post and post.get("tags"):
                                classified = classify_gelbooru_tags(post["tags"], local_vocab, local_ips_map)
                                chars = classified["characters"]
                                series = classified["series"]
                                general = classified["general"]
                                rating = post.get("rating") or "general"
                                if chars or series or general:
                                    for c in chars:
                                        gb_rows.append((fp, c, 4, 1.0))
                                    for s in series:
                                        gb_rows.append((fp, s, 3, 1.0))
                                    for g in general:
                                        gb_rows.append((fp, g, 0, 1.0))
                                    gb_rows.append((fp, rating, 5, 1.0))
                                    with self._stat_lock:
                                        counters["t1b"] += 1
                                    _safe_emit(
                                        self.signals.item_tagged,
                                        fp,
                                        [(c, 1.0) for c in chars],
                                        [(s, 1.0) for s in series],
                                        [(g, 1.0) for g in general[:8]],
                                        rating
                                    )
                                    _advance_progress(fp)
                                    continue
                            missed_fps.append(fp)
                        if missed_fps:
                            leftover_items.append((iid, missed_fps))

                    if gb_rows:
                        with self._db_lock:
                            cur_g.executemany(
                                "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                                gb_rows
                            )
                            conn_g.commit()

                    if leftover_items:
                        _put_safe(pixiv_queue, (aid, leftover_items))

                    if gb_checked >= 100 and gb_checked % 100 < max(1, sum(len(fps) for _, fps in items_list)):
                        with self._stat_lock:
                            t1, t1b, t2, t3, proc = counters["t1"], counters["t1b"], counters["t2"], counters["t3"], counters["processed"]
                        _safe_emit(
                            self.signals.log,
                            f"🟦 [Lane 1B Gelbooru] ตรวจ MD5 แล้ว {gb_checked:,} ไฟล์ | เจอ: {t1b:,} | Danbooru: {t1:,} | Pixiv: {t2:,} | AI: {t3:,} ({min(proc, total_target_files):,}/{total_target_files:,})"
                        )

                try:
                    conn_g = get_thread_local_conn(self.db_file, timeout=30.0)
                    cur_g = conn_g.cursor()
                    # 1. Sweep pre-cached Danbooru misses first at t=0
                    for aid, items_list in gelbooru_pre_groups:
                        if not self.running:
                            break
                        try:
                            _process_gelbooru_group(aid, items_list)
                        except Exception as ge:
                            logging.warning(f"[Lane 1B Gelbooru] Group error, forwarding to Pixiv: {ge}")
                            _put_safe(pixiv_queue, (aid, items_list))

                    # 2. Drain live Danbooru misses from gelbooru_queue
                    while self.running:
                        try:
                            item = gelbooru_queue.get(timeout=0.25)
                        except queue.Empty:
                            continue
                        if item is None:
                            break
                        aid, items_list = item
                        try:
                            _process_gelbooru_group(aid, items_list)
                        except Exception as ge:
                            logging.warning(f"[Lane 1B Gelbooru] Group error, forwarding to Pixiv: {ge}")
                            _put_safe(pixiv_queue, (aid, items_list))
                except Exception as e:
                    logging.error(f"[Lane 1B Gelbooru] Fatal lane error: {e}")
                finally:
                    close_current_thread_conn(self.db_file)
                    pixiv_queue.put(None)

            # -----------------------------------------------------------------
            # LANE 2: PIXIV THREAD (2-Stage: 48-ID Batch -> Polite Per-ID R-18 + 404 Fast-Skip + AIMD Adaptive Pacing)
            # -----------------------------------------------------------------
            def _pixiv_lane():
                conn_p = None
                cur_p = None
                px_session = None
                last_px_ts = 0.0
                px_req_cnt = 0
                batch_req_cnt = 0
                consecutive_429 = 0
                pace_mult = 1.0
                min_safe_mult = 0.45  # AIMD floor (~0.55s/req = ~90-100 req/min); auto-locks higher floor on first 429
                clean_streak = 0
                pending_ok = {}  # iid -> (payload, fps)
                deferred_single_items = deque()  # (artist_id, iid, fps) queued for polite per-ID R-18 lookup

                def _on_px_clean():
                    nonlocal consecutive_429, clean_streak, pace_mult
                    consecutive_429 = 0
                    clean_streak += 1
                    # Smooth AIMD speedup: nudge -0.05x after every 30 clean requests down to min_safe_mult
                    if clean_streak >= 30:
                        clean_streak = 0
                        if pace_mult > min_safe_mult:
                            pace_mult = max(min_safe_mult, round(pace_mult - 0.05, 3))

                def _on_px_rate_limited(http_status, label):
                    nonlocal consecutive_429, clean_streak, pace_mult, min_safe_mult
                    consecutive_429 += 1
                    clean_streak = 0
                    # Lock a new higher safety floor so we NEVER speed back up into the 429 zone for this IP
                    min_safe_mult = min(2.5, max(min_safe_mult, round(pace_mult * 1.25, 2)))
                    pace_mult = min(3.0, max(round(pace_mult * 1.5, 2), min_safe_mult))
                    wait_s = min(120.0, 30.0 * (2 ** (consecutive_429 - 1)))
                    _safe_emit(
                        self.signals.log,
                        f"⚠️ [{label}] จำกัดความเร็ว (HTTP {http_status}) ครั้งที่ {consecutive_429}/3 — "
                        f"พัก {int(wait_s)} วิ และลดสปีดอัตโนมัติ (×{pace_mult:.2f}) เพื่อกัน 429 ซ้ำ..."
                    )
                    if consecutive_429 >= 3:
                        counters["px_ratelimited"] = True
                        _safe_emit(
                            self.signals.log,
                            "🛑 [Lane 2 Pixiv] ติด 429 ติดต่อกัน 3 ครั้ง — หยุดสาย Pixiv ชั่วคราวอย่างปลอดภัย (Danbooru และงานที่แคชแล้วถูกบันทึกครบ)"
                        )
                        return False
                    self._interruptible_sleep(wait_s)
                    return True

                def _polite_px_wait():
                    nonlocal last_px_ts, px_req_cnt
                    if last_px_ts > 0.0 and d_max > 0.0:
                        if px_req_cnt > 0 and px_req_cnt % 60 == 0:
                            gap = random.uniform(1.8, 2.8) * pace_mult
                        else:
                            gap = random.uniform(d_min, d_max) * pace_mult
                        elapsed_px = time.time() - last_px_ts
                        if elapsed_px < gap:
                            self._interruptible_sleep(gap - elapsed_px)

                def _flush_pending_ok():
                    """Non-blocking handoff to Lane 2B Normalizer so Pixiv HTTP never stalls on Danbooru Wiki."""
                    if not pending_ok:
                        return
                    norm_queue.put(dict(pending_ok))
                    pending_ok.clear()

                def _sweep_artist_batch(artist_id, items_list):
                    """Stage 2A: Sweeps cached entries + 48-ID artist batch; caches batch misses (0ms resume) & fast-skips 404."""
                    nonlocal last_px_ts, px_req_cnt, batch_req_cnt
                    if not items_list or not self.running:
                        return

                    cache_keys = []
                    for iid, _ in items_list:
                        cache_keys.append(f"pixiv_meta:{iid}")
                        cache_keys.append(f"pixiv_batch_checked:{iid}")
                    cached_px = DanbooruTagResolverWorker._load_cache_entries(cur_p, cache_keys)

                    batch_candidates = []
                    already_batch_checked = []
                    for iid, fps in items_list:
                        ck = f"pixiv_meta:{iid}"
                        if ck in cached_px:
                            payload, ts = cached_px[ck]
                            if isinstance(payload, dict):
                                if payload.get("status") == "ok":
                                    pending_ok[iid] = (payload, fps)
                                    if len(pending_ok) >= 12:
                                        _flush_pending_ok()
                                    continue
                                if payload.get("status") == "not_found" and (now - ts < self.NEGATIVE_CACHE_TTL):
                                    _put_safe(ai_queue, fps)
                                    continue
                        bck = f"pixiv_batch_checked:{iid}"
                        if bck in cached_px:
                            bval, bts = cached_px[bck]
                            if bval and (now - bts < self.NEGATIVE_CACHE_TTL):
                                already_batch_checked.append((iid, fps))
                                continue
                        batch_candidates.append((iid, fps))

                    all_uncached = batch_candidates + already_batch_checked
                    if not all_uncached or not self.running:
                        return
                    if counters["px_ratelimited"]:
                        skip_fps = [fp for _, fps in all_uncached for fp in fps]
                        if skip_fps:
                            _put_safe(ai_queue, skip_fps)
                        return

                    # Fast-skip known deleted artists (0 Pixiv HTTP requests!) -> straight to AI + Filename/Wiki
                    if artist_id and artist_id in deleted_artist_ids:
                        skip_fps = [fp for _, fps in all_uncached for fp in fps]
                        with self._stat_lock:
                            counters["px_deleted_artist_skipped"] += len(skip_fps)
                        if skip_fps:
                            _put_safe(ai_queue, skip_fps)
                        return

                    # 2A. Try 48-ID Artist Batch Endpoint FIRST (only for >= pixiv_batch_min_group un-checked IDs, or Fast Batch-Only mode)
                    remaining_after_batch = list(already_batch_checked) + list(batch_candidates)
                    did_batch_call = False
                    if artist_id and artist_id.isdigit() and (
                        len(batch_candidates) >= self.pixiv_batch_min_group
                        or (self.pixiv_batch_only and len(batch_candidates) >= 1)
                    ):
                        self._wait_if_paused()
                        if not self.running:
                            return
                        _polite_px_wait()
                        if not self.running:
                            return
                        b_res = fetch_batch_fn(artist_id, [iid for iid, _ in batch_candidates], session=px_session)
                        last_px_ts = time.time()
                        px_req_cnt += 1
                        batch_req_cnt += 1
                        did_batch_call = True
                        b_status = b_res.get("status")

                        if b_status == "rate_limited":
                            _on_px_rate_limited(b_res.get("http_status", 429), "Lane 2 Pixiv Batch")
                            skip_fps = [fp for _, fps in all_uncached for fp in fps]
                            if skip_fps:
                                _put_safe(ai_queue, skip_fps)
                            return
                        elif b_status == "artist_deleted":
                            _on_px_clean()
                            deleted_artist_ids.add(artist_id)
                            to_save_del = {f"pixiv_artist_deleted:{artist_id}": True}
                            for iid, _ in all_uncached:
                                to_save_del[f"pixiv_meta:{iid}"] = {"status": "not_found"}
                            if self.running:
                                with self._db_lock:
                                    DanbooruTagResolverWorker._save_cache_entries(conn_p, cur_p, to_save_del)
                            skip_fps = [fp for _, fps in all_uncached for fp in fps]
                            with self._stat_lock:
                                counters["px_deleted_artist_skipped"] += len(skip_fps)
                            _safe_emit(
                                self.signals.log,
                                f"⏭️ [Lane 2 Pixiv] ศิลปิน {artist_id} ลบบัญชีแล้ว (404) — ข้าม {len(all_uncached):,} IDs ส่งเข้า AI + ชื่อไฟล์ทันที"
                            )
                            if skip_fps:
                                _put_safe(ai_queue, skip_fps)
                            return
                        elif b_status != "ok":
                            # Transient error / timeout / 5xx: do NOT poison 14-day cache and do NOT amplify 1 -> 48 requests!
                            with self._stat_lock:
                                counters["errors"] += 1
                            skip_fps = [fp for _, fps in all_uncached for fp in fps]
                            if skip_fps:
                                _put_safe(ai_queue, skip_fps)
                            return
                        else:
                            _on_px_clean()
                            works_map = b_res.get("works") or {}
                            to_save = {}
                            still_left = []
                            for iid, fps in batch_candidates:
                                w_payload = works_map.get(iid)
                                if w_payload and w_payload.get("status") == "ok":
                                    to_save[f"pixiv_meta:{iid}"] = w_payload
                                    pending_ok[iid] = (w_payload, fps)
                                    with self._stat_lock:
                                        counters["px_batch_hits"] += 1
                                else:
                                    # Remember that anonymous 48-ID batch omitted this ID (likely R-18) so resume skips Stage 2A in 0ms!
                                    to_save[f"pixiv_batch_checked:{iid}"] = 1
                                    still_left.append((iid, fps))
                            if to_save and self.running:
                                with self._db_lock:
                                    DanbooruTagResolverWorker._save_cache_entries(conn_p, cur_p, to_save)
                            if len(pending_ok) >= 12:
                                _flush_pending_ok()
                            remaining_after_batch = list(already_batch_checked) + still_left

                    if remaining_after_batch and self.running:
                        # 2B. Fast Batch-Only Mode: skip per-ID Pixiv requests -> route straight to Lane 3 (AI + Filename/Wiki)
                        if self.pixiv_batch_only:
                            ai_batch_fps = [fp for _, fps in remaining_after_batch for fp in fps]
                            if ai_batch_fps:
                                _put_safe(ai_queue, ai_batch_fps)
                        else:
                            # 2C. Full Mode: defer remaining R-18 / small-folder items so ALL 48-ID artist batches sweep first!
                            for iid, fps in remaining_after_batch:
                                deferred_single_items.append((artist_id, iid, fps))

                    if did_batch_call and batch_req_cnt % 25 == 0:
                        with self._stat_lock:
                            t1, t2, t3 = counters["t1"], counters["t2"], counters["t3"]
                        _safe_emit(
                            self.signals.log,
                            f"📦 [Lane 2A Pixiv Batch] กวาดชุดเหมาศิลปินแล้ว {batch_req_cnt:,} กลุ่ม (×{pace_mult:.2f}) | "
                            f"Danbooru: {t1:,} | Pixiv: {t2:,} | AI: {t3:,} | รอเก็บตก R-18: {len(deferred_single_items):,} IDs"
                        )

                def _fetch_single_item(artist_id, iid, fps):
                    """Stage 2C: Polite per-ID `/ajax/illust/{id}` for deferred R-18 / single-work items."""
                    nonlocal last_px_ts, px_req_cnt
                    if artist_id and artist_id in deleted_artist_ids:
                        with self._stat_lock:
                            counters["px_deleted_artist_skipped"] += len(fps)
                        _put_safe(ai_queue, fps)
                        return
                    self._wait_if_paused()
                    if not self.running:
                        return
                    if counters["px_ratelimited"]:
                        _put_safe(ai_queue, fps)
                        return
                    _polite_px_wait()
                    if not self.running:
                        return
                    res_meta = fetch_single_fn(iid, session=px_session)
                    last_px_ts = time.time()
                    px_req_cnt += 1
                    status = res_meta.get("status")

                    if status == "ok":
                        _on_px_clean()
                        with self._db_lock:
                            DanbooruTagResolverWorker._save_cache_entries(conn_p, cur_p, {f"pixiv_meta:{iid}": res_meta})
                        pending_ok[iid] = (res_meta, fps)
                        if len(pending_ok) >= 12:
                            _flush_pending_ok()
                    elif status == "not_found":
                        _on_px_clean()
                        with self._db_lock:
                            DanbooruTagResolverWorker._save_cache_entries(conn_p, cur_p, {f"pixiv_meta:{iid}": {"status": "not_found"}})
                        _put_safe(ai_queue, fps)
                    elif status == "rate_limited":
                        keep_going = _on_px_rate_limited(res_meta.get("http_status", 429), "Lane 2 Pixiv")
                        if keep_going and self.running:
                            # Re-queue so this R-18 item is retried cleanly after cooldown
                            deferred_single_items.append((artist_id, iid, fps))
                        elif self.running:
                            _put_safe(ai_queue, fps)
                    else:
                        with self._stat_lock:
                            counters["errors"] += 1
                        _put_safe(ai_queue, fps)

                try:
                    conn_p = get_thread_local_conn(self.db_file, timeout=30.0)
                    cur_p = conn_p.cursor()
                    px_session = requests.Session()
                    # Send non-Pixiv files to GPU AI immediately so Lane 3 starts working at t=0
                    if non_pixiv_files and self.running:
                        _put_safe(ai_queue, non_pixiv_files)

                    # 1. Sweep all already-cached Danbooru misses via fast 48-ID artist batches first (t=0!)
                    for aid, items_list in pixiv_pre_groups:
                        if not self.running:
                            break
                        if counters["px_ratelimited"]:
                            skip_fps = [fp for _, fps in items_list for fp in fps]
                            if skip_fps:
                                _put_safe(ai_queue, skip_fps)
                            continue
                        _sweep_artist_batch(aid, items_list)

                    # 2. Priority drain live misses from Lane 1 (Danbooru):
                    #    Always prioritize 48-ID artist batches from pixiv_queue; if pixiv_queue is
                    #    momentarily empty, opportunistically work on deferred R-18 per-ID items!
                    danbooru_done = False
                    while self.running and not danbooru_done:
                        item = None
                        try:
                            item = pixiv_queue.get_nowait()
                        except queue.Empty:
                            if deferred_single_items and not counters["px_ratelimited"]:
                                d_aid, d_iid, d_fps = deferred_single_items.popleft()
                                _fetch_single_item(d_aid, d_iid, d_fps)
                                continue
                            try:
                                item = pixiv_queue.get(timeout=0.2)
                            except queue.Empty:
                                continue
                        if item is None:
                            danbooru_done = True
                            break
                        if not counters["px_ratelimited"]:
                            aid, items_list = item
                            _sweep_artist_batch(aid, items_list)
                        else:
                            _, items_list = item
                            skip_fps = [fp for _, fps in items_list for fp in fps]
                            if skip_fps:
                                _put_safe(ai_queue, skip_fps)

                    _flush_pending_ok()

                    # 3. Drain all remaining deferred R-18 / single-work items politely via /ajax/illust/{id}
                    if deferred_single_items and self.running:
                        if counters["px_ratelimited"]:
                            skip_fps = [fp for _, _, fps in deferred_single_items for fp in fps]
                            deferred_single_items.clear()
                            if skip_fps:
                                _put_safe(ai_queue, skip_fps)
                        else:
                            total_def = len(deferred_single_items)
                            _safe_emit(
                                self.signals.log,
                                f"🔄 [Lane 2 Pixiv] กวาดชุดเหมา 48 ID ครบทุกศิลปินแล้ว — เริ่มเก็บตกงาน R-18 / รายชิ้นจาก Pixiv อีก {total_def:,} IDs (ไม่ใช้ Cookie | Adaptive ×{pace_mult:.2f})..."
                            )
                            done_def = 0
                            while deferred_single_items and self.running and not counters["px_ratelimited"]:
                                d_aid, d_iid, d_fps = deferred_single_items.popleft()
                                _fetch_single_item(d_aid, d_iid, d_fps)
                                done_def += 1
                                if done_def % 50 == 0:
                                    _flush_pending_ok()
                                    with self._stat_lock:
                                        t1, t2, t3, proc = counters["t1"], counters["t2"], counters["t3"], counters["processed"]
                                    _safe_emit(
                                        self.signals.log,
                                        f"🔍 [Lane 2 Pixiv R-18] เก็บตกแล้ว {done_def:,}/{total_def:,} IDs (×{pace_mult:.2f}) | Danbooru: {t1:,} | Pixiv: {t2:,} | AI: {t3:,} ({min(proc, total_target_files):,}/{total_target_files:,})"
                                    )
                            if deferred_single_items and self.running and counters["px_ratelimited"]:
                                skip_fps = [fp for _, _, fps in deferred_single_items for fp in fps]
                                deferred_single_items.clear()
                                if skip_fps:
                                    _put_safe(ai_queue, skip_fps)

                    _flush_pending_ok()
                except Exception as e:
                    logging.error(f"[Lane 2 Pixiv] Fatal lane error: {e}")
                finally:
                    if px_session is not None:
                        try:
                            px_session.close()
                        except Exception:
                            pass
                    close_current_thread_conn(self.db_file)
                    norm_queue.put(None)

            # -----------------------------------------------------------------
            # LANE 2B: PIXIV TAG NORMALIZER THREAD (Decoupled Wiki/SQLite Commit)
            # Runs concurrently with Lane 2A so Pixiv HTTP fetching NEVER pauses
            # waiting for Danbooru Wiki translations or SQLite batch commits.
            # -----------------------------------------------------------------
            def _pixiv_norm_lane():
                try:
                    conn_n = get_thread_local_conn(self.db_file, timeout=30.0)
                    cur_n = conn_n.cursor()
                    while True:
                        try:
                            batch_dict = norm_queue.get(timeout=0.25)
                        except queue.Empty:
                            if not self.running:
                                break
                            continue
                        if batch_dict is None:
                            break
                        if not self.running:
                            break
                        payload_only = {k: v[0] for k, v in batch_dict.items()}
                        norm_map = self._normalize_pixiv_batch(
                            conn_n, cur_n, danbooru_client, local_ips_map,
                            payload_only, now, local_vocab=local_vocab
                        )
                        px_rows = []
                        ai_fallback = []
                        for pid, (_, fps_for_pid) in batch_dict.items():
                            ntags = norm_map.get(pid)
                            if not ntags:
                                ai_fallback.extend(fps_for_pid)
                                continue
                            chars = ntags["characters"]
                            series = ntags["series"]
                            general = ntags["general"]
                            rating = ntags["rating"]
                            for fp in fps_for_pid:
                                for c in chars:
                                    px_rows.append((fp, c, 4, 0.98))
                                for s in series:
                                    px_rows.append((fp, s, 3, 0.98))
                                for g in general:
                                    px_rows.append((fp, g, 0, 0.90))
                                px_rows.append((fp, rating, 5, 0.95))
                                with self._stat_lock:
                                    counters["t2"] += 1
                                _safe_emit(
                                    self.signals.item_tagged,
                                    fp,
                                    [(c, 0.98) for c in chars],
                                    [(s, 0.98) for s in series],
                                    [(g, 0.90) for g in general[:8]],
                                    rating
                                )
                                _advance_progress(fp)

                        if px_rows:
                            with self._db_lock:
                                cur_n.executemany(
                                    "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, ?)",
                                    px_rows
                                )
                                conn_n.commit()
                        if ai_fallback:
                            _put_safe(ai_queue, ai_fallback)
                except Exception as e:
                    logging.error(f"[Lane 2B PixivNorm] Fatal lane error: {e}")
                finally:
                    close_current_thread_conn(self.db_file)
                    while not ai_stopped.is_set():
                        try:
                            ai_queue.put(None, timeout=0.2)
                            break
                        except queue.Full:
                            if not self.running or ai_stopped.is_set():
                                try: ai_queue.get_nowait()
                                except queue.Empty: pass

            # -----------------------------------------------------------------
            # LANE 3: GPU AI + FILENAME/WIKI THREAD (Runs Continuously in Parallel)
            # -----------------------------------------------------------------
            def _ai_lane():
                try:
                    conn_a = get_thread_local_conn(self.db_file, timeout=30.0)
                    cur_a = conn_a.cursor()
                    pending_ai_fps = []

                    def _on_ai_done(fp, res):
                        if res and res.get("all_tags"):
                            _safe_emit(
                                self.signals.item_tagged,
                                fp,
                                res.get("characters", []),
                                res.get("series", []),
                                res.get("general", [])[:8],
                                res.get("rating", "general")
                            )
                        _advance_progress(fp)

                    def _flush_ai_buf():
                        if not pending_ai_fps or not self.running:
                            return
                        ok_cnt, err_cnt = self._tag_files_with_ai(
                            conn_a, cur_a, pending_ai_fps, _on_ai_done,
                            danbooru_client=danbooru_client, local_ips_map=local_ips_map
                        )
                        with self._stat_lock:
                            counters["t3"] += ok_cnt
                            counters["errors"] += err_cnt
                        pending_ai_fps.clear()

                    done_received = False
                    while self.running and not done_received:
                        try:
                            batch_fps = ai_queue.get(timeout=0.25)
                        except queue.Empty:
                            if pending_ai_fps:
                                _flush_ai_buf()
                            continue
                        if batch_fps is None:
                            done_received = True
                            break
                        pending_ai_fps.extend(batch_fps)
                        if len(pending_ai_fps) >= max(4, self._ai_batch_cap):
                            _flush_ai_buf()

                    if pending_ai_fps and self.running:
                        _flush_ai_buf()
                except Exception as e:
                    logging.error(f"[Lane 3 AI] Fatal lane error: {e}")
                finally:
                    ai_stopped.set()
                    close_current_thread_conn(self.db_file)

            # Launch all parallel lanes simultaneously (Danbooru || [Gelbooru MD5] || Pixiv HTTP || Pixiv Wiki Normalizer || GPU AI)!
            t_dan = threading.Thread(target=_danbooru_lane, name="Cascade-Danbooru", daemon=True)
            t_gel = threading.Thread(target=_gelbooru_lane, name="Cascade-Gelbooru", daemon=True) if gelbooru_active else None
            t_pxv = threading.Thread(target=_pixiv_lane, name="Cascade-Pixiv", daemon=True)
            t_norm = threading.Thread(target=_pixiv_norm_lane, name="Cascade-PixivNorm", daemon=True)
            t_ai = threading.Thread(target=_ai_lane, name="Cascade-AI", daemon=True)
            t_dan.start()
            if t_gel is not None:
                t_gel.start()
            t_pxv.start()
            t_norm.start()
            t_ai.start()

            t_dan.join()
            if t_gel is not None:
                t_gel.join()
            t_pxv.join()
            t_norm.join()
            t_ai.join()

            total_tagged = counters["t1"] + counters["t1b"] + counters["t2"] + counters["t3"]
            total_elapsed = time.time() - start_time
            invalidate_tag_stats_cache(self.db_file)
            gb_summary = f" | Gelbooru {counters['t1b']:,}" if (gelbooru_active or counters["t1b"] > 0) else ""
            _safe_emit(
                self.signals.log,
                f"🎉 3-Lane Parallel เสร็จสิ้น: Danbooru {counters['t1']:,}{gb_summary} | Pixiv {counters['t2']:,} (Batch 48 ฮิต {counters['px_batch_hits']:,} ID) | AI {counters['t3']:,} ไฟล์ "
                f"(รวม {total_tagged:,} ไฟล์ ใน {total_elapsed:.1f} วินาที)"
            )
            return total_tagged, counters["errors"], total_elapsed
        finally:
            self._cleanup_ai_tagger()
            if own_danbooru:
                try:
                    danbooru_client.close()
                except Exception:
                    pass
            if own_gelbooru:
                try:
                    gelbooru_client.close()
                except Exception:
                    pass

    @pyqtSlot()
    def run(self):
        total_tagged, total_errors, total_elapsed = self.run_cascade()
        _safe_emit(self.signals.finished, total_tagged, total_errors, total_elapsed)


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
                    from database import build_path_prefix_ranges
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
                return "Empty file (0 bytes)"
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
                        return f"Bad ZIP member CRC: {bad_member}"
            elif ext in EXT_VID:
                if _CV2_AVAILABLE and _cv2 is not None:
                    cap = _cv2.VideoCapture(path)
                    try:
                        ok, _ = cap.read()
                    finally:
                        cap.release()
                    if not ok:
                        return "Video unreadable (failed to read first frame)"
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
