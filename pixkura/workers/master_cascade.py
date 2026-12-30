"""3-Tier Parallel Master Cascade tagging worker (Danbooru || Gelbooru || Pixiv || AI)."""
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
from pixkura.workers.ai_tagging import AiTagWorkerSignals
from pixkura.workers.base import _safe_emit
from pixkura.workers.danbooru_resolver import DanbooruTagResolverWorker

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
        rescan_unknown_chars=False,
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
        self.rescan_unknown_chars = bool(rescan_unknown_chars)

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

        from pixkura.services.tagger import WD14Tagger, get_model_paths
        chosen_model = self.model_key
        if not WD14Tagger.is_model_installed(chosen_model):
            for fallback_key in ("speed-duo-ensemble", "all-best-ensemble", "camie-tagger-v2", "wd-v3-eva02-large", "pixai-tagger-v0.9", "wd-v3-convnext", "wd-v1-4-convnext-v2"):
                if WD14Tagger.is_model_installed(fallback_key):
                    chosen_model = fallback_key
                    break

        if not WD14Tagger.is_model_installed(chosen_model):
            _safe_emit(self.signals.log, tr("wk.cas_ai_no_model"))
            return None

        meta = get_model_paths(chosen_model)["meta"]
        _safe_emit(self.signals.model_loading, tr("wk.cas_ai_loading", name=meta['short_name']))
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
            _safe_emit(self.signals.log, tr("wk.cas_ai_loaded", name=meta['short_name'], provider=tagger.active_provider))
            return tagger
        except Exception as e:
            _safe_emit(self.signals.log, tr("wk.cas_ai_fail", err=e))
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

            # Resolve series-scoped short CJK names when title OR AI gave a non-'original' series hint
            scoped_hints_tuple = tuple(sorted(
                h for h in (active_series_hints or ()) if h and h != "original"
            ))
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
                                require_series_match=True,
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
                from pixkura.data.database import build_path_prefix_ranges
                ranges = build_path_prefix_ranges(self.root_path)
                or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
                params = [v for r in ranges for v in r]
                cursor.execute(f"SELECT path FROM file_index WHERE ({or_sql}) ORDER BY mtime DESC", params)
            else:
                cursor.execute("SELECT path FROM file_index ORDER BY mtime DESC")
            disk_files = [row[0] for row in cursor.fetchall()]

        if self.root_path:
            from pixkura.data.database import build_path_prefix_ranges
            ranges = build_path_prefix_ranges(self.root_path)
            or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
            params = [v for r in ranges for v in r]
            if self.rescan_unknown_chars:
                cursor.execute(
                    f"SELECT DISTINCT path FROM file_tags WHERE ({or_sql}) AND category = 4 AND tag_name != '__none__'",
                    params
                )
            else:
                cursor.execute(
                    f"SELECT DISTINCT path FROM file_tags WHERE ({or_sql}) AND tag_name != '__none__' AND category NOT IN (5, 9, 10, 11, 99)",
                    params
                )
        else:
            if self.rescan_unknown_chars:
                cursor.execute("SELECT DISTINCT path FROM file_tags WHERE category = 4 AND tag_name != '__none__'")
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
        from pixkura.data.query_parser import NSFW_EXPLICIT_TAGS, SENSITIVE_ECCHI_TAGS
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

        if not self.run_ai_tier:
            mode_desc = tr("wk.cas_mode_no_ai")
        elif self.pixiv_batch_only:
            mode_desc = tr("wk.cas_mode_fast")
        else:
            mode_desc = tr("wk.cas_mode_full")
        _safe_emit(self.signals.model_loading, f"{mode_desc}...")
        untagged_files, total_files, already_tagged = self._collect_untagged_files(cursor_main)
        if not self.running:
            return 0, 0, 0.0

        total_target_files = len(untagged_files)
        _safe_emit(
            self.signals.log,
            tr("wk.cas_start", mode=mode_desc, untagged=total_target_files, tagged=already_tagged, total=total_files)
        )
        if total_target_files == 0:
            _safe_emit(self.signals.log, tr("wk.cas_all_tagged"))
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
                tr("wk.cas_vocab_loaded", chars=len(local_vocab['characters']), series=len(local_vocab['series']), gen=len(local_vocab['general']))
            )
        if gelbooru_active:
            _safe_emit(self.signals.log, tr("wk.cas_gel_on"))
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
                tr("wk.cas_queues", dan=len(uncached_dan_ids), px=len(cached_empty_missed), nonpx=len(non_pixiv_files))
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
                                tr("wk.cas_l1_log", idx=b_idx, tot=total_batches, t1=t1, gb=gb_part, t2=t2, t3=t3, proc=min(proc, total_target_files), total=total_target_files)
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
                                tr("wk.cas_l1b_auth", msg=gelbooru_client.auth_error_msg or tr("wk.cas_l1b_auth_default"))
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
                                tr("wk.cas_l1b_auth", msg=gelbooru_client.auth_error_msg or tr("wk.cas_l1b_auth_default"))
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
                            tr("wk.cas_l1b_log", checked=gb_checked, t1b=t1b, t1=t1, t2=t2, t3=t3, proc=min(proc, total_target_files), total=total_target_files)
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
                        tr("wk.cas_l2_rl", label=label, code=http_status, cnt=consecutive_429, wait=int(wait_s), mult=pace_mult)
                    )
                    if consecutive_429 >= 3:
                        counters["px_ratelimited"] = True
                        _safe_emit(self.signals.log, tr("wk.cas_l2_rl_stop"))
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
                                tr("wk.cas_l2_deleted", aid=artist_id, cnt=len(all_uncached))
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
                            tr("wk.cas_l2a_log", batches=batch_req_cnt, mult=pace_mult, t1=t1, t2=t2, t3=t3, def_cnt=len(deferred_single_items))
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
                                tr("wk.cas_l2c_start", tot=total_def, mult=pace_mult)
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
                                        tr("wk.cas_l2c_log", done=done_def, tot=total_def, mult=pace_mult, t1=t1, t2=t2, t3=t3, proc=min(proc, total_target_files), total=total_target_files)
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
                        if not self.run_ai_tier:
                            for fp in pending_ai_fps:
                                _advance_progress(fp)
                            pending_ai_fps.clear()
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
                tr("wk.cas_finished", t1=counters['t1'], gb=gb_summary, t2=counters['t2'], bhits=counters['px_batch_hits'], t3=counters['t3'], tot=total_tagged, elapsed=total_elapsed)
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
