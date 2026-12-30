<div align="left">

<img src="icon.jpg" alt="PixKura Logo" width="130" style="border-radius: 24px;">

# PixKura (蔵) — Version 2.8.0-V.36
### *by Kurito*

**A high-performance, memory-efficient desktop illustration vault, account-safe downloader & AI tag classifier for Pixiv artworks.**

[![Python](https://img.shields.io/badge/Python-3.9%20%7C%203.10%20%7C%203.11%20%7C%203.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![PyQt6](https://img.shields.io/badge/GUI-PyQt6-41CD52?logo=qt&logoColor=white)](https://riverbankcomputing.com/software/pyqt/)
[![DirectML](https://img.shields.io/badge/AI%20Inference-DirectML%20%7C%20OpenVINO%20%7C%20QNN-0078D7?logo=windows&logoColor=white)](https://github.com/microsoft/DirectML)
[![License](https://img.shields.io/badge/License-Custom%20NC--SA%201.0-orange.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)](#installation--setup)

[Screenshots](#screenshots) • [Key Features](#key-features) • [Architecture](#system-architecture--technical-workflow) • [Installation & Setup](#installation--setup) • [File Structure](#file-structure) • [Changelog](CHANGELOG.md) • [Future Roadmap](future_plan.md) • [Disclaimer](#disclaimer)

---
</div>

**PixKura (蔵)** is a high-performance desktop application built in Python and PyQt6. Designed as an art vault (*Kura - 蔵*) by Kurito, it allows users to browse, index, manage, tag, download, deduplicate, export datasets, and search massive locally downloaded Pixiv artwork collections. By leveraging an SQLite database cache, viewport-based lazy loading, an asynchronous background processing engine, and a DirectML/OpenVINO/QNN-accelerated local Vision AI inference engine, PixKura smoothly indexes and classifies libraries containing hundreds of thousands of files with maximum hardware efficiency.

## Screenshots

### Main Library Vault (Smart Adaptive Folder Covers & Virtual Grid)
<p align="center">
  <img src="docs/screenshots/main_gallery.png" alt="PixKura Main Library Vault" width="880">
</p>

### All Files View (SFW Lock, Filter Chips & Quick Inspector) & All Animate View
| All Files View (`🛡️ SFW Only` • Filter Chips • Quick Inspector) | All Animate View (`▶` MP4 Ugoira • `GIF` • `ZIP` Badges) |
| :---: | :---: |
| <img src="docs/screenshots/all_files_view.png" alt="PixKura All Files View with Quick Inspector" width="430"> | <img src="docs/screenshots/animate_view.png" alt="PixKura All Animate View" width="430"> |

### Lightbox Viewer (Real-Pixel Zoom, Filmstrip Media Badges & Clickable Tag Chips)
<p align="center">
  <img src="docs/screenshots/lightbox_viewer.png" alt="PixKura Lightbox Viewer" width="880">
</p>

### 4-Tab Library Visual Dashboard & Multi-Tag Query Builder
<p align="center">
  <img src="docs/screenshots/dashboard_analytics.png" alt="PixKura Library Visual Dashboard" width="840">
</p>

### 3-Tab AI & Booru Tag Scanner (4-Lane Parallel Cascade + Speed Duo 2-in-1)
<p align="center">
  <img src="docs/screenshots/ai_tag_scanner.png" alt="PixKura AI & Booru Tag Scanner" width="800">
</p>

### Account-Safe Pixiv Download Manager (Single Download & Batch Queue)
| Single Download (`Auto-Abort 429/403/401` + `0ms` Auto-Tag) | Batch Queue (`หลายลิงก์` • `Max/Target` • Safe Breaks) |
| :---: | :---: |
| <img src="docs/screenshots/download_manager.png" alt="PixKura Pixiv Download Manager" width="430"> | <img src="docs/screenshots/download_batch_queue.png" alt="PixKura Batch Queue Mode" width="430"> |

### Built-in Tools & Library Utilities (`🧰 Tools ▾`)
| 🔍 Duplicate Finder (`64-bit dHash`) | 📦 LoRA Dataset Exporter (SFW Guard) | 📂 Relocate Library Path (Atomic DB) |
| :---: | :---: | :---: |
| <img src="docs/screenshots/duplicate_finder.png" alt="Duplicate Finder" width="280"> | <img src="docs/screenshots/dataset_exporter.png" alt="LoRA Dataset Exporter" width="280"> | <img src="docs/screenshots/relocate_library.png" alt="Relocate Library Path" width="280"> |

---

## Key Features

### 0. Modern Gallery UI, Lightbox, Dashboard & Account-Safe Downloader Overhaul (V.34)
* **⚡ `O(1)` 201 FPS `VirtualGridView` + Smooth Thumbnail Zoom (`120px – 320px`)**: Replaced `QListView(IconMode)` with a custom math-based virtualized gallery grid (`VirtualGridView` + `ThumbnailItemDelegate`), delivering buttery-smooth continuous zooming (`Ctrl + Scroll` or status-bar slider) and instant scrolling even across **277,000+ artworks** with clean 2-line wrapped filenames.
* **🎨 Smart Adaptive Folder Covers (`1 / 2 / 3 / 4+` Layout) + Live Viewport Upgrade**: Eliminates empty dark quadrants on artist folders with fewer than 4 artworks — renders full-bleed `240×240` for 1 image, 2-column split for 2 images, hero + 2 stacked right for 3 images, and a crisp 2×2 mosaic with 2px dividers for 4+ images, with seamless live viewport auto-upgrading for legacy covers as you scroll.
* **🧰 Decluttered Toolbar + Mutually Exclusive `🛡️ SFW` & `🔞 NSFW` 1-Click Toggles**: Consolidates maintenance actions (`Rescan`, `Update Artist Names`, `Randomize Covers`, `Find Duplicates`, `Export LoRA Dataset`, `Optimize Database (VACUUM)`, and `Relocate Library Path...`) into a sleek `🧰 Tools ▾` dropdown, paired with instant emerald `🛡️ SFW Only` and crimson `🔞 NSFW Only` toggles.
* **🏷️ Removable Active Filter Chips & Collapsible Quick Inspector Drawer (`Ctrl+I`)**: Displays color-coded removable filter pills directly beneath the Search bar, plus a collapsible right-side `QuickInspectorPanel` with artwork preview, dimensions/size, safety badge, clickable tag chips, and 1-click `⭐ Fav` / `🔍 Lightbox` / `📂 Folder` actions.
* **🖼️ Modernized Lightbox Viewer (Real-Pixel Zoom, Filmstrip & Media Badges)**: True-pixel zoom (`5%–1600%`, `100% == 1:1 Actual`), cursor-pinned wheel zoom & smart double-click (`Fit ↔ 1:1`), edge-clamped panning, `90°` rotation (`Ctrl+R`), corner Minimap navigator, collapsible bottom Filmstrip with crisp **`▶` Video / `GIF` / `UGO` Ugoira badges**, background Next/Prev preloader, clickable Character/Series/General tag chips, custom tag deletion (`×`), `🌐 Pixiv` / `📋 Copy` / `▶ Slide` / `⛶ Fullscreen`, and focus-safe keyboard shortcuts.
* **📊 4-Tab Library Visual Dashboard + Multi-Tag Query Builder + Animated Loading Overlay**: Displays 5 clickable KPI cards (including Total Storage GB), a 3-color `SafetyRatioBar` (`General / Sensitive / NSFW`), 4 searchable tabs (`🏆 Characters & Series`, `🎨 Top Artists`, `☁️ Tag Cloud`, `💾 Storage & Health`), a **Multi-Tag Query Builder** basket (`Ctrl+Click` to combine tags), in-memory analytics caching, and a frosted animated loading overlay.
* **🛡️ Account-Safe Download Manager (`Auto-Abort 429/403/401` + Batch Queue)**: Dark gradient 2-tab UI (`📥 Single Download` + `📋 Batch Queue`) with an immediate HTTP `429 / 403 / 401` & JSON rate-limit **Circuit Breaker** that halts both single downloads and entire batch queues to protect your Pixiv account, strict `.pixiv.net`-only `PHPSESSID` cookie scoping, zero-waste disk skip before API calls, human-like randomized cooldown jitter + auto-breaks every 10 items, independent `Max/Target` limit per tab, and instant `0ms` offline auto-tagging.
* **📂 One-Click Library Path Relocation (`Relocate Library Path...`)**: Move your Pixiv archive to a new drive or PC and update `file_index`, `file_tags`, and `file_thumbnails` atomically in 1 click without losing any AI tags, favorites, or thumbnails.

### 0.5 Multi-Select, Copy & Dataset Export (V.35)
* **☑️ Multi-Select** in All Files / Photos / Animate / Artist Detail (`☑️ Select`, `Ctrl/Shift+Click`, `Ctrl+A`, `Esc`) with batch `⭐ Favorite`, `📁 Copy to Folder` (original files are never modified) and `📦 Export Dataset (+ .txt)`.
* **Dataset Exporter** supports 5 rating levels (SFW / General / Sensitive / NSFW / All) plus `char:` / `series:` / `tag:` filters; the selected rating can never be bypassed by query text.
* **Safer scanning**: if the library drive is offline or the folder is missing, PixKura keeps your index, tags and favorites untouched.
* **Post-V.35 polish**: selectable `Date Modified` / `Date Created` filter (with `st_birthtime` & `sort_mode` persistence), dual `Overall` / `Current Stage` AI Tagger progress bars with split Stage vs Tag lines, `pixiv_meta:` / `cjk:` / `cjk_series:` offline tagging & Stage 2 scoped katakana (`cjk_s:`), rating-only rescue, and a read-only `🩺 Check Corrupt Files...` tool with CSV export in `🧰 Tools ▾`.
* Verified by **93 automated unit tests** (`python -m unittest discover -s tests -p "test_*.py" -v` or `.\run.bat --test`).

### 0.6 Bilingual EN / TH Live Language Switching (V.36)
* **🌐 Full Live EN ↔ TH Switcher**: Toggle between **English (EN)** (default on fresh installs) and **ภาษาไทย (TH)** instantly with zero restart using the **`🌐 EN` / `🌐 TH`** pill button on the top toolbar or **`🧰 Tools ▾` → `🌐 Language`**, persisted automatically in `config.json`.
* **Complete UI & Worker Log Localization (`pixkura/core/i18n.py` + `locales/`)**: Pure-stdlib, lock-free thread-safe catalog (**938 keys**, 100% EN/TH key & placeholder parity) covering the Splash Launcher, Main Window, Quick Inspector, Tooltips, Search Help, Dataset Exporter, Duplicate Finder, Corrupt File Checker, Relocate Library, 4-Tab Dashboard, Lightbox Viewer, 3-Tab AI Tagger, 2-Tab Download Manager, Tagger model downloader, and all Worker console logs.
* **Language-Invariant Data Safety**: Real SQLite tags, `.txt` LoRA captions, search syntax (`char:`, `series:`, `artist:`, `tag:`, `rating:sfw`, `is:fav`), `"[Deleted User]"` DB records, `"SAFETY_ABORT"` prefixes, optimizer protocol signals (`"SUCCESS"` / `"ERROR:"`), CSV headers (`["path", "problem"]`), `QComboBox userData`, and standard technical terms remain untouched in both languages.

### 1. 3-Tier Parallel Master Tagging Cascade & Local GPU/NPU AI Engine (V.33)
* **True 3-Lane Parallel 3-Tier Cascade (`Danbooru || Pixiv || Local AI + Smart Filename`)**:
  * **Lane 1A (Danbooru Full Tags)**: Batch-fetches human-curated character, series, general, and rating tags (`60 Illust IDs / request`) with Smart Priority Ordering, optional DPAPI-encrypted `Danbooru Username + API Key` (`3×` faster), and persistent SQLite caching (`danbooru_tag_cache`).
  * **Lane 1B (Optional Gelbooru MD5 Fast Interceptor)**: When `Gelbooru User ID + API Key` are saved (DPAPI-encrypted in `config.json`), intercepts Danbooru misses by exact file MD5 hash (`~7 req/sec` across 3 keep-alive threads, well under Gelbooru's `10 req/sec` limit), classifies tags in `0ms` via the offline 63k Danbooru vocab, and resolves R-18 works before they ever need Pixiv!
  * **Lane 2 (Anonymous Pixiv Public API + Zero-Request Download Cache + Decoupled Normalizer)**: Reuses official Pixiv tags already cached during downloads (`0` extra requests), then runs a zero-cookie 2-stage sweep (**48-ID Artist Profile Batch** first → polite per-ID R-18 sweep) with unbounded `pixiv_queue` (zero backpressure on Danbooru), a **decoupled Lane 2B Pixiv Tag Normalizer (`Cascade-PixivNorm`)** so Pixiv HTTP fetching never pauses waiting for Danbooru Wiki translations, automatic **Deleted Artist 404 Fast-Skip** (`[Deleted User]` / HTTP 404 → straight to AI), **AIMD Adaptive Speed Probe** (`min_safe_mult=0.45`, ~90–100 req/min with automatic 429 ceiling lock & retry), plus optional **⚡ Fast Pixiv Batch-Only Mode**.
  * **Lane 3 (Local GPU/NPU AI + Offline 63k Vocab & Multilingual `EN / JP / CN / KO` Engine)**: Combines local neural tagging with a `0ms` offline 63,000+ Danbooru vocabulary, 4,000+ multi-word series matcher, multi-word `_(series)` base lookup (`Hu Tao` → `hu_tao_(genshin_impact)`), Ugoira resolution parser, Latin accent folding, Japanese/Chinese/Korean character & series extraction, series-scoped disambiguation, and automatic `OC` / `オリジナル` / `原创` / `자캐` → `original` tagging.
* **Next-Gen Multi-Model Registry & Heterogeneous Ensembles**:
  * **⚡ Speed Duo 2-in-1 (`speed-duo-ensemble`) [Recommended]**: Combines **`WD v3 ConvNeXt` (FP16 197 MB)** + **`Camie Tagger v2` (FP32 788 MB, 70,527 tags)** under `<1 GB` VRAM with Batch Cap `<= 8` and dual native Rating heads.
  * **🌌 All Best Model in One (`all-best-ensemble`)**: Heterogeneous 3-in-1 powerhouse combining `WD v3 EVA02-Large` + `PixAI Tagger v0.9` + `Camie Tagger v2` for final Unknown Character sweeps.
  * Full individual model support for **Camie Tagger v2 (70k tags)**, **PixAI Tagger v0.9 (13.4k tags + auto IP mapping)**, **WD Tagger v3 Series** (`ConvNeXt`, `ViT`, `SwinV2`, `EVA02-Large`, `ViT-Large`), **WD v3 Ensembles**, and **WD14 ConvNeXt v2**.
* **Calibrated Per-Model Confidence Presets (`Auto Recommended` / `Strict` / `Custom`)**: Automatically locks scientifically calibrated character & general thresholds per model/submodel (`WD v3 0.70`, `Camie v2 0.78`, `PixAI v0.9 0.85`) and enforces FP32 safety on `allow_fp16=False` architectures.
* **One-Click Database Backup & Tag Reset**: Safely creates verified full SQLite snapshots in `backups/` before clearing old AI tags while preserving user Favorites (`cat=10`) and Custom Tags (`cat=11`).
* **Universal GPU & NPU Acceleration + Alpha-Aware OpenCV Pipeline**: Native DirectX 12 (`DirectML`), `CUDA`, `OpenVINO`, and `QNN` acceleration, single-decode OpenCV multi-tensor preprocessing (`decode_image_cv2_multi`) with white-background RGBA compositing, adaptive HDD/SSD prefetching, and real-time stopwatch/FPS/ETA telemetry.

### 2. Curated Collections, Duplicate Finder & LoRA Dataset Exporter (V.32)
* **⭐ Favorites & Custom Manual Tags**:
  * Bookmark any artwork with a single click (`⭐ Favorite` button in Lightbox, keyboard shortcut `S`, or right-click context menu in gallery grids).
  * Add custom manual tags (`category=2`) directly in the Lightbox sidebar (`+ tag_name`) or filter favorites instantly via the toolbar `⭐ Favorites` button or `is:fav` / `is:favorite` query syntax.
* **🔍 Duplicate & Similar Artwork Finder (Perceptual dHash)**:
  * Computes 64-bit Difference Perceptual Hashes (`dHash`) across your library (`dhash` column in `file_index`) to detect exact duplicates, multi-folder copies, and resized variations using configurable Hamming distance thresholds (`0` to `10`).
* **📦 One-Click Dataset Exporter for LoRA / Kohya_ss / Google Colab**:
  * Exports any search query or character filter (with optional **Strict SFW Guard**) into a ready-to-train folder containing images alongside matching `.txt` caption files (`trigger_word, character, series, general_tags`).

### 3. Security & Privacy Hardening (V.32)
* **Windows DPAPI Credential Encryption**: Automatically encrypts sensitive credentials (`pixiv_cookie`, `danbooru_api_key`, and `gelbooru_api_key`) in `config.json` using Windows Data Protection API (`CryptProtectData` bound to your Windows user account) with atomic `.tmp` file replacement (`update_app_config`) to prevent race-condition corruption.
* **Zip Bomb & Memory Exhaustion Shield**: Enforces frame count and uncompressed byte limits (`MAX_UGOIRA_FRAME_BYTES`, `MAX_UGOIRA_TOTAL_BYTES`, `MAX_UGOIRA_FRAMES`) across Ugoira ZIP readers and Lightbox previews.
* **HTML Injection Sanitization & Model Download Verification**: Escapes untrusted filenames/tags in rich-text UI components (`html.escape`) and verifies exact byte length (`Content-Length`) before finalizing ONNX model downloads.

### 4. Universal Minimizable Dialogs Architecture (V.31+)
* **Unified `MinimizableDialog` Base Class**: All dialogs (`PixivDownloadDialog`, `AiTagDialog`, `DashboardDialog`, `SearchHelpDialog`, `LightboxViewerDialog`, `DatasetExporterDialog`, `DuplicateFinderDialog`) inherit standard window control hints (`WindowMinimizeButtonHint` and `WindowMaximizeButtonHint`).
* **Two-Way Windows Taskbar Synchronization**:
  * Clicking the **Minimize `[-]`** button on any active dialog immediately minimizes both the dialog and the parent `QMainWindow` simultaneously to the Windows Taskbar.
  * Restoring the application from the Windows Taskbar smoothly brings the main window and active dialog right back to the front.

### 5. Ultra-Low Memory & Fluid Scrolling Across All Views
* **Viewport-Based Icon Architecture (92% RAM Reduction)**: Replaced full-memory `QPixmap` instantiations with in-memory compressed raw byte storage (~10 KB per folder), slashing memory usage from **3,775 MB to ~303 MB** across Folder, File, and Detail views.
* **Smooth Lookahead Overscan Buffer**: Pre-renders items ahead (120 items below, 50 items above) to eliminate gray placeholder boxes during fast scrolling.
* **Bounded LRU Cache (`OrderedDict`)**: Keeps recently browsed items in memory for instant 0ms response when scrolling up/down, while strictly enforcing memory safety limits across all 3 views (`folder_icon_cache`, `file_icon_cache`, `detail_icon_cache`).

### 6. High-Performance Caching, Indexing & Orphan Cleanup
* **SQLite Backend**: Caches folder structures, file details, file sizes, modification times (`mtime`), perceptual hashes (`dhash`), pre-generated image thumbnails, and AI/custom tags.
* **Automatic Orphaned Record Cleanup**: Automatically purges stale entries from `file_tags` and `file_thumbnails` when files or folders are deleted during Quick Sync or Database Optimization (`VACUUM`), while preserving manual favorites and custom tags during AI re-scans.

### 7. Advanced Boolean Search & Content Safety Engine
* **Comprehensive Boolean Logic Engine**: Full support for `AND`, `OR`, `NOT`, and `NOR` operators across database tags and filenames:
  * **Conjunction (`AND`, `&&`, or Space)**: e.g. `solo 1girl swimsuit`, `tag:crossed_legs AND tag:toes`, `1girl && barefoot`.
  * **Alternative (`OR`, `||`)**: Multi-tag alternatives with prefix stripping and chaining, e.g. `cat_ears OR dog_ears OR fox_ears`, `tag:a || tag:b`.
  * **Exclusion & Negation (`NOT`, `-`, `!`)**: e.g. `solo -glasses`, `tag:swimsuit NOT tag:glasses`, `solo !hat`.
  * **Neither / Nor (`NOR`)**: e.g. `cat_ears NOR dog_ears`, `tag:a NOR tag:b` (excludes both tags simultaneously).
* **Strict Safety & Rating Filtering (Colab-Proof)**:
  * Dropdown selector and syntax commands (`rating:sfw`, `rating:nsfw`, `rating:sensitive`, `rating:all`).
  * Hybrid classification algorithm cross-referencing AI tagger rating categories (5, 9) and explicit NSFW anatomical keywords (`nude`, `nipples`, `sex`, etc.) with 0% overlap.
* **Prefix Search**: Supports `char:`, `series:`, `artist:` (matches artist display names & folder IDs), `tag:` (B-Tree index-first lookup), `is:fav` / `is:favorite`, `type:` (`mp4`, `gif`, `video`, `png`), and `size:` (`>5mb`, `<1mb`).

### 8. Account-Safe Pixiv Download Manager & Native `.mp4` Ugoira Engine (V.32–V.33)
* **Instant 0ms Auto-Tagging & Zero-Extra-Request Caching on Download**: Automatically requests `?lang=en` on the existing `/ajax/illust/{id}` metadata call already required for downloading (`0` extra HTTP requests, zero added ban/429 risk), saves raw Pixiv metadata permanently into `danbooru_tag_cache` (`pixiv_meta:{id}`), **and immediately classifies & writes `character`, `series`, `general`, and `rating` tags into `file_tags` in `0ms` offline** using the 63k local Danbooru vocabulary so newly downloaded artworks are searchable right away.
* **Native `.mp4` Ugoira Conversion**: Automatically compiles downloaded Ugoira animation frames and variable per-frame delays into smooth, high-efficiency `.mp4` video files (eliminating GIF's 256-color quantization artifacts and cutting file sizes by 70–85%), with automatic fallback to `.gif` if OpenCV is unavailable.
* **Smart URL Auto-Extraction**: Directly paste full Pixiv URLs (e.g. `https://www.pixiv.net/artworks/76691698` or `https://www.pixiv.net/users/7819951`); the dialog automatically extracts numeric IDs and switches modes seamlessly.
* **DPAPI-Encrypted Cookie Persistence**: Securely remembers optional `PHPSESSID` session cookies in `config.json` encrypted via Windows DPAPI.
* **Zero-Freeze Instant Cancellation & Partial File Shield**: Powered by `interruptible_sleep`, canceling long download queues aborts in <0.3s and automatically purges incomplete 0-byte files.

---

## System Architecture & Technical Workflow

PixKura is designed specifically to solve the performance bottlenecks of managing massive digital artwork libraries (100,000+ images / 15,000+ artist folders) without memory bloat or UI freezes.

```
┌─────────────────────────────────────────────────────────────────────────┐
│                           Main Thread (PyQt6 UI)                        │
│   ┌─────────────────────┐   ┌─────────────────┐   ┌─────────────────┐   │
│   │ VirtualGridView     │   │ VirtualGridView │   │ Search / Chips /│   │
│   │ (Folders - O(1))    │   │ (Files - O(1))  │   │ Quick Inspector │   │
│   └──────────┬──────────┘   └────────┬────────┘   └────────┬────────┘   │
│              │                       │                     │            │
│   ┌──────────┴───────────────────────┴─────────────────────┴────────┐   │
│   │     ThumbnailListModel (MVC Data Model + In-Memory LRU Cache)    │   │
│   └──────────────────────────────────┬──────────────────────────────┘   │
└──────────────────────────────────────┼──────────────────────────────────┘
                                       │ Signals / Slots
┌──────────────────────────────────────┴──────────────────────────────────┐
│                   Asynchronous Multithreaded Engine                     │
│  ┌─────────────────┐  ┌──────────────────┐  ┌────────────────────────┐  │
│  │    scan_pool    │  │     fg_pool      │  │        bg_pool         │  │
│  │ (Disk Scanning) │  │(Viewport Loader) │  │  (Thumbnail Generator  │  │
│  │  [Max 1 Thread] │  │ [Max 4 Threads]  │  │   & Caching Engine)    │  │
│  └────────┬────────┘  └────────┬─────────┘  │    [Max 6 Threads]     │  │
│           │                    │            └───────────┬────────────┘  │
│           │                    │                        │               │
│           │   ┌────────────────┴────────────────────────▼────────┐      │
│           │   │     AI Tagging Pipeline (DirectML / OpenVINO)    │      │
│           │   │ [BGRA->White OpenCV (16T)] ➔ [Batch=4..32 FP16]  │      │
│           │   └────────────────────────┬─────────────────────────┘      │
│           │                            │                                │
│           └────────────────────┬───────┘                                │
│                                │ Thread-Safe Queries                    │
│                     ┌──────────▼──────────┐                             │
│                     │  SQLite Database    │                             │
│                     │   (WAL Mode +       │                             │
│                     │  Thread-Local Pool) │                             │
│                     └─────────────────────┘                             │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## Installation & Setup

### Prerequisites
* **Python 3.9 – 3.12** is recommended.
* **DirectX 12 Compatible GPU** (AMD Radeon, NVIDIA GeForce, or Intel Arc) or NPU for hardware AI acceleration on Windows.
* **Git** (for cloning the repository).

### Step-by-Step Installation

1. **Clone the repository**:
   ```bash
   git clone https://github.com/kjanard/PixKura.git
   cd PixKura
   ```

2. **(Recommended) Create and activate a Virtual Environment**:
   * **Windows (Command Prompt / PowerShell)**:
     ```bash
     python -m venv .venv
     .venv\Scripts\activate
     ```
   * **Linux / macOS**:
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     ```

3. **Install required dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

4. **Launch the application**:
   * **Option A (One-Click Launcher for Windows)**:
     Double-click `run.bat` to launch the app cleanly in the background without an intrusive console window (or run `run.bat --console` for live debug output, or `run.bat --test` to run the automated unit test suite).
   * **Option B (Command Line)**:
     ```bash
     python main.py
     ```
   * **Option C (Run Automated Unit Tests)**:
     ```bash
     python -m unittest discover -s tests -p "test_*.py" -v
     ```

---

## File Structure

```
pixkura/
├── main.py                         # Thin application entry point (delegates to pixkura.app)
├── splash_launcher.py              # Ultra-fast splash launcher entrypoint (delegates to pixkura.ui.splash)
├── run.bat                         # One-click Windows bootstrapper (--console, --no-splash, --test)
├── config.json.example             # Configuration template for GitHub users (no personal credentials)
├── requirements.txt                # Python package dependencies with cross-platform fallbacks
├── pixkura/                        # Main modular Python package
│   ├── app.py                      # Runtime bootstrap (SQLite tuning, error.log, excepthook, QApplication)
│   ├── core/                       # Pure-stdlib foundation & shared helpers
│   │   ├── paths.py                # Centralized project-root paths (BASE_DIR, DB_FILE, CONFIG_FILE, MODELS_DIR, icons)
│   │   ├── config.py               # AI model registry, DPAPI secret encryption, atomic config read/write, AppConfig
│   │   ├── i18n.py                 # Lock-free thread-safe bilingual i18n engine (live EN ↔ TH switching)
│   │   ├── locales/                # Split EN / TH translation catalogs (938 keys, 100% parity)
│   │   │   ├── en.py
│   │   │   └── th.py
│   │   └── utils.py                # Media decoding, dHash, NPU discovery, and drive media type detection
│   ├── data/                       # Storage, connection pool & query engine
│   │   ├── database.py             # SQLite schema, migrations, favorites/custom tags, analytics, backup & relocate
│   │   ├── connection_pool.py      # OS-thread-keyed reusable SQLite connection pool & clean shutdown flag
│   │   └── query_parser.py         # Danbooru boolean parser, artist/favorite resolvers & hybrid SFW/NSFW engine
│   ├── services/                   # AI inference, media processing & external API clients
│   │   ├── tagger.py               # Local AI Tagger engine (WD14/WD v3/PixAI v0.9/Camie v2, ensembles)
│   │   ├── media.py                # OpenCV fast-path tensor decoders & MP4 Ugoira video encoder
│   │   ├── offline_vocab.py        # 63k+ offline Danbooru vocabulary & 0ms tag/character classifiers
│   │   ├── pixiv_meta.py           # Anonymous Pixiv 48-ID batch fetcher & EN/JP/CN/KO title/filename NLP
│   │   ├── danbooru_client.py      # Danbooru REST & Wiki client with persistent caching
│   │   └── gelbooru_client.py      # Optional Gelbooru MD5 fast-interceptor client
│   ├── workers/                    # Focused QRunnable / QThread background workers
│   │   ├── base.py                 # _safe_emit helper & WorkerSignals
│   │   ├── gallery.py              # FolderCacheScanner, StreamScanner, thumbnails & preloader
│   │   ├── downloader.py           # Account-safe PixivDownloaderWorker, ApiFetcherWorker, BooruNameUpdateWorker
│   │   ├── ai_tagging.py           # AiTagWorkerSignals & AiTaggingWorker
│   │   ├── danbooru_resolver.py    # DanbooruTagResolverWorker (Stage 1/2 + persistent cache)
│   │   ├── master_cascade.py       # MasterCascadeTagWorker (4-Lane parallel & No-AI cascade modes)
│   │   └── maintenance.py          # DB Optimizer, Duplicate Scanner, Dataset Exporter & Corrupt File Checker
│   └── ui/                         # PyQt6 presentation layer
│       ├── style_sheet.py          # Dark theme QSS stylesheets
│       ├── splash.py               # Frameless PixKura logo splash screen (~0.4s startup)
│       ├── models/
│       │   └── thumbnail_model.py  # ThumbnailListModel for VirtualGridView
│       ├── widgets/
│       │   ├── common.py           # NaturalSortItem, LoadingSpinner, LoadingOverlay, MinimizableDialog, FlowLayout
│       │   ├── virtual_grid.py     # O(1) VirtualGridView & ThumbnailItemDelegate
│       │   └── quick_inspector.py  # Collapsible right-side QuickInspectorPanel
│       ├── main_window/            # PixivManagerApp split cleanly into window + 5 mixins
│       │   ├── window.py           # Window initialization, events, config & session lifecycle
│       │   ├── i18n_mixin.py       # Live EN/TH switching & UI retranslation
│       │   ├── filter_mixin.py     # Search, SFW/NSFW locks, filter chips & sorting
│       │   ├── gallery_mixin.py    # Scanning, adaptive covers, thumbnail queues & zoom
│       │   ├── selection_mixin.py  # Multi-select bar, batch actions & context menus
│       │   └── dialogs_mixin.py    # Inspector, Lightbox launcher, tool dialogs & sync
│       ├── lightbox/               # LightboxViewerDialog split into canvas + dialog + 3 mixins
│       │   ├── canvas.py           # ZoomableImageLabel, VideoDisplayWidget & image preloader
│       │   ├── dialog.py           # Core dialog lifecycle, shortcuts & navigation
│       │   ├── playback_mixin.py   # GIF, Ugoira, QtMultimedia & OpenCV video controls
│       │   ├── sidebar_mixin.py    # Metadata sidebar, favorites, custom tags & actions
│       │   └── filmstrip_mixin.py  # Zoom bar, filmstrip, slideshow & display modes
│       └── dialogs/                # All tool & manager dialogs in one place
│           ├── ai_tag_dialog.py    # 3-Tab AI Tagger & 4-Lane / No-AI Cascade dialog
│           ├── dashboard_dialog.py # 4-Tab Visual Dashboard & Multi-Tag Query Builder
│           ├── download_dialog.py  # 2-Tab Account-Safe Pixiv Download Manager
│           ├── dataset_exporter.py # LoRA / Kohya_ss Dataset & Copy-Only Exporter
│           ├── duplicate_finder.py # 64-bit perceptual dHash Duplicate Finder
│           ├── corrupt_file.py     # Read-only Corrupt File Checker with CSV export
│           ├── relocate_library.py # Atomic library path relocation tool
│           └── search_help.py      # Interactive search syntax reference dialog
├── docs/
│   └── screenshots/                # SFW UI showcase screenshots used in README.md
├── tests/                          # Feature-split automated unit test suite (93 tests)
│   ├── __init__.py
│   ├── test_query_parser.py        # Boolean search, DPAPI config, artist/favorite queries (11 tests)
│   ├── test_ai_tagger.py           # Tagger models, DB layer, workers, conn pool & UI (27 tests)
│   ├── test_cascade_resolver.py    # Threshold presets, Danbooru/Gelbooru/Pixiv cascade (16 tests)
│   ├── test_lightbox_and_media.py  # Lightbox, zoom, video, MP4 Ugoira, OpenCV RGBA (8 tests)
│   ├── test_dashboard_and_dialogs.py # Dashboard, dialogs, corrupt checker & i18n (11 tests)
│   ├── test_downloader_and_sync.py # Download manager, circuit breaker, No-AI mode (6 tests)
│   ├── test_dataset_and_duplicates.py # dHash duplicates & 5-rating dataset exporter (4 tests)
│   └── test_gallery_and_audits.py  # Covers, VirtualGrid, multi-select & audit regressions (10 tests)
├── CHANGELOG.md                    # Comprehensive history of releases, features, and refactors
├── future_plan.md                  # Roadmap for SoC NPU, Hailo-10H M.2 coprocessors & hybrid AI
├── LICENSE                         # Non-Commercial & Share-Alike software license
└── .gitignore                      # Git exclusion rules (protects DB, /models/, cookies & temp media)
```

---

## Disclaimer

*Pixiv is a registered trademark of pixiv Inc. PixKura is an independent, unofficial open-source tool created by Kurito and is not affiliated with, sponsored by, or endorsed by pixiv Inc. All product names, logos, and brands are property of their respective owners.*

---

## License

This project is licensed under the **Custom Non-Commercial & Share-Alike License (NC-SA 1.0)** - see the [LICENSE](LICENSE) file for details.
