"""Gelbooru MD5 post lookup client and tag classification helpers."""
import hashlib
import html
import logging
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

import requests

from pixkura.core.config import AppConfig, CONFIG_FILE, decrypt_secret, load_app_config
from pixkura.services.pixiv_meta import _DANBOORU_RATING_MAP

logger = logging.getLogger(__name__)

def compute_file_md5(file_path: str, chunk_size: int = 65536) -> str:
    """Computes lowercase 32-char hex MD5 hash of a local file in streaming chunks."""
    if not file_path or not os.path.isfile(file_path):
        return ""
    h = hashlib.md5()
    try:
        with open(file_path, "rb") as f:
            while True:
                buf = f.read(chunk_size)
                if not buf:
                    break
                h.update(buf)
        return h.hexdigest().lower()
    except Exception:
        return ""


def classify_gelbooru_tags(raw_tags: List[str], local_vocab: Optional[Dict[str, Any]], local_ips_map: Optional[Dict[str, List[str]]] = None) -> Dict[str, List[str]]:
    """
    Classifies Gelbooru's flat Danbooru-style tag list into characters (cat 4),
    series/copyright (cat 3), and general tags (cat 0) in 0ms using local 63k Danbooru vocab.
    Automatically skips unknown artist/commentary noise tags while rescuing brand-new
    franchise-qualified character tags `<name>_(<known_series>)`.
    """
    vocab = local_vocab or {}
    v_chars = vocab.get("characters", set())
    v_series = vocab.get("series", set())
    v_gen = vocab.get("general", set())
    ips_map = local_ips_map if local_ips_map is not None else vocab.get("ips", {})

    chars, seen_c = [], set()
    series, seen_s = [], set()
    general, seen_g = [], set()

    for raw in raw_tags or ():
        t = html.unescape(str(raw or "")).strip().lower()
        if not t:
            continue
        if t in v_chars:
            if t not in seen_c:
                seen_c.add(t)
                chars.append(t)
        elif t in v_series:
            if t not in seen_s:
                seen_s.add(t)
                series.append(t)
        elif t in v_gen:
            if t not in seen_g:
                seen_g.add(t)
                general.append(t)
        elif "_(" in t and t.endswith(")"):
            # Rescue brand-new character tags qualified with a known series suffix: e.g. char_(genshin_impact)
            base_suf = t[t.rfind("_(") + 2:-1]
            if base_suf in v_series and t not in seen_c:
                seen_c.add(t)
                chars.append(t)

    # Auto-enrich missing series from local PixAI ips map
    for c in chars:
        for ip in ips_map.get(c, ()):
            if ip and ip not in seen_s:
                seen_s.add(ip)
                series.append(ip)

    return {"characters": chars, "series": series, "general": general}


