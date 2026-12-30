"""Main window package re-exporting PixivManagerApp and patchable config/DB symbols."""
from pixkura.core.config import DB_FILE, load_app_config, update_app_config  # noqa: F401
from pixkura.ui.main_window.window import PixivManagerApp  # noqa: F401

__all__ = ["PixivManagerApp", "DB_FILE", "load_app_config", "update_app_config"]
