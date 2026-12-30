import os
import time
import sqlite3
import logging
import threading
from pixkura.core.config import DB_FILE
from pixkura.core.paths import BACKUPS_DIR


class DatabaseSetup:
    def __init__(self, db_file=DB_FILE):
        self.conn = sqlite3.connect(db_file)
        self.create_tables()
        self.migrate_tables()
        self.conn.close()

    def create_tables(self):
        cursor = self.conn.cursor()
        try:
            cursor.execute('PRAGMA journal_mode = WAL;')
            cursor.execute('PRAGMA synchronous = NORMAL;')
            cursor.execute('PRAGMA cache_size = -20000;')
            cursor.execute('PRAGMA temp_store = MEMORY;')
            cursor.execute('PRAGMA mmap_size = 2147483648;')
        except Exception:
            pass
        # ตารางศิลปินและรูปปกโฟลเดอร์
        cursor.execute('''CREATE TABLE IF NOT EXISTS artists (artist_id TEXT PRIMARY KEY, name TEXT, profile_blob BLOB)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS thumbnails (artist_id TEXT PRIMARY KEY, image_data BLOB, folder_mtime REAL, last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP, file_count INTEGER DEFAULT 0, folder_ctime REAL DEFAULT 0)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS file_index (path TEXT PRIMARY KEY, filename TEXT, parent_folder TEXT, mtime REAL, size INTEGER DEFAULT 0, ctime REAL DEFAULT 0, dhash TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS file_thumbnails (path TEXT PRIMARY KEY, image_data BLOB, last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        cursor.execute('''CREATE INDEX IF NOT EXISTS idx_filename ON file_index (filename)''')
        # ตารางจัดเก็บแท็ก AI และแท็กผู้ใช้
        cursor.execute('''CREATE TABLE IF NOT EXISTS file_tags (
            path TEXT,
            tag_name TEXT,
            category INTEGER,
            confidence REAL,
            PRIMARY KEY (path, tag_name)
        )''')
        cursor.execute('''CREATE INDEX IF NOT EXISTS idx_tag_name ON file_tags (tag_name)''')
        cursor.execute('''CREATE INDEX IF NOT EXISTS idx_tag_category ON file_tags (category)''')
        cursor.execute('''CREATE INDEX IF NOT EXISTS idx_file_tags_path ON file_tags (path)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS danbooru_tag_cache (
            cache_key TEXT PRIMARY KEY,
            payload_json TEXT,
            updated_at REAL
        )''')
        self.conn.commit()

    def migrate_tables(self):
        cursor = self.conn.cursor()
        cursor.execute("PRAGMA table_info(thumbnails)")
        thumb_cols = {r[1] for r in cursor.fetchall()}
        if "file_count" not in thumb_cols:
            try: cursor.execute("ALTER TABLE thumbnails ADD COLUMN file_count INTEGER DEFAULT 0")
            except sqlite3.OperationalError: pass
        if "folder_ctime" not in thumb_cols:
            try: cursor.execute("ALTER TABLE thumbnails ADD COLUMN folder_ctime REAL DEFAULT 0")
            except sqlite3.OperationalError: pass

        cursor.execute("PRAGMA table_info(file_index)")
        fi_cols = {r[1] for r in cursor.fetchall()}
        if "size" not in fi_cols:
            try: cursor.execute("ALTER TABLE file_index ADD COLUMN size INTEGER DEFAULT 0")
            except sqlite3.OperationalError: pass
        if "ctime" not in fi_cols:
            try: cursor.execute("ALTER TABLE file_index ADD COLUMN ctime REAL DEFAULT 0")
            except sqlite3.OperationalError: pass
        if "parent_folder" not in fi_cols:
            try: cursor.execute("ALTER TABLE file_index ADD COLUMN parent_folder TEXT")
            except sqlite3.OperationalError: pass
        if "dhash" not in fi_cols:
            try: cursor.execute("ALTER TABLE file_index ADD COLUMN dhash TEXT")
            except sqlite3.OperationalError: pass

        try: cursor.execute("CREATE INDEX IF NOT EXISTS idx_parent ON file_index (parent_folder)")
        except sqlite3.OperationalError: pass
        try: cursor.execute("CREATE INDEX IF NOT EXISTS idx_dhash ON file_index (dhash)")
        except sqlite3.OperationalError: pass
        try: cursor.execute('''CREATE TABLE IF NOT EXISTS file_thumbnails (path TEXT PRIMARY KEY, image_data BLOB, last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        except sqlite3.OperationalError: pass

        cursor.execute("PRAGMA table_info(artists)")
        art_cols = {r[1] for r in cursor.fetchall()}
        if "profile_blob" not in art_cols:
            try: cursor.execute("ALTER TABLE artists ADD COLUMN profile_blob BLOB")
            except sqlite3.OperationalError: pass

        # AI Tags Migration
        try:
            cursor.execute('''CREATE TABLE IF NOT EXISTS file_tags (
                path TEXT,
                tag_name TEXT,
                category INTEGER,
                confidence REAL,
                PRIMARY KEY (path, tag_name)
            )''')
            cursor.execute('''CREATE INDEX IF NOT EXISTS idx_tag_name ON file_tags (tag_name)''')
            cursor.execute('''CREATE INDEX IF NOT EXISTS idx_tag_category ON file_tags (category)''')
            cursor.execute('''CREATE INDEX IF NOT EXISTS idx_file_tags_path ON file_tags (path)''')
        except sqlite3.OperationalError: pass
        try:
            cursor.execute('''CREATE TABLE IF NOT EXISTS danbooru_tag_cache (
                cache_key TEXT PRIMARY KEY,
                payload_json TEXT,
                updated_at REAL
            )''')
        except sqlite3.OperationalError: pass
        try:
            # Index seek on idx_tag_name first before issuing write lock
            cursor.execute("SELECT 1 FROM file_tags WHERE tag_name = '__none__' LIMIT 1")
            if cursor.fetchone():
                cursor.execute("DELETE FROM file_tags WHERE tag_name = '__none__'")
        except sqlite3.OperationalError: pass
        self.conn.commit()


def get_file_tags(db_file, path):
    """Returns all AI and custom tags for a specific file path."""
    tags = {
        "characters": [],
        "series": [],
        "general": [],
        "custom": [],
        "rating": "general",
        "is_favorite": False,
        "all": []
    }
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=5.0)
        cursor = conn.cursor()
        cursor.execute("SELECT tag_name, category, confidence FROM file_tags WHERE path = ? ORDER BY confidence DESC", (path,))
        for tag_name, category, conf in cursor.fetchall():
            if tag_name == "__none__":
                continue
            if category == 10 and tag_name == "favorite":
                tags["is_favorite"] = True
                continue
            tags["all"].append((tag_name, category, conf))
            if category == 4:
                tags["characters"].append((tag_name, conf))
            elif category == 3:
                tags["series"].append((tag_name, conf))
            elif category in (0, 11):
                tags["general"].append((tag_name, conf))
                if category == 11:
                    tags["custom"].append((tag_name, conf))
            elif category in (5, 9):
                tags["rating"] = tag_name
    except Exception:
        pass
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass
    return tags


def is_file_favorite(db_file, path) -> bool:
    """Checks if a file is marked as favorite (category=10, tag_name='favorite')."""
    if not path:
        return False
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=5.0)
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM file_tags WHERE path = ? AND tag_name = 'favorite' AND category = 10 LIMIT 1", (path,))
        return cursor.fetchone() is not None
    except Exception:
        return False
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass


def toggle_file_favorite(db_file, path, fav_state=None) -> bool:
    """
    Toggles or sets favorite status for a file path.
    Returns the new favorite state (True = Favorited, False = Unfavorited).
    """
    if not path:
        return False
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=10.0)
        cursor = conn.cursor()
        if fav_state is None:
            cursor.execute("SELECT 1 FROM file_tags WHERE path = ? AND tag_name = 'favorite' AND category = 10 LIMIT 1", (path,))
            currently_fav = cursor.fetchone() is not None
            new_state = not currently_fav
        else:
            new_state = bool(fav_state)

        if new_state:
            cursor.execute(
                "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, 'favorite', 10, 1.0)",
                (path,)
            )
        else:
            cursor.execute(
                "DELETE FROM file_tags WHERE path = ? AND tag_name = 'favorite' AND category = 10",
                (path,)
            )
        conn.commit()
        invalidate_tag_stats_cache(db_file)
        return new_state
    except Exception as e:
        logging.error(f"Error toggling favorite for {path}: {e}")
        return False
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass


def set_files_favorite(db_file, paths, fav_state: bool = True) -> int:
    """
    Batch-sets favorite state (category=10, tag_name='favorite') for multiple files
    in a single SQLite transaction. Returns the number of unique valid paths updated.
    """
    unique_paths = list(dict.fromkeys(p for p in (paths or []) if p))
    if not unique_paths:
        return 0
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=15.0)
        cursor = conn.cursor()
        if fav_state:
            cursor.executemany(
                "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, 'favorite', 10, 1.0)",
                [(p,) for p in unique_paths],
            )
        else:
            cursor.executemany(
                "DELETE FROM file_tags WHERE path = ? AND tag_name = 'favorite' AND category = 10",
                [(p,) for p in unique_paths],
            )
        conn.commit()
        invalidate_tag_stats_cache(db_file)
        return len(unique_paths)
    except Exception as e:
        logging.error(f"Error batch-updating favorites ({len(unique_paths)} files): {e}")
        return 0
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass


def add_custom_file_tag(db_file, path, tag_name: str, category: int = 11) -> bool:
    """
    Adds a user-defined tag to a file (default category=11 for custom manual tag, confidence=1.0).
    """
    if not path or not tag_name:
        return False
    clean_tag = tag_name.strip().lower().replace(' ', '_')
    if not clean_tag or clean_tag == '__none__':
        return False
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=10.0)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO file_tags (path, tag_name, category, confidence) VALUES (?, ?, ?, 1.0)",
            (path, clean_tag, category)
        )
        conn.commit()
        invalidate_tag_stats_cache(db_file)
        return True
    except Exception as e:
        logging.error(f"Error adding custom tag '{clean_tag}' to {path}: {e}")
        return False
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass


def remove_file_tag(db_file, path, tag_name: str) -> bool:
    """Removes a specific tag from a file."""
    if not path or not tag_name:
        return False
    clean_tag = tag_name.strip().lower().replace(' ', '_')
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=10.0)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM file_tags WHERE path = ? AND tag_name = ?", (path, clean_tag))
        conn.commit()
        invalidate_tag_stats_cache(db_file)
        return True
    except Exception as e:
        logging.error(f"Error removing tag '{clean_tag}' from {path}: {e}")
        return False
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass


def cleanup_orphaned_records(db_file=DB_FILE) -> dict:
    """
    Purges orphaned entries from file_tags and file_thumbnails whose file paths
    are no longer present in file_index (when file_index is populated).
    """
    removed = {"tags": 0, "thumbnails": 0, "orphaned_tags": 0, "orphaned_thumbnails": 0}
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=30.0)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM file_index")
        index_count = cursor.fetchone()[0] or 0
        if index_count > 0:
            cursor.execute("DELETE FROM file_thumbnails WHERE path NOT IN (SELECT path FROM file_index)")
            t_cnt = max(0, cursor.rowcount)
            removed["thumbnails"] = t_cnt
            removed["orphaned_thumbnails"] = t_cnt
            cursor.execute("DELETE FROM file_tags WHERE path NOT IN (SELECT path FROM file_index)")
            g_cnt = max(0, cursor.rowcount)
            removed["tags"] = g_cnt
            removed["orphaned_tags"] = g_cnt
            conn.commit()
        invalidate_tag_stats_cache(db_file)
    except Exception as e:
        logging.error(f"Error cleaning orphaned records: {e}")
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass
    return removed


def backup_database(db_file=DB_FILE, backup_dir=BACKUPS_DIR) -> str:
    """
    Creates a transactionally consistent SQLite snapshot of `db_file` inside `backup_dir`
    using SQLite's online Backup API (safe even in WAL mode).
    Returns the absolute path of the created backup file.
    """
    import datetime
    if not db_file or not os.path.exists(db_file):
        raise FileNotFoundError(f"Database file not found: {db_file}")

    os.makedirs(backup_dir, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(db_file))
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.abspath(os.path.join(backup_dir, f"{stem}_backup_{ts}{ext or '.db'}"))

    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(db_file, timeout=60.0)
        dst_conn = sqlite3.connect(backup_path)
        src_conn.backup(dst_conn, pages=4096)
        dst_conn.commit()
    except Exception:
        if os.path.exists(backup_path):
            try: os.remove(backup_path)
            except Exception: pass
        raise
    finally:
        if dst_conn is not None:
            try: dst_conn.close()
            except Exception: pass
        if src_conn is not None:
            try: src_conn.close()
            except Exception: pass

    return backup_path


def build_path_prefix_ranges(root_path: str):
    """
    Returns sorted (start, end) range tuples matching `path >= start AND path < end`
    across Windows drive roots ('D:\\'), trailing slashes, drive-letter case, and '/' vs '\\' variants.
    Uses '\\U0010ffff' as upper bound so emoji/supplementary Unicode filenames are never excluded.
    """
    if not root_path:
        return []
    raw = str(root_path).strip()
    if not raw:
        return []
    clean = raw.rstrip("/\\")
    if len(clean) == 2 and clean[1] == ":":
        bases = {clean + "\\", clean + "/"}
    elif not clean:
        bases = {raw}
    else:
        fwd = clean.replace("\\", "/")
        bwd = clean.replace("/", "\\")
        bases = {
            clean + os.sep,
            clean + "/",
            bwd + "\\",
            bwd + "/",
            fwd + "/",
            fwd + "\\",
        }
    if os.name == "nt":
        expanded = set(bases)
        for b in bases:
            if len(b) >= 2 and b[1] == ":" and b[0].isalpha():
                expanded.add(b[0].upper() + b[1:])
                expanded.add(b[0].lower() + b[1:])
        bases = expanded
    return [(b, b + "\U0010ffff") for b in sorted(bases)]


