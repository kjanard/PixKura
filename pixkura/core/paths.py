"""Centralized runtime path constants anchored to the PixKura project root.

Pure Python stdlib only — safe to import from the fast splash launcher.
"""
import os

# pixkura/core/paths.py -> parents: core -> pixkura -> project root
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB_FILE = os.path.join(BASE_DIR, "pixiv_artists.db")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
BACKUPS_DIR = os.path.join(BASE_DIR, "backups")
MODELS_DIR = os.path.join(BASE_DIR, "models")
ICON_ICO = os.path.join(BASE_DIR, "icon.ico")
ICON_JPG = os.path.join(BASE_DIR, "icon.jpg")
ERROR_LOG = os.path.join(BASE_DIR, "error.log")
DANBUDL_CONFIG_FILE = os.path.join(os.path.dirname(BASE_DIR), "DanbuDownloader", "config.json")
