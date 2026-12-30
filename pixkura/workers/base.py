"""Shared Qt worker signal helpers and base gallery worker signals."""
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QImage


def _safe_emit(signal, *args):
    """Safely emits a Qt signal, ignoring RuntimeError if the underlying QObject was deleted."""
    try:
        signal.emit(*args)
    except RuntimeError:
        pass


class WorkerSignals(QObject):
    result = pyqtSignal(int, object)
    image_loaded = pyqtSignal(int, str, QImage, str)
    api_log = pyqtSignal(str)
    # Also sends the avatar/cover QImage alongside artist metadata
    api_updated = pyqtSignal(str, str, object)
    scan_batch = pyqtSignal(int, list)
    scan_finished = pyqtSignal(int, int)
    folder_updated = pyqtSignal(int, str, str, object, int, float, float)
    folders_removed = pyqtSignal(int, list)
