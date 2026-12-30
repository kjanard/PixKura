"""AI tagging background worker (WD14 / WD v3 / PixAI / Camie / Ensembles)."""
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
from pixkura.workers.base import _safe_emit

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
        from pixkura.services.tagger import WD14Tagger, get_model_paths
        if not WD14Tagger.is_model_installed(self.model_key):
            _safe_emit(self.signals.log, tr("wk.ai_no_model"))
            _safe_emit(self.signals.finished, 0, 0, 0.0)
            return

        model_meta = get_model_paths(self.model_key)["meta"]
        precision_label = "FP16 (Turbo)" if (self.use_gpu and self.use_fp16) else "FP32 Standard"
        _safe_emit(self.signals.model_loading, tr("wk.ai_loading", name=model_meta['short_name'], precision=precision_label))
        try:
            tagger = WD14Tagger(model_key=self.model_key, use_gpu=self.use_gpu, use_fp16=self.use_fp16 if self.use_gpu else False)
            tagger.load_model()
            self.tagger = tagger
            _safe_emit(self.signals.log, tr("wk.ai_loaded", name=model_meta['short_name'], provider=tagger.active_provider, precision=precision_label))
            if self.threshold_mode in ("recommended", "strict"):
                mode_label = tr("wk.ai_mode_rec") if self.threshold_mode == "recommended" else tr("wk.ai_mode_strict")
                if getattr(tagger, "is_heterogeneous", False):
                    _safe_emit(self.signals.log, tr("wk.ai_thresh_het", mode=mode_label))
                else:
                    rec_c, rec_g = WD14Tagger.get_recommended_thresholds(self.model_key, mode=self.threshold_mode)
                    _safe_emit(self.signals.log, tr("wk.ai_thresh_std", mode=mode_label, c=rec_c, g=rec_g))
            else:
                _safe_emit(self.signals.log, tr("wk.ai_thresh_custom", c=self.char_threshold))
        except Exception as e:
            _safe_emit(self.signals.log, tr("wk.ai_load_fail", err=e))
            _safe_emit(self.signals.finished, 0, 1, 0.0)
            return

        conn = get_thread_local_conn(self.db_file)
        cursor = conn.cursor()

        _safe_emit(self.signals.log, tr("wk.ai_scanning_disk"))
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
                    from pixkura.data.database import build_path_prefix_ranges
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
                _safe_emit(self.signals.log, tr("wk.ai_mode_full", count=len(target_files)))
            elif self.rescan_unknown_chars:
                if self.root_path:
                    from pixkura.data.database import build_path_prefix_ranges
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
                    tr("wk.ai_mode_unknown", total=len(target_files), new=new_count, unknown=unknown_count, skipped=skipped_count)
                )
            else:
                if self.root_path:
                    from pixkura.data.database import build_path_prefix_ranges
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
                    tr("wk.ai_mode_quick", total=len(target_files), skipped=skipped_count, all=len(disk_files))
                )

        except Exception as e:
            _safe_emit(self.signals.log, tr("wk.ai_find_err", err=e))
            _safe_emit(self.signals.finished, 0, 1, 0.0)
            self._cleanup_tagger()
            return

        total_files = len(target_files)
        if total_files == 0:
            _safe_emit(self.signals.log, tr("wk.ai_none_new"))
            self._cleanup_tagger()
            if self.use_danbooru_fallback and not self._user_stopped:
                _safe_emit(self.signals.log, tr("wk.ai_handoff_dan"))
                from pixkura.workers.danbooru_resolver import DanbooruTagResolverWorker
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
            profile_label = tr("wk.ai_prof_hdd")
        elif self.storage_mode == "ssd":
            is_hdd = False
            profile_label = tr("wk.ai_prof_ssd")
        else:  # auto
            is_hdd = (detected_media == "HDD")
            profile_label = tr("wk.ai_prof_auto_hdd") if is_hdd else (tr("wk.ai_prof_auto_ssd") if detected_media == 'SSD' else tr("wk.ai_prof_auto_fast"))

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

        cap_txt = f" [Auto-VRAM Cap {len(sub_specs)}]" if is_heterogeneous and self.inference_batch > het_cap else ""
        _safe_emit(
            self.signals.log,
            tr("wk.ai_start_pipe", total=total_files, batch=INFERENCE_BATCH, cap=cap_txt, profile=profile_label, threads=num_prefetchers)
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
                _safe_emit(self.signals.log, tr("wk.ai_stopped"))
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
                _safe_emit(self.signals.stage_progress, tr("wk.ai_stage_scan"), tr("wk.ai_unit_files"), items_processed, total_files, overall_pct, filename, fps, eta_sec)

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
            except (queue.Empty, ValueError): break
        while not prefetch_queue.empty():
            try: prefetch_queue.get_nowait(); prefetch_queue.task_done()
            except (queue.Empty, ValueError): break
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
        _safe_emit(self.signals.log, tr("wk.ai_finished", ok=processed_count, err=error_count, elapsed=total_elapsed))
        self._cleanup_tagger()

        if self.use_danbooru_fallback and not was_stopped:
            _safe_emit(self.signals.log, tr("wk.ai_step2_dan"))
            from pixkura.workers.danbooru_resolver import DanbooruTagResolverWorker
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
