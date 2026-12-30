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

from config import AppConfig, CONFIG_FILE, load_app_config, decrypt_secret

logger = logging.getLogger("PixKura.DanbooruClient")

_PIXIV_FILENAME_RE = re.compile(r'^(\d{5,12})(?:_p(\d+)|(_ugoira[^\s-]*))?(?:\s*-\s*(.+))?$', re.IGNORECASE)
_SPLIT_DELIM_RE = re.compile(r'(?:\s+_\s+|[,/|;~～()\[\]{}【】「」『』〈〉《》+＋&×!！?？:：]+)')
_LATIN_PHRASE_RE = re.compile(r"[A-Za-z][A-Za-z'\-]*(?:\s+[A-Za-z][A-Za-z'\-]*)+")
_LATIN_SINGLE_RE = re.compile(r"\b[A-Za-z]{4,24}\b")
_CJK_RUN_RE = re.compile(r'[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF・·＝ー]+')
_CJK_SPACED_NAME_RE = re.compile(r'(?<![\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF])([\u4E00-\u9FFF]{1,3})[\s　]+([\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]{1,4})(?![\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF])')
_CJK_HONORIFIC_SUFFIX_RE = re.compile(r'(?:ちゃん|さん|くん|様|さま|殿|先生|先輩)+$')
_KANJI_PREFIX_KANA_RE = re.compile(
    r'^(?:[\u4E00-\u9FFF]{2,5}(?:[\u3040-\u309F]{1,5}|[\u30A0-\u30FFー]{1,5})|[\u4E00-\u9FFF](?:[\u3040-\u309F]{3,5}|[\u30A0-\u30FFー]{3,5}))$'
)
_PURE_KANJI_RE = re.compile(r'^[\u4E00-\u9FFF]{3,6}$')
_PURE_KANJI_4_6_RE = re.compile(r'^[\u4E00-\u9FFF]{4,6}$')
_PURE_KATAKANA_RE = re.compile(r'^[\u30A0-\u30FFー]{4,12}$')
_SHORT_CJK_CHAR_RE = re.compile(r'^(?:[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFFー]{2,6}|[\u4E00-\u9FFF])$')
_SINGLE_KANJI_BLOCKLIST = {
    "絵", "図", "画", "作", "完", "前", "後", "上", "下", "中", "新", "旧",
    "版", "集", "話", "巻", "編", "章", "枚", "人", "子", "女", "男", "本",
    "日", "月", "年", "時", "今", "初", "次", "仮", "無", "有", "大", "小",
}
_CJK_SENTENCE_SPLIT_RE = re.compile(r'(?:られる|ている|ていた|された|捨てた|した|して|から|より|まで|って|ので|のに|[のをがはにでとへもや、。！？])+')
_NOISE_BRACKET_RE = re.compile(
    r'[\(\[【「『]\s*(?:skeb[^\)\]】」』]*|リクエスト|request|commission|comm|修正|無修正|差分[^\)\]】」』]*|アニメあり|r-?18g?|nsfw|sfw|naked(?:\s+ver\.?)?|topless|nude|preview|wip|fanart|sample|ver\.?\s*\d*|\d+_\d+)\s*[\)\]】」』]',
    re.IGNORECASE
)
_NOISE_PREFIX_RE = re.compile(r'^(?:[0-9a-f]{24,64}(?:_p\d+)?\s*-\s*|\d{8}[\s_]+|#\s*\d+\s*)', re.IGNORECASE)
_NOISE_SYMBOL_RE = re.compile(r'[🔞♫♪♡★☆♥◆◇※#]+')
_OC_MARKER_RE = re.compile(r'(?:(?<![a-z0-9])(?:oc|original)(?![a-z0-9])|オリジナル|原创|原創|오리지널|자캐)', re.IGNORECASE)
_KR_RUN_RE = re.compile(r'[\uAC00-\uD7AF]+')
_KR_SPACED_FULL_RE = re.compile(r'(?<![\uAC00-\uD7AF])([\uAC00-\uD7AF]{1,5})[\s_]+([\uAC00-\uD7AF]{2,5})(?![\uAC00-\uD7AF])')
_KR_PARTICLE_SUFFIX_RE = re.compile(r'(?:의|은|는|이|가|을|를|와|과|도|만|님|짱|씨|군|양)$')
_KR_COMMON_SURNAMES = {
    "김", "이", "박", "최", "정", "강", "조", "윤", "장", "임",
    "한", "오", "서", "신", "권", "황", "안", "송", "유", "홍",
    "전", "고", "문", "양", "손", "배", "백", "허", "남", "심",
    "노", "하", "곽", "성", "차", "주", "우", "구", "민", "진",
    "엄", "채", "원", "천", "방", "공", "현", "함", "변", "염",
}

LATIN_STOPWORDS = {
    "the", "and", "for", "with", "from", "into", "onto", "over", "under", "without",
    "calls", "call", "night", "day", "morning", "evening", "time", "love", "world",
    "ver", "version", "part", "page", "pages", "vol", "volume", "chapter", "episode",
    "illust", "illustration", "illustrations", "art", "artwork", "works", "work",
    "fanart", "original", "commission", "request", "sketch", "doodle", "wip", "log",
    "pack", "set", "extra", "bonus", "nsfw", "sfw", "r18", "ai", "generated",
    "girl", "boy", "girls", "boys", "lady", "woman", "man", "maid", "nurse", "bunny",
    "swimsuit", "bikini", "uniform", "dress", "costume", "outfit", "casual", "nude",
    "naked", "topless", "preview", "sample", "dump", "defeat", "happy", "new", "year",
    "summer", "winter", "spring", "autumn", "fall", "december", "january", "february",
    "march", "april", "june", "july", "august", "september", "october", "november",
    "christmas", "halloween", "valentine", "birthday", "anniversary", "cover",
    "blue", "red", "white", "black", "green", "yellow", "pink", "purple", "gold", "silver",
    "sweet", "devil", "angel", "princess", "queen", "king", "knight", "witch", "hero"
}

