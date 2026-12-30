"""Offline 63k+ Danbooru vocabulary loader and 0ms tag/character classifiers."""
import ast
import csv
import json
import logging
import os
import re
import threading

from pixkura.core.config import AI_MODELS_DIR
from pixkura.services.pixiv_meta import (
    COMMON_AMBIGUOUS_SINGLE_NAMES,
    LATIN_STOPWORDS,
    SERIES_PHRASE_BLOCKLIST,
    SERIES_PHRASE_STOPWORDS,
    clean_pixiv_tag_text,
    collapse_same_character_tags,
)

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
    cleaned_raw, _ = clean_pixiv_tag_text(raw_tag)
    cleaned_en, _ = clean_pixiv_tag_text(en_trans)
    for src in (cleaned_en, cleaned_raw if (cleaned_raw and cleaned_raw.isascii()) else ""):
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
    for src in (cleaned_en, cleaned_raw if (cleaned_raw and cleaned_raw.isascii()) else ""):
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
