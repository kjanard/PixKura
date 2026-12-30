"""Danbooru-only unknown character tag resolver worker."""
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

        _safe_emit(self.signals.model_loading, tr("wk.dan_collecting"))
        unknown_files, total_scanned, known_count = self._collect_unknown_char_files(cursor)
        if not self.running:
            return 0, 0, 0.0

        total_unknown = len(unknown_files)
        _safe_emit(
            self.signals.log,
            tr("wk.dan_found_unknown", unknown=total_unknown, known=known_count, total=total_scanned)
        )
        if total_unknown == 0:
            _safe_emit(self.signals.log, tr("wk.dan_none_unknown"))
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
            _safe_emit(self.signals.model_loading, tr("wk.dan_s1_loading", count=len(unique_ids)))
            _safe_emit(self.signals.log, tr("wk.dan_s1_log", count=len(unique_ids)))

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
                _safe_emit(self.signals.log, tr("wk.dan_s1_cache_hit", hit=cached_hit_ids, miss=len(ids_to_query)))

            if not ids_to_query:
                _safe_emit(
                    self.signals.stage_progress,
                    tr("wk.dan_stage1_cache"),
                    tr("wk.dan_unit_ids"),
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
                    tr("wk.dan_stage1_label"),
                    tr("wk.dan_unit_ids"),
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

            _safe_emit(self.signals.log, tr("wk.dan_s1_done", count=len(stage1_resolved_paths)))

            # --- Stage 2: Strict Title / Wiki other_names Lookup ---
            remaining_files = [fp for fp in unknown_files if fp not in stage1_resolved_paths]
            if self.running and remaining_files:
                _safe_emit(self.signals.model_loading, tr("wk.dan_s2_loading", count=len(remaining_files)))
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
                            raw_t_orig = str(t.get("tag") or "").strip()
                            en_t_orig = str(t.get("en") or "").strip()
                            if not raw_t_orig or raw_t_orig.lower() in ("r-18", "r-18g", "r18", "r18g"):
                                continue
                            raw_t, paren_series_txt = clean_pixiv_tag_text(raw_t_orig)
                            en_t, en_paren_series = clean_pixiv_tag_text(en_t_orig)
                            if not raw_t:
                                continue
                            if is_pixiv_original_tag(raw_t_orig, en_t_orig) or is_pixiv_original_tag(raw_t, en_t):
                                cand["is_original"] = True
                                continue
                            if paren_series_txt:
                                ps_c = extract_character_candidates_from_title(paren_series_txt, series_phrase_map=series_phrase_map)
                                for sv in ps_c.get("series_hints") or ():
                                    if sv and sv not in cand["series_hints"]:
                                        cand["series_hints"].append(sv)
                            if en_paren_series:
                                ep_c = extract_character_candidates_from_title(en_paren_series, series_phrase_map=series_phrase_map)
                                for sv in ep_c.get("series_hints") or ():
                                    if sv and sv not in cand["series_hints"]:
                                        cand["series_hints"].append(sv)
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

                    non_orig_hints = [h for h in (cand.get("series_hints") or ()) if h and h != "original"]
                    has_scoped = bool(non_orig_hints and (cand.get("short_cjk_hints") or cand.get("katakana_names")))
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
                            hints_tuple = tuple(sorted(non_orig_hints))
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
                    tr("wk.dan_s2_extracted", slugs=len(all_slugs), cjk=len(all_cjk), kata=len(all_kata), scoped=len(all_scoped_cjk), files=len(file_candidates))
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
                        tr("wk.dan_unit_wiki"),
                        s2_done,
                        max(1, s2_total),
                        ov_s2,
                        detail,
                        rate_s2,
                        eta_s2,
                    )

                if s2_total == 0:
                    _emit_s2(tr("wk.dan_stage2_cache"), "Cache Hit 100%")
                else:
                    _emit_s2(tr("wk.dan_stage2_init"), tr("wk.dan_s2_prep", count=s2_total))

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
                    _emit_s2(tr("wk.dan_stage2_slug"), f"{s2_done:,}/{s2_total:,}")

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
                    _emit_s2(tr("wk.dan_stage2_cjk"), f"{s2_done:,}/{s2_total:,}")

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
                            _emit_s2(tr("wk.dan_stage2_kata"), f"{s2_done:,}/{s2_total:,}")
                            break
                        except Exception as e:
                            errors += 1
                            logging.warning(f"Danbooru Stage 2 katakana wiki batch error: {e}")
                        s2_done += len(chunk)
                        _emit_s2(tr("wk.dan_stage2_kata"), f"{s2_done:,}/{s2_total:,}")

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
                                    require_series_match=True,
                                )
                                to_save = {}
                                for n in chunk:
                                    res_tag = matched_map.get(n)
                                    scoped_cjk_resolved[(n, ht)] = res_tag
                                    to_save[f"cjk_s:{hints_str}:{n}"] = res_tag
                                self._save_cache_entries(conn, cursor, to_save)
                            except TypeError:
                                s2_done += len(names_list) - i
                                _emit_s2(tr("wk.dan_stage2_scoped"), f"{s2_done:,}/{s2_total:,}")
                                break
                            except Exception as e:
                                errors += 1
                                logging.warning(f"Danbooru Stage 2 series-scoped CJK wiki batch error: {e}")
                            s2_done += len(chunk)
                            _emit_s2(tr("wk.dan_stage2_scoped"), f"{s2_done:,}/{s2_total:,}")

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
                        non_orig_h = tuple(sorted(h for h in (cand.get("series_hints") or ()) if h and h != "original"))
                        for k_name in cand.get("katakana_names") or ():
                            res_tag = kata_resolved.get(k_name)
                            if not res_tag and non_orig_h:
                                res_tag = scoped_cjk_resolved.get((k_name, non_orig_h))
                            if res_tag and res_tag not in seen_fc:
                                seen_fc.add(res_tag)
                                found_chars.append(res_tag)
                        if non_orig_h and cand.get("short_cjk_hints"):
                            for sc_name in cand["short_cjk_hints"]:
                                res_tag = scoped_cjk_resolved.get((sc_name, non_orig_h))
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
                            _safe_emit(self.signals.model_loading, tr("wk.dan_s2_series", count=len(to_api)))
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
                    tr("wk.dan_s2_done", count=len(stage2_matches))
                    + (tr("wk.dan_s2_done_series", count=series_only_added) if series_only_added else "")
                )

            # --- Additive Safe Database Commit ---
            total_resolved = len(resolved_records)
            if total_resolved > 0 and self.running:
                _safe_emit(self.signals.model_loading, tr("wk.dan_saving", count=total_resolved))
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
                        tr("wk.dan_save_label"),
                        tr("wk.dan_unit_files"),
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
                _safe_emit(self.signals.log, tr("wk.dan_no_more"))
                if self.running:
                    _safe_emit(
                        self.signals.stage_progress,
                        tr("wk.dan_done_label"),
                        tr("wk.dan_unit_files"),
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
                tr("wk.dan_finished", resolved=total_resolved, total=total_unknown, elapsed=total_elapsed)
            )
            return total_resolved, errors, total_elapsed

        except Exception as e:
            logging.error(f"DanbooruTagResolverWorker error: {e}")
            _safe_emit(self.signals.log, tr("wk.dan_err", err=e))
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
