import os
import re
import shlex
import sqlite3
import logging


class SearchQuery:
    def __init__(self, rating=None, **kwargs):
        self.raw_text = ""
        self.keywords = []          # General words (filename or tag search)
        self.include_tags = []       # General tags to require (AND)
        self.exclude_tags = []       # Tags to exclude (NOT)
        self.include_chars = []      # Characters to require
        self.exclude_chars = []      # Characters to exclude
        self.include_series = []     # Series/Copyright to require
        self.include_artists = []    # Artist name / ID to require
        self.exclude_artists = []    # Artist name / ID to exclude
        self.only_favorites = False  # is:favorite / is:fav
        self.exclude_favorites = False  # -is:favorite / -is:fav
        self.rating = rating.upper() if isinstance(rating, str) else rating  # 'ALL', 'SFW', 'NSFW', 'SENSITIVE', 'QUESTIONABLE', 'EXPLICIT'
        self.min_size = None         # Bytes
        self.max_size = None         # Bytes
        self.file_types = set()      # e.g. {'jpg', 'png'}, {'gif'}, {'video'}, {'zip'}
        self.or_tag_groups = []      # List of lists of alternative tags: [[t1, t2], [t3, t4]]
        for k, v in kwargs.items():
            if hasattr(self, k):
                setattr(self, k, v)

    def has_tag_or_rating_filter(self, active_rating=None, active_char=None):
        return (
            bool(self.include_tags) or
            bool(self.exclude_tags) or
            bool(self.include_chars) or
            bool(self.exclude_chars) or
            bool(self.include_series) or
            bool(self.include_artists) or
            bool(self.exclude_artists) or
            bool(self.only_favorites) or
            bool(self.exclude_favorites) or
            bool(self.or_tag_groups) or
            (self.rating is not None and self.rating != 'ALL') or
            (active_rating is not None and active_rating != 'ALL') or
            bool(active_char)
        )


# Explicit NSFW tags for Danbooru classification
NSFW_EXPLICIT_TAGS = (
    'nude', 'nipples', 'pussy', 'penis', 'sex', 'fellatio', 'masturbation',
    'areola', 'cum', 'breasts_out', 'topless', 'bottomless', 'spread_legs',
    'explicit', 'nsfw', 'uncensored', 'dildo', 'penetration', 'paizuri',
    'anus', 'anal', 'fingering', 'lactation', 'cameltoe', 'erection'
)

NSFW_ALL_FILTER_TAGS = NSFW_EXPLICIT_TAGS + ('questionable',)

SENSITIVE_ECCHI_TAGS = (
    'sensitive', 'cleavage', 'bikini', 'swimsuit', 'panties', 'underwear',
    'lingerie', 'bra', 'sideboob', 'underboob', 'thong', 'ass', 'crotch'
)


def parse_size_str(s):
    s = s.strip().lower()
    mult = 1
    if s.endswith('gb') or s.endswith('g'):
        mult = 1024 * 1024 * 1024
        s = s.rstrip('gb')
    elif s.endswith('mb') or s.endswith('m'):
        mult = 1024 * 1024
        s = s.rstrip('mb')
    elif s.endswith('kb') or s.endswith('k'):
        mult = 1024
        s = s.rstrip('kb')
    elif s.endswith('b'):
        s = s.rstrip('b')
    try:
        return int(float(s) * mult)
    except Exception:
        return None


def clean_tag_token(token):
    """Strips leading -, !, or tag: prefix and formats for DB matching."""
    t = token.lstrip('-!').strip()
    if t.lower().startswith(('tag:', 'char:', 'character:', 'series:', 'copyright:', 'artist:', 'author:')):
        t = t.split(':', 1)[1]
    return t.replace(' ', '_').lower()