def clear_all_ai_tags(db_file=DB_FILE, preserve_user_tags=True, root_path=None) -> int:
    """
    Clears AI / Booru tags from `file_tags`.
    When `preserve_user_tags=True` (default), Favorites (category=10) and Custom Tags (category=11)
    are strictly preserved. Optionally restricts deletion to `root_path`.
    Returns the number of deleted rows.
    """
    conn = None
    deleted = 0
    try:
        conn = sqlite3.connect(db_file, timeout=60.0)
        cursor = conn.cursor()
        clauses = []
        params = []
        if preserve_user_tags:
            clauses.append("category NOT IN (10, 11)")
        if root_path:
            ranges = build_path_prefix_ranges(root_path)
            if ranges:
                or_sql = " OR ".join(["(path >= ? AND path < ?)"] * len(ranges))
                clauses.append(f"({or_sql})")
                for lo, hi in ranges:
                    params.extend([lo, hi])

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cursor.execute(f"DELETE FROM file_tags{where_sql}", params)
        deleted = max(0, cursor.rowcount)
        conn.commit()
        invalidate_tag_stats_cache(db_file)
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass
    return deleted


_CACHE_LOCK = threading.RLock()
_CHAR_CACHE = {}
_SERIES_CACHE = {}
_SUGGESTIONS_CACHE = {}


def get_all_characters(db_file, min_count=1, max_age_seconds=60):
    """Returns list of unique character tags ordered by frequency with in-memory caching."""
    now = time.time()
    cache_key = (db_file, min_count)
    with _CACHE_LOCK:
        cached = _CHAR_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < max_age_seconds:
            return list(cached[1])

    chars = []
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=10.0)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT tag_name, COUNT(*) as cnt 
            FROM file_tags 
            WHERE category = 4 AND tag_name != '__none__' 
            GROUP BY tag_name 
            HAVING cnt >= ? 
            ORDER BY cnt DESC, tag_name ASC
        """, (min_count,))
        chars = [row[0] for row in cursor.fetchall()]
        with _CACHE_LOCK:
            _CHAR_CACHE[cache_key] = (now, chars)
    except Exception:
        pass
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass
    return chars


def get_all_series(db_file, min_count=1, max_age_seconds=60):
    """Returns list of unique series/copyright tags ordered by frequency with in-memory caching."""
    now = time.time()
    cache_key = (db_file, min_count)
    with _CACHE_LOCK:
        cached = _SERIES_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < max_age_seconds:
            return list(cached[1])

    series = []
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=10.0)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT tag_name, COUNT(*) as cnt 
            FROM file_tags 
            WHERE category = 3 AND tag_name != '__none__' 
            GROUP BY tag_name 
            HAVING cnt >= ? 
            ORDER BY cnt DESC, tag_name ASC
        """, (min_count,))
        series = [row[0] for row in cursor.fetchall()]
        with _CACHE_LOCK:
            _SERIES_CACHE[cache_key] = (now, series)
    except Exception:
        pass
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass
    return series


_TAG_STATS_CACHE = {}
_TAG_STATS_CACHE_TIME = {}


_DASHBOARD_ANALYTICS_CACHE = {}


def invalidate_tag_stats_cache(db_file=None):
    """Clears the cached tag statistics, characters, series, search suggestions, and dashboard analytics."""
    with _CACHE_LOCK:
        if db_file:
            _TAG_STATS_CACHE.pop(db_file, None)
            _TAG_STATS_CACHE_TIME.pop(db_file, None)
            _DASHBOARD_ANALYTICS_CACHE.pop(db_file, None)
            for cache_dict in (_CHAR_CACHE, _SERIES_CACHE, _SUGGESTIONS_CACHE):
                for k in [k for k in list(cache_dict.keys()) if k[0] == db_file]:
                    cache_dict.pop(k, None)
        else:
            _TAG_STATS_CACHE.clear()
            _TAG_STATS_CACHE_TIME.clear()
            _DASHBOARD_ANALYTICS_CACHE.clear()
            _CHAR_CACHE.clear()
            _SERIES_CACHE.clear()
            _SUGGESTIONS_CACHE.clear()


