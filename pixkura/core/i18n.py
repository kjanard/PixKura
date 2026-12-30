"""
PixKura (蔵) Lightweight Thread-Safe Bilingual i18n Engine (EN / TH).

Design rules:
- Pure Python stdlib only (no PyQt6 / cv2 / onnxruntime imports) so `splash_launcher.py`
  stays ultra-fast (<0.5 ms startup).
- Lock-free reads in `tr()` against immutable read-only dicts, making it 100% thread-safe
  for QRunnable, ThreadPoolExecutor, and concurrent worker threads.
- When running under `unittest`, config.json is NOT auto-loaded unless explicitly requested,
  guaranteeing deterministic test runs regardless of the user's personal config.json.
"""
import sys
import threading

from pixkura.core.locales import TRANSLATIONS

SUPPORTED_LANGUAGES = ("en", "th")
DEFAULT_LANGUAGE = "en"

_CURRENT_LANG = DEFAULT_LANGUAGE
_LANG_LOCK = threading.RLock()
_LISTENERS = []


def normalize_language(lang: str) -> str:
    val = str(lang or "").strip().lower()
    if val in ("th", "thai", "th_th", "th-th"):
        return "th"
    return "en"


def is_unittest_mode() -> bool:
    return "unittest" in sys.modules


def get_language() -> str:
    return _CURRENT_LANG


def set_language(lang: str, notify: bool = True) -> str:
    global _CURRENT_LANG
    norm = normalize_language(lang)
    with _LANG_LOCK:
        _CURRENT_LANG = norm
        listeners = list(_LISTENERS) if notify else []
    for cb in listeners:
        try:
            cb(norm)
        except Exception:
            pass
    return norm


def init_language_from_config(config_dict: dict = None) -> str:
    """Initializes active language from config dict or config.json (skipped under unittest)."""
    if config_dict is not None:
        return set_language(config_dict.get("language", DEFAULT_LANGUAGE), notify=False)
    if is_unittest_mode():
        return set_language(DEFAULT_LANGUAGE, notify=False)
    try:
        from pixkura.core.config import load_app_config
        cfg = load_app_config()
        return set_language(cfg.get("language", DEFAULT_LANGUAGE), notify=False)
    except Exception:
        return set_language(DEFAULT_LANGUAGE, notify=False)


def register_language_listener(callback):
    if callback is None:
        return
    with _LANG_LOCK:
        if callback not in _LISTENERS:
            _LISTENERS.append(callback)


def unregister_language_listener(callback):
    with _LANG_LOCK:
        if callback in _LISTENERS:
            _LISTENERS.remove(callback)


def tr(key: str, **kwargs) -> str:
    """Returns the localized string for `key`, falling back to EN then `key`."""
    lang = _CURRENT_LANG
    lang_map = TRANSLATIONS.get(lang) or TRANSLATIONS["en"]
    template = lang_map.get(key)
    if template is None:
        template = TRANSLATIONS["en"].get(key, key)
    if kwargs:
        try:
            return template.format(**kwargs)
        except (KeyError, ValueError, IndexError):
            return template
    return template