def parse_search_query(text):
    """
    Parses user input into a structured SearchQuery object.
    Supports prefixes, quoted phrases, AND, OR, NOT, NOR operators.
    """
    query = SearchQuery()
    if not text:
        return query

    query.raw_text = text.strip()

    try:
        raw_tokens = shlex.split(text)
    except Exception:
        raw_tokens = text.split()

    i = 0
    while i < len(raw_tokens):
        token = raw_tokens[i].strip()
        if not token:
            i += 1
            continue

        # 1. Explicit AND / && conjunction operator (AND logic is default)
        if token.upper() in ('AND', '&&') and len(raw_tokens) > 1:
            i += 1
            continue

        # 2. NOR operator (neither A nor B == NOT A AND NOT B)
        if token.upper() == 'NOR' and i > 0 and i + 1 < len(raw_tokens):
            prev_token = raw_tokens[i - 1].strip()
            next_token = raw_tokens[i + 1].strip()
            clean_prev = clean_tag_token(prev_token)
            clean_next = clean_tag_token(next_token)
            for lst in (query.keywords, query.include_tags, query.include_chars, query.include_artists, query.include_series):
                if clean_prev in lst:
                    lst.remove(clean_prev)
            if prev_token.lower().startswith(('char:', 'character:')):
                if clean_prev not in query.exclude_chars:
                    query.exclude_chars.append(clean_prev)
            elif prev_token.lower().startswith(('artist:', 'author:')):
                if clean_prev not in query.exclude_artists:
                    query.exclude_artists.append(clean_prev)
            else:
                if clean_prev not in query.exclude_tags:
                    query.exclude_tags.append(clean_prev)

            if next_token.lower().startswith(('char:', 'character:')):
                if clean_next not in query.exclude_chars:
                    query.exclude_chars.append(clean_next)
            elif next_token.lower().startswith(('artist:', 'author:')):
                if clean_next not in query.exclude_artists:
                    query.exclude_artists.append(clean_next)
            else:
                if clean_next not in query.exclude_tags:
                    query.exclude_tags.append(clean_next)
            i += 2
            continue

        # 3. OR / || operator (A OR B, tag:A OR tag:B, artist:A OR artist:B, A || B)
        if token.upper() in ('OR', '||') and i > 0 and i + 1 < len(raw_tokens):
            prev_token = raw_tokens[i - 1].strip()
            next_token = raw_tokens[i + 1].strip()
            prev_neg = prev_token.startswith(('-', '!')) and len(prev_token) > 1
            next_neg = (next_token.upper() in ('NOT', '!')) or (next_token.startswith(('-', '!')) and len(next_token) > 1)
            if prev_neg or next_neg:
                # Never swallow NOT / negated tokens into a positive OR tag group
                i += 1
                continue
            clean_prev = clean_tag_token(prev_token)
            clean_next = clean_tag_token(next_token)
            for lst in (query.keywords, query.include_tags, query.include_chars, query.include_series, query.include_artists):
                if clean_prev in lst:
                    lst.remove(clean_prev)
            or_prev = f"artist:{clean_prev}" if prev_token.lower().startswith(('artist:', 'author:')) else clean_prev
            or_next = f"artist:{clean_next}" if next_token.lower().startswith(('artist:', 'author:')) else clean_next
            if query.or_tag_groups and or_prev in query.or_tag_groups[-1]:
                query.or_tag_groups[-1].append(or_next)
            else:
                query.or_tag_groups.append([or_prev, or_next])
            i += 2
            continue

        # 4. Standalone NOT / ! operator (e.g. tag:a NOT tag:b, solo NOT glasses)
        is_standalone_not = False
        if token.upper() in ('NOT', '!') and i + 1 < len(raw_tokens):
            is_standalone_not = True
            token = raw_tokens[i + 1].strip()
            i += 1

        is_negated = is_standalone_not or (token.startswith(('-', '!')) and len(token) > 1)
        clean_token = token.lstrip('-!') if is_negated else token
        lower_token = clean_token.lower()

        # 1. Character
        if lower_token.startswith(('char:', 'character:')):
            val = clean_token.split(':', 1)[1].strip().replace(' ', '_').lower()
            if val:
                if is_negated:
                    query.exclude_chars.append(val)
                else:
                    query.include_chars.append(val)

        # 2. Series / Copyright
        elif lower_token.startswith(('series:', 'copyright:')):
            val = clean_token.split(':', 1)[1].strip().replace(' ', '_').lower()
            if val:
                if is_negated:
                    if val not in query.exclude_tags:
                        query.exclude_tags.append(val)
                else:
                    query.include_series.append(val)

        # 3. Artist / Author
        elif lower_token.startswith(('artist:', 'author:')):
            val = clean_token.split(':', 1)[1].strip().replace(' ', '_').lower()
            if val:
                if is_negated:
                    query.exclude_artists.append(val)
                else:
                    query.include_artists.append(val)

        # 4. Tag
        elif lower_token.startswith('tag:'):
            val = clean_token.split(':', 1)[1].strip().replace(' ', '_').lower()
            if val:
                if is_negated:
                    query.exclude_tags.append(val)
                else:
                    query.include_tags.append(val)

        # 5. Rating / Safety / Favorites
        elif lower_token.startswith(('rating:', 'is:', 'r:')):
            val = clean_token.split(':', 1)[1].strip().lower()
            if val in ('fav', 'favorite', 'favorites', 'starred'):
                if is_negated:
                    query.exclude_favorites = True
                else:
                    query.only_favorites = True
            elif val in ('sfw', 'safe', 'general'):
                query.rating = 'NSFW' if is_negated else 'SFW'
            elif val in ('nsfw', 'r18', 'r-18', 'explicit'):
                query.rating = 'SFW' if is_negated else 'NSFW'
            elif val in ('sensitive', 'ecchi'):
                if is_negated:
                    query.rating = 'SFW'
                else:
                    query.rating = 'SENSITIVE'
            elif val in ('questionable',):
                if is_negated:
                    query.rating = 'SFW'
                else:
                    query.rating = 'QUESTIONABLE'
            elif val == 'all':
                query.rating = 'ALL'

        # 6. Size
        elif lower_token.startswith('size:'):
            val = clean_token.split(':', 1)[1].strip()
            if val.startswith(('>', '>=')):
                sz = parse_size_str(val.lstrip('>='))
                if sz is not None:
                    query.min_size = sz
            elif val.startswith(('<', '<=')):
                sz = parse_size_str(val.lstrip('<='))
                if sz is not None:
                    query.max_size = sz

        # 7. File Type
        elif lower_token.startswith(('type:', 'ext:')):
            val = clean_token.split(':', 1)[1].strip().lower().lstrip('.')
            if val in ('photo', 'image', 'img'):
                query.file_types.update({'jpg', 'jpeg', 'png', 'webp', 'bmp'})
            elif val in ('gif',):
                query.file_types.add('gif')
            elif val in ('video', 'vid', 'mp4', 'webm', 'mov'):
                query.file_types.update({'mp4', 'webm', 'mov', 'avi', 'mkv'})
            elif val in ('zip', 'ugoira', 'anim', 'animate'):
                query.file_types.update({'zip', 'ugoira', 'gif', 'mp4', 'webm'})
            else:
                query.file_types.add(val)

        # 8. Negated general tag: -tag or !tag
        elif is_negated:
            val = clean_token.replace(' ', '_').lower()
            query.exclude_tags.append(val)

        # 9. Plain keyword (matches filename or tag)
        else:
            val = clean_token.replace(' ', '_').lower()
            query.keywords.append(val)

        i += 1

    return query


