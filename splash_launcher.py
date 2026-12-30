"""PixKura (蔵) Ultra-Fast Splash Launcher entrypoint.

Sets C-level warning suppression BEFORE importing PyQt6 or heavy modules, then
delegates to pixkura.ui.splash.
"""
import os
import sys

os.environ["OPENCV_LOG_LEVEL"] = "OFF"
os.environ["QT_LOGGING_RULES"] = (
    "qt.text.font.db=false;qt.text.font.db.debug=false;qt.text.font.db.warning=false;"
    "qt.gui.imageio=false;qt.gui.imageio.warning=false;qt.gui.icc=false;qt.gui.icc.warning=false;*.debug=false"
)

if __name__ == "__main__" and not any(flag in sys.argv for flag in ("--console", "-c", "--debug")):
    try:
        _c_devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(_c_devnull, 2)
        os.close(_c_devnull)
    except Exception:
        pass

from pixkura.ui.splash import PixKuraSplash, _make_rounded_pixmap, launch_with_splash

if __name__ == "__main__":
    launch_with_splash()