SERIES_PHRASE_STOPWORDS = LATIN_STOPWORDS | {
    "you", "me", "my", "your", "it", "is", "be", "do", "go", "no", "so", "to",
    "in", "on", "at", "by", "of", "or", "up", "us", "we", "he", "she", "his",
    "her", "our", "all", "not", "but", "can", "are", "was", "has", "had", "did",
    "out", "off", "too", "one", "two", "yourself", "myself", "this", "that",
    "just", "more", "very", "here", "there", "when", "what", "how", "why", "who",
    "thank", "thanks", "please", "sorry", "hello", "good", "bad", "best", "last",
}

SERIES_PHRASE_BLOCKLIST = {
    "with_you", "do_it_yourself", "for_you", "to_you", "thank_you", "love_you",
    "see_you", "my_love", "first_love", "true_love", "good_morning", "good_night",
    "good_luck", "happy_birthday", "merry_christmas", "happy_halloween", "new_year",
    "high_school", "school_days", "after_school", "hot_spring", "sweet_dreams",
    "snow_white", "black_cat", "white_album", "bad_apple", "free_style", "real_life",
    "last_order", "in_bed",
}

COMMON_AMBIGUOUS_SINGLE_NAMES = {
    "hotaru", "sakura", "hinata", "akari", "hikari", "kaede", "mikoto", "ayaka",
    "haruka", "mizuki", "yuzuki", "fubuki", "shizuka", "tsubaki", "kanade", "koharu",
    "asuna", "kotori", "nadeshiko", "alice", "maria", "claire", "elena", "chloe",
    "emily", "sophia", "hannah", "laura", "anna", "nina", "mina", "yuna", "rina",
    "sara", "kara", "tina", "lisa", "maya", "kira", "aria", "luna", "stella", "iris",
    "lily", "rose", "violet", "amber", "ruby", "jade", "pearl", "generic",
    "grace", "nicole", "mikasa", "sarah", "rachel", "rebecca", "jessica", "jennifer",
    "amanda", "ashley", "megan", "lauren", "olivia", "charlotte", "victoria", "diana",
    "evelyn", "vivian", "catherine", "elizabeth", "isabelle", "stephanie", "natalie",
    "vanessa", "samantha", "michelle", "veronica", "melissa", "abigail", "madeline",
    "caroline", "eleanor", "josephine", "katherine", "margaret", "penelope", "scarlett",
    "titan", "paradise", "demon", "desire", "shadow", "crystal", "dragon", "phoenix",
    "crimson", "phantom", "mirage", "eclipse", "horizon", "genesis", "eternal",
    "valkyrie", "paladin", "assassin", "samurai", "ninja", "pirate", "vampire",
    "succubus", "monster", "goddess", "empress", "captain", "general", "admiral",
    "commander", "doctor", "teacher", "student", "sister", "brother", "mother", "father"
}

CJK_BLOCK_SUBSTRINGS = (
    "の", "を", "が", "は", "から", "より", "ない", "する", "した", "して",
    "れる", "てる", "てた", "だす", "出す", "イラスト", "表紙", "設定画", "落書き",
    "らくがき", "まとめ", "漫画", "小説", "無題", "練習", "差分", "ちゃんねる",
    "リクエスト", "アニメ", "コミック", "依頼", "修正", "販売", "開始"
)

KATAKANA_BLOCKLIST = {
    "イラスト", "リクエスト", "オリジナル", "スケッチ", "ハロウィン", "クリスマス",
    "バレンタイン", "スイートデビル", "コミッション", "キャラクター", "アニメーション",
    "ポートレート", "プロフィール", "コスプレ", "バニーガール", "サンプル", "プレビュー",
    "ラクガキ", "ドクター", "ゴブリン", "サバイバル", "メイド", "バニー", "サンタ",
    "ダンサー", "シリーズ", "コレクション", "バージョン", "デジタル", "ファンタジー"
}

KOREAN_STOPWORDS = {
    "낙서", "무제", "팬아트", "만화", "그림", "그린거", "그린것", "오리지널", "자캐",
    "커미션", "리퀘스트", "리퀘", "스케치", "연습", "완성", "수정", "차분", "버전",
    "빨강", "파랑", "노랑", "검정", "하양", "고양이", "강아지", "소녀", "여자", "남자",
    "선생", "선생님", "학생", "메이드", "바니걸", "수영복", "교복", "짧은", "꿈속",
    "기념", "복귀", "간만에", "너무", "귀여어", "귀여워", "사랑", "행복", "생일", "축하",
    "할로윈", "크리스마스", "발렌타인", "여름", "겨울", "봄", "가을", "일러스트", "표지",
    "모음", "습작", "채색", "선화", "러프", "배경", "얼굴", "전신", "반신", "포즈",
    "그냥", "오늘", "어제", "내일", "요즘", "근황", "일기", "테스트", "샘플", "프리뷰",
    "스카이", "안아죠요", "복귀기념", "넷플에", "언제나와", "학년"
}