def _escape_like(s: str) -> str:
    """Escapes SQLite LIKE wildcards ('\\', '%', '_') so Danbooru underscores match literally."""
    return str(s).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _query_tag_paths_smart(cursor, tag_str: str) -> set:
    """
    Executes a fast B-Tree index seek (WHERE tag_name = ?) first.
    Falls back to substring LIKE (with escaped '_', '%') only when wildcard '*' is used or exact match yields 0 results.
    Prevents short tags like 'bra' or 'ass' from matching 'umbrella' or 'glasses' while keeping index speed.
    """
    if '*' in tag_str:
        like_pat = _escape_like(tag_str).replace('*', '%')
        cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name LIKE ? ESCAPE '\\'", (like_pat,))
        return {r[0] for r in cursor.fetchall()}

    cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name = ?", (tag_str,))
    exact_rows = {r[0] for r in cursor.fetchall()}
    if exact_rows:
        return exact_rows

    cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name LIKE ? ESCAPE '\\'", (f"%{_escape_like(tag_str)}%",))
    return {r[0] for r in cursor.fetchall()}


def _resolve_artist_paths(cursor, artist_term: str) -> set:
    """
    Resolves all file paths belonging to an artist by matching:
    1. Artist name or artist_id in `artists` table -> matching `parent_folder` or `path` in `file_index`
    2. Direct folder name / path match in `file_index` (normalizing '/' and '\\' for hybrid paths)
    """
    clean_term = artist_term.replace('_', ' ').strip().lower()
    raw_term = artist_term.strip().lower()
    matched_aids = {raw_term}

    try:
        esc_clean = _escape_like(clean_term)
        esc_raw = _escape_like(raw_term)
        cursor.execute(
            "SELECT artist_id FROM artists WHERE LOWER(name) LIKE ? ESCAPE '\\' OR LOWER(name) LIKE ? ESCAPE '\\' OR LOWER(artist_id) = ?",
            (f"%{esc_clean}%", f"%{esc_raw}%", raw_term)
        )
        for (aid,) in cursor.fetchall():
            if aid:
                matched_aids.add(str(aid).strip())
    except Exception:
        pass

    paths = set()
    try:
        for aid in matched_aids:
            aid_low = aid.lower()
            esc_aid = _escape_like(aid_low)
            cursor.execute(
                "SELECT path FROM file_index WHERE replace(LOWER(parent_folder), '\\', '/') LIKE ? ESCAPE '\\' OR replace(LOWER(path), '\\', '/') LIKE ? ESCAPE '\\' OR LOWER(parent_folder) = ?",
                (f"%/{esc_aid}", f"%/{esc_aid}/%", aid_low)
            )
            paths.update(r[0] for r in cursor.fetchall())
    except Exception:
        pass

    return paths


