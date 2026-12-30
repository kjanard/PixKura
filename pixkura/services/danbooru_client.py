import os
import re
import html
import json
import time
import queue
import hashlib
import logging
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional, Dict, Any, List, Set, Tuple
from collections import Counter
import requests
from requests.auth import HTTPBasicAuth

from pixkura.core.config import AppConfig, CONFIG_FILE, load_app_config, decrypt_secret
from pixkura.core.paths import DANBUDL_CONFIG_FILE

logger = logging.getLogger("PixKura.DanbooruClient")

from pixkura.services.pixiv_meta import (
    _DANBOORU_RATING_MAP,
    _LATIN_SINGLE_RE,
    COMMON_AMBIGUOUS_SINGLE_NAMES,
    LATIN_STOPWORDS,
    _fold_latin_accents,
    clean_pixiv_tag_text,
    collapse_same_character_tags,
    extract_character_candidates_from_title,
    extract_series_hints_from_title,
    parse_pixiv_filename_info,
)

class DanbooruClient:
    """
    Danbooru REST API Client adapted from DanbuDownloader (DanbuDL).
    Adheres to official Danbooru API guidelines:
    - Standard User-Agent identification
    - HTTP Basic Authentication (RFC 7617)
    - Thread-safe polite rate limiting (~1 req/sec) to avoid HTTP 429
    - Reusable Session connection pooling
    - Exponential backoff on HTTP 429 (handling Retry-After) and 5xx errors
    - Lightweight field querying via 'only' parameter
    - Precise regex boundary URL verification to prevent ID prefix collisions
    """
    BASE_URL = "https://danbooru.donmai.us"
    SAFEBOORU_URL = "https://safebooru.donmai.us"

    def __init__(self, username: str = "", api_key: str = "", delay: Optional[float] = None):
        self.username = username.strip()
        self.api_key = api_key.strip()
        self.last_request_time = 0.0
        self._cooldown_until = 0.0
        self._lock = threading.Lock()
        self._req_lock = threading.Lock()

        # Auto-load credentials if not supplied
        if not self.username:
            self._load_credentials()

        # Official Danbooru API allows 10 req/s for authenticated members vs ~1-2 req/s anonymous
        if delay is not None:
            self.delay = max(0.2, float(delay))
        else:
            self.delay = 0.35 if (self.username and self.api_key) else 0.75

        self.auth_failed = False
        self.session = requests.Session()
        self._update_session_auth_and_headers()

    def _load_credentials(self):
        """
        Loads Danbooru API credentials from:
        1. Local PixKura config.json ('danbooru_username', 'danbooru_api_key', with DPAPI decryption)
        2. DanbuDownloader config.json ('api_username', 'api_key') if available
        """
        try:
            # 1. Try local config.json via thread-safe DPAPI-aware loader
            cfg = load_app_config(CONFIG_FILE)
            u = str(cfg.get("danbooru_username", "")).strip()
            k = str(cfg.get("danbooru_api_key", "")).strip()
            if u:
                self.username = u
                self.api_key = k
                return

            # 2. Try sibling DanbuDownloader project config.json
            danbudl_cfg = Path(DANBUDL_CONFIG_FILE)
            if danbudl_cfg.exists():
                with open(danbudl_cfg, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                    u = str(cfg.get("api_username", "")).strip()
                    k = decrypt_secret(str(cfg.get("api_key", "")).strip())
                    if u:
                        self.username = u
                        self.api_key = k
                        return
        except Exception as e:
            logger.debug(f"Could not load Danbooru credentials: {e}")

    def _update_session_auth_and_headers(self):
        """Configure User-Agent and Basic Auth according to Danbooru specifications."""
        version = AppConfig.VERSION
        if self.username:
            user_agent = f"PixKura/{version} (DanbuDL-Engine; user: {self.username}; +https://danbooru.donmai.us/)"
        else:
            user_agent = f"PixKura/{version} (DanbuDL-Engine; anonymous; +https://danbooru.donmai.us/)"

        self.session.headers.update({
            "User-Agent": user_agent,
            "Accept": "application/json, text/plain, */*",
        })

        if self.username and self.api_key:
            self.session.auth = HTTPBasicAuth(self.username, self.api_key)
        else:
            self.session.auth = None

    def _wait_rate_limit(self):
        """Enforce polite rate limiting and shared cross-thread cooldown between requests."""
        while True:
            with self._lock:
                now = time.monotonic()
                wait_cd = self._cooldown_until - now
                if wait_cd > 0:
                    sleep_s = min(wait_cd, 0.5)
                else:
                    elapsed = time.time() - self.last_request_time
                    if elapsed < self.delay:
                        sleep_s = self.delay - elapsed
                    else:
                        self.last_request_time = time.time()
                        return
            time.sleep(sleep_s)

    def _request_with_retry(self, method: str, url: str, params: Optional[Dict] = None, max_retries: int = 3, **kwargs) -> Optional[requests.Response]:
        """Execute HTTP request with shared cross-thread backoff on 429/403 or transient server errors."""
        params = params or {}
        backoff = 2.0

        for attempt in range(max_retries):
            self._wait_rate_limit()
            try:
                with self._req_lock:
                    response = self.session.request(method, url, params=params, timeout=12, **kwargs)

                if response.status_code == 401:
                    with self._req_lock:
                        had_auth = self.session.auth is not None
                        if had_auth:
                            self.session.auth = None
                    if had_auth:
                        logger.warning("Danbooru 401 Unauthorized — invalid username/api_key; falling back to anonymous read.")
                        try:
                            response.close()
                        except Exception:
                            pass
                        self.auth_failed = True
                        with self._lock:
                            self.delay = max(self.delay, 0.75)
                        continue
                    return response

                if response.status_code == 403:
                    with self._lock:
                        self._cooldown_until = max(self._cooldown_until, time.monotonic() + 2.0)
                    return response

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        wait_time = float(retry_after) if retry_after else backoff
                    except Exception:
                        wait_time = backoff
                    wait_time = min(60.0, max(1.0, wait_time))
                    try:
                        response.close()
                    except Exception:
                        pass
                    with self._lock:
                        self._cooldown_until = max(self._cooldown_until, time.monotonic() + wait_time)
                    logger.warning(f"Danbooru 429 User Throttled. Waiting {wait_time:.1f}s (Attempt {attempt+1}/{max_retries})")
                    if attempt < max_retries - 1:
                        time.sleep(wait_time)
                    backoff *= 2.0
                    continue

                if response.status_code in (500, 502, 503, 504):
                    code = response.status_code
                    try:
                        response.close()
                    except Exception:
                        pass
                    logger.warning(f"Danbooru server error {code}. Retrying in {backoff:.1f}s...")
                    if attempt < max_retries - 1:
                        time.sleep(backoff)
                    backoff *= 1.5
                    continue

                return response

            except (requests.ConnectionError, requests.Timeout) as e:
                logger.warning(f"Network error querying Danbooru: {e}. Retrying in {backoff:.1f}s...")
                if attempt < max_retries - 1:
                    time.sleep(backoff)
                backoff *= 1.5

        return None

    def find_artist_by_pixiv_id(self, aid: str) -> Optional[str]:
        """
        Searches Danbooru for an artist matching the Pixiv User ID.
        Uses exact boundary verification against returned URLs to prevent prefix collisions.
        Returns formatted display name (e.g. 'Kiri Amai') or None.
        """
        aid = str(aid).strip()
        if not aid:
            return None

        # Danbooru search patterns
        patterns = [
            f"*pixiv.net*/{aid}*",
            f"*pixiv.net*id={aid}*"
        ]

        for pattern in patterns:
            url = f"{self.BASE_URL}/artists.json"
            params = {
                "search[url_matches]": pattern,
                "only": "id,name,other_names,urls",
                "limit": 5
            }
            res = None
            try:
                res = self._request_with_retry("GET", url, params=params)
                if res and res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list):
                        for artist in data:
                            # Verify that at least one associated URL exactly matches this user ID
                            urls = [u.get("url", "") for u in artist.get("urls", []) if isinstance(u, dict)]
                            if not urls and "url" in artist:
                                urls = [artist.get("url")]

                            matched = False
                            esc_aid = re.escape(aid)
                            for target_url in urls:
                                if (re.search(rf'pixiv\.net/(?:users|fanbox/creator|u)/{esc_aid}(?:/|$|\?|#)', target_url) or
                                    re.search(rf'pixiv\.net/.*[?&]id={esc_aid}(?:&|$|#)', target_url) or
                                    re.search(rf'pixiv\.me/{esc_aid}(?:/|$|\?|#)', target_url)):
                                    matched = True
                                    break

                            if matched:
                                raw_name = artist.get("name", "")
                                if raw_name:
                                    return raw_name.replace("_", " ").title()
            except Exception as e:
                logger.debug(f"Error querying Danbooru for ID {aid}: {e}")
            finally:
                if res is not None:
                    try: res.close()
                    except Exception: pass

        return None

    def find_artist_on_safebooru(self, aid: str) -> Optional[str]:
        """
        Fallback query to Safebooru using polite rate limiting.
        """
        aid = str(aid).strip()
        if not aid:
            return None

        patterns = [
            f"*pixiv.net*/{aid}*",
            f"*pixiv.net*id={aid}*"
        ]
        for pattern in patterns:
            url = f"{self.SAFEBOORU_URL}/artists.json"
            params = {
                "search[url_matches]": pattern,
                "only": "id,name,urls",
                "limit": 5,
            }
            res = None
            try:
                self._wait_rate_limit()
                with self._req_lock:
                    res = self.session.get(url, params=params, timeout=8)
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list):
                        for artist in data:
                            if not isinstance(artist, dict):
                                continue
                            urls = [u.get("url", "") for u in artist.get("urls", []) if isinstance(u, dict)]
                            if not urls and "url" in artist:
                                urls = [artist.get("url")]
                            matched = False
                            esc_aid = re.escape(aid)
                            for target_url in urls:
                                if (re.search(rf'pixiv\.net/(?:users|fanbox/creator|u)/{esc_aid}(?:/|$|\?|#)', target_url) or
                                    re.search(rf'pixiv\.net/.*[?&]id={esc_aid}(?:&|$|#)', target_url) or
                                    re.search(rf'pixiv\.me/{esc_aid}(?:/|$|\?|#)', target_url)):
                                    matched = True
                                    break
                            if matched:
                                raw_name = artist.get("name", "")
                                if raw_name:
                                    return raw_name.replace("_", " ").title()
            except Exception as e:
                logger.debug(f"Error querying Safebooru for ID {aid}: {e}")
            finally:
                if res is not None:
                    try: res.close()
                    except Exception: pass
        return None

    def fetch_posts_by_pixiv_ids(
        self,
        illust_ids: List[str],
        cancel_check=None,
        include_general: bool = False,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Batch-queries Danbooru /posts.json using `pixiv:id1,id2,...` (up to 40 IDs per request)
        with cursor pagination (`page=b<min_id>`) when dense multi-page logs fill a 200-post page.
        Returns {pixiv_id_str: [{'id', 'page', 'characters', 'series', ('general'), 'rating'}, ...]}.
        """
        unique_ids = []
        seen_ids: Set[str] = set()
        for raw_id in illust_ids or ():
            pid = str(raw_id).strip()
            if pid.isdigit() and pid not in seen_ids:
                seen_ids.add(pid)
                unique_ids.append(pid)

        results: Dict[str, List[Dict[str, Any]]] = {pid: [] for pid in unique_ids}
        if not unique_ids:
            return results

        only_fields = (
            "id,pixiv_id,source,tag_string_character,tag_string_copyright,tag_string_general,rating"
            if include_general else
            "id,pixiv_id,source,tag_string_character,tag_string_copyright,rating"
        )

        chunk_size = 60
        for i in range(0, len(unique_ids), chunk_size):
            if cancel_check and cancel_check():
                break
            chunk = unique_ids[i:i + chunk_size]
            tag_query = "pixiv:" + ",".join(chunk)
            next_page = None

            for _ in range(5):
                if cancel_check and cancel_check():
                    break
                params = {
                    "tags": tag_query,
                    "only": only_fields,
                    "limit": 200,
                }
                if next_page:
                    params["page"] = next_page

                res = None
                data = None
                try:
                    res = self._request_with_retry("GET", f"{self.BASE_URL}/posts.json", params=params)
                    if res is None:
                        raise requests.RequestException("Danbooru request failed after retries")
                    if res.status_code == 200:
                        parsed = res.json()
                        if isinstance(parsed, list):
                            data = parsed
                    elif res.status_code in (401, 403, 429) or res.status_code >= 500:
                        raise requests.RequestException(f"Danbooru HTTP {res.status_code}")
                finally:
                    if res is not None:
                        try: res.close()
                        except Exception: pass

                if not data:
                    break

                min_post_id = None
                for post in data:
                    if not isinstance(post, dict):
                        continue
                    post_id = post.get("id")
                    if isinstance(post_id, int):
                        min_post_id = post_id if min_post_id is None else min(min_post_id, post_id)

                    pid = str(post.get("pixiv_id") or "").strip()
                    src = str(post.get("source") or "")
                    if not pid:
                        m_src_id = re.search(r'(\d{5,12})_p\d+', src)
                        if m_src_id:
                            pid = m_src_id.group(1)
                    if pid not in results:
                        continue

                    page_idx = None
                    m_page = re.search(rf'(?:^|\D){re.escape(pid)}_p(\d+)(?:\D|$)', src)
                    if m_page:
                        page_idx = int(m_page.group(1))

                    chars = [t for t in str(post.get("tag_string_character") or "").split() if t]
                    series = [t for t in str(post.get("tag_string_copyright") or "").split() if t]
                    rating_code = str(post.get("rating") or "g").lower()
                    rating = _DANBOORU_RATING_MAP.get(rating_code, "general")

                    entry = {
                        "id": post_id,
                        "page": page_idx,
                        "characters": chars,
                        "series": series,
                        "rating": rating,
                    }
                    if include_general:
                        entry["general"] = [t for t in str(post.get("tag_string_general") or "").split() if t]

                    results[pid].append(entry)

                if len(data) < 200 or min_post_id is None:
                    break
                next_page = f"b{min_post_id}"

        return results

    def resolve_character_slugs_batch(self, slugs: List[str], cancel_check=None) -> Set[str]:
        """
        Batch-verifies candidate Danbooru character tag slugs against /tags.json
        (enforces category == 4 and post_count > 0).
        """
        unique_slugs = []
        seen: Set[str] = set()
        for s in slugs or ():
            clean = str(s).strip().lower()
            if clean and clean not in seen:
                seen.add(clean)
                unique_slugs.append(clean)

        verified: Set[str] = set()
        if not unique_slugs:
            return verified

        chunk_size = 60
        for i in range(0, len(unique_slugs), chunk_size):
            if cancel_check and cancel_check():
                break
            chunk = unique_slugs[i:i + chunk_size]
            res = None
            try:
                res = self._request_with_retry(
                    "GET",
                    f"{self.BASE_URL}/tags.json",
                    params={
                        "search[name_comma]": ",".join(chunk),
                        "search[category]": 4,
                        "search[hide_empty]": "true",
                        "only": "name,category,post_count",
                        "limit": 100,
                    },
                )
                if res is None:
                    raise requests.RequestException("Danbooru /tags.json request failed after retries")
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list):
                        for item in data:
                            if not isinstance(item, dict):
                                continue
                            if item.get("category") == 4 and (item.get("post_count") or 0) > 0:
                                name = str(item.get("name") or "").strip()
                                if name:
                                    verified.add(name)
                elif res.status_code in (401, 403, 429) or res.status_code >= 500:
                    raise requests.RequestException(f"Danbooru /tags.json HTTP {res.status_code}")
            except requests.RequestException:
                raise
            except Exception as e:
                logger.debug(f"Error resolving Danbooru character slugs batch: {e}")
            finally:
                if res is not None:
                    try: res.close()
                    except Exception: pass

        return verified

    def resolve_cjk_character_names_batch(
        self,
        cjk_names: List[str],
        cancel_check=None,
        min_post_count: int = 1,
        series_hints_by_name: Optional[Dict[str, List[str]]] = None,
        local_ips_map: Optional[Dict[str, List[str]]] = None,
        require_series_match: bool = False,
    ) -> Dict[str, Optional[str]]:
        """
        Batch-resolves CJK character names via Danbooru /wiki_pages.json `other_names`
        filtered to active character tags (category=4, post_count >= min_post_count).
        Optionally uses `series_hints_by_name` to disambiguate short names shared across franchises.
        When `require_series_match=True`, rejects candidates that do not match the non-'original'
        series hints via tag suffix, `local_ips_map`, or Danbooru copyright verification.
        Returns {cjk_name: canonical_char_tag_or_None}.
        """
        unique_names = []
        seen: Set[str] = set()
        for n in cjk_names or ():
            clean = str(n).strip()
            if clean and clean not in seen:
                seen.add(clean)
                unique_names.append(clean)

        resolved: Dict[str, Optional[str]] = {n: None for n in unique_names}
        if not unique_names:
            return resolved

        post_count_gt = max(0, int(min_post_count or 1) - 1)
        hints_map = series_hints_by_name or {}
        ips_map = local_ips_map or {}

        chunk_size = 20
        for i in range(0, len(unique_names), chunk_size):
            if cancel_check and cancel_check():
                break
            chunk = unique_names[i:i + chunk_size]
            matches_by_query: Dict[str, List[str]] = {n: [] for n in chunk}
            res = None
            try:
                res = self._request_with_retry(
                    "GET",
                    f"{self.BASE_URL}/wiki_pages.json",
                    params={
                        "search[other_names_include_any]": " ".join(chunk),
                        "search[tag][category]": 4,
                        "search[tag][post_count_gt]": post_count_gt,
                        "only": "title,other_names",
                        "limit": 100,
                    },
                )
                if res is None:
                    raise requests.RequestException("Danbooru /wiki_pages.json request failed after retries")
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list):
                        for wiki in data:
                            if not isinstance(wiki, dict):
                                continue
                            title = str(wiki.get("title") or "").strip()
                            other_names = set(wiki.get("other_names") or [])
                            if not title or not other_names:
                                continue
                            for q in chunk:
                                if q in other_names:
                                    matches_by_query[q].append(title)
                elif res.status_code in (401, 403, 429) or res.status_code >= 500:
                    raise requests.RequestException(f"Danbooru /wiki_pages.json HTTP {res.status_code}")
            except requests.RequestException:
                raise
            except Exception as e:
                logger.debug(f"Error resolving Danbooru CJK wiki names batch: {e}")
            finally:
                if res is not None:
                    try: res.close()
                    except Exception: pass

            def _tag_matches_series(tag_name: str, hints_norm: List[str], extra_ips: Optional[Dict[str, List[str]]] = None) -> bool:
                t_low = str(tag_name or "").lower()
                t_ips = [str(ip).lower() for ip in ((extra_ips or {}).get(tag_name) or ips_map.get(tag_name) or ())]
                for h in hints_norm:
                    h_norm = re.sub(r'[^a-z0-9_]+', '', h)
                    if h in t_low or (h_norm and h_norm in re.sub(r'[^a-z0-9_]+', '', t_low)):
                        return True
                    for ip in t_ips:
                        if h in ip or ip in h:
                            return True
                return False

            for q, matched_titles in matches_by_query.items():
                filtered = matched_titles
                raw_hints = hints_map.get(q) or []
                q_hints = [str(h).strip().lower() for h in raw_hints if h and str(h).strip().lower() != "original"]

                if require_series_match:
                    if not q_hints or not filtered:
                        resolved[q] = None
                        continue
                    scoped = [t for t in filtered if _tag_matches_series(t, q_hints)]
                    if not scoped:
                        # Check Danbooru copyrights only for a tiny set of unindexed candidates (e.g. 'seele_vollerei')
                        unindexed = [t for t in filtered if t not in ips_map][:6]
                        if unindexed and not (cancel_check and cancel_check()):
                            try:
                                api_ips = self.resolve_series_for_characters(
                                    unindexed, local_ips_map=ips_map, cancel_check=cancel_check
                                )
                                scoped = [t for t in unindexed if _tag_matches_series(t, q_hints, extra_ips=api_ips)]
                            except Exception:
                                scoped = []
                    if not scoped:
                        resolved[q] = None
                        continue
                    filtered = scoped
                elif q_hints and len(filtered) > 1:
                    scoped = [t for t in filtered if _tag_matches_series(t, q_hints)]
                    if scoped:
                        filtered = scoped
                resolved[q] = collapse_same_character_tags(filtered)

        return resolved

    def resolve_cjk_copyright_names_batch(self, cjk_names: List[str], cancel_check=None) -> Dict[str, Optional[str]]:
        """
        Batch-resolves CJK series/copyright names via Danbooru /wiki_pages.json `other_names`
        filtered to active copyright tags (category=3, post_count > 0).
        Returns {cjk_name: canonical_copyright_tag_or_None}.
        """
        unique_names = []
        seen: Set[str] = set()
        for n in cjk_names or ():
            clean = str(n).strip()
            if clean and clean not in seen:
                seen.add(clean)
                unique_names.append(clean)

        resolved: Dict[str, Optional[str]] = {n: None for n in unique_names}
        if not unique_names:
            return resolved

        chunk_size = 20
        for i in range(0, len(unique_names), chunk_size):
            if cancel_check and cancel_check():
                break
            chunk = unique_names[i:i + chunk_size]
            matches_by_query: Dict[str, List[str]] = {n: [] for n in chunk}
            res = None
            try:
                res = self._request_with_retry(
                    "GET",
                    f"{self.BASE_URL}/wiki_pages.json",
                    params={
                        "search[other_names_include_any]": " ".join(chunk),
                        "search[tag][category]": 3,
                        "search[tag][post_count_gt]": 0,
                        "only": "title,other_names",
                        "limit": 100,
                    },
                )
                if res is None:
                    raise requests.RequestException("Danbooru /wiki_pages.json copyright request failed after retries")
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list):
                        for wiki in data:
                            if not isinstance(wiki, dict):
                                continue
                            title = str(wiki.get("title") or "").strip()
                            other_names = set(wiki.get("other_names") or [])
                            if not title or not other_names:
                                continue
                            for q in chunk:
                                if q in other_names:
                                    matches_by_query[q].append(title)
                elif res.status_code in (401, 403, 429) or res.status_code >= 500:
                    raise requests.RequestException(f"Danbooru /wiki_pages.json HTTP {res.status_code}")
            except requests.RequestException:
                raise
            except Exception as e:
                logger.debug(f"Error resolving Danbooru CJK copyright wiki batch: {e}")
            finally:
                if res is not None:
                    try: res.close()
                    except Exception: pass

            for q, matched_titles in matches_by_query.items():
                uniq = list(dict.fromkeys(matched_titles))
                if len(uniq) == 1:
                    resolved[q] = uniq[0]
                elif len(uniq) > 1:
                    shortest = min(uniq, key=len)
                    if all(t.startswith(shortest) for t in uniq):
                        resolved[q] = shortest

        return resolved

    def resolve_series_for_characters(
        self,
        char_tags: List[str],
        local_ips_map: Optional[Dict[str, List[str]]] = None,
        cancel_check=None,
    ) -> Dict[str, List[str]]:
        """
        Resolves canonical Series/Copyright (category=3) tags for verified character tags
        using local PixAI ips mapping first, then Danbooru /posts.json consensus.
        """
        unique_chars = []
        seen: Set[str] = set()
        for c in char_tags or ():
            clean = str(c).strip()
            if clean and clean not in seen:
                seen.add(clean)
                unique_chars.append(clean)

        series_map: Dict[str, List[str]] = {}
        local_ips = local_ips_map or {}

        for c in unique_chars:
            if c in local_ips and local_ips[c]:
                series_map[c] = list(local_ips[c])
                continue
            if cancel_check and cancel_check():
                break

            res = None
            try:
                res = self._request_with_retry(
                    "GET",
                    f"{self.BASE_URL}/posts.json",
                    params={
                        "tags": c,
                        "only": "tag_string_copyright",
                        "limit": 5,
                    },
                )
                if res and res.status_code == 200:
                    posts = res.json()
                    if isinstance(posts, list) and posts:
                        counts = Counter()
                        for post in posts:
                            if not isinstance(post, dict):
                                continue
                            for s_tag in set(str(post.get("tag_string_copyright") or "").split()):
                                if s_tag:
                                    counts[s_tag] += 1
                        min_votes = 1 if len(posts) == 1 else 2
                        picked = [s_tag for s_tag, cnt in counts.most_common() if cnt >= min_votes]
                        non_orig = [s_tag for s_tag in picked if s_tag != "original"]
                        series_map[c] = non_orig if non_orig else picked
                    else:
                        series_map[c] = []
                else:
                    series_map[c] = []
            except Exception as e:
                logger.debug(f"Error resolving series for character '{c}': {e}")
                series_map[c] = []
            finally:
                if res is not None:
                    try: res.close()
                    except Exception: pass

        return series_map

    def close(self):
        """Closes the underlying requests.Session connection pool."""
        if hasattr(self, 'session') and self.session is not None:
            try:
                self.session.close()
            except Exception:
                pass

