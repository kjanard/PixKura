"""Application bootstrap: SQLite tuning, logging, excepthook, and QApplication loop."""
import logging
import os
import sqlite3
import sys

from pixkura.core.config import AppConfig
from pixkura.core.paths import ERROR_LOG

_orig_sqlite_connect = sqlite3.connect
_sqlite_patched = False


def _optimized_sqlite_connect(*args, **kwargs):
    conn = _orig_sqlite_connect(*args, **kwargs)
    try:
        conn.execute('PRAGMA synchronous = NORMAL;')
        conn.execute('PRAGMA mmap_size = 134217728;')  # 128 MB
        conn.execute('PRAGMA temp_store = MEMORY;')
        conn.execute('PRAGMA cache_size = -4000;')     # 4 MB per connection
    except Exception:
        pass
    return conn


def _global_excepthook(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logging.critical("Unhandled exception:", exc_info=(exc_type, exc_value, exc_traceback))
    import traceback
    print("Unhandled Exception:\n" + "".join(traceback.format_exception(exc_type, exc_value, exc_traceback)), file=sys.stdout)


def configure_runtime(suppress_stderr: bool = False):
    """Configures C-level warning suppression, SQLite PRAGMAs, error.log, and excepthook."""
    global _sqlite_patched
    os.environ["OPENCV_LOG_LEVEL"] = "OFF"
    os.environ["QT_LOGGING_RULES"] = (
        "qt.text.font.db=false;qt.text.font.db.debug=false;qt.text.font.db.warning=false;"
        "qt.gui.imageio=false;qt.gui.imageio.warning=false;qt.gui.icc=false;qt.gui.icc.warning=false;*.debug=false"
    )
    if suppress_stderr:
        try:
            _c_devnull = os.open(os.devnull, os.O_RDWR)
            os.dup2(_c_devnull, 2)
            os.close(_c_devnull)
        except Exception:
            pass

    if not _sqlite_patched:
        sqlite3.connect = _optimized_sqlite_connect
        _sqlite_patched = True

    logging.basicConfig(
        level=logging.ERROR,
        filename=ERROR_LOG,
        format='%(asctime)s - %(levelname)s - %(message)s',
    )
    sys.excepthook = _global_excepthook


def main():
    configure_runtime(suppress_stderr=not any(flag in sys.argv for flag in ("--console", "-c", "--debug")))
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(AppConfig.APP_USER_MODEL_ID)
    except Exception:
        pass

    from PyQt6.QtWidgets import QApplication
    from pixkura.ui.main_window import PixivManagerApp

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = PixivManagerApp()
    window.show()
    sys.exit(app.exec())