TITLE_SERIES_ALIASES = {
    # Japanese / English
    "原神": "genshin_impact",
    "genshin": "genshin_impact",
    "genshin impact": "genshin_impact",
    "ブルアカ": "blue_archive",
    "ブルーアーカイブ": "blue_archive",
    "blue archive": "blue_archive",
    "アークナイツ": "arknights",
    "明日方舟": "arknights",
    "arknights": "arknights",
    "fgo": "fate/grand_order",
    "fate/grand order": "fate/grand_order",
    "アズレン": "azur_lane",
    "アズールレーン": "azur_lane",
    "azur lane": "azur_lane",
    "東方": "touhou",
    "東方project": "touhou",
    "touhou": "touhou",
    "ウマ娘": "umamusume",
    "umamusume": "umamusume",
    "崩壊3rd": "honkai_impact_3rd",
    "崩壊スターレイル": "honkai:_star_rail",
    "スターレイル": "honkai:_star_rail",
    "スタレ": "honkai:_star_rail",
    "honkai star rail": "honkai:_star_rail",
    "ゼンゼロ": "zenless_zone_zero",
    "ゼンレスゾーンゼロ": "zenless_zone_zero",
    "zenless zone zero": "zenless_zone_zero",
    "艦これ": "kantai_collection",
    "艦隊これくしょん": "kantai_collection",
    "kancolle": "kantai_collection",
    "ホロライブ": "hololive",
    "hololive": "hololive",
    "ポケモン": "pokemon",
    "pokemon": "pokemon",
    "helltaker": "helltaker",
    "ヘルテイカー": "helltaker",
    "リンバス": "limbus_company",
    "limbus company": "limbus_company",
    "nikke": "goddess_of_victory:_nikke",
    "ニケ": "goddess_of_victory:_nikke",
    "鳴潮": "wuthering_waves",
    "wuthering waves": "wuthering_waves",
    "ドルフロ": "girls'_frontline",
    "少女前線": "girls'_frontline",
    "プリコネ": "princess_connect!",
    "グラブル": "granblue_fantasy",
    "ff": "final_fantasy",
    "ff7": "final_fantasy",
    "final fantasy": "final_fantasy",
    "転スラ": "tensei_shitara_slime_datta_ken",
    "転生したらスライムだった件": "tensei_shitara_slime_datta_ken",
    "ラブライブ": "love_live!",
    "love live": "love_live!",
    "アイマス": "idolmaster",
    "デレマス": "idolmaster",
    "シャニマス": "idolmaster",
    "リゼロ": "re:zero_kara_hajimeru_isekai_seikatsu",
    "チェンソーマン": "chainsaw_man",
    "葬送のフリーレン": "sousou_no_frieren",
    "鬼滅の刃": "kimetsu_no_yaiba",
    "呪術廻戦": "jujutsu_kaisen",
    "ぼっち・ざ・ろっく": "bocchi_the_rock!",
    # Chinese (Simplified & Traditional)
    "崩坏三": "honkai_impact_3rd",
    "崩坏3": "honkai_impact_3rd",
    "崩壞3": "honkai_impact_3rd",
    "崩坏星穹铁道": "honkai:_star_rail",
    "崩壞星穹鐵道": "honkai:_star_rail",
    "星穹铁道": "honkai:_star_rail",
    "星穹鐵道": "honkai:_star_rail",
    "碧蓝档案": "blue_archive",
    "蔚蓝档案": "blue_archive",
    "碧藍檔案": "blue_archive",
    "蔚藍檔案": "blue_archive",
    "碧蓝航线": "azur_lane",
    "碧藍航線": "azur_lane",
    "绝区零": "zenless_zone_zero",
    "絕區零": "zenless_zone_zero",
    "胜利女神": "goddess_of_victory:_nikke",
    "勝利女神": "goddess_of_victory:_nikke",
    "鸣潮": "wuthering_waves",
    "电锯人": "chainsaw_man",
    "電鋸人": "chainsaw_man",
    "少女前线": "girls'_frontline",
    "公主连结": "princess_connect!",
    "公主連結": "princess_connect!",
    "赛马娘": "umamusume",
    "賽馬娘": "umamusume",
    "鬼灭之刃": "kimetsu_no_yaiba",
    "鬼滅之刃": "kimetsu_no_yaiba",
    "咒术回战": "jujutsu_kaisen",
    "咒術迴戰": "jujutsu_kaisen",
    "孤独摇滚": "bocchi_the_rock!",
    "孤獨搖滾": "bocchi_the_rock!",
    "葬送的芙莉莲": "sousou_no_frieren",
    "葬送的芙莉蓮": "sousou_no_frieren",
    "间谍过家家": "spy_x_family",
    "間諜家家酒": "spy_x_family",
    "舰队collection": "kantai_collection",
    "艦隊收藏": "kantai_collection",
    "东方project": "touhou",
    "命运冠位指定": "fate/grand_order",
    "宝可梦": "pokemon",
    "寶可夢": "pokemon",
    # Korean (Hangul)
    "블루아카": "blue_archive",
    "블루 아카이브": "blue_archive",
    "블루아카이브": "blue_archive",
    "원신": "genshin_impact",
    "명일방주": "arknights",
    "니케": "goddess_of_victory:_nikke",
    "승리의 여신": "goddess_of_victory:_nikke",
    "붕괴3rd": "honkai_impact_3rd",
    "붕괴3": "honkai_impact_3rd",
    "스타레일": "honkai:_star_rail",
    "붕괴 스타레일": "honkai:_star_rail",
    "젠레스": "zenless_zone_zero",
    "젠레스 존 제로": "zenless_zone_zero",
    "사펑": "cyberpunk_edgerunners",
    "엣지러너": "cyberpunk_edgerunners",
    "사이버펑크 엣지러너": "cyberpunk_edgerunners",
    "림버스": "limbus_company",
    "림버스 컴퍼니": "limbus_company",
    "우마무스메": "umamusume",
    "체인소맨": "chainsaw_man",
    "동방프로젝트": "touhou",
    "페그오": "fate/grand_order",
    "벽람항로": "azur_lane",
    "소녀전선": "girls'_frontline",
    "명조": "wuthering_waves",
    "포켓몬": "pokemon",
    "홀로라이브": "hololive",
    "프리코네": "princess_connect!",
    "대마인": "taimanin_(series)",
}

