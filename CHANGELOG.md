# Changelog - PixKura (蔵)

All notable changes to the PixKura project will be documented in this file.

---

## [Version 2.8.1-V.36.1] - 2026-12-30

### Fixed
* **Win32 Drive Media Type Device Path (`pixkura/core/utils.py`)**: Fixed double backslash typo in `get_drive_media_type_win32()` (`r'\\.\\' + clean_drive + ':'` -> `f"\\\\.\\{clean_drive}:"`) to use the canonical `\\.\X:` Win32 device namespace path.
* **Narrowed Bare `except:` Handlers (`pixkura/workers/ai_tagging.py`, `pixkura/workers/gallery.py`)**: Replaced bare `except:` blocks with `except (queue.Empty, ValueError):` during AI tagging queue teardown and `except OSError:` around `os.stat`/`os.listdir` in `FolderCacheScanner`, preventing accidental suppression of `KeyboardInterrupt` / `SystemExit`.

### Added
* **No-AI Cascade Scan Mode (`cascade_no_ai`) & Unknown-Char Rescan in Cascade**: Added a fast metadata-only Cascade mode (Danbooru / Gelbooru / Pixiv / offline vocab without invoking local GPU/CPU AI inference), enabled `chk_unknown_chars` rescan inside Cascade modes, and added strict `cjk_s:` series matching and Pixiv tag cleaning (`#`, `users入り`, `Name(Series)`, CJK `_`) with bilingual EN/TH catalog expansion (**938 keys**).

### Refactored
* **Option A — Modular `pixkura/` Package Architecture** (`27504f2`):
  * Reorganized 15 flat root Python modules into clean layers under `pixkura/`: `core/` (`paths`, `config`, `i18n`, `locales/{en,th}`, `utils`), `data/` (`database`, `connection_pool`, `query_parser`), `services/` (`tagger`, `media`, `offline_vocab`, `pixiv_meta`, `danbooru_client`, `gelbooru_client`), `workers/` (`base`, `gallery`, `downloader`, `ai_tagging`, `danbooru_resolver`, `master_cascade`, `maintenance`), `ui/` (`style_sheet`, `splash`, `main_window`, `models/thumbnail_model`, `widgets/`, `lightbox/`, `dialogs/`), and `app.py`.
  * Centralized all runtime asset paths in `pixkura/core/paths.py` (`BASE_DIR`, `DB_FILE`, `CONFIG_FILE`, `BACKUPS_DIR`, `MODELS_DIR`, `ICON_ICO`, `ICON_JPG`, `ERROR_LOG`, `DANBUDL_CONFIG_FILE`) while keeping `main.py`, `splash_launcher.py`, `run.bat`, and all runtime assets at the project root.
  * Resolved the `models.py` vs `models/` naming collision (`pixkura/ui/models/thumbnail_model.py`) and updated `.gitignore` from `models/` to `/models/` so the Qt model package is properly tracked.
  * Added `is_shutting_down()` to `pixkura/data/connection_pool.py` and preserved `WorkerSignals` parity (`api_log`, `api_updated`, `scan_batch`, `folder_updated`, `folders_removed`).
  * Preserved pure-stdlib fast startup for `pixkura.core.{paths,config,i18n}` (zero heavy GUI/AI/CV imports).
* **Option B-Full — Mixin Decomposition & Feature-Split Test Suite** (`eca92e1`):
  * Decomposed `PixivManagerApp` (105 methods) into `pixkura/ui/main_window/` (`window.py` + `i18n_mixin`, `filter_mixin`, `gallery_mixin`, `selection_mixin`, `dialogs_mixin`).
  * Decomposed `LightboxViewerDialog` (75 methods + `SPEEDS` & `tag_search_requested`) into `pixkura/ui/lightbox/` (`dialog.py` + `playback_mixin`, `sidebar_mixin`, `filmstrip_mixin`).
  * Split `tests/` from 3 monolithic files into **8 focused feature test files** (`test_query_parser`, `test_ai_tagger`, `test_cascade_resolver`, `test_lightbox_and_media`, `test_dashboard_and_dialogs`, `test_downloader_and_sync`, `test_dataset_and_duplicates`, `test_gallery_and_audits`) — **93 / 93 passing automated unit tests** via `.\run.bat --test`.

---

## [Version 2.8.0-V.36] - 2026-12-30

### Added
* **🌐 Full Bilingual EN / TH Live Language Switching (`i18n.py`, `main.py`, `style_sheet.py`, `config.py`, `config.json.example`)**:
  * Added a pure-stdlib, lock-free thread-safe i18n engine (`get_language`, `set_language`, `init_language_from_config`, `register_language_listener`, `tr`) with **931 EN / TH translation keys** (100% key and `{placeholder}` parity).
  * Default language is **`en` (English)** when `"language"` is not yet set in `config.json` (deterministic in `unittest` mode).
  * Added a 1-click **`🌐 EN` / `🌐 TH`** pill button at the far right of the top toolbar (plus **`🧰 Tools ▾` → `🌐 Language`** submenu) for instant live switching without restart, persisting `"language"` via `update_app_config` delta saves.
  * Added `name_en` / `name_th` and `get_ai_model_display_name()` for all AI models in `AVAILABLE_AI_MODELS`.
* **Complete UI & Worker Log Localization**:
  * Localized Splash Launcher (`splash_launcher.py`), Main Window & context menus (`main.py`), `ThumbnailListModel` tooltips (`models.py`), shared components & utility dialogs (`components.py`), 4-Tab Dashboard (`dashboard_dialog.py`), 3-Tab AI Tagger (`ai_tag_dialog.py`), 2-Tab Download Manager (`download_dialog.py`), Lightbox Viewer (`lightbox_viewer.py`), Tagger downloads/errors (`tagger.py`), and all background worker/scanner logs (`workers.py`) while keeping standard technical terms intact.
  * Preserved language-invariant rules: DB tags, `.txt` captions, search syntax, `"[Deleted User]"` DB writes, `"SAFETY_ABORT"` prefix, `"SUCCESS"`/`"ERROR:"` optimizer protocol, CSV header `["path", "problem"]`, and all `QComboBox userData` values.
* **Read-Only Corrupt File Checker (`🧰 Tools ▾` → `🩺 Check Corrupt Files...`)**: Added `CorruptScannerWorker` (`workers.py`) and `CorruptFileDialog` (`components.py`) to inspect 0-byte files, image decode errors (`PIL verify()+load()`), ZIP/Ugoira CRC integrity (`zipfile.testzip()`), and video first-frame readability (OpenCV) without modifying, moving, or deleting source files. Supports Explorer double-click and UTF-8-SIG CSV report export.
* **Date Modified vs Date Created Clarity & Sort Persistence**: Added `get_file_ctime()` (prefers `st_birthtime`, falls back to `st_ctime`) and `format_timestamp()` (`utils.py`), switched the date filter label to a selectable `Date Modified` / `Date Created` combobox (`main.py`, `StreamScanner.date_field`), displayed both `📅 Modified:` and `🕒 Created:` in tooltips and `QuickInspectorPanel`, preserved non-zero `folder_ctime` in `FolderCacheScanner`, and persisted `sort_mode` in `config.json`.
* **Dual Progress Bars & Split Status Lines in AI Tagger Dialog**: Added `stage_progress` signal (`workers.py`), separate `Overall` and `Current Stage` progress bars, dedicated Stage status vs Detected Tag labels (`ai_tag_dialog.py`), dynamic unit/speed readouts (`Illust IDs` / `ID/s`, `Names/Wiki` / `items/s`, `Files` / `FPS`), and Stage 2 monotonic progress reporting across `DanbooruTagResolverWorker`.