def get_tag_stats(db_file, force_refresh=False, max_age_seconds=60):
    """Returns statistics of AI tagged images with in-memory caching."""
    now = time.time()
    if not force_refresh:
        with _CACHE_LOCK:
            cached = _TAG_STATS_CACHE.get(db_file)
            cached_t = _TAG_STATS_CACHE_TIME.get(db_file, 0)
            if cached is not None and (now - cached_t) < max_age_seconds:
                return dict(cached)

    stats = {"total_tagged_files": 0, "unique_characters": 0, "unique_tags": 0}
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=10.0)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(DISTINCT path) FROM file_tags WHERE tag_name != '__none__' AND category != 10")
        stats["total_tagged_files"] = cursor.fetchone()[0] or 0
        cursor.execute("SELECT COUNT(DISTINCT tag_name) FROM file_tags WHERE category = 4 AND tag_name != '__none__'")
        stats["unique_characters"] = cursor.fetchone()[0] or 0
        cursor.execute("SELECT COUNT(DISTINCT tag_name) FROM file_tags WHERE tag_name != '__none__' AND category != 10")
        stats["unique_tags"] = cursor.fetchone()[0] or 0

        with _CACHE_LOCK:
            _TAG_STATS_CACHE[db_file] = stats
            _TAG_STATS_CACHE_TIME[db_file] = now
    except Exception:
        pass
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass
    return stats


def get_all_search_suggestions(db_file, min_count=1, limit=2000, max_age_seconds=60):
    """Returns formatted list of suggestions for search auto-complete with in-memory caching."""
    now = time.time()
    cache_key = (db_file, min_count, limit)
    with _CACHE_LOCK:
        cached = _SUGGESTIONS_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < max_age_seconds:
            return list(cached[1])

    suggestions = []
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=10.0)
        cursor = conn.cursor()
        syntax_suggestions = [
            "rating:sfw", "rating:nsfw", "rating:sensitive",
            "is:favorite", "is:fav",
            "type:mp4", "type:gif", "type:png", "type:video", "type:ugoira",
            "size:>5mb", "size:<2mb"
        ]
        suggestions.extend(syntax_suggestions)

        seen_suggestions = set(syntax_suggestions)
        # 1. Fast index-backed character & series lookup (< 300ms even on 7.7M rows)
        for c_name in get_all_characters(db_file, min_count=min_count):
            for s in (f"char:{c_name}", f"tag:{c_name}"):
                if s not in seen_suggestions:
                    suggestions.append(s)
                    seen_suggestions.add(s)

        for s_name in get_all_series(db_file, min_count=min_count):
            for s in (f"series:{s_name}", f"tag:{s_name}"):
                if s not in seen_suggestions:
                    suggestions.append(s)
                    seen_suggestions.add(s)

        # 2. Index-only scan on idx_tag_name for general tags (avoids 20s full-table GROUP BY on 7.7M rows)
        cursor.execute(
            "SELECT DISTINCT tag_name FROM file_tags WHERE tag_name != '__none__' AND tag_name != 'favorite' LIMIT ?",
            (limit,)
        )
        for (tag_name,) in cursor.fetchall():
            s = f"tag:{tag_name}"
            if s not in seen_suggestions:
                suggestions.append(s)
                seen_suggestions.add(s)

        # Add known artist names for artist: autocomplete
        try:
            cursor.execute("SELECT name FROM artists WHERE name IS NOT NULL AND name != '' AND name != '[Deleted User]' LIMIT 300")
            for (a_name,) in cursor.fetchall():
                clean_artist = a_name.strip().replace(' ', '_').lower()
                if clean_artist:
                    s = f"artist:{clean_artist}"
                    if s not in seen_suggestions:
                        suggestions.append(s)
                        seen_suggestions.add(s)
        except Exception:
            pass

        with _CACHE_LOCK:
            _SUGGESTIONS_CACHE[cache_key] = (now, suggestions)
    except Exception:
        pass
    finally:
        if conn is not None:
            try: conn.close()
            except Exception: pass
    return suggestions