_DANBOORU_RATING_MAP = {
    "g": "general",
    "s": "sensitive",
    "q": "questionable",
    "e": "explicit",
}

_PIXIV_META_NOISE_TAGS = {
    "r-18", "r-18g", "r18", "r18g", "pixiv", "original", "オリジナル",
    "イラスト", "漫画", "マンガ", "落書き", "らくがき", "無題", "練習", "差分",
    "ai", "ai生成", "aiイラスト", "ai-generated", "ai_generated", "novelai",
    "stablediffusion", "stable_diffusion", "commission", "request", "fanart",
    "sketch", "doodle", "work", "artwork", "illust", "illustration", "bookmarks"
}
_PIXIV_USERS_IRI_RE = re.compile(r'users入り$', re.IGNORECASE)
_CLEAN_ASCII_TAG_RE = re.compile(r'^[a-z0-9][a-z0-9_\-\']{1,38}$')


def normalize_pixiv_tag_to_general(raw_tag: str, en_trans: str = "") -> Optional[str]:
    """
    Converts a Pixiv tag + optional English translation into a clean lowercase snake_case
    general tag, filtering out Pixiv bookmark/meta/AI noise and overly long phrases.
    """
    raw_clean = str(raw_tag or "").strip()
    if not raw_clean:
        return None
    raw_low = raw_clean.lower()
    if raw_low in _PIXIV_META_NOISE_TAGS or _PIXIV_USERS_IRI_RE.search(raw_clean):
        return None

    en_clean = str(en_trans or "").strip()
    if en_clean:
        words = [w for w in re.split(r'[\s/]+', re.sub(r'[^\w\s\'\-]', '', en_clean.lower())) if w]
        if 1 <= len(words) <= 4:
            slug = "_".join(words)
            if slug not in _PIXIV_META_NOISE_TAGS and _CLEAN_ASCII_TAG_RE.match(slug):
                return slug
        return None

    # No English translation: keep clean short ASCII/romaji general tag only
    if raw_clean.isascii():
        words = [w for w in re.split(r'[\s/]+', re.sub(r'[^\w\s\'\-]', '', raw_low)) if w]
        if 1 <= len(words) <= 3:
            slug = "_".join(words)
            if slug not in _PIXIV_META_NOISE_TAGS and _CLEAN_ASCII_TAG_RE.match(slug):
                return slug
    return None


def fetch_pixiv_public_illust_tags(
    illust_id: str,
    session: Optional[requests.Session] = None,
    timeout: int = 12,
) -> Dict[str, Any]:
    """
    Fetches public Pixiv artwork metadata/tags anonymously via /ajax/illust/{id}?lang=en
    (NEVER sends PHPSESSID cookies — zero risk to user's Pixiv account).
    Returns dict with status in {'ok', 'not_found', 'rate_limited', 'error'}.
    """
    pid = str(illust_id or "").strip()
    if not pid.isdigit():
        return {"status": "not_found", "illust_id": pid, "tags": []}

    url = f"https://www.pixiv.net/ajax/illust/{pid}?lang=en"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": f"https://www.pixiv.net/artworks/{pid}",
        "Accept": "application/json",
    }
    requester = session if session is not None else requests
    res = None
    try:
        res = requester.get(url, headers=headers, timeout=timeout)
        if res.status_code == 200:
            data = res.json()
            if data.get("error"):
                msg = str(data.get("message") or "").lower()
                if "deleted" in msg or "not exist" in msg or "cannot be found" in msg or "404" in msg:
                    return {"status": "not_found", "illust_id": pid, "tags": []}
                return {"status": "error", "illust_id": pid, "tags": []}
            body = data.get("body") or {}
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
            return {
                "status": "ok",
                "illust_id": pid,
                "title": str(body.get("illustTitle") or "").strip(),
                "x_restrict": int(body.get("xRestrict") or 0),
                "ai_type": int(body.get("aiType") or 0),
                "tags": parsed_tags,
            }
        if res.status_code == 404:
            return {"status": "not_found", "illust_id": pid, "tags": []}
        if res.status_code in (429, 403):
            return {"status": "rate_limited", "http_status": res.status_code, "illust_id": pid, "tags": []}
        return {"status": "error", "http_status": res.status_code, "illust_id": pid, "tags": []}
    except Exception as e:
        logger.debug(f"Pixiv public illust fetch error for {pid}: {e}")
        return {"status": "error", "illust_id": pid, "tags": []}
    finally:
        if res is not None:
            try: res.close()
            except Exception: pass