class GelbooruClient:
    """
    Authenticated Gelbooru v0.2 JSON API client for fast exact MD5 lookup (Tier 1B).
    - Reads DPAPI-protected `gelbooru_user_id` & `gelbooru_api_key` from `config.json`.
    - Strictly paces under Gelbooru's 10 req/sec quota (~7 req/sec default via shared lock)
      with 3 concurrent keep-alive threads to hide network RTT and automatic 429 backoff.
    """
    BASE_URL = "https://gelbooru.com/index.php"
    RATING_MAP = {
        "g": "general", "general": "general", "safe": "general",
        "s": "sensitive", "sensitive": "sensitive",
        "q": "questionable", "questionable": "questionable",
        "e": "explicit", "explicit": "explicit",
    }

    def __init__(self, user_id: Optional[str] = None, api_key: Optional[str] = None, request_delay: float = 0.14):
        self.user_id = str(user_id).strip() if user_id is not None else ""
        self.api_key = str(api_key).strip() if api_key is not None else ""
        if user_id is None and api_key is None:
            self._load_credentials()

        self.request_delay = max(0.0, float(request_delay))
        self._rate_lock = threading.Lock()
        self._last_request_time = 0.0
        self._cooldown_until = 0.0
        self.auth_failed = False
        self.auth_error_msg = ""
        self.headers = {
            "User-Agent": f"PixKura/{AppConfig.VERSION} (Local Artwork Vault; by {AppConfig.AUTHOR})",
            "Accept": "application/json",
        }
        self._sessions: List[requests.Session] = []
        self._sessions_lock = threading.Lock()
        self._session_pool: queue.Queue = queue.Queue()

    def _load_credentials(self):
        try:
            cfg = load_app_config(CONFIG_FILE)
            uid = str(cfg.get("gelbooru_user_id") or "").strip()
            key = decrypt_secret(str(cfg.get("gelbooru_api_key") or "").strip())
            self.user_id = uid
            self.api_key = key
        except Exception as e:
            logger.debug(f"Could not load Gelbooru credentials from config: {e}")

    @property
    def is_configured(self) -> bool:
        return bool(self.user_id and self.api_key and not self.auth_failed)

    def _get_session(self) -> requests.Session:
        sess = requests.Session()
        sess.headers.update(self.headers)
        with self._sessions_lock:
            self._sessions.append(sess)
        return sess

    def _acquire_session(self) -> requests.Session:
        try:
            return self._session_pool.get_nowait()
        except queue.Empty:
            return self._get_session()

    def _release_session(self, sess: requests.Session):
        if sess is not None:
            self._session_pool.put(sess)

    @staticmethod
    def _interruptible_sleep(seconds: float, cancel_check=None):
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if cancel_check and cancel_check():
                return
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            time.sleep(min(0.2, rem))

    def _wait_for_rate_limit(self, cancel_check=None):
        if self.request_delay <= 0.0 and self._cooldown_until <= 0.0:
            return
        while True:
            if cancel_check and cancel_check():
                return
            with self._rate_lock:
                now = time.monotonic()
                cd_rem = self._cooldown_until - now
                if cd_rem > 0:
                    sleep_s = min(0.2, cd_rem)
                else:
                    elapsed = now - self._last_request_time
                    if elapsed < self.request_delay:
                        sleep_s = min(0.2, self.request_delay - elapsed)
                    else:
                        self._last_request_time = now
                        return
            time.sleep(sleep_s)

    def _parse_post(self, post: dict) -> Optional[dict]:
        if not isinstance(post, dict):
            return None
        md5_val = str(post.get("md5") or "").strip().lower()
        raw_tags_str = str(post.get("tags") or "")
        tags_list = [html.unescape(t).strip().lower() for t in raw_tags_str.split() if t.strip()]
        rating_raw = str(post.get("rating") or "general").strip().lower()
        rating = self.RATING_MAP.get(rating_raw, "general")
        return {
            "id": post.get("id"),
            "md5": md5_val,
            "rating": rating,
            "tags": tags_list,
            "source": str(post.get("source") or ""),
        }

    _TRANSIENT_ERROR = object()

    def _fetch_post_by_md5_internal(self, md5_hex: str, cancel_check=None, max_retries: int = 3):
        """Internal MD5 lookup returning dict (hit), None (confirmed miss), or _TRANSIENT_ERROR (do not cache)."""
        clean_md5 = str(md5_hex or "").strip().lower()
        if not clean_md5 or not self.is_configured:
            return self._TRANSIENT_ERROR
        if cancel_check and cancel_check():
            return self._TRANSIENT_ERROR

        params = {
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": "1",
            "user_id": self.user_id,
            "api_key": self.api_key,
            "tags": f"md5:{clean_md5}",
            "limit": "1",
        }

        sess = self._acquire_session()
        try:
            for attempt in range(max_retries):
                if cancel_check and cancel_check():
                    return self._TRANSIENT_ERROR
                if self.auth_failed:
                    return self._TRANSIENT_ERROR
                self._wait_for_rate_limit(cancel_check=cancel_check)
                if cancel_check and cancel_check():
                    return self._TRANSIENT_ERROR
                res = None
                try:
                    res = sess.get(self.BASE_URL, params=params, timeout=12)
                    if res.status_code == 200:
                        try:
                            data = res.json()
                        except Exception:
                            text_snip = (res.text or "")[:160].lower()
                            if "api" in text_snip and ("auth" in text_snip or "missing" in text_snip or "invalid" in text_snip):
                                self.auth_failed = True
                                self.auth_error_msg = "Gelbooru API credentials rejected (invalid user_id / api_key)"
                            return self._TRANSIENT_ERROR
                        if isinstance(data, dict) and data.get("success") is False:
                            msg = str(data.get("message") or "Gelbooru searcher error").strip()
                            low_msg = msg.lower()
                            if any(k in low_msg for k in ("auth", "api", "key", "user_id", "missing", "invalid", "denied")):
                                self.auth_failed = True
                                self.auth_error_msg = msg
                                return self._TRANSIENT_ERROR
                            if attempt < max_retries - 1:
                                self._interruptible_sleep(2.0 * (attempt + 1), cancel_check)
                                continue
                            return self._TRANSIENT_ERROR
                        posts = None
                        if isinstance(data, dict):
                            posts = data.get("post")
                        elif isinstance(data, list):
                            posts = data
                        if isinstance(posts, list) and posts:
                            return self._parse_post(posts[0])
                        return None
                    elif res.status_code in (401, 403):
                        self.auth_failed = True
                        self.auth_error_msg = f"Gelbooru API authentication failed (HTTP {res.status_code})"
                        return self._TRANSIENT_ERROR
                    elif res.status_code == 429:
                        wait_s = min(30.0, 5.0 * (2 ** attempt))
                        with self._rate_lock:
                            now = time.monotonic()
                            if now >= self._cooldown_until:
                                self.request_delay = min(1.0, max(0.25, self.request_delay * 1.5))
                                self._cooldown_until = now + wait_s
                                logger.warning(f"Gelbooru HTTP 429 — backing off {wait_s:.0f}s (delay={self.request_delay:.2f}s)")
                        if attempt < max_retries - 1:
                            self._interruptible_sleep(wait_s, cancel_check)
                        continue
                    elif res.status_code >= 500:
                        if attempt < max_retries - 1:
                            self._interruptible_sleep(2.0 * (attempt + 1), cancel_check)
                        continue
                    else:
                        return self._TRANSIENT_ERROR
                except requests.RequestException as e:
                    if attempt < max_retries - 1:
                        self._interruptible_sleep(1.5 * (attempt + 1), cancel_check)
                    else:
                        logger.debug(f"Gelbooru MD5 lookup network error ({clean_md5}): {e}")
                finally:
                    if res is not None:
                        try:
                            res.close()
                        except Exception:
                            pass
            return self._TRANSIENT_ERROR
        finally:
            self._release_session(sess)

    def fetch_post_by_md5(self, md5_hex: str, cancel_check=None, max_retries: int = 3) -> Optional[dict]:
        """Looks up a single exact MD5 hash on Gelbooru JSON API. Returns parsed post dict or None."""
        val = self._fetch_post_by_md5_internal(md5_hex, cancel_check=cancel_check, max_retries=max_retries)
        return None if val is self._TRANSIENT_ERROR else val

    def fetch_posts_by_md5s(self, md5_list: List[str], cancel_check=None, max_workers: int = 3) -> Dict[str, Optional[dict]]:
        """
        Fetches a batch of MD5 hashes concurrently using up to `max_workers` keep-alive threads
        paced by the shared rate limiter (~7 req/sec, strictly below Gelbooru's 10 req/sec limit).
        Omits keys that hit transient errors/auth failures so callers never cache false misses.
        """
        unique_md5s = []
        seen = set()
        for m in md5_list or ():
            cm = str(m or "").strip().lower()
            if cm and cm not in seen:
                seen.add(cm)
                unique_md5s.append(cm)

        results: Dict[str, Optional[dict]] = {}
        if not unique_md5s or not self.is_configured:
            return results

        workers_n = max(1, min(int(max_workers or 3), len(unique_md5s)))
        if workers_n == 1:
            for cm in unique_md5s:
                if cancel_check and cancel_check():
                    break
                if self.auth_failed:
                    break
                val = self._fetch_post_by_md5_internal(cm, cancel_check=cancel_check)
                if val is not self._TRANSIENT_ERROR:
                    results[cm] = val
            return results

        with ThreadPoolExecutor(max_workers=workers_n, thread_name_prefix="GelbooruMD5") as ex:
            fut_map = {ex.submit(self._fetch_post_by_md5_internal, cm, cancel_check): cm for cm in unique_md5s}
            for fut in as_completed(fut_map):
                cm = fut_map[fut]
                try:
                    val = fut.result()
                    if val is not self._TRANSIENT_ERROR:
                        results[cm] = val
                except Exception:
                    pass
        return results

    def close(self):
        while True:
            try:
                self._session_pool.get_nowait()
            except queue.Empty:
                break
        with self._sessions_lock:
            for s in self._sessions:
                try:
                    s.close()
                except Exception:
                    pass
            self._sessions.clear()