def get_dashboard_analytics(db_file, force_refresh: bool = False, conn_callback=None):
    """
    Computes aggregated library statistics for the Visual Dashboard:
    total files, folders, storage size, media/extension breakdown, tagged files,
    4-level rating breakdown (General/Sensitive/Questionable/Explicit), favorites,
    OC/Original count, top 150 characters, top 100 series, top 100 artists,
    top 200 general tags, and custom tags.
    Caches result in memory per db_file until invalidated or force_refresh=True.
    """
    if not force_refresh:
        with _CACHE_LOCK:
            cached = _DASHBOARD_ANALYTICS_CACHE.get(db_file)
            if cached is not None:
                return dict(cached)
    data = {
        "total_files": 0,
        "total_folders": 0,
        "total_size_bytes": 0,
        "tagged_files": 0,
        "favorite_count": 0,
        "original_count": 0,
        "sfw_count": 0,
        "nsfw_count": 0,
        "sensitive_count": 0,
        "rating_breakdown": {"general": 0, "sensitive": 0, "questionable": 0, "explicit": 0},
        "ext_breakdown": [],
        "media_breakdown": {
            "images": (0, 0),
            "gifs": (0, 0),
            "videos": (0, 0),
            "ugoira": (0, 0),
        },
        "top_characters": [],
        "top_series": [],
        "top_artists": [],
        "top_tags": [],
        "custom_tags": [],
    }
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=15.0)
        if conn_callback is not None:
            try:
                conn_callback(conn)
            except Exception:
                pass
        cursor = conn.cursor()

        # 1. Single-pass file count, total storage bytes, and extension/media breakdown
        cursor.execute("""
            SELECT
                CASE
                    WHEN lower(filename) LIKE '%.jpg' OR lower(filename) LIKE '%.jpeg' THEN '.jpg'
                    WHEN lower(filename) LIKE '%.png' THEN '.png'
                    WHEN lower(filename) LIKE '%.webp' THEN '.webp'
                    WHEN lower(filename) LIKE '%.bmp' THEN '.bmp'
                    WHEN lower(filename) LIKE '%.gif' THEN '.gif'
                    WHEN lower(filename) LIKE '%.mp4' THEN '.mp4'
                    WHEN lower(filename) LIKE '%.webm' THEN '.webm'
                    WHEN lower(filename) LIKE '%.mov' OR lower(filename) LIKE '%.mkv' OR lower(filename) LIKE '%.avi' THEN '.video'
                    WHEN lower(filename) LIKE '%.zip' OR lower(filename) LIKE '%.ugoira' THEN '.zip'
                    ELSE 'other'
                END AS ext,
                COUNT(*) AS cnt,
                COALESCE(SUM(size), 0) AS total_bytes
            FROM file_index
            GROUP BY ext
            ORDER BY total_bytes DESC
        """)
        ext_rows = cursor.fetchall()
        data["ext_breakdown"] = ext_rows
        tot_files = 0
        tot_bytes = 0
        img_c, img_b = 0, 0
        gif_c, gif_b = 0, 0
        vid_c, vid_b = 0, 0
        ugo_c, ugo_b = 0, 0
        for ext, cnt, bsz in ext_rows:
            tot_files += cnt
            tot_bytes += bsz
            if ext in ('.jpg', '.png', '.webp', '.bmp'):
                img_c += cnt; img_b += bsz
            elif ext == '.gif':
                gif_c += cnt; gif_b += bsz
            elif ext in ('.mp4', '.webm', '.video'):
                vid_c += cnt; vid_b += bsz
            elif ext == '.zip':
                ugo_c += cnt; ugo_b += bsz
        data["total_files"] = tot_files
        data["total_size_bytes"] = tot_bytes
        data["media_breakdown"] = {
            "images": (img_c, img_b),
            "gifs": (gif_c, gif_b),
            "videos": (vid_c, vid_b),
            "ugoira": (ugo_c, ugo_b),
        }

        cursor.execute("SELECT COUNT(*) FROM thumbnails")
        data["total_folders"] = cursor.fetchone()[0] or 0

        cursor.execute("SELECT COUNT(DISTINCT path) FROM file_tags WHERE category != 10")
        raw_tagged = cursor.fetchone()[0] or 0
        if data["total_files"] > 0 and raw_tagged > data["total_files"]:
            cursor.execute("""
                SELECT COUNT(DISTINCT ft.path)
                FROM file_tags ft
                INNER JOIN file_index fi ON ft.path = fi.path
                WHERE ft.category != 10
            """)
            data["tagged_files"] = cursor.fetchone()[0] or 0
        else:
            data["tagged_files"] = raw_tagged

        cursor.execute("SELECT COUNT(DISTINCT path) FROM file_tags WHERE category = 10 AND tag_name = 'favorite'")
        data["favorite_count"] = cursor.fetchone()[0] or 0

        cursor.execute("SELECT COUNT(DISTINCT path) FROM file_tags WHERE category = 3 AND tag_name = 'original'")
        data["original_count"] = cursor.fetchone()[0] or 0

        # 4-Level Rating Breakdown (indexed by category IN (5, 9))
        cursor.execute("""
            SELECT tag_name, COUNT(DISTINCT path)
            FROM file_tags
            WHERE category IN (5, 9) AND tag_name IN ('general', 'sensitive', 'questionable', 'explicit')
            GROUP BY tag_name
        """)
        for rname, rcnt in cursor.fetchall():
            if rname in data["rating_breakdown"]:
                data["rating_breakdown"][rname] = rcnt or 0

        # SFW / NSFW Counts (exact parity with query_parser safety definitions)
        from pixkura.data.query_parser import NSFW_EXPLICIT_TAGS, SENSITIVE_ECCHI_TAGS
        nsfw_placeholders = ','.join(['?'] * len(NSFW_EXPLICIT_TAGS))
        cursor.execute(f"""
            SELECT COUNT(DISTINCT path) FROM file_tags 
            WHERE (category IN (5, 9) AND tag_name IN ('questionable', 'explicit'))
               OR (tag_name IN ({nsfw_placeholders}))
        """, NSFW_EXPLICIT_TAGS)
        nsfw = min(cursor.fetchone()[0] or 0, data["tagged_files"])
        data["nsfw_count"] = nsfw
        data["sfw_count"] = max(0, data["tagged_files"] - nsfw)

        sens_placeholders = ','.join(['?'] * len(SENSITIVE_ECCHI_TAGS))
        cursor.execute(f"""
            SELECT COUNT(DISTINCT path) FROM file_tags 
            WHERE (category IN (5, 9) AND tag_name = 'sensitive')
               OR (tag_name IN ({sens_placeholders}))
        """, SENSITIVE_ECCHI_TAGS)
        data["sensitive_count"] = cursor.fetchone()[0] or 0

        # Top 150 Characters (Category 4)
        cursor.execute("""
            SELECT tag_name, COUNT(*) as cnt 
            FROM file_tags 
            WHERE category = 4 AND tag_name != '__none__' 
            GROUP BY tag_name 
            ORDER BY cnt DESC, tag_name ASC 
            LIMIT 150
        """)
        data["top_characters"] = cursor.fetchall()

        # Top 100 Series (Category 3)
        cursor.execute("""
            SELECT tag_name, COUNT(*) as cnt 
            FROM file_tags 
            WHERE category = 3 AND tag_name != '__none__' 
            GROUP BY tag_name 
            ORDER BY cnt DESC, tag_name ASC 
            LIMIT 100
        """)
        data["top_series"] = cursor.fetchall()

        # Top 100 Artists (from thumbnails + artists)
        cursor.execute("""
            SELECT t.artist_id, COALESCE(NULLIF(a.name, ''), t.artist_id) AS artist_name, COALESCE(t.file_count, 0) AS cnt
            FROM thumbnails t
            LEFT JOIN artists a ON t.artist_id = a.artist_id
            WHERE COALESCE(t.file_count, 0) > 0
            ORDER BY cnt DESC, artist_name ASC
            LIMIT 100
        """)
        data["top_artists"] = cursor.fetchall()

        # Top 200 General Tags (Category 0 & 11)
        cursor.execute("""
            SELECT tag_name, COUNT(*) as cnt 
            FROM file_tags 
            WHERE category IN (0, 11) AND tag_name != '__none__' 
            GROUP BY tag_name 
            ORDER BY cnt DESC, tag_name ASC 
            LIMIT 200
        """)
        data["top_tags"] = cursor.fetchall()

        # Top 60 Custom User Tags (Category 11)
        cursor.execute("""
            SELECT tag_name, COUNT(*) as cnt 
            FROM file_tags 
            WHERE category = 11 AND tag_name != '__none__' 
            GROUP BY tag_name 
            ORDER BY cnt DESC, tag_name ASC 
            LIMIT 60
        """)
        data["custom_tags"] = cursor.fetchall()
        with _CACHE_LOCK:
            _DASHBOARD_ANALYTICS_CACHE[db_file] = dict(data)
    except Exception as e:
        if "interrupted" not in str(e).lower():
            logging.error(f"Error computing dashboard analytics: {e}")
    finally:
        if conn_callback is not None:
            try:
                conn_callback(None)
            except Exception:
                pass
        if conn is not None:
            try: conn.close()
            except Exception: pass
    return data