def fetch_pixiv_artist_illusts_batch(
    artist_id: str,
    illust_ids: List[str],
    session: Optional[requests.Session] = None,
    timeout: int = 12,
) -> Dict[str, Any]:
    """
    Fetches up to 48 public (SFW) Pixiv artworks + full tag arrays for one artist in ONE single
    anonymous HTTP request via /ajax/user/{artist_id}/profile/illusts (NO Cookie / PHPSESSID).
    Note: Pixiv omits R-18 works from anonymous profile grids; any omitted IDs simply stay
    absent from `works` so callers can handle them via per-ID lookup or AI fallback.
    Returns {'status': 'ok'|'rate_limited'|'error', 'works': {iid: payload_dict}}.
    """
    aid = str(artist_id or "").strip()
    clean_ids = []
    seen = set()
    for raw_id in illust_ids or ():
        pid = str(raw_id).strip()
        if pid.isdigit() and pid not in seen:
            seen.add(pid)
            clean_ids.append(pid)
            if len(clean_ids) >= 48:
                break

    if not aid.isdigit() or not clean_ids:
        return {"status": "ok", "works": {}}

    url = f"https://www.pixiv.net/ajax/user/{aid}/profile/illusts"
    params = [("ids[]", pid) for pid in clean_ids] + [
        ("work_category", "illustManga"),
        ("is_first_page", "0"),
        ("lang", "en"),
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": f"https://www.pixiv.net/users/{aid}/artworks",
        "Accept": "application/json",
    }
    requester = session if session is not None else requests
    res = None
    try:
        res = requester.get(url, params=params, headers=headers, timeout=timeout)
        if res.status_code == 200:
            data = res.json()
            if data.get("error"):
                msg = str(data.get("message") or "").lower()
                if any(k in msg for k in ("left pixiv", "not exist", "deleted", "cannot be found", "404", "存在しません", "退会")):
                    return {"status": "artist_deleted", "works": {}}
                return {"status": "ok", "works": {}}
            raw_works = (data.get("body") or {}).get("works") or {}
            works_out = {}
            if isinstance(raw_works, dict):
                for wid, w in raw_works.items():
                    if not isinstance(w, dict):
                        continue
                    pid = str(w.get("id") or wid).strip()
                    raw_tags = w.get("tags") or []
                    parsed_tags = [
                        {"tag": str(t).strip(), "en": ""}
                        for t in raw_tags
                        if isinstance(t, str) and t.strip()
                    ]
                    works_out[pid] = {
                        "status": "ok",
                        "illust_id": pid,
                        "title": str(w.get("title") or "").strip(),
                        "x_restrict": int(w.get("xRestrict") or 0),
                        "ai_type": int(w.get("aiType") or 0),
                        "tags": parsed_tags,
                    }
            return {"status": "ok", "works": works_out}
        if res.status_code == 404:
            return {"status": "artist_deleted", "works": {}}
        if res.status_code in (429, 403):
            return {"status": "rate_limited", "http_status": res.status_code, "works": {}}
        return {"status": "error", "http_status": res.status_code, "works": {}}
    except Exception as e:
        logger.debug(f"Pixiv artist batch fetch error for artist {aid}: {e}")
        return {"status": "error", "works": {}}
    finally:
        if res is not None:
            try: res.close()
            except Exception: pass


def parse_pixiv_filename_info(filename: str) -> Dict[str, Any]:
    """Extracts Pixiv Illust ID, optional page index, ugoira flag, and title from a filename."""
    stem, _ = os.path.splitext(os.path.basename(filename or ""))
    m = _PIXIV_FILENAME_RE.match(stem)
    if not m:
        return {
            "illust_id": None,
            "page_index": None,
            "is_ugoira": False,
            "title": stem.strip(),
        }
    return {
        "illust_id": m.group(1),
        "page_index": int(m.group(2)) if m.group(2) is not None else None,
        "is_ugoira": bool(m.group(3)),
        "title": (m.group(4) or "").strip(),
    }


def _fold_latin_accents(text: str) -> str:
    """Folds accented Latin letters (é->e, ā->a, ñ->n) without touching Japanese kana, Kanji, Hangul, or ×."""
    if not text:
        return ""
    out = []
    for ch in text:
        cp = ord(ch)
        if ((0x00C0 <= cp <= 0x024F) or (0x1E00 <= cp <= 0x1EFF)) and cp not in (0x00D7, 0x00F7):
            decomp = unicodedata.normalize("NFD", ch)
            base = "".join(c for c in decomp if unicodedata.category(c) != "Mn")
            out.append(base if base else ch)
        else:
            out.append(ch)
    return "".join(out)


_PIXIV_USERS_SUFFIX_RE = re.compile(r'(\d+users入り)$', re.IGNORECASE)
_PIXIV_TAG_PAREN_SERIES_RE = re.compile(r'^(.+?)\s*[\(（]([^()（）]{2,40})[\)）]$')


def clean_pixiv_tag_text(raw_tag: str) -> Tuple[str, Optional[str]]:
    """
    Normalizes noisy Pixiv tag strings before offline/Danbooru matching:
      - Strips leading '#' ('#erza_scarlet' -> 'erza_scarlet', '#lycoris_recoil' -> 'lycoris_recoil')
      - Strips trailing bookmark suffixes ('Limbus_Company5000users入り' -> 'Limbus_Company')
      - Splits Pixiv 'Name(Series)' suffixes ('M4A1_MOD3(ドールズフロントライン)' -> ('M4A1_MOD3', 'ドールズフロントライン'))
    Returns (cleaned_tag, optional_series_hint_text).
    """
    s = str(raw_tag or "").strip()
    if not s:
        return "", None
    while s.startswith(("#", "＃")):
        s = s[1:].strip()
    if not s:
        return "", None
    # Strip trailing Nusers入り bookmark suffix (e.g. Limbus_Company5000users入り)
    m_u = _PIXIV_USERS_SUFFIX_RE.search(s)
    if m_u and m_u.start() > 0:
        s = s[:m_u.start()].strip(" _")
    series_hint_txt: Optional[str] = None
    # Split Pixiv 'Character(Series)' when not a Danbooru-style '_(' suffix
    m_p = _PIXIV_TAG_PAREN_SERIES_RE.match(s)
    if m_p:
        base_part = m_p.group(1).strip()
        paren_part = m_p.group(2).strip()
        # Treat as series hint if base doesn't end with '_' (Danbooru tag format) or paren contains CJK/Hangul
        has_cjk_paren = any(
            ('\u3040' <= ch <= '\u30ff') or ('\u4e00' <= ch <= '\u9fff') or ('\uac00' <= ch <= '\ud7af')
            for ch in paren_part
        )
        if base_part and paren_part and (has_cjk_paren or not base_part.endswith("_")):
            if paren_part.lower() not in ("commission", "skeb", "r-18", "r18", "wip", "oc", "original"):
                s = base_part.rstrip(" _")
                series_hint_txt = paren_part
    return s, series_hint_txt