### Fixed
* **Offline Download Tagging, Stage 2 `pixiv_meta:` & Scoped Katakana (`cjk_s:`)**: `PixivDownloaderWorker._apply_cached_pixiv_tags_offline()` now reuses cached `cjk:` / `cjk_series:` entries and `series_phrase_to_tag`; `DanbooruTagResolverWorker` Stage 2 reads `pixiv_meta:{illust_id}` (with `(title, iid_fp)` memoization to prevent cross-file leakage) and queries katakana names with `series_hints` via `cjk_s:` at `min_post_count=1` so rare side characters (e.g., illust `152001399`) can resolve.
* **Rating-Only File Rescue**: Quick Mode (`AiTaggingWorker`) and `MasterCascadeTagWorker._collect_untagged_files()` now treat rows containing only `rating`/`favorite`/`custom` categories (`5, 9, 10, 11, 99`) as still needing tags.
* **Test Suite & Cleanups**: Updated 5 Thai-specific assertions in `tests/test_ui_dialogs.py` to match `"en"` default, added `test_v36_i18n_en_th_completeness_and_live_switching` (verifying EN/TH key/placeholder parity, clean EN mode, live switching, dialog instantiation, and config persistence), and removed trailing whitespace in `main.py`.
* Automated test suite expanded to **92 passing tests**.

---

## [Version 2.7.0-V.35] - 2026-12-28

### Added
* **Multi-Select, Copy to Folder & Dataset Exporter**: Select multiple files in All Files / Photos / Animate / Artist Detail views (`☑️ Select`, `Ctrl/Shift+Click`, `Ctrl+A`, `Esc`), then batch ⭐ Favorite, `📁 Copy to Folder` (non-destructive `shutil.copy2`) or `📦 Export Dataset (+ .txt)` with a 5-level rating filter (SFW / General / Sensitive / NSFW / All) and `char:` / `series:` / `tag:` query filter.
* Download dialog now live-syncs the library (folders and files) after every download, including cancelled or safety-stopped runs.
* Relocate Library Path now refreshes character filters, inspector and file lists after moving.

### Fixed (Full-Project Audit Rounds 1–3)
* **Data safety**: `FolderCacheScanner` / `StreamScanner` never delete DB rows when the library root is missing or unreadable (e.g. drive offline); scanners commit per batch and roll back on cancel/error. `build_path_prefix_ranges()` matches mixed `/` and `\` keys so no duplicate `file_index` rows are created.
* **Duplicate Finder**: corrupt files are skipped instead of being hashed as `0000000000000000` false duplicates.
* **Dataset Exporter**: `rating:nsfw` typed in the filter box can no longer bypass `SFW Only`; stale resolved paths are cleared when filters change; mixed-extension `.txt` collisions no longer overwrite files.
* **Main window**: SFW / NSFW Lock cannot be bypassed by search text; `Folders` tab no longer bounces to `All Files`; folder covers with no images no longer re-queue forever; all name-update workers are tracked and stopped; shutdown no longer races background workers (fixed an intermittent `0xC0000005` crash).
* **Dialogs**: Enter in text fields no longer triggers unrelated buttons (`autoDefault` disabled); modal `exec()` always exits on close/reject; Quick Inspector no longer shows `SFW (General)` for unscanned files.
* **Downloader / API clients**: stricter URL parsing, inline `# comment` stripping, bounded Gelbooru session pool, interruptible 429 back-off, Danbooru `RequestException` on 401/403/429/5xx.
* `run.bat` uses `exit /b` and preserves the exit code in `--console` mode.
* Automated test suite expanded to **87 passing tests**.

---

## [Version 2.6.0-V.34] - 2026-12-16

### Added (Comprehensive UI/UX Overhaul, O(1) 201 FPS VirtualGridView, Lightbox, 4-Tab Dashboard & Account-Safe Downloader)
* **⚡ True `O(1)` 201 FPS `VirtualGridView` & Custom `ThumbnailItemDelegate` (`components.py`, `main.py`)**:
  * Replaced Qt's `QListView(IconMode)` (which stuttered at `~325ms/frame` on 277k items during zoom) with a pure math-based `VirtualGridView(QAbstractScrollArea)` running at **`4.98ms/frame` (201 FPS)** with anchor-preserving smooth continuous zoom (`120px–320px`) via the status-bar slider or `Ctrl + Mouse Wheel`.
  * Implemented `ThumbnailItemDelegate` with crisp 2-line separator-aware filename wrapping and `setClipRect` so unbroken UUID filenames never overflow card boundaries even at `120px`.
* **🎨 Smart Adaptive Folder Covers (`1/2/3/4+`) & Live Viewport Auto-Upgrader (`workers.py`, `main.py`)**:
  * Upgraded `ThumbnailGeneratorWorker.composite()` to adaptively lay out `240×240` artist folder covers without empty dark quadrants: **1 image** = full-bleed `240×240`, **2 images** = side-by-side 2-column split, **3 images** = hero left + 2 stacked right, and **4+ images** = 2×2 mosaic with crisp 2px dark dividers.
  * Added fast `_is_legacy_empty_quadrant_cover()` viewport detection in `main.py` so legacy dark-quadrant covers seamlessly upgrade as you scroll.
* **🧰 Decluttered Toolbar (`🧰 Tools ▾`) & Mutually Exclusive `🛡️ SFW` / `🔞 NSFW` 1-Click Toggles (`main.py`, `style_sheet.py`)**:
  * Grouped maintenance utilities (`Rescan`, `Update Artist Names`, `Randomize Folder Covers`, `Find Duplicates`, `Export LoRA Dataset`, `Optimize Database (VACUUM)`, and `Relocate Library Path...`) into a sleek `🧰 Tools ▾` dropdown menu.
  * Added mutually exclusive 1-click **`🛡️ SFW`** (emerald pill) and **`🔞 NSFW`** (crimson pill) toggles on the control bar that lock `rating_filter` cleanly and update Active Filter Chips immediately.
* **🏷️ Removable Active Filter Chips & Collapsible Quick Inspector Drawer (`components.py`, `main.py`)**:
  * Built a wrapping `FlowLayout` (checking `w.isHidden()` to prevent hidden-parent sizing glitches) and an auto-hiding Active Filter Chips bar beneath Search.
  * Added collapsible right-side `QuickInspectorPanel` (`ℹ️ Info` or `Ctrl+I`) showing preview, dimensions/size, safety badge, 1-click `⭐ Fav` / `🔍 Lightbox` / `📂 Folder` actions, and clickable Character / Series / Custom / General tag chips.
* **🖼️ Lightbox Viewer Major UI/UX & Zoom Overhaul (`lightbox_viewer.py`, `main.py`)**:
  * Upgraded `ZoomableImageLabel` with real-pixel zoom percentages (`5%–1600%`, `100% == 1:1 Actual`), cursor-pinned wheel zoom, smart double-click (`Fit ↔ 1:1`), edge-clamped panning, `90°` rotation (`Ctrl+R`), and a corner Minimap navigator when zoomed in.
  * Added a dedicated bottom Zoom/Fit/Fill/1:1 bar, floating `⟨ / ⟩` arrows, collapsible bottom Filmstrip with crisp **`▶` Video / `GIF` / `UGO` Ugoira media badges**, LRU-5 background Next/Prev preloader, clickable FlowLayout tag chips + custom tag delete (`×`), `🌐 Pixiv` / `📋 Copy` / `▶ Slide` / `⛶ Fullscreen`, and focus-safe keyboard shortcuts.
* **📊 4-Tab Library Visual Dashboard, Multi-Tag Query Builder & Animated Loading Overlay (`database.py`, `dashboard_dialog.py`, `components.py`)**:
  * Expanded `get_dashboard_analytics()` with in-memory RAM caching, single-pass `file_index` storage & extension breakdowns, 4-level rating breakdown, OC count, Top 150 Characters, Top 100 Series, Top 100 Artists, Top 200 Tags, and Top 60 Custom Tags.
  * Rebuilt `DashboardDialog` with 5 clickable KPI cards (including Total Storage GB), custom 3-color `SafetyRatioBar`, 4 live-searchable tabs (`🏆 Characters & Series`, `🎨 Top Artists`, `☁️ Tag Cloud`, `💾 Storage & Health`), a **Multi-Tag Query Builder** basket, and a frosted animated `LoadingOverlay` with elapsed-seconds counter.
