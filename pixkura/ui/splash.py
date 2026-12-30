"""
PixKura (蔵) Ultra-Fast Splash Launcher
Displays the PixKura logo splash screen in ~0.2s BEFORE importing heavy modules
(OpenCV, NumPy, Pillow, ONNX/AI, SQLite workers), then seamlessly closes the splash
once the main application window is fully rendered on screen.
"""
import os
import sys

# Suppress noisy C-level libpng/OpenCV/Qt warnings before importing PyQt6 or cv2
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

from PyQt6.QtWidgets import QApplication, QWidget, QVBoxLayout, QLabel, QProgressBar, QGraphicsDropShadowEffect
from PyQt6.QtCore import Qt, QTimer, QPropertyAnimation, QEasingCurve, QRectF
from PyQt6.QtGui import QIcon, QPixmap, QPainter, QPainterPath, QColor, QLinearGradient, QPen
from pixkura.core.config import AppConfig
from pixkura.core.i18n import init_language_from_config, tr
from pixkura.core.paths import BASE_DIR, ERROR_LOG, ICON_ICO, ICON_JPG


def _make_rounded_pixmap(src_pixmap: QPixmap, size: int = 132, radius: int = 28, inset_ratio: float = 0.035) -> QPixmap:
    """Renders a crisp rounded-square logo pixmap, trimming any tiny outer white fringe."""
    if src_pixmap.isNull():
        return QPixmap()
    sw, sh = src_pixmap.width(), src_pixmap.height()
    mx = int(sw * inset_ratio)
    my = int(sh * inset_ratio)
    if sw - 2 * mx > 16 and sh - 2 * my > 16:
        src_pixmap = src_pixmap.copy(mx, my, sw - 2 * mx, sh - 2 * my)
    scaled = src_pixmap.scaled(
        size, size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x0 = max(0, (scaled.width() - size) // 2)
    y0 = max(0, (scaled.height() - size) // 2)
    cropped = scaled.copy(x0, y0, size, size)

    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, cropped)
    p.end()
    return out


class PixKuraSplash(QWidget):
    """Frameless translucent rounded splash card displaying the PixKura logo while loading."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.SplashScreen
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(410, 320)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 20, 20, 20)

        self.card = QWidget(self)
        self.card.setObjectName("splash_card")
        self.card.setStyleSheet("""
            QWidget#splash_card {
                background: qlineargradient(
                    x1:0, y1:0, x2:1, y2:1,
                    stop:0 #14192a, stop:0.55 #12141c, stop:1 #161826
                );
                border: 1px solid #2b3859;
                border-radius: 18px;
            }
        """)
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 175))
        self.card.setGraphicsEffect(shadow)

        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(28, 26, 28, 22)
        card_layout.setSpacing(8)
        card_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # Crisp Rounded Logo (trims outer white margin from icon.jpg / icon.ico for seamless dark card blending)
        self.lbl_logo = QLabel()
        self.lbl_logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_logo.setStyleSheet("background: transparent; border: none;")
        jpg_path = ICON_JPG
        ico_path = ICON_ICO
        logo_pm = QPixmap()
        if os.path.exists(jpg_path):
            logo_pm = _make_rounded_pixmap(QPixmap(jpg_path), size=132, radius=28, inset_ratio=0.04)
        elif os.path.exists(ico_path):
            qicon = QIcon(ico_path)
            avail = qicon.availableSizes()
            best_sz = max(avail, key=lambda s: s.width() * s.height()) if avail else None
            raw_pm = qicon.pixmap(best_sz) if best_sz else qicon.pixmap(256, 256)
            logo_pm = _make_rounded_pixmap(raw_pm, size=132, radius=28, inset_ratio=0.04)
        if not logo_pm.isNull():
            self.lbl_logo.setPixmap(logo_pm)
        card_layout.addWidget(self.lbl_logo)

        # App Name & Version (single source of truth from config.AppConfig)
        self.lbl_title = QLabel(AppConfig.APP_TITLE_JP)
        self.lbl_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_title.setStyleSheet(
            "font-family: 'Segoe UI', sans-serif; font-size: 22px; font-weight: 700; "
            "color: #f8fafc; background: transparent; border: none; letter-spacing: 0.5px;"
        )
        card_layout.addWidget(self.lbl_title)

        init_language_from_config()
        self.lbl_subtitle = QLabel(tr("splash.subtitle", version=AppConfig.DISPLAY_VERSION))
        self.lbl_subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_subtitle.setStyleSheet(
            "font-family: 'Segoe UI', sans-serif; font-size: 11px; font-weight: 500; "
            "color: #94a3b8; background: transparent; border: none;"
        )
        card_layout.addWidget(self.lbl_subtitle)

        card_layout.addSpacing(8)

        # Sleek Progress Bar
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(18)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        self.progress.setStyleSheet("""
            QProgressBar {
                background-color: #1e2433;
                border: none;
                border-radius: 3px;
            }
            QProgressBar::chunk {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #06b6d4, stop:1 #3b82f6);
                border-radius: 3px;
            }
        """)
        card_layout.addWidget(self.progress)

        self.lbl_status = QLabel(tr("splash.init"))
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_status.setStyleSheet(
            "font-family: 'Segoe UI', sans-serif; font-size: 11px; "
            "color: #93c5fd; background: transparent; border: none;"
        )
        card_layout.addWidget(self.lbl_status)

        outer.addWidget(self.card)
        self._fade_anim = None
        self._center_on_screen()

    def _center_on_screen(self):
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            x = geo.x() + (geo.width() - self.width()) // 2
            y = geo.y() + (geo.height() - self.height()) // 2
            self.move(x, y)

    def set_progress(self, value: int, message: str):
        self.progress.setValue(max(0, min(100, int(value))))
        self.lbl_status.setText(message)
        QApplication.processEvents()

    def fade_out_and_close(self, duration_ms: int = 180):
        """Smoothly fades out the splash once the main window is ready."""
        if duration_ms <= 0 or not self.isVisible():
            self.close()
            return
        self._fade_anim = QPropertyAnimation(self, b"windowOpacity")
        self._fade_anim.setDuration(duration_ms)
        self._fade_anim.setStartValue(1.0)
        self._fade_anim.setEndValue(0.0)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_anim.finished.connect(self.close)
        self._fade_anim.start()


def launch_with_splash():
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(AppConfig.APP_USER_MODEL_ID)
    except Exception:
        pass

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    ico_path = ICON_ICO
    if os.path.exists(ico_path):
        app.setWindowIcon(QIcon(ico_path))

    no_splash = "--no-splash" in sys.argv
    init_language_from_config()
    splash = None
    if not no_splash:
        splash = PixKuraSplash()
        splash.show()
        splash.set_progress(20, tr("splash.loading_modules"))

    try:
        if splash:
            splash.set_progress(45, tr("splash.preparing_db"))
        from pixkura.app import configure_runtime
        configure_runtime(suppress_stderr=False)
        from pixkura.ui.main_window import PixivManagerApp

        if splash:
            splash.set_progress(75, tr("splash.building_ui"))
        window = PixivManagerApp()

        if splash:
            splash.set_progress(100, tr("splash.ready"))
        window.show()
        window.raise_()
        window.activateWindow()
        app.processEvents()

        if splash:
            QTimer.singleShot(120, lambda: splash.fade_out_and_close(180))
    except Exception as exc:
        if splash:
            try:
                splash.close()
            except Exception:
                pass
        try:
            import logging
            import traceback
            logging.basicConfig(
                level=logging.ERROR,
                filename=ERROR_LOG,
                format="%(asctime)s - %(levelname)s - %(message)s",
            )
            logging.critical("Startup crash:\n" + traceback.format_exc())
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.critical(None, tr("splash.error_title"), tr("splash.error_body", exc=exc))
        except Exception:
            pass
        raise

    sys.exit(app.exec())


if __name__ == "__main__":
    launch_with_splash()