def _clean_title_noise(title: str) -> str:
    """Strips common Pixiv meta brackets ([skeb], (Commission), (naked ver)), date/MD5 prefixes, emojis, and folds Latin accents."""
    s = str(title or "").strip()
    if not s:
        return ""
    s = _fold_latin_accents(s)
    s = _NOISE_BRACKET_RE.sub(" ", s)
    s = _NOISE_SYMBOL_RE.sub(" ", s)
    s = _NOISE_PREFIX_RE.sub("", s.strip())
    return s.strip()


def extract_series_hints_from_title(
    title: str,
    series_phrase_map: Optional[Dict[str, str]] = None,
) -> List[str]:
    """
    Extracts known canonical Danbooru copyright/series tags mentioned in an artwork title:
      1) Curated JP / ZH / KO / EN alias map (`TITLE_SERIES_ALIASES`: e.g. '原神', 'ブルアカ', '碧蓝档案', '블루아카', 'FGO', 'NIKKE')
      2) Optional 0ms offline multi-word series map from local 5,364-series Danbooru vocab
         (`series_phrase_map`: e.g. 'Cyberpunk Edgerunners', 'Lycoris Recoil', 'Little Witch Academia')
    """
    cleaned = _clean_title_noise(title)
    if not cleaned:
        return []
    cleaned_sp = cleaned.replace("_", " ")
    low = cleaned_sp.lower()
    hints = []
    seen = set()
    for alias, series_tag in TITLE_SERIES_ALIASES.items():
        matched = False
        if alias.isascii():
            if re.search(rf'(?<![a-z0-9\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF]){re.escape(alias)}(?![a-z0-9\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF])', low):
                matched = True
        else:
            if alias in cleaned or alias in cleaned_sp:
                matched = True
        if matched and series_tag not in seen:
            seen.add(series_tag)
            hints.append(series_tag)

    if series_phrase_map:
        norm_title = cleaned.replace("_", " ")
        for seg in _SPLIT_DELIM_RE.split(norm_title):
            words = re.findall(r"[a-z0-9']+", seg.lower())
            if len(words) < 2:
                continue
            used_pos = set()
            max_n = min(5, len(words))
            for n in range(max_n, 1, -1):
                for i in range(0, len(words) - n + 1):
                    if any(j in used_pos for j in range(i, i + n)):
                        continue
                    slug = "_".join(words[i:i + n])
                    canonical = series_phrase_map.get(slug)
                    if canonical:
                        used_pos.update(range(i, i + n))
                        if canonical not in seen:
                            seen.add(canonical)
                            hints.append(canonical)
    return hints