* **🛡️ Account-Safe 2-Tab Download Manager Hardening (`download_dialog.py`, `workers.py`)**:
  * Added immediate **HTTP `429 / 403 / 401` & JSON Rate-Limit Circuit Breaker** (`_check_http_safety`, `_check_api_error_safety`, `MAX_CONSECUTIVE_ERRORS = 5`) across all modes (`ILLUST`, `ARTIST`, `BOOKMARK`, `/pages`, `/ugoira_meta`, CDN) — halting both single downloads and entire Batch Queues immediately to prevent account bans.
  * Scoped `PHPSESSID` cookies strictly to `.pixiv.net` domain (never leaking to `i.pximg.net`), unified realistic Chrome `User-Agent`, eliminated wasted `/ajax/illust/` calls when an artist folder is already synced on disk, replaced fixed robotic sleeps with human-like randomized jitter + auto-breaks every 10 batch items / 15 bookmark pages, and added Windows-safe `_sanitize_title()`.
  * Fixed Batch Queue `Cancel` deadlock during cooldown timers, added double-start guard, added independent `Max/Target` limit inside Tab 2 (`Batch Queue`), added large-queue (`> 20`) amber Safe Mode caution, and fixed Bookmark URL auto-detection on Tab 1.
* **📂 One-Click Library Path Relocation (`database.py`, `components.py`, `main.py`)**:
  * Added `relocate_library_paths(db_file, old_prefix, new_prefix)` (atomic SQLite transaction across `file_index`, `file_tags`, and `file_thumbnails` handling both `/` and `\` separators with strict boundary checks) and `RelocateLibraryDialog` inside `🧰 Tools ▾`.

* **⚡ Fast Logo Splash Launcher & Single-Source Version (`splash_launcher.py`, `run.bat`, `config.py`, `main.py`, `danbooru_api.py`)**:
  * Added `splash_launcher.py` displaying a frameless rounded **PixKura (蔵)** logo splash card (~0.4s startup) before importing heavy libraries, automatically fading out once the main window is rendered (`run.bat` launches via `splash_launcher.py`, with `--no-splash` opt-out).
  * Unified all version strings and Windows `AppUserModelID` into `AppConfig` (`config.py`) as a single source of truth (`DISPLAY_VERSION`, `WINDOW_TITLE`, `APP_USER_MODEL_ID`).

### Fixed & Verified
* **Instant Visible-First Folder Cover Generation & SQLite Upsert Race Fix (`main.py`, `workers.py`, `components.py`)**:
  * Fixed race condition where `FolderCacheScanner`'s final batch `INSERT OR REPLACE` could overwrite freshly generated covers back to `NULL` — replaced with `ON CONFLICT(artist_id) DO UPDATE` preserving valid covers when `file_count` and `folder_mtime` match, and stopped re-queuing covers on timestamp-only `mtime` touches.
  * Added high-priority visible-first cover generation (`_queue_priority_missing_cover` on `fg_pool`) in `load_visible_folder_icons()` with live Quick Inspector preview refresh, and unblocked `bg_pool` when `fg_pool` is busy.
  * Hardened `ThumbnailGeneratorWorker` to retry cleanly if a pooled SQLite connection was closed mid-composite (eliminating `Cannot operate on a closed database.` spam in `error.log`), and made `ThumbnailItemDelegate.paint()` defensive for `QIcon` / `QPixmap` / `QImage`.
* **Zero-Warning Full-Project Audit (`workers.py`, `query_parser.py`, `requirements.txt`)**:
  * Replaced deprecated Pillow `Image.getdata()` with `get_flattened_data()` fallback in `ThumbnailGeneratorWorker` (zero Pillow 14 deprecation warnings).
  * Suppressed noisy `"Cannot operate on a closed database"` / `"interrupted"` errors in `query_parser.py` (`resolve_matching_paths`) and `StreamScanner` during shutdown and DB `VACUUM`.
  * Updated all 11 SFW documentation screenshots in `docs/screenshots/` and expanded the automated unit test suite from `67` to **76 passing unit tests (`100% OK`)**.

---

## [Version 2.5.0-V.33] - 2026-12-06

### Added (3-Lane Parallel 3-Tier Cascade, Speed Duo 2-in-1, Offline 63k Vocab & Smart Filename/Series Engine)
* **🚀 True 3-Lane Parallel 3-Tier Master Tagging Cascade (`workers.py`, `danbooru_api.py`, `ai_tag_dialog.py`)**:
  * Built `MasterCascadeTagWorker` running **3 concurrent pipeline lanes simultaneously**:
    * **Lane 1A (Danbooru Full Tags)**: Batch-queries up to `60 Illust IDs / request` (`pixiv:id1,id2,...`) with Smart Danbooru Priority Ordering, adaptive rate-limit pacing (`0.25s` authenticated / `0.75s` anonymous), and persistent SQLite caching (`danbooru_tag_cache`).
    * **Lane 1B (Optional Gelbooru MD5 Fast Interceptor — `GelbooruClient`)**: Automatically activates when `gelbooru_user_id` & `gelbooru_api_key` are configured in `AiTagDialog` Tab 2 (`🔑 บัญชี API`) — computes exact file MD5 hashes (`compute_file_md5`), queries Gelbooru JSON API at `~7 req/sec` (3 concurrent keep-alive threads with shared rate-limiter & 429 backoff), classifies Danbooru-style tags in `0ms` via the offline 63k vocab (`classify_gelbooru_tags`), caches results in `gelbooru_md5:{md5}`, and intercepts R-18 artworks before they reach Pixiv.
    * **In-App DPAPI API Key Manager (`ai_tag_dialog.py`, `config.py`)**: Added dedicated `🔑 บัญชี API (Danbooru / Gelbooru)` tab in `AiTagDialog` with password-masked inputs, visibility toggle, auto-load/auto-save to `config.json`, and Windows DPAPI encryption for `danbooru_api_key` and `gelbooru_api_key`.
    * **Lane 2 (Anonymous Pixiv Public Metadata + Decoupled Lane 2B Normalizer)**: Zero-cookie (`/ajax/user/{aid}/profile/illusts` 48-ID Artist Batch + polite 2-stage per-ID `/ajax/illust/{id}` R-18 sweep) — unbounded `pixiv_queue` prevents backpressure on Lane 1 Danbooru, decoupled `Cascade-PixivNorm` normalizer thread prevents Pixiv HTTP from stalling on Danbooru Wiki translations, `pixiv_batch_checked:{id}` cache skips redundant Stage 2A batches in `0ms` on resume (with `>= 4` group threshold & live Stage 2A progress logs), automatically fast-skips `[Deleted User]` / HTTP 404 artists (`pixiv_artist_deleted:`) straight to AI, and uses AIMD Adaptive Speed Probe (`min_safe_mult=0.45`, ~90–100 req/min + automatic 429 ceiling memory & retry) with zero risk to the user's Pixiv account (~2×–2.5× faster anonymous R-18 sweep).
    * **Lane 3 (Local GPU AI + Smart Filename/Wiki Assist)**: Continuously processes Danbooru/Pixiv misses in parallel with network lanes, boosting full-library throughput ~20× (from `~0.8 FPS` to `16+ FPS`).
  * Added **⚡ Fast Pixiv Batch-Only Mode (`chk_fast_pixiv_batch`)** in `AiTagDialog` to skip slow per-ID Pixiv lookups (e.g. omitted R-18 works) and route directly to GPU AI + Smart Filename/Wiki for ~5× faster full-library runs with minimal HTTP 429 risk.
* **📥 Instant 0ms Auto-Tagging & Zero-Extra-Request Caching on Download (`workers.py`)**:
  * Updated `PixivDownloaderWorker` across all download modes (`ILLUST`, `ARTIST`, `BOOKMARK`, and Ugoira) to append `?lang=en` to the existing `/ajax/illust/{id}` metadata request, persist raw `pixiv_meta:{id}` permanently in `danbooru_tag_cache`, **and immediately auto-tag each saved file into `file_tags` (`character`, `series`, `general`, `rating`) in `0ms` offline** via the 63k local Danbooru vocabulary (`_apply_cached_pixiv_tags_offline()`).
  * Downloaded images and Ugoira videos become immediately searchable/filterable (`SFW`/`NSFW`, characters, series, tags) with **0 extra HTTP requests** while still preserving raw `pixiv_meta:{id}` in cache forever.
* **⚡ Speed Duo 2-in-1 Heterogeneous Ensemble (`speed-duo-ensemble`) (`config.py`, `tagger.py`, `workers.py`, `ai_tag_dialog.py`)**:
  * Added lightweight 2-in-1 heterogeneous preset combining **`WD v3 ConvNeXt` (FP16 ~197 MB)** + **`Camie Tagger v2` (FP32 ~788 MB, 70,527 tags)** under `<1 GB` VRAM with dynamic Batch Cap (`<= 8`), dual native Rating heads, and automatic per-submodel calibrated thresholds (`🔒 0.70 / 0.78` Recommended, `🛡️ 0.85 / 0.86` Strict).
  * Set `Speed Duo 2-in-1` as the default recommended AI model for 3-Tier scanning while keeping **`All Best 3-in-1`** ready for final Unknown Character sweeps.
* **📚 Offline 63k Danbooru Vocabulary & 4,000+ Multi-Word Series Matcher (`workers.py`, `danbooru_api.py`)**:
  * Implemented `load_local_danbooru_vocab()` and `classify_pixiv_tag_offline()` loading **63,372+ official Danbooru tags** (27k+ characters, 5.3k+ series, 30k+ general + PixAI `ips`) from installed local model metadata into RAM for `0ms` offline Pixiv tag classification, eliminating redundant Danbooru Wiki/Tags API calls.
  * Built `resolve_single_and_series_latin_offline()` and `series_phrase_to_tag` (`4,000+` multi-word anime/game series phrases) for `0ms` offline character & series extraction.
* **🧠 Smart Multilingual Filename, Character, Series & OC Extraction Engine (`EN / JP / CN / KO`) (`danbooru_api.py`, `workers.py`)**:
  * Rescued `_ugoira1920x1080` resolution-suffixed Ugoira filenames (`parse_pixiv_filename_info`).
  * Added noise/bracket/emoji/date/MD5-hash stripping (`_clean_title_noise`), Latin Unicode accent folding (`_fold_latin_accents`: `Vladilena Milizé`, `Pokémon`), spaced CJK full names (`白鳥 歌野`, fullwidth `　`), sentence-embedded CJK full name extraction (`...見られる橘ありす`), Chinese middle-dot (`·`) support (`米卡莎·阿克曼`), unique Katakana ≥ 4 chars with `min_post_count=50` (`cjk_kata:` isolated cache), and costume-variant collapse (`skyla_(pokemon)` / `outis_(project_moon)`).
  * Added full **Korean (Hangul)** & **Chinese (Simplified/Traditional)** support: Korean 1-syllable surname + full name extraction (`한 주리` → `한주리`, `나나쿠사 나즈나` → `나나쿠사나즈나` / `나나쿠사_나즈나`), Korean particle stripping & stopword filtering (`KOREAN_STOPWORDS`), and curated JP/ZH/KO/EN series aliases (`블루아카`, `사펑_엣지러너`, `崩坏三`, `蔚蓝档案`, `绝区零` ฯลฯ).
  * Added `0ms` offline multi-word character base matching for franchise-qualified Danbooru tags (`resolve_multiword_latin_group_offline`: e.g. `Hu Tao` → `hu_tao_(genshin_impact)`, `Silver Wolf` → `silver_wolf_(honkai:_star_rail)`).
  * Added Series-Scoped disambiguation (using both title series hints and AI-detected series, e.g. `Rebecca (Cyberpunk Edgerunners)` → `rebecca_(cyberpunk)`, `사펑_엣지러너 레베카`, `原神 蛍` → `lumine_(genshin_impact)`, `フブキ` + `blue_archive` → `fubuki_(blue_archive)`).
  * Automatically writes verified title series tags (`category=3`) to rescue `Unknown Series` files and tags explicit `オリジナル` / `原创` / `原創` / `자캐` / `오리지널` / `OC` / `Original` titles as `original`.
* **🎯 Calibrated Per-Model Confidence Presets & Database Backup/Clear (`config.py`, `tagger.py`, `database.py`, `ai_tag_dialog.py`)**:
  * Added `recommended` / `strict` / `custom` threshold modes (`WD14 0.65`, `WD v3 0.70`, `PixAI 0.85`, `Camie v2 0.78`) with dynamic submodel threshold badges and FP32 lock enforcement on `allow_fp16=False` models.
  * Added verified `backup_database()`, `clear_all_ai_tags()` (preserving Favorites `cat=10` and Custom Tags `cat=11`), `danbooru_tag_cache` schema, and `backups/` exclusion in `.gitignore`.
  * Added standalone **🌐 Danbooru Tag Resolver (`DanbooruTagResolverWorker`)** (`ดึง Danbooru (เฉพาะ Unknown)`) with persistent SQLite caching and additive tag merging.

### Fixed & Optimized
* **Redesigned 2-Tab `AiTagDialog` (`860×740`) (`ai_tag_dialog.py`)**:
  * Reorganized into `🎯 ตั้งค่าการสแกน (Scan Setup)` and `⚙️ ฮาร์ดแวร์ & สำรองข้อมูล (Advanced)` tabs, eliminating Thai text clipping, cramped ComboBoxes, button truncation, and Qt `&` mnemonic underline artifacts.
* **Precision Hardening on Single-Word Character, OC/Original & Pixiv Tag Matching (`danbooru_api.py`, `workers.py`)**:
  * Excluded tokens inside multi-word Latin phrases, explicit OC/Original titles, common Western names/nouns, CJK-glued acronyms (`ガンダムFF`), and generic English phrases (`With You`, `Do It Yourself`) while stripping matched series phrases before character name parsing (`Chainsaw Man Mitaka Asa` → `chainsaw_man` + `mitaka_asa`).
  * Added `is_pixiv_original_tag()` recognizing `OC`/`oc`, `オリキャラ`, `一次創作`, `オリジナル50users入り` bookmark milestones, and `原创`/`자캐` as `series: original` (preventing `oc` from polluting general tags), plus `is_false_generic_franchise_char()` preventing generic RPG class/weapon Pixiv nouns (`剣士`, `エペ`, `騎士`, etc.) from mis-matching franchise characters (`swordsman_(ragnarok_online)`, `epee_(azur_lane)`) on OC/unrelated works while still allowing them when the matching series tag is present.
* **Automated Unit Test Expansion (`tests/test_ai_tagger.py`, `tests/test_query_parser.py`)**:
  * Expanded test suite from `42` to **67 passing unit tests** covering calibrated thresholds, 3-lane parallel cascade, Lane 1B Gelbooru MD5 interceptor & DPAPI API key persistence, 2-stage Pixiv batch-first sweep, `pixiv_batch_checked:` 0ms resume cache & `>= 4` batch threshold, decoupled Lane 2B Pixiv Wiki normalizer, 404 deleted-artist fast-skip, AIMD speed probe & 429 retry, instant offline auto-tagging on download, OC/Original & generic-noun false-character guards, offline 63k vocab, full `EN / JP / CN / KO` smart filename/series/OC rules, `Speed Duo 2-in-1`, and isolated temp DB testing.

---

## [Unreleased / Post-v2.4.0] - 2026-11-24

### Added (Next-Gen Community Tagger Models & Heterogeneous 3-in-1 Ensemble)
* **🔥 PixAI Tagger v0.9 (`deepghs/pixai-tagger-v0.9-onnx`) (`config.py`, `tagger.py`, `workers.py`)**:
  * Added PixAI's 13,461-tag anime tagger with RGB `[-1, 1]` NCHW preprocessing, dynamic header-based CSV parsing, **automatic Character → Series/IP mapping** via the `ips` column, and smart SFW/NSFW rating inference.
  * Automatically prunes unused `embedding` / `logits` ONNX outputs during FP16 conversion so DirectML GPU runs at full speed (~3.8 FPS, 606 MB) without falling back to CPU, with official `min_char_threshold = 0.85` calibration.
* **🌟 Camie Tagger v2 (`Camais03/camie-tagger-v2`) (`config.py`, `tagger.py`, `workers.py`)**:
  * Added Camie Tagger v2 supporting **70,527 tags** via JSON metadata (`camie-tagger-v2-metadata.json`), 512×512 ImageNet-normalized NCHW preprocessing, `refined_predictions` cross-attention output selection, normalized ratings (`rating_sensitive` → `sensitive`), and `min_char_threshold = 0.50` calibration (~14.9 FPS on RX 6800 DirectML).
* **🌌 All Best Model in One (`all-best-ensemble`) (`config.py`, `tagger.py`, `workers.py`, `ai_tag_dialog.py`)**:
  * Added heterogeneous 3-in-1 ensemble combining `WD v3 EVA02-Large` + `PixAI Tagger v0.9` + `Camie Tagger v2` using single-decode OpenCV multi-tensor generation (`decode_image_cv2_multi`), cross-vocabulary Union + Consensus Boost fusion, explicit rating head priority, and automatic VRAM micro-batch capping (`Batch <= 4`) to prevent Shared RAM spillover.

### Fixed & Optimized
* **Comprehensive Memory / Handle / Socket Leak Hardening (`download_dialog.py`, `ai_tag_dialog.py`, `lightbox_viewer.py`, `components.py`, `database.py`, `danbooru_api.py`, `tagger.py`, `workers.py`)**:
  * Added `WA_DeleteOnClose` on `MinimizableDialog`, capped log buffers to 2,000 blocks in `PixivDownloadDialog` and `AiTagDialog`, added `_cleanup_resources()` in `LightboxViewerDialog`, `WD14Tagger.unload()`, `requests.Session` HTTP pooling, and `try/finally` SQLite/HTTP/PIL cleanup across the codebase.
* **AI Model Updater & Post-Processing Polish (`tagger.py`, `ai_tag_dialog.py`)**:
  * Fixed `force_redownload` flow when confirming a Hugging Face model update, fixed `btn_download_model` staying disabled after switching models post-download, closed `requests.head` handles cleanly, cancelled active download threads on dialog close, and removed redundant `0.20` threshold floor in `_extract_tags_from_probs` (~5× faster post-processing on 70k-tag models).

---

## [Version 2.4.0-V.32] - 2026-11-02

### Added (Security Hardening, Native `.mp4` Ugoira, Favorites, Duplicate Finder & Dataset Exporter)
* **Flagship AI Tagger Models & Ultra Ensemble (`config.py`, `tagger.py`, `ai_tag_dialog.py`, `workers.py`)**:
  * Added **`WD v3 - EVA02-Large` (`SmilingWolf/wd-eva02-large-tagger-v3`)**: Flagship ~300M parameter model recognized as the highest-accuracy anime tagger in the community, excelling in subtle character attributes, rare characters, and complex scenes with zero tag noise.
  * Added **`WD v3 - ViT-Large` (`SmilingWolf/wd-vit-large-tagger-v3`)**: Large Vision Transformer architecture providing rich attention mapping across intricate backgrounds and diverse illustration styles.
  * Added **`WD v3 - Ultra Ensemble` (`wd-v3-ultra-ensemble`)**: A powerhouse 3-in-1 ensemble combining `EVA02-Large` (transformer), `SwinV2` (hierarchical transformer), and `ConvNeXt` (convolutional network) via soft-voting probability averaging for unmatched reliability.
  * Added **🔍 Re-scan Unknown Characters Option (`ai_tag_dialog.py`, `workers.py`)**: Dedicated checkbox allowing users to specifically re-evaluate previously tagged artworks that still lack recognized character tags (`category = 4`), automatically skipping known characters while applying the new AI model to uncover missed characters.
* **Native `.mp4` Ugoira Video Conversion (`workers.py`)**:
  * Upgraded `PixivDownloaderWorker.process_ugoira` (and pre-emptive skip checks across `ILLUST`, `ARTIST`, and `BOOKMARK` modes) to compile downloaded Pixiv Ugoira ZIP frames and variable per-frame delays directly into high-efficiency `.mp4` video files via OpenCV (`convert_frames_to_mp4`).
  * Eliminates 256-color GIF quantization artifacts, preserves full 24-bit color fidelity, reduces output file sizes by 70–85%, supports Unicode destination paths on Windows via temporary staging, and automatically pads odd dimensions `(w + w % 2, h + h % 2)` for H.264/MPEG-4 hardware decoder compatibility (with automatic fallback to `.gif` if OpenCV is unavailable).
* **Security & Privacy Hardening (`config.py`, `utils.py`, `tagger.py`, `lightbox_viewer.py`, `ai_tag_dialog.py`, `main.py`)**:
  * **Windows DPAPI Credential Encryption**: Implemented `encrypt_secret()` and `decrypt_secret()` in `config.py` using native Windows `CryptProtectData` / `CryptUnprotectData` (`crypt32.dll`). Sensitive credentials (`pixiv_cookie` and `danbooru_api_key`) are now automatically encrypted at rest in `config.json`.
  * **Thread-Safe Atomic Configuration (`load_app_config`, `update_app_config`)**: All reads and writes to `config.json` are now synchronized with a re-entrant lock and written atomically via `.tmp` + `os.replace`, preventing lost settings or JSON corruption during concurrent UI/worker updates.
  * **Ugoira Zip Bomb & Memory Exhaustion Shield**: Enforced `MAX_UGOIRA_FRAME_BYTES` (35 MB/frame), `MAX_UGOIRA_TOTAL_BYTES` (350 MB/archive), and `MAX_UGOIRA_FRAMES` (2,000 frames) across `PixivDownloaderWorker`, `LightboxViewerDialog.load_ugoira_frames`, and `utils.load_media_thumbnail`.
  * **HTML Injection Protection (`html.escape`)**: Escaped untrusted filenames, artist names, and tag names before rendering in `QLabel` and `QTextEdit` across `main.py`, `lightbox_viewer.py`, and `ai_tag_dialog.py`.
  * **Model Download Size Verification**: Added strict `downloaded == total_size` verification in `WD14Tagger.download_models()` before renaming `.download` temporary files to prevent corrupted ONNX model loads on dropped connections.
* **⭐ Favorites & Custom Manual Tagging System (`database.py`, `lightbox_viewer.py`, `main.py`, `query_parser.py`)**:
  * Added `toggle_file_favorite()`, `is_file_favorite()`, `add_custom_file_tag()`, and `remove_file_tag()` in `database.py` (using `category = 2` for custom tags and `__favorite__` marker, preserved across AI Tagger Full Re-scans).
  * Added `⭐ Favorite` toggle button (shortcut `S`) and custom tag input box (`+ tag_name`) in `LightboxViewerDialog`, plus right-click context menu favorite toggling in gallery views and a top toolbar `⭐ Favorites` quick filter button.
  * Added `is:fav` / `is:favorite` support in `query_parser.py` and `StreamScanner`.
* **🔍 Duplicate & Similar Artwork Finder (`utils.py`, `workers.py`, `components.py`, `dashboard_dialog.py`, `main.py`)**:
  * Added 64-bit Difference Perceptual Hash (`compute_dhash`, `hamming_distance_hex`) in `utils.py` and `dhash` column migration on `file_index` in `database.py`.
  * Added `DuplicateScannerWorker` and `DuplicateFinderDialog` to scan the library for exact and near-duplicate artworks (configurable Hamming distance threshold `0–10`) with one-click filter preview in the main gallery.
* **📦 One-Click LoRA / Kohya_ss Dataset Exporter (`workers.py`, `components.py`, `dashboard_dialog.py`, `main.py`)**:
  * Added `DatasetExportWorker` and `DatasetExporterDialog` to export any search query (e.g. `char:hatsune_miku rating:sfw`) into a destination directory with copied images and matching `.txt` caption files (`activation_prefix, character_tags, series_tags, general_tags`) and optional Strict SFW safety filtering.
* **⚡ AI Hardware Accelerator Expansion & Dynamic Batch Selector (`tagger.py`, `ai_tag_dialog.py`, `workers.py`, `utils.py`)**:
  * Added `OpenVINOExecutionProvider` and `QNNExecutionProvider` detection alongside `DmlExecutionProvider` and `CUDAExecutionProvider` in `WD14Tagger`, plus NPU hardware detection in `utils.detect_ai_accelerators()`.
  * Added configurable Batch Size selector (`Batch = 4 / 8 / 16 / 32`) in `AiTagDialog` to scale from 2 GB integrated GPUs to 24 GB flagship GPUs.

### Fixed & Optimized
* **Critical SQLite Connection & Handle Leak on QThreadPool (`workers.py`, `tests/test_ai_tagger.py`)**:
  * Fixed massive handle (343,000+ handles) and commit charge (49.5 GB virtual memory exhaustion) leak caused by `get_thread_local_conn()`. On PyQt6 `QThreadPool` worker threads, Python's thread state (`PyThreadState`) is wiped on every `QRunnable.run()` invocation, causing `threading.local()` attributes to reset every time. As a result, background prefetchers and thumbnail workers opened a brand-new `sqlite3.connect()` on every iteration (~16 new connections/sec) which were held alive indefinitely in `_all_thread_conns`.
  * Replaced `threading.local()` with `(threading.get_ident(), db_file)` dictionary keying (`_conns_by_thread`), allowing persistent OS threads in `QThreadPool` to properly reuse their cached connections. Connections and file handles now remain strictly bounded across long-running scans. Added automated regression test `TestThreadLocalConnLeak`.
* **OpenCV Alpha Channel Black-Background Bug in AI Tagger (`workers.py`)**:
  * Fixed critical accuracy bug in `AiTaggingWorker` where `cv2.imdecode(..., cv2.IMREAD_COLOR)` stripped the alpha channel of transparent PNGs and turned transparent regions pitch black `(0, 0, 0)` instead of white `(255, 255, 255)`, causing WD14/WDv3 models to mispredict `black_background` / `dark` tags and miss character features. Implemented `decode_image_cv2_for_wd14()` using `IMREAD_UNCHANGED` with fast vectorized white-background alpha compositing, 2D grayscale handling, and dynamic `input_dtype`/`input_shape` support.
* **Qt Deleted C++ Object `RuntimeError` Crash Fix (`utils.py`, `workers.py`, `main.py`, `lightbox_viewer.py`)**:
  * Eliminated `RuntimeError: wrapped C/C++ object of type QPushButton / WorkerSignals has been deleted` (logged in `error.log`) by introducing `safe_single_shot()` in `utils.py` and `_safe_emit()` in `workers.py`.
* **`artist:` Search Query Resolution & B-Tree Index Optimization (`query_parser.py`, `workers.py`)**:
  * Fixed bug where `artist:name` tokens were parsed into `SearchQuery` but never resolved against the `artists` table or `file_index`. Implemented `_resolve_artist_paths()` in `query_parser.py` and `StreamScanner`.
  * Optimized `_query_tag_paths_smart()` in `query_parser.py` to perform an O(log N) exact B-Tree index seek (`WHERE tag_name = ?`) on `idx_tag_name` first before falling back to `LIKE` substring matching, dramatically accelerating multi-tag queries on 7.7M+ tag rows.
* **Orphaned Database Rows & >100% Dashboard Coverage Fix (`database.py`, `workers.py`)**:
  * Added `cleanup_orphaned_records()` to purge orphaned rows in `file_tags` and `file_thumbnails` when files/folders are deleted during `FolderCacheScanner` Quick Sync or `DatabaseOptimizerWorker` (`VACUUM`).
  * Bounded `tagged_files` and `nsfw_count` in `get_dashboard_analytics()` against active `file_index` paths so AI Tagged coverage never exceeds 100%.
* **Detail View (`page_detail`) Viewport Lazy Loading & LRU Cache (`main.py`)**:
  * Replaced eager full-directory thumbnail loading in `load_detail_images()` with viewport-based lazy loading (`load_visible_detail_thumbnails`, `detail_scroll_timer`) and a bounded `detail_icon_cache` (`MAX_DETAIL_CACHE = 300`), preventing UI freezes when opening artist folders containing 1,000+ illustrations.
* **Clean SQLite WAL Shutdown & Console Stderr Preservation (`workers.py`, `main.py`)**:
  * Added `close_all_thread_local_conns()` to track and close all worker thread-local SQLite connections prior to `PRAGMA wal_checkpoint(TRUNCATE)` on shutdown and `VACUUM`.
  * Made C-level `stderr` redirection conditional on running `main.py` directly without `--console`/`--debug`, preserving console output during CLI debugging and `unittest` execution.
* **Test Suite Reorganization & Bootstrapper Upgrade (`tests/`, `run.bat`, `requirements.txt`)**:
  * Relocated all automated unit tests and test media (`test_ai_tagger.py`, `test_query_parser.py`, `test_ui_dialogs.py`, `test_video.mp4`) into a dedicated `tests/` directory (`42/42` tests passing).
  * Upgraded `run.bat` with UTF-8 codepage (`chcp 65001`), `.venv`/`venv` awareness in `--console` mode, and a new `run.bat --test` (`-t`) command to execute the entire unit test suite.

---

## [Version 2.3.4-V.31.2] - 2026-10-09

### Added & Improved (Danbooru API Engine & Artist Resolver Overhaul)
* **Full Danbooru API Integration (Powered by DanbuDL Engine) (`danbooru_api.py`, `workers.py`)**:
  * Adapted high-efficiency REST client from sibling project `DanbuDownloader` (`DanbuDL`).
  * **Standardized User-Agent**: Configured official User-Agent format `PixKura/{VERSION} (DanbuDL-Engine; ...)` adhering to Danbooru API guidelines.
  * **Automatic Credential Discovery**: Seamlessly detects and applies Danbooru API credentials from local `config.json` or fallback to sibling `DanbuDownloader/config.json`.
  * **Thread-Safe Rate Limiting & Connection Pooling**: Utilizes shared `requests.Session()` with mutex-locked polite pacing (~0.8s), preventing concurrent threads from triggering HTTP 429 throttling.
  * **Exponential Backoff**: Resilient retry loop parsing Danbooru's `Retry-After` header and handling transient 5xx server errors.
  * **Exact URL Boundary Matching**: Enforces strict regex validation on returned artist profile URLs (`pixiv.net/(?:users|fanbox/creator|u)/{aid}`) to prevent ID prefix collisions (e.g. short ID 11 matching 115734584).
  * **Optimized Payload**: Queries minimal attributes (`only=id,name,other_names,urls`) to drastically cut payload size and response latency.

* **Permanent Resolution for Deleted Accounts & Name Update Loop (`workers.py`, `main.py`)**:
  * Solved the perpetual 88-artist update loop: Detects when accounts have officially left Pixiv (HTTP 404 / `"User has left pixiv"`) with no Booru records, saving them as `[Deleted User]` in `pixiv_artists.db`.
  * Subsequent scans skip deleted accounts, allowing "Update Names" to reach 100% completion cleanly.
  * Real-time UI updates: Displays `[Deleted User] (ID)` immediately in the folder list view.

* **High-Resolution Artist Avatar Auto-Fetch (`workers.py`, `main.py`)**:
  * Automatically retrieves artist profile avatars (`imageBig`) directly from Pixiv during name resolution, storing the image blob into `artists.profile_blob` and overlaying it on folder cover collages.

* **Single-Folder Context Menu Name Updater (`main.py`)**:
  * Added `🔄 Update Artist Name (ค้นหาชื่อศิลปิน)` to the folder right-click context menu, enabling instant individual name and avatar refreshes.

* **Updated Configuration Template (`config.json.example`)**:
  * Added `lightbox_bg_mode`, `danbooru_username`, and `danbooru_api_key` to the configuration template for full out-of-the-box reference.

---

## [Version 2.3.3-V.31.1] - 2026-10-08

### Added & Improved (Transparent PNG & Line Art Rendering Overhaul)
* **Smart Luminance-Based Background Engine (`lightbox_viewer.py`)**:
  * Fixed critical usability issue where black line art and sketch illustrations on transparent backgrounds (e.g. `70151194_p11 - Wendy Marvell 147.png`) were virtually invisible when rendered against the viewer's dark gray (`#0c0c0e`) background.
  * Added **Streamlined Background Canvas Selector** (`combo_bg`) in Lightbox Viewer with 3 intuitive modes:
    * `✨ BG: Auto`: **Smart AI Luminance Analysis**. Analyzes visible pixels in milliseconds — automatically chooses a pristine **White Canvas** for dark/black line drawings and manga pages, and retains **Dark Canvas** for opaque illustrations and bright/white artworks.
    * `⚪ BG: White`: Clean pure white canvas (`#ffffff`), rendering sketches and manga line arts like real printed paper.
    * `⬛ BG: Dark`: Classic dark canvas (`#0c0c0e`).
  * **Interactive Keyboard Shortcut (`B` / `Ctrl+B`)**: Instant one-key cycling between `Auto` ➔ `White Canvas` ➔ `Dark Canvas` with real-time floating on-screen HUD toast badge feedback.
  * **Preference Persistence**: User's chosen background mode is automatically saved in `config.json` (`lightbox_bg_mode`).
  * **Artwork Frame Boundary**: Added subtle 1px border framing around the active artwork canvas so users can clearly distinguish the artwork edges from the application window.

* **Alpha-Composited Thumbnail Generation (`utils.py`, `workers.py`)**:
  * Implemented `make_thumbnail_rgb()` in `utils.py`: Safely composites transparent images (RGBA, LA, paletted with alpha) onto a clean White (or Dark for bright lines) background before converting to RGB JPEG for SQLite caching.
  * Completely eliminates the bug where Pillow's default `.convert('RGB')` dropped the alpha channel and turned transparent line art images into completely pitch black squares in the gallery grid.
  * Integrated across `ForegroundThumbnailWorker`, `BackgroundThumbnailPreloader`, and folder collage compositing.
* **Instant AI Tagger Dialog Startup Optimization (`ai_tag_dialog.py`, `utils.py`, `database.py`)**:
  * **12x Speedup (from ~4.0s delay down to ~0.3s instant pop-up)** when opening the AI Tagger dialog from the main window.
  * **Direct Win32 API Hardware Drive Query (`utils.py`)**: Replaced slow synchronous PowerShell subprocesses (`Get-Partition` & `Get-PhysicalDisk` taking ~2,000 ms) with native Windows `DeviceIoControl` (`StorageDeviceSeekPenaltyProperty` via `ctypes` taking < 0.1 ms).
  * **Asynchronous Database Aggregation (`ai_tag_dialog.py`, `database.py`)**: Moved heavy `COUNT(DISTINCT)` tag statistics queries across 7.7+ million database rows to background thread pool (`TagStatsWorker` via `QRunnable`) with a 60-second in-memory cache, completely removing UI thread freeze upon dialog initialization.


---

## [Version 2.3.2-V.31] - 2026-10-04

### Added
* **Project Rebranding to PixKura (蔵) by Kurito**:
  * Officially rebranded the project from 'Pixiv Manager' to **PixKura (蔵)** to establish a unique identity, celebrate the author **Kurito**, align with the **P** & **K** icon monogram, and ensure full trademark safety on GitHub.
* **Universal Minimizable Dialogs Architecture (`MinimizableDialog`)**:
  * Introduced base class [MinimizableDialog](file:///d:/MyProject/test_pixiv/components.py) in `components.py` equipped with `WindowMinimizeButtonHint` and `WindowMaximizeButtonHint`.
  * Applied across all 5 application dialogs:
    * `PixivDownloadDialog` ([download_dialog.py](file:///d:/MyProject/test_pixiv/download_dialog.py))
    * `AiTagDialog` ([ai_tag_dialog.py](file:///d:/MyProject/test_pixiv/ai_tag_dialog.py))
    * `DashboardDialog` ([dashboard_dialog.py](file:///d:/MyProject/test_pixiv/dashboard_dialog.py))
    * `SearchHelpDialog` ([components.py](file:///d:/MyProject/test_pixiv/components.py))
    * `LightboxViewerDialog` ([lightbox_viewer.py](file:///d:/MyProject/test_pixiv/lightbox_viewer.py))
  * **Two-Way Taskbar Synchronization**:
    * Clicking the **Minimize `[-]`** button on any dialog immediately minimizes both the dialog and the parent `QMainWindow`, cleanly sending the entire application to the Windows Taskbar so users can freely work on other tasks while long downloads or AI taggings run.
    * Restoring the app from the Windows Taskbar automatically restores the main window and re-activates the active dialog directly in front.

### Fixed & Improved (Pixiv Download Manager)
* **Accurate Cancel State & Lifecycle Management**:
  * Fixed critical bug where cancelling a download in Illust, Artist, or Bookmark mode incorrectly reported `"Download completed successfully!"` and completed the progress bar.
  * Now properly displays `"Download Cancelled"` information dialog and preserves download status without false success popups.
* **Corrupt/Partial File Prevention**:
  * Re-engineered `download_image` to automatically delete incomplete 0-byte or partially downloaded image files if interrupted or cancelled by the user.
* **Instant Cancellation Response (`interruptible_sleep`)**:
  * Replaced blocking `time.sleep` calls with `interruptible_sleep`, allowing Cancel requests to abort immediately (<0.3s) even during 15–30s human-like session breaks.
* **Pixiv URL Auto-Extraction & Smart Mode Detection**:
  * `Target ID` now accepts full Pixiv URLs (e.g. `https://www.pixiv.net/artworks/76691698`, `https://www.pixiv.net/users/7819951`), automatically parsing the numeric ID and switching between Illust and Artist modes seamlessly.
* **UI Controls Locking During Download**:
  * Automatically locks mode radio buttons, ID inputs, bookmark range, and browse controls during active downloads to prevent inconsistent UI states, restoring them cleanly upon finish or cancel.
* **Private Bookmarks Pre-validation**:
  * Prevents starting Private Bookmarks extraction without a `PHPSESSID` cookie, alerting the user immediately instead of failing halfway with Pixiv API errors.
* **R-18 Detection & Skip Logging in Gallery/Bookmark Modes**:
  * Added explicit log messages when R-18 artworks are skipped due to missing `PHPSESSID` cookie, eliminating confusion about missing files.
* **Artist Mode Descending Sort**:
  * Sorted artist works descending by ID (newest to oldest) so max download limits capture the artist's latest creations first.
* **R-18 Ugoira Animation 404 Fix**:
  * Fixed 404 error when downloading R-18 animated illustrations by injecting session cookie headers into metadata queries, enabling seamless ugoira zip retrieval and GIF conversion.
* **Cookie Input UI & Auto-Persistence**:
  * Enabled the `PHPSESSID` cookie input across Illust and Artist modes for restricted content access, and automatically saves the cookie into `config.json` upon initiating downloads.
* **Network Resilience**:
  * Increased API call timeouts from 5s to 15s across all metadata endpoints.
* **GitHub Repository Preparation & Cross-Platform Support**:
  * Created `config.json.example` template and updated `.gitignore` to safeguard against committing the 5.8 GB database, large AI models, and sensitive personal cookies.
  * Added non-Windows fallback for `onnxruntime` in `requirements.txt` to support Linux and macOS environments.

---

## [Version 2.3.1-V.30] - 2026-09-27

### Added
* **Full Boolean Logic Query Engine (`AND`, `OR`, `NOT`, `NOR`)**:
  * **Conjunction Operators (`AND`, `&&`)**: Full support for explicit `AND` and `&&` keywords (e.g. `tag:crossed_legs AND tag:toes`, `1girl && barefoot`) alongside default whitespace conjunction, preventing `and` from being misinterpreted as a plain keyword.
  * **Exclusion & Negation (`NOT`, `!`, `-`)**: Full support for standalone `NOT` (e.g. `tag:swimsuit NOT tag:glasses`, `solo NOT glasses`) and exclamation mark `!` prefix (e.g. `solo !glasses`), complementing the existing `-` negation syntax.
  * **Neither / Nor Operator (`NOR`)**: Native support for `NOR` boolean logic ($A \text{ NOR } B \equiv \text{NOT } A \land \text{NOT } B$, e.g. `cat_ears NOR dog_ears` or `tag:a NOR tag:b`), automatically excluding both tags simultaneously.
  * **Advanced Multi-Group `OR` & `||`**: Enhanced `OR` operator to properly strip prefixes (`tag:cat_ears OR tag:dog_ears`), chain multi-term alternatives (`a OR b OR c`), and support `||` syntax.
  * **Standalone Pure Negation Queries**: Fixed database path resolution when searching only exclusion tags (e.g. `-glasses`, `NOT swimsuit`, `cat_ears NOR dog_ears`), accurately subtracting exclusions from all scanned files without returning empty sets.
* **Lightbox Viewer Sizing Modes & Stability Overhaul (`lightbox_viewer.py`)**:
  * **Zero Window Overflow (`paintEvent` Architecture)**: Re-engineered `ZoomableImageLabel` to inherit from `QWidget` using custom `paintEvent` (`QPainter`) with a fixed `sizeHint`, completely eliminating the critical bug where `QLabel.setPixmap` expanded the parent `QDialog` beyond screen boundaries and locked zoom out.
  * **Sizing Mode ComboBox (`combo_scale`)**: Added top-bar dropdown selector supporting 3 viewing modes:
    * `🔍 Fit to Window`: Scales image to fit cleanly within the viewport while preserving full aspect ratio.
    * `📐 Fill / Cover`: Expands image to cover the entire viewport without letterboxing, centered with pan capability.
    * `🎯 Actual Size (1:1)`: Maps 1 image pixel to 1 screen pixel for 100% native clarity.
  * **Live Zoom Synchronization**: Automatically updates the dropdown to `🔍 Zoom: XX%` during manual wheel zooming.
  * **Persistent View Mode**: Remembers the selected sizing mode (`Fit`, `Fill`, or `Actual Size`) when navigating through images with `⟨` Prev / `⟩` Next.
  * **Smooth Pan & Cursor-Anchored Wheel Zoom**: Smooth mouse wheel zooming anchored directly to the cursor coordinate, with viewport bounds clamping and draggable panning.
  * **Quick Keyboard Shortcuts**: Added `1` (Fit), `2` (Fill), `3` (Actual Size), `+`/`=` (Zoom in), `-` (Zoom out), `0`/`R` (Reset to Fit), and `F` (Fullscreen).
* **Automated Test Suites**:
  * Expanded `test_query_parser.py`: Comprehensive test cases for `AND`, `OR`, `NOT`, and `NOR` operators (8/8 tests passing).
  * Expanded `test_ui_dialogs.py`: Automated tests for `combo_scale` view modes, fixed sizeHint stability, and zoom calculations (4/4 tests passing).

---

## [Version 2.3.0-V.29] - 2026-09-26

### Added
* **Danbooru Boolean Multi-Tag Query Engine (`query_parser.py`)**:
  * Full Danbooru-style boolean syntax support: `AND` (spaces), `OR` operators, and `-negation` (e.g. `solo 1girl swimsuit -glasses`, `cat_ears OR dog_ears`).
  * Prefix search syntax: `char:`, `series:`, `artist:`, `tag:`, `type:` (`gif`, `video`, `png`, `ugoira`), and `size:` (`>5mb`, `<1mb`).
  * Dual keyword matching: Plain keywords seamlessly match against both image filenames AND AI Danbooru tags.
  * Ultra-fast sub-second index query execution (`resolve_matching_paths`) across 2.45+ million database rows (< 10ms).
* **Strict Content Safety & Rating Filter (Colab-Proof)**:
  * Dedicated toolbar Safety dropdown: `All (ทั้งหมด)`, `🟢 SFW Only (ปลอดภัย / ไม่โป๊)`, `🔞 NSFW Only (18+ / ผู้ใหญ่)`, `⚠️ Sensitive / Ecchi`, `🔞 Questionable`, and `🔞 Explicit`.
  * Hybrid classification algorithm cross-referencing AI tagger rating categories (5, 9) and explicit NSFW anatomical keywords (`nude`, `nipples`, `sex`, etc.) with verified 0% overlap between SFW and NSFW, strictly preventing 18+ images from leaking into Google Colab LoRA training datasets.
  * Direct query syntax integration: `rating:sfw`, `rating:nsfw`, `is:sfw`, `is:ecchi`.
* **Search Syntax Guide & Quick-Try Modal (`❓ Help`)**:
  * Added `SearchHelpDialog` in `components.py` with modern dark-mode layout, comprehensive syntax documentation, and operator cheat sheets.
  * Interactive clickable quick-try example pills (`🛡️ SFW Only`, `🔞 NSFW Only`, `👗 Swimsuit -Glasses`, `👤 Miku SFW`, `🎬 GIF Only`, `📦 Large (>5MB)`) that immediately populate the search bar and filter results.
* **Visual Dashboard & Interactive Tag Cloud (`dashboard_dialog.py`)**:
  * New `📊 Dashboard` button on the top toolbar styled with indigo accent theme.
  * Library Overview KPI Cards: Total Artworks, Artist Folders, AI Tagged coverage %, SFW safe count, and NSFW adult count.
  * Color-coded Safety Ratio visual progress bar (Green for SFW vs Red for NSFW).
  * 25-character Leaderboard with relative frequency progress bars and 1-click search filtering.
  * Top Series & Franchises ranking with instant filter clicks.
  * Interactive Tag Cloud displaying 60 top Danbooru tags with hot tags highlighted in vibrant amber/red gradients.
* **In-App Lightbox / Fast Image Viewer (`lightbox_viewer.py`)**:
  * Instant double-click preview directly inside the application with 0ms lag, replacing slow external viewer launches.
  * Smooth zoom up to 500% via mouse scroll wheel, click-and-drag panning, and 100% zoom toggle.
  * Keyboard rapid photo cycling using `Left`/`Right` arrow keys, `A`/`D` keys, and `Space`.
  * Collapsible AI Metadata sidebar showing file dimensions, file size, rating badges, detected characters (with confidence %), series, tags, and one-click `📋 Copy All Tags` action for LoRA training prompts.
  * Quick action buttons for `📂 Open in Explorer` and fallback to external Windows Photos.
* **Automated Test Suites**:
  * Added `test_query_parser.py`: Unit tests for boolean parsing, prefixes, and zero-overlap SFW/NSFW database queries.
  * Added `test_ui_dialogs.py`: Unit tests for Dashboard analytics calculation, Lightbox viewer, and Search Help dialogs. (Total 28/28 tests passing).

---

## [Version 2.2.0-V.28] - 2026-08-23
* Integrated local anime vision AI tagger supporting WD14 Tagger (v1.4) and WD Tagger v3 Series (ConvNeXt, ViT, SwinV2) by SmilingWolf with DirectML GPU, FP16, and Batch=16 inference.

## [Version 2.1.0-V.27] - 2026-08-17
* Implemented Viewport-Based Icon Management (92% RAM reduction), Smooth Lookahead Overscan Buffer, and Bounded LRU Caches.

## [Version 2.0.0-V.26] - 2026-07-09
* Replaced `QListWidget` with MVC `QListView` + `ThumbnailListModel` and added thread-local SQLite connection pooling.

## [Version 1.0.0-V.25] - 2026-07-01
* Added Account-Safe Stealth Downloader Tool, Dark Mode QSS Stylesheet, and Parallel Background Preloading.

## [Version 0.9.0-V.24] - Historical Baseline
* Initial implementation of the Pixiv Manager app.