def relocate_library_paths(db_file, old_prefix, new_prefix):
    """
    Rewrites stored library path prefixes across file_index, file_tags, and file_thumbnails
    in a single atomic SQLite transaction (single pass per table) so users can move their
    Pixiv library to a new folder/drive, subpath, or PC without losing AI tags, favorites,
    or thumbnails. Preserves '/' vs '\\' style and handles mixed slashes and drive roots safely.
    """
    old_clean = (old_prefix or "").strip().rstrip("/\\")
    new_clean = (new_prefix or "").strip().rstrip("/\\")
    if not old_clean or not new_clean:
        raise ValueError("Both old and new library paths are required.")

    old_fwd = old_clean.replace("\\", "/")
    new_fwd = new_clean.replace("\\", "/")
    new_bwd = new_fwd.replace("/", "\\")

    if old_fwd.lower() == new_fwd.lower() and os.name == "nt":
        raise ValueError("Old and new paths are identical.")
    if old_fwd == new_fwd:
        raise ValueError("Old and new paths are identical.")

    is_old_drive_root = (len(old_fwd) == 2 and old_fwd[1] == ":")
    is_new_drive_root = (len(new_fwd) == 2 and new_fwd[1] == ":")
    new_exact_fwd = (new_fwd + "/") if is_new_drive_root else new_fwd
    new_exact_bwd = (new_bwd + "\\") if is_new_drive_root else new_bwd

    n = len(old_fwd)
    match_v = old_fwd.lower() if os.name == "nt" else old_fwd

    counts = {"file_index": 0, "file_tags": 0, "file_thumbnails": 0}
    conn = sqlite3.connect(db_file, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        if os.name == "nt":
            conn.create_function("py_lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        if os.name == "nt":
            def _cond(col):
                return f"(py_lower(replace(substr({col}, 1, ?), '\\', '/')) = ? AND (length({col}) = ? OR substr({col}, ?, 1) IN ('/', '\\')))"
        else:
            def _cond(col):
                return f"(replace(substr({col}, 1, ?), '\\', '/') = ? AND (length({col}) = ? OR substr({col}, ?, 1) IN ('/', '\\')))"

        def _rewrite(col):
            # Single-pass replacement: never re-matches new_prefix when moving into a subpath (e.g. D:/Art -> D:/Art/Pixiv).
            # Inspects n+1 characters for '\' so Windows drive-root moves (D:\ -> E:\Pixiv) preserve backslashes cleanly.
            return (
                f"(CASE WHEN length({col}) = ? OR (? AND length({col}) = ? AND substr({col}, ?, 1) IN ('/', '\\')) THEN "
                f"(CASE WHEN instr(substr({col}, 1, ?), '\\') > 0 THEN ? ELSE ? END) "
                f"ELSE (CASE WHEN instr(substr({col}, 1, ?), '\\') > 0 THEN ? ELSE ? END) || substr({col}, ?) END)"
            )

        def _rewrite_params():
            sep_check_len = (n + 1) if is_old_drive_root else n
            return (
                n, 1 if is_old_drive_root else 0, n + 1, n + 1,
                sep_check_len, new_exact_bwd, new_exact_fwd,
                sep_check_len, new_bwd, new_fwd, n + 1,
            )

        path_cond = _cond("path")
        pf_cond = _cond("parent_folder")
        path_rewrite = _rewrite("path")
        pf_rewrite = _rewrite("parent_folder")
        cond_params = (n, match_v, n, n + 1)

        # 1. file_index (path + parent_folder)
        cursor.execute(
            f"""
            UPDATE OR REPLACE file_index
            SET path = CASE WHEN {path_cond} THEN {path_rewrite} ELSE path END,
                parent_folder = CASE WHEN {pf_cond} THEN {pf_rewrite} ELSE parent_folder END
            WHERE {path_cond} OR {pf_cond}
            """,
            cond_params + _rewrite_params() + cond_params + _rewrite_params() + cond_params + cond_params,
        )
        counts["file_index"] = max(0, cursor.rowcount)

        # 2. file_tags (path)
        cursor.execute(
            f"""
            UPDATE OR REPLACE file_tags
            SET path = {path_rewrite}
            WHERE {path_cond}
            """,
            _rewrite_params() + cond_params,
        )
        counts["file_tags"] = max(0, cursor.rowcount)

        # 3. file_thumbnails (path)
        cursor.execute(
            f"""
            UPDATE OR REPLACE file_thumbnails
            SET path = {path_rewrite}
            WHERE {path_cond}
            """,
            _rewrite_params() + cond_params,
        )
        counts["file_thumbnails"] = max(0, cursor.rowcount)

        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass

    invalidate_tag_stats_cache()
    counts["total"] = counts["file_index"] + counts["file_tags"] + counts["file_thumbnails"]
    return counts