def extract_character_candidates_from_title(
    title: str,
    series_phrase_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Strictly extracts plausible character & series candidates from an artwork title across smart rules:
      - Noise/bracket cleanup ([skeb], (Commission), emojis, date/MD5 prefixes)
      - Multi-word Latin names ('Hinata Sakaguchi', 'hinata_sakaguchi') -> `latin_groups`
      - Standalone single Latin words (len >= 4) for offline unambiguous lookup -> `single_latin_words`
      - Full CJK names (3-6 Kanji, Kanji+Kana surnames, spaced CJK names like '白鳥 歌野',
        nakaguro names like 'ヒナタ・サカグチ', and full names hidden inside long sentences like '橘ありす') -> `cjk_names`
      - Unique pure-Katakana foreign names (len >= 4, e.g. 'エウルア', 'アーニャ') -> `katakana_names`
      - Series hints ('原神' -> 'genshin_impact', plus 5,364 offline Danbooru series phrases) &
        short CJK tokens for series-scoped disambiguation -> `series_hints`, `short_cjk_hints`
      - Explicit OC / Original detection -> `is_original`
    """
    cleaned_title = _clean_title_noise(title)
    is_oc_title = bool(_OC_MARKER_RE.search(cleaned_title))
    series_hints = extract_series_hints_from_title(cleaned_title, series_phrase_map=series_phrase_map)

    latin_groups: List[List[str]] = []
    seen_latin_groups: Set[tuple] = set()
    single_latin_words: List[str] = []
    seen_single_latin: Set[str] = set()
    cjk_names: List[str] = []
    seen_cjk: Set[str] = set()
    katakana_names: List[str] = []
    seen_kata: Set[str] = set()
    short_cjk_hints: List[str] = []
    seen_short_cjk: Set[str] = set()

    series_alias_keys = set(TITLE_SERIES_ALIASES.keys())

    def _add_cjk_name(candidate: str):
        if candidate and candidate not in seen_cjk and candidate not in series_alias_keys:
            seen_cjk.add(candidate)
            cjk_names.append(candidate)

    for seg in _SPLIT_DELIM_RE.split(cleaned_title):
        seg = seg.strip()
        if not seg:
            continue

        # 0. Spaced CJK full names (e.g. '白鳥 歌野', '白鳥_歌野', '武部 沙織', '耳郎 響香')
        for m_sp in _CJK_SPACED_NAME_RE.finditer(seg.replace("_", " ")):
            p1, p2 = m_sp.group(1), m_sp.group(2)
            if p1 in series_alias_keys or p2 in series_alias_keys:
                continue
            joined = _CJK_HONORIFIC_SUFFIX_RE.sub("", p1 + p2)
            if 3 <= len(joined) <= 7 and not any(b in joined for b in CJK_BLOCK_SUBSTRINGS):
                if _PURE_KANJI_RE.match(joined) or _KANJI_PREFIX_KANA_RE.match(joined):
                    _add_cjk_name(joined)

        # 1. Latin multi-word phrases (2-4 alphabetic words, normalized underscores -> spaces)
        # Strip any matched offline series phrases first so 'Chainsaw Man Mitaka Asa' -> 'Mitaka Asa'
        # and 'Rebecca Cyberpunk Edgerunners' -> 'Rebecca' + series_hint 'cyberpunk_edgerunners'.
        latin_seg = seg.replace("_", " ")
        if series_phrase_map and series_hints:
            s_words = re.findall(r"[A-Za-z0-9']+", latin_seg)
            if len(s_words) >= 2:
                used_pos = set()
                max_n = min(5, len(s_words))
                for n in range(max_n, 1, -1):
                    for i in range(0, len(s_words) - n + 1):
                        if any(j in used_pos for j in range(i, i + n)):
                            continue
                        slug = "_".join(w.lower() for w in s_words[i:i + n])
                        if slug in series_phrase_map:
                            used_pos.update(range(i, i + n))
                if used_pos:
                    # Rebuild segment keeping non-series tokens separated by a delimiter where series was removed
                    rebuilt = []
                    prev_removed = False
                    for idx_w, tok in enumerate(s_words):
                        if idx_w in used_pos:
                            if not prev_removed and rebuilt:
                                rebuilt.append(" | ")
                            prev_removed = True
                        else:
                            rebuilt.append(tok)
                            prev_removed = False
                    latin_seg = " ".join(rebuilt)
        matched_phrase_spans = []
        for m in _LATIN_PHRASE_RE.finditer(latin_seg):
            words = [w.strip("'-").lower() for w in m.group(0).split()]
            words = [w for w in words if len(w) >= 2 and w.isalpha()]
            if 2 <= len(words) <= 4 and not any(w in LATIN_STOPWORDS for w in words):
                matched_phrase_spans.append(m.span())
                joined_w = "_".join(words)
                if series_phrase_map and joined_w in series_phrase_map:
                    continue
                group = [joined_w]
                if len(words) == 2:
                    rev = f"{words[1]}_{words[0]}"
                    if rev not in group:
                        group.append(rev)
                key = tuple(group)
                if key not in seen_latin_groups:
                    seen_latin_groups.add(key)
                    latin_groups.append(group)

        # 1b. Single standalone Latin words (for 0ms offline unambiguous character lookup or series-scoped match)
        # Skip tokens already inside a matched multi-word Latin phrase (e.g. 'Mikasa' in 'Mikasa Ackerman',
        # 'Nicole' in 'Nicole Demara') and skip context-free single words on explicit OC/Original titles.
        if not is_oc_title or series_hints:
            for m_sw in _LATIN_SINGLE_RE.finditer(latin_seg):
                sw_s, sw_e = m_sw.span()
                if any(ps <= sw_s and sw_e <= pe for ps, pe in matched_phrase_spans):
                    continue
                w = m_sw.group(0).lower()
                if w in LATIN_STOPWORDS or w in series_alias_keys:
                    continue
                if w not in seen_single_latin:
                    seen_single_latin.add(w)
                    single_latin_words.append(w)

        # 2. CJK runs (strict full names + particle-split sentence extraction + unique Katakana >= 4 + short hints)
        for m in _CJK_RUN_RE.finditer(seg):
            raw = m.group(0).strip("・·＝")
            cleaned = _CJK_HONORIFIC_SUFFIX_RE.sub("", raw).strip("・·＝")
            if not cleaned or cleaned in series_alias_keys:
                continue

            # 2a. Direct strict full name
            direct_ok = False
            if 3 <= len(cleaned) <= 14 and not any(b in cleaned for b in CJK_BLOCK_SUBSTRINGS):
                is_valid_name = (
                    (("・" in cleaned or "·" in cleaned or "＝" in cleaned) and len(cleaned) >= 4)
                    or bool(_PURE_KANJI_RE.match(cleaned))
                    or bool(_KANJI_PREFIX_KANA_RE.match(cleaned))
                )
                if is_valid_name:
                    _add_cjk_name(cleaned)
                    direct_ok = True
                elif _PURE_KATAKANA_RE.match(cleaned) and cleaned not in KATAKANA_BLOCKLIST:
                    if cleaned not in seen_kata:
                        seen_kata.add(cleaned)
                        katakana_names.append(cleaned)
                    direct_ok = True

            # 2b. Extract full names hidden inside long Japanese sentences (e.g. '...見られる橘ありす')
            if not direct_ok and len(cleaned) >= 6:
                for piece in _CJK_SENTENCE_SPLIT_RE.split(cleaned):
                    p_clean = _CJK_HONORIFIC_SUFFIX_RE.sub("", piece.strip("・·＝")).strip("・·＝")
                    if not p_clean or p_clean in series_alias_keys or any(b in p_clean for b in CJK_BLOCK_SUBSTRINGS):
                        continue
                    if (
                        (("・" in p_clean or "·" in p_clean or "＝" in p_clean) and len(p_clean) >= 4)
                        or bool(_PURE_KANJI_4_6_RE.match(p_clean))
                        or bool(_KANJI_PREFIX_KANA_RE.match(p_clean))
                    ):
                        _add_cjk_name(p_clean)
                    elif _PURE_KATAKANA_RE.match(p_clean) and p_clean not in KATAKANA_BLOCKLIST:
                        if p_clean not in seen_kata:
                            seen_kata.add(p_clean)
                            katakana_names.append(p_clean)

            # 2c. Short CJK tokens for Series-Scoped disambiguation (e.g. '[リクエスト]原神 - 宵宮', '原神 蛍')
            if (
                _SHORT_CJK_CHAR_RE.match(cleaned)
                and cleaned not in _SINGLE_KANJI_BLOCKLIST
                and not any(b in cleaned for b in CJK_BLOCK_SUBSTRINGS)
                and cleaned not in KATAKANA_BLOCKLIST
            ):
                if cleaned not in seen_short_cjk:
                    seen_short_cjk.add(cleaned)
                    short_cjk_hints.append(cleaned)

        # 3. Korean (Hangul) character names:
        #    3a. Spaced 2-word full names (e.g. '나나쿠사 나즈나' -> '나나쿠사_나즈나') -> `cjk_names`
        #    3b. Standalone 3-6 syllable names (e.g. '한주리', '레베카', '호시노') -> `katakana_names` (min_post_count=50)
        #        AND `short_cjk_hints` (for series-scoped disambiguation like '사펑_엣지러너 레베카')
        #    3c. 2-syllable names (e.g. '파워', '덴지') -> `short_cjk_hints` ONLY (requires series context)
        def _strip_kr_particle(tok: str) -> str:
            if len(tok) >= 3:
                stripped = _KR_PARTICLE_SUFFIX_RE.sub("", tok)
                if len(stripped) >= 2:
                    return stripped
            return tok

        kr_series_tokens = {
            part for k in series_alias_keys if _KR_RUN_RE.search(k) for part in k.split()
        }
        for m_ksp in _KR_SPACED_FULL_RE.finditer(seg):
            kp1 = _strip_kr_particle(m_ksp.group(1))
            kp2 = _strip_kr_particle(m_ksp.group(2))
            if len(kp1) == 1 and kp1 not in _KR_COMMON_SURNAMES:
                continue
            if (
                kp1 in KOREAN_STOPWORDS or kp2 in KOREAN_STOPWORDS
                or kp1 in kr_series_tokens or kp2 in kr_series_tokens
                or f"{kp1} {kp2}" in series_alias_keys
            ):
                continue
            # Danbooru Wiki stores Korean full names both joined ('한주리', '나나쿠사나즈나') and underscored ('나나쿠사_나즈나')
            _add_cjk_name(f"{kp1}{kp2}")
            if len(kp1) >= 2:
                _add_cjk_name(f"{kp1}_{kp2}")

        for m_kr in _KR_RUN_RE.finditer(seg):
            kr_raw = m_kr.group(0)
            kr_clean = _strip_kr_particle(kr_raw)
            if (
                not kr_clean
                or kr_clean in KOREAN_STOPWORDS
                or kr_clean in series_alias_keys
                or kr_clean in kr_series_tokens
            ):
                continue
            if 3 <= len(kr_clean) <= 6:
                if kr_clean not in seen_kata:
                    seen_kata.add(kr_clean)
                    katakana_names.append(kr_clean)
                if kr_clean not in seen_short_cjk:
                    seen_short_cjk.add(kr_clean)
                    short_cjk_hints.append(kr_clean)
            elif len(kr_clean) == 2:
                if kr_clean not in seen_short_cjk:
                    seen_short_cjk.add(kr_clean)
                    short_cjk_hints.append(kr_clean)

    return {
        "latin_groups": latin_groups,
        "single_latin_words": single_latin_words,
        "cjk_names": cjk_names,
        "katakana_names": katakana_names,
        "series_hints": series_hints,
        "short_cjk_hints": short_cjk_hints,
        "is_original": is_oc_title,
    }


def collapse_same_character_tags(tags: List[str]) -> Optional[str]:
    """
    If all matched Danbooru character tags belong to the same base character
    (e.g. ['outis_(project_moon)', 'outis_(seven_association)_(project_moon)'] or
    ['artoria_pendragon', 'artoria_pendragon_(swimsuit_ruler)']), returns the shortest canonical base tag.
    Returns None if ambiguous across distinct characters.
    """
    unique_tags = []
    seen = set()
    for t in tags or ():
        clean = str(t).strip()
        if clean and clean not in seen:
            seen.add(clean)
            unique_tags.append(clean)

    if not unique_tags:
        return None
    if len(unique_tags) == 1:
        return unique_tags[0]

    base = min(unique_tags, key=len)
    if all(t == base or t.startswith(f"{base}_(") for t in unique_tags):
        return base
    # Also collapse costume variants within the exact same franchise suffix, e.g.
    # ['skyla_(pokemon)', 'skyla_(holiday_2020)_(pokemon)'] or
    # ['outis_(project_moon)', 'outis_(seven_association)_(project_moon)']
    m_base = re.match(r'^([^()]+)_\(([^()]+)\)$', base)
    if m_base:
        prefix, series_sfx = m_base.group(1), f"_({m_base.group(2)})"
        if all(
            t == base or t.startswith(f"{base}_(") or (t.startswith(f"{prefix}_(") and t.endswith(series_sfx))
            for t in unique_tags
        ):
            return base
    return None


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
        1. Local test_pixiv config.json ('danbooru_username', 'danbooru_api_key', with DPAPI decryption)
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
            danbudl_cfg = Path(__file__).resolve().parent.parent / "DanbuDownloader" / "config.json"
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