def resolve_matching_paths(conn, query, active_rating='ALL', active_char=None):
    """
    Executes an optimized multi-tag, artist, favorite, and rating query against the SQLite database.
    Returns:
        set[str] of matching file paths, OR None if no tag/rating/artist restrictions apply.
    """
    effective_rating = query.rating or active_rating or 'ALL'
    all_include_chars = list(query.include_chars)
    if active_char and active_char not in all_include_chars:
        all_include_chars.append(active_char)

    has_tag_filters = (
        bool(query.include_tags) or
        bool(query.exclude_tags) or
        bool(all_include_chars) or
        bool(query.exclude_chars) or
        bool(query.include_series) or
        bool(query.include_artists) or
        bool(query.exclude_artists) or
        bool(query.only_favorites) or
        bool(query.exclude_favorites) or
        bool(query.or_tag_groups) or
        (effective_rating and effective_rating != 'ALL')
    )

    if not has_tag_filters:
        return None

    def _is_db_closed_or_interrupted(err):
        msg = str(err).lower()
        return "closed database" in msg or "interrupted" in msg

    try:
        cursor = conn.cursor()
    except Exception as e:
        if not _is_db_closed_or_interrupted(e):
            logging.error(f"Error creating cursor in resolve_matching_paths: {e}")
        return set()
    matched_paths = None

    # 0. Require Favorites (is:favorite / is:fav)
    if query.only_favorites:
        try:
            cursor.execute("SELECT DISTINCT path FROM file_tags WHERE category = 10 AND tag_name = 'favorite'")
            fav_paths = {r[0] for r in cursor.fetchall()}
            matched_paths = fav_paths if matched_paths is None else (matched_paths & fav_paths)
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error querying favorites: {e}")

    # 1. Require Artists (AND)
    for art in query.include_artists:
        try:
            art_paths = _resolve_artist_paths(cursor, art)
            matched_paths = art_paths if matched_paths is None else (matched_paths & art_paths)
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error querying artist '{art}': {e}")

    # 2. Require Characters (AND) - Exact index seek first, escaped LIKE fallback if 0 matches
    for ch in all_include_chars:
        try:
            cursor.execute(
                "SELECT DISTINCT path FROM file_tags WHERE (category = 4 OR category = 0 OR category = 11) AND tag_name = ?",
                (ch,)
            )
            paths = {r[0] for r in cursor.fetchall()}
            if not paths:
                cursor.execute(
                    "SELECT DISTINCT path FROM file_tags WHERE (category = 4 OR category = 0 OR category = 11) AND tag_name LIKE ? ESCAPE '\\'",
                    (f"%{_escape_like(ch)}%",)
                )
                paths = {r[0] for r in cursor.fetchall()}
            matched_paths = paths if matched_paths is None else (matched_paths & paths)
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error querying character '{ch}': {e}")

    # 3. Require Series (AND) - Exact index seek first, escaped LIKE fallback if 0 matches
    for sr in query.include_series:
        try:
            cursor.execute(
                "SELECT DISTINCT path FROM file_tags WHERE category = 3 AND tag_name = ?",
                (sr,)
            )
            paths = {r[0] for r in cursor.fetchall()}
            if not paths:
                cursor.execute(
                    "SELECT DISTINCT path FROM file_tags WHERE category = 3 AND tag_name LIKE ? ESCAPE '\\'",
                    (f"%{_escape_like(sr)}%",)
                )
                paths = {r[0] for r in cursor.fetchall()}
            matched_paths = paths if matched_paths is None else (matched_paths & paths)
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error querying series '{sr}': {e}")

    # 4. Require General Tags (AND) - Uses fast index seek first
    for tg in query.include_tags:
        try:
            paths = _query_tag_paths_smart(cursor, tg)
            matched_paths = paths if matched_paths is None else (matched_paths & paths)
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error querying tag '{tg}': {e}")

    # 5. OR Tag / Artist Groups
    for or_group in query.or_tag_groups:
        try:
            group_paths = set()
            for t in or_group:
                if isinstance(t, str) and t.startswith("artist:"):
                    group_paths.update(_resolve_artist_paths(cursor, t[7:]))
                else:
                    group_paths.update(_query_tag_paths_smart(cursor, t))
            matched_paths = group_paths if matched_paths is None else (matched_paths & group_paths)
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error querying OR group {or_group}: {e}")

    # 6. Rating / Safety Filter
    if effective_rating and effective_rating != 'ALL':
        try:
            if effective_rating == 'SFW':
                # SFW: Must NOT have any explicit NSFW tags or questionable/explicit rating
                nsfw_placeholders = ','.join(['?'] * len(NSFW_ALL_FILTER_TAGS))
                cursor.execute(f"""
                    SELECT DISTINCT path FROM file_tags 
                    WHERE tag_name IN ({nsfw_placeholders})
                """, NSFW_ALL_FILTER_TAGS)
                nsfw_set = {r[0] for r in cursor.fetchall()}

                if matched_paths is not None:
                    matched_paths = matched_paths - nsfw_set
                else:
                    # Get all scanned paths minus NSFW using fast index semi-join
                    cursor.execute("SELECT path FROM file_index f WHERE EXISTS (SELECT 1 FROM file_tags t WHERE t.path = f.path AND t.category != 10)")
                    all_scanned = {r[0] for r in cursor.fetchall()}
                    if not all_scanned:
                        cursor.execute("SELECT DISTINCT path FROM file_tags WHERE category != 10")
                        all_scanned = {r[0] for r in cursor.fetchall()}
                    matched_paths = all_scanned - nsfw_set

            elif effective_rating == 'NSFW':
                # NSFW: Has explicit/questionable rating or any explicit NSFW tags
                nsfw_placeholders = ','.join(['?'] * len(NSFW_ALL_FILTER_TAGS))
                cursor.execute(f"""
                    SELECT DISTINCT path FROM file_tags 
                    WHERE tag_name IN ({nsfw_placeholders})
                """, NSFW_ALL_FILTER_TAGS)
                nsfw_paths = {r[0] for r in cursor.fetchall()}
                matched_paths = nsfw_paths if matched_paths is None else (matched_paths & nsfw_paths)

            elif effective_rating == 'SENSITIVE':
                # SENSITIVE: Sensitive/Ecchi tags
                sens_placeholders = ','.join(['?'] * len(SENSITIVE_ECCHI_TAGS))
                cursor.execute(f"""
                    SELECT DISTINCT path FROM file_tags 
                    WHERE tag_name IN ({sens_placeholders})
                """, SENSITIVE_ECCHI_TAGS)
                sens_paths = {r[0] for r in cursor.fetchall()}
                matched_paths = sens_paths if matched_paths is None else (matched_paths & sens_paths)

            elif effective_rating in ('QUESTIONABLE', 'EXPLICIT'):
                target_tag = effective_rating.lower()
                cursor.execute("SELECT DISTINCT path FROM file_tags WHERE category IN (5, 9) AND tag_name = ?", (target_tag,))
                r_paths = {r[0] for r in cursor.fetchall()}
                matched_paths = r_paths if matched_paths is None else (matched_paths & r_paths)

        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error applying rating filter '{effective_rating}': {e}")

    # 7. Exclude Tags & Characters (NOT / Negation / NOR) with wildcard '*' and category isolation
    excl_tags = list(dict.fromkeys(query.exclude_tags))
    excl_chars = list(dict.fromkeys(query.exclude_chars))
    if excl_tags or excl_chars:
        try:
            excluded_paths = set()
            exact_tags = [t for t in excl_tags if '*' not in t]
            wild_tags = [t for t in excl_tags if '*' in t]
            if exact_tags:
                placeholders = ','.join(['?'] * len(exact_tags))
                cursor.execute(
                    f"SELECT DISTINCT path FROM file_tags WHERE category != 10 AND tag_name IN ({placeholders})",
                    exact_tags
                )
                excluded_paths.update(r[0] for r in cursor.fetchall())
            for wt in wild_tags:
                like_pat = _escape_like(wt).replace('*', '%')
                cursor.execute(
                    "SELECT DISTINCT path FROM file_tags WHERE category != 10 AND tag_name LIKE ? ESCAPE '\\'",
                    (like_pat,)
                )
                excluded_paths.update(r[0] for r in cursor.fetchall())

            exact_chars = [c for c in excl_chars if '*' not in c]
            wild_chars = [c for c in excl_chars if '*' in c]
            if exact_chars:
                placeholders = ','.join(['?'] * len(exact_chars))
                cursor.execute(
                    f"SELECT DISTINCT path FROM file_tags WHERE category = 4 AND tag_name IN ({placeholders})",
                    exact_chars
                )
                excluded_paths.update(r[0] for r in cursor.fetchall())
            for wc in wild_chars:
                like_pat = _escape_like(wc).replace('*', '%')
                cursor.execute(
                    "SELECT DISTINCT path FROM file_tags WHERE category = 4 AND tag_name LIKE ? ESCAPE '\\'",
                    (like_pat,)
                )
                excluded_paths.update(r[0] for r in cursor.fetchall())

            if matched_paths is not None:
                matched_paths = matched_paths - excluded_paths
            else:
                cursor.execute("SELECT path FROM file_index f WHERE EXISTS (SELECT 1 FROM file_tags t WHERE t.path = f.path AND t.category != 10)")
                all_scanned = {r[0] for r in cursor.fetchall()}
                if not all_scanned:
                    cursor.execute("SELECT DISTINCT path FROM file_tags WHERE category != 10")
                    all_scanned = {r[0] for r in cursor.fetchall()}
                matched_paths = all_scanned - excluded_paths
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error excluding tags: {e}")

    # 7b. Exclude Favorites (-is:fav / -is:favorite) without hiding untagged files
    if query.exclude_favorites:
        try:
            cursor.execute("SELECT DISTINCT path FROM file_tags WHERE category = 10 AND tag_name = 'favorite'")
            fav_set = {r[0] for r in cursor.fetchall()}
            if matched_paths is not None:
                matched_paths = matched_paths - fav_set
            else:
                cursor.execute("SELECT path FROM file_index")
                all_indexed = {r[0] for r in cursor.fetchall()}
                if not all_indexed:
                    cursor.execute("SELECT DISTINCT path FROM file_tags")
                    all_indexed = {r[0] for r in cursor.fetchall()}
                matched_paths = all_indexed - fav_set
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error excluding favorites: {e}")

    # 8. Exclude Artists
    if query.exclude_artists:
        try:
            excluded_art_paths = set()
            for art in query.exclude_artists:
                excluded_art_paths.update(_resolve_artist_paths(cursor, art))
            if matched_paths is not None:
                matched_paths = matched_paths - excluded_art_paths
            else:
                cursor.execute("SELECT path FROM file_index")
                all_indexed = {r[0] for r in cursor.fetchall()}
                matched_paths = all_indexed - excluded_art_paths
        except Exception as e:
            if _is_db_closed_or_interrupted(e):
                return set()
            logging.error(f"Error excluding artists: {e}")

    return matched_paths if matched_paths is not None else set()
