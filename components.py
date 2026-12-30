import os
import re
import secrets
import hashlib
import base64
import sqlite3
import requests
from urllib.parse import urlparse, parse_qs
from PyQt6.QtWidgets import (
    QListWidgetItem, QDialog, QVBoxLayout, QPushButton, QTextEdit, 
    QLabel, QMessageBox, QLineEdit, QHBoxLayout, QWidget, QApplication,
    QProgressBar, QCheckBox, QComboBox, QFileDialog, QSlider, QListWidget,
    QGroupBox, QAbstractItemView, QFrame, QScrollArea, QLayout, QSizePolicy,
    QStyledItemDelegate, QStyle, QAbstractScrollArea, QStyleOptionViewItem, QToolTip,
    QRadioButton, QButtonGroup
)
from PyQt6.QtCore import Qt, QUrl, QTimer, QRectF, QRect, QPoint, QSize, QEvent, QThreadPool, QThread, pyqtSignal, pyqtSlot, QModelIndex
from PyQt6.QtGui import QDesktopServices, QPainter, QColor, QPixmap, QImage, QIcon, QPen, QBrush, QPainterPath

from config import AppConfig, DB_FILE
from utils import format_size, show_in_file_manager, safe_single_shot, get_file_ctime, format_timestamp

_DETACHED_COMPONENT_THREADS = set()

class NaturalSortItem(QListWidgetItem):
    sort_mode = 0 
    def __lt__(self, other):
        if self.sort_mode == 1:
            try:
                val1 = self.data(Qt.ItemDataRole.UserRole + 2) or 0
                val2 = other.data(Qt.ItemDataRole.UserRole + 2) or 0
                return val1 < val2
            except Exception: 
                pass
        try: 
            return self.natural_keys(self.text()) < self.natural_keys(other.text())
        except Exception: 
            return self.text() < other.text()
    def natural_keys(self, text):
        return [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', text) if c]


class LoadingSpinner(QWidget):
    def __init__(self, parent=None, center_on_parent=True):
        super().__init__(parent)
        self.center_on_parent = center_on_parent
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.rotate)
        self.angle = 0
        self.setFixedSize(50, 50)
        self.setVisible(False)

    def start(self):
        self.timer.start(50)  # 50ms interval
        self.setVisible(True)
        if self.center_on_parent and self.parentWidget():
            self.center()

    def stop(self):
        self.timer.stop()
        self.setVisible(False)

    def rotate(self):
        self.angle = (self.angle + 30) % 360
        self.update()

    def center(self):
        if self.parentWidget():
            p_rect = self.parentWidget().rect()
            self.move(
                (p_rect.width() - self.width()) // 2,
                (p_rect.height() - self.height()) // 2
            )

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        painter.translate(self.width() / 2, self.height() / 2)
        painter.rotate(self.angle)
        
        color = QColor("#3b82f6")
        for i in range(12):
            painter.setPen(Qt.PenStyle.NoPen)
            alpha = int(255 * (i / 11))
            color.setAlpha(alpha)
            painter.setBrush(color)
            
            painter.drawRoundedRect(QRectF(-2.5, -20, 5, 12), 2.5, 2.5)
            painter.rotate(30)


class LoadingOverlay(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.parent = parent
        self.parent.installEventFilter(self)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame(self)
        card.setStyleSheet(
            "QFrame { background-color: rgba(20, 22, 34, 238); border: 1px solid #334155; border-radius: 14px; }"
            "QLabel { background: transparent; border: none; }"
        )
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(32, 24, 32, 24)
        card_layout.setSpacing(10)
        card_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        
        self.spinner = LoadingSpinner(card, center_on_parent=False)
        card_layout.addWidget(self.spinner, alignment=Qt.AlignmentFlag.AlignCenter)
        
        self.label = QLabel("Loading...", card)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setStyleSheet("color: #93c5fd; font-size: 14px; font-weight: bold;")
        card_layout.addWidget(self.label, alignment=Qt.AlignmentFlag.AlignCenter)

        self.sub_label = QLabel("กำลังประมวลผลในพื้นหลัง หน้าต่างยังไม่ค้างครับ", card)
        self.sub_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub_label.setStyleSheet("color: #9ca3af; font-size: 11px;")
        self.sub_label.setVisible(False)
        card_layout.addWidget(self.sub_label, alignment=Qt.AlignmentFlag.AlignCenter)

        layout.addWidget(card, alignment=Qt.AlignmentFlag.AlignCenter)
        self.setVisible(False)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(10, 11, 16, 195))
        painter.end()

    def start(self, text="Loading...", sub_text=""):
        self.label.setText(text)
        if sub_text:
            self.sub_label.setText(sub_text)
            self.sub_label.setVisible(True)
        else:
            self.sub_label.setVisible(False)
        self.spinner.start()
        self.resize(self.parent.size())
        self.raise_()
        self.setVisible(True)

    def stop(self):
        self.spinner.stop()
        self.setVisible(False)

    def eventFilter(self, obj, event):
        if obj == self.parent and event.type() == QEvent.Type.Resize:
            self.resize(self.parent.size())
        return super().eventFilter(obj, event)


class MinimizableDialog(QDialog):
    """
    Base QDialog supporting Minimize and Maximize buttons on Windows,
    with synchronized minimizing/restoring with the parent QMainWindow
    so the entire application cleanly minimizes to the Taskbar.
    """
    def __init__(self, parent=None, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)
        self.setWindowFlags(
            self.windowFlags() 
            | Qt.WindowType.WindowMinimizeButtonHint 
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

    def closeEvent(self, event):
        self._in_close_event = True
        try:
            super().closeEvent(event)
        finally:
            try:
                self._in_close_event = False
            except RuntimeError:
                pass

    def reject(self):
        # When invoked from QDialog.closeEvent (via X button / close()) or while hidden,
        # finish rejecting cleanly via QDialog.reject() without re-entering close().
        if (
            getattr(self, "_in_close_event", False)
            or getattr(self, "_in_close_reject", False)
            or not self.isVisible()
        ):
            super().reject()
            return
        self._in_close_reject = True
        try:
            self.close()
        finally:
            try:
                self._in_close_reject = False
            except RuntimeError:
                pass

    def changeEvent(self, event):
        if event.type() == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                p = self.parent()
                if not p:
                    for top in QApplication.topLevelWidgets():
                        if top != self and top.isWindow() and top.isVisible() and hasattr(top, 'showMinimized'):
                            p = top
                            break
                if p and hasattr(p, 'showMinimized') and not p.isMinimized():
                    p.showMinimized()
            elif not self.isMinimized():
                p = self.parent()
                if not p:
                    for top in QApplication.topLevelWidgets():
                        if top != self and top.isWindow() and top.isVisible() and hasattr(top, 'showNormal'):
                            p = top
                            break
                if p and hasattr(p, 'showNormal') and p.isMinimized():
                    p.showNormal()
        super().changeEvent(event)


class SearchHelpDialog(MinimizableDialog):
    """
    Dialog explaining Danbooru-style multi-tag search, safety rating filters,
    and query syntax with clickable example chips.
    """
    def __init__(self, parent=None, on_apply_query=None):
        super().__init__(parent)
        self.on_apply_query = on_apply_query
        self.setWindowTitle("❓ Search Syntax Guide & Safety Help (คู่มือการค้นหาและความปลอดภัย)")
        self.resize(740, 640)
        self.setStyleSheet("""
            QDialog {
                background-color: #121216;
                color: #e5e7eb;
            }
            QTextEdit {
                background-color: #181820;
                color: #f3f4f6;
                border: 1px solid #2d2d38;
                border-radius: 8px;
                padding: 12px;
                font-family: 'Segoe UI', Arial, sans-serif;
                font-size: 13px;
                line-height: 1.6;
            }
            QPushButton.chip {
                background-color: #222230;
                color: #60a5fa;
                border: 1px solid #3b82f6;
                border-radius: 12px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton.chip:hover {
                background-color: #3b82f6;
                color: #ffffff;
            }
            QPushButton.chip-sfw {
                background-color: #142a20;
                color: #34d399;
                border: 1px solid #10b981;
                border-radius: 12px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton.chip-sfw:hover {
                background-color: #10b981;
                color: #ffffff;
            }
            QPushButton.chip-nsfw {
                background-color: #301820;
                color: #f87171;
                border: 1px solid #ef4444;
                border-radius: 12px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton.chip-nsfw:hover {
                background-color: #ef4444;
                color: #ffffff;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        title_label = QLabel("🔍 PixKura Search & Safety Engine")
        title_label.setStyleSheet("font-size: 16px; font-weight: bold; color: #60a5fa;")
        layout.addWidget(title_label)

        sub_label = QLabel("รองรับการค้นหาแบบ Danbooru Boolean Query (AND, OR, NOT), รายการโปรด (is:fav), การคัดกรองเรตติ้งความปลอดภัย และประเภท/ขนาดไฟล์")
        sub_label.setStyleSheet("font-size: 12px; color: #9ca3af;")
        sub_label.setWordWrap(True)
        layout.addWidget(sub_label)

        doc_view = QTextEdit()
        doc_view.setReadOnly(True)
        doc_html = """
        <style>
            h3 { color: #60a5fa; margin-top: 14px; margin-bottom: 6px; font-size: 14px; }
            code { background-color: #27273a; color: #38bdf8; padding: 2px 6px; border-radius: 4px; font-family: Consolas, monospace; }
            .badge-sfw { background-color: #064e3b; color: #34d399; padding: 2px 6px; border-radius: 4px; font-weight: bold; }
            .badge-nsfw { background-color: #7f1d1d; color: #f87171; padding: 2px 6px; border-radius: 4px; font-weight: bold; }
            .badge-sens { background-color: #78350f; color: #fbbf24; padding: 2px 6px; border-radius: 4px; font-weight: bold; }
            table { width: 100%; border-collapse: collapse; margin-top: 6px; }
            th { text-align: left; color: #9ca3af; border-bottom: 1px solid #374151; padding: 6px; }
            td { padding: 6px; border-bottom: 1px solid #1f2937; }
        </style>

        <h3>🛡️ 1. Safety, Favorites & Rating Filters (ความปลอดภัยและรายการโปรด)</h3>
        <p>สามารถเลือกจากช่อง <b>Safety</b> ในแถบเครื่องมือ หรือพิมพ์คีย์เวิร์ดในช่องค้นหา:</p>
        <table>
            <tr><th>คำสั่ง</th><th>ประเภท</th><th>คำอธิบาย</th></tr>
            <tr>
                <td><code>is:fav</code> หรือ <code>is:favorite</code></td>
                <td><span class="badge-sens">⭐ FAVORITES</span></td>
                <td>แสดงเฉพาะภาพที่กดติดดาวรายการโปรดไว้ (กดปุ่ม ⭐ หรือปุ่มลัด <code>S</code> ใน Lightbox)</td>
            </tr>
            <tr>
                <td><code>rating:sfw</code> หรือ <code>is:sfw</code></td>
                <td><span class="badge-sfw">🟢 SFW ONLY</span></td>
                <td>แสดงเฉพาะภาพปลอดภัย (General) ไม่โป๊ <b>ช่วยป้องกันภาพ 18+ หลุดเข้าไปเทรนใน Colab</b></td>
            </tr>
            <tr>
                <td><code>rating:nsfw</code> หรือ <code>is:nsfw</code></td>
                <td><span class="badge-nsfw">🔞 NSFW ONLY</span></td>
                <td>แสดงเฉพาะภาพเรตผู้ใหญ่ 18+ (Explicit / R-18) หรือมีแท็กทางเพศชัดเจน</td>
            </tr>
            <tr>
                <td><code>rating:sensitive</code> หรือ <code>is:ecchi</code></td>
                <td><span class="badge-sens">⚠️ SENSITIVE</span></td>
                <td>แสดงภาพล่อแหลม วับๆ แวมๆ เช่น ชุดว่ายน้ำ บิกินี่ ชุดชั้นใน (Ecchi)</td>
            </tr>
            <tr>
                <td><code>rating:all</code></td>
                <td><span>⚪ ALL</span></td>
                <td>แสดงทั้งหมดโดยไม่จำกัดเรตติ้งความปลอดภัย</td>
            </tr>
        </table>

        <h3>👤 2. Characters, Series & Artists (ตัวละคร ซีรีส์ และนักวาด)</h3>
        <table>
            <tr><th>ไวยากรณ์</th><th>ตัวอย่าง</th><th>ผลลัพธ์</th></tr>
            <tr>
                <td><code>char:name</code></td>
                <td><code>char:hatsune_miku</code></td>
                <td>ค้นหาเฉพาะภาพที่มีตัวละครนั้น</td>
            </tr>
            <tr>
                <td><code>series:name</code></td>
                <td><code>series:genshin_impact</code></td>
                <td>ค้นหาเฉพาะภาพที่มาจากซีรีส์หรือเกมนั้น</td>
            </tr>
            <tr>
                <td><code>artist:name</code></td>
                <td><code>artist:morikura</code></td>
                <td>ค้นหาตามชื่อนักวาดหรือรหัสโฟลเดอร์ Pixiv ID</td>
            </tr>
        </table>

        <h3>🏷️ 3. Boolean Logic & Tag Operators (การผสมเงื่อนไข)</h3>
        <table>
            <tr><th>เครื่องหมาย</th><th>ตัวอย่าง</th><th>ผลลัพธ์</th></tr>
            <tr>
                <td><b>AND</b> (เว้นวรรค หรือ <code>AND</code> / <code>&&</code>)</td>
                <td><code>solo 1girl</code> หรือ <code>tag:solo AND tag:swimsuit</code></td>
                <td>ภาพต้องมีครบทุกแท็กที่ระบุ (AND อัตโนมัติ)</td>
            </tr>
            <tr>
                <td><b>OR</b> (หรือ <code>||</code>)</td>
                <td><code>cat_ears OR dog_ears</code> หรือ <code>tag:a || tag:b</code></td>
                <td>ภาพที่มีแท็กใดแท็กหนึ่ง อย่างน้อยหนึ่งแท็ก (รองรับ OR หลายชั้น)</td>
            </tr>
            <tr>
                <td><b>NOT</b> (หรือ <code>-</code> / <code>!</code>)</td>
                <td><code>solo -glasses</code> หรือ <code>tag:swimsuit NOT tag:glasses</code></td>
                <td>คัดออก / ไม่รวมภาพที่มีแท็กหรือตัวละครนั้น</td>
            </tr>
            <tr>
                <td><b>NOR</b> (ไม่เอาทั้งคู่)</td>
                <td><code>cat_ears NOR dog_ears</code> หรือ <code>tag:a NOR tag:b</code></td>
                <td>คัดทิ้งทั้งสองเงื่อนไข (Neither A nor B = NOT A AND NOT B)</td>
            </tr>
        </table>

        <h3>📁 4. File Types & Sizes (ประเภทและขนาดไฟล์)</h3>
        <table>
            <tr><th>คำสั่ง</th><th>ตัวอย่าง</th><th>คำอธิบาย</th></tr>
            <tr>
                <td><code>type:ext</code></td>
                <td><code>type:mp4</code>, <code>type:gif</code>, <code>type:png</code>, <code>type:video</code></td>
                <td>กรองเฉพาะไฟล์ภาพเคลื่อนไหว หรือวิดีโอ หรือภาพนิ่ง</td>
            </tr>
            <tr>
                <td><code>size:&gt;XX</code> หรือ <code>size:&lt;XX</code></td>
                <td><code>size:>5mb</code>, <code>size:<1mb</code></td>
                <td>กรองตามขนาดไฟล์ (รองรับ kb, mb, gb)</td>
            </tr>
        </table>
        """
        doc_view.setHtml(doc_html)
        layout.addWidget(doc_view)

        layout.addWidget(QLabel("💡 Quick Try (คลิกตัวอย่างเพื่อใส่ลงช่องค้นหาทันที):"))
        chips_layout = QHBoxLayout()
        chips_layout.setSpacing(8)

        examples = [
            ("⭐ Favorites", "is:fav", "chip"),
            ("🛡️ SFW Only", "rating:sfw", "chip-sfw"),
            ("🔞 NSFW Only", "rating:nsfw", "chip-nsfw"),
            ("👗 Swimsuit -Glasses", "swimsuit -glasses", "chip"),
            ("👤 Miku SFW", "char:hatsune_miku rating:sfw", "chip-sfw"),
            ("🎬 MP4 Video", "type:mp4", "chip"),
            ("📦 Large (>5MB)", "size:>5mb", "chip"),
        ]

        for label_text, query_text, chip_class in examples:
            btn = QPushButton(label_text)
            btn.setProperty("class", chip_class)
            btn.setStyleSheet(self.styleSheet())
            btn.clicked.connect(lambda checked, q=query_text: self.apply_example(q))
            chips_layout.addWidget(btn)

        layout.addLayout(chips_layout)

        footer = QHBoxLayout()
        footer.addStretch()
        btn_close = QPushButton("ปิดหน้าต่าง (Close)")
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        layout.addLayout(footer)
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def apply_example(self, query):
        if self.on_apply_query:
            self.on_apply_query(query)
            self.accept()
        else:
            QApplication.clipboard().setText(query)


class _DatasetCountWorker(QThread):
    """
    Background worker that resolves Dataset Exporter candidate paths using optional
    Rating filter (`ALL` / `SFW` / `GENERAL` / `SENSITIVE` / `NSFW`) and optional
    Danbooru-style Character/Series/Tag query (`char:...`, `series:...`, `-tag`, etc.)
    without blocking the GUI thread.
    """
    finished = pyqtSignal(int, list)  # req_id, resolved_paths

    def __init__(self, req_id, db_file, base_paths, rating_mode="SFW", query_text=""):
        super().__init__()
        self.req_id = int(req_id)
        self.db_file = db_file
        self.base_paths = list(base_paths or [])
        self.rating_mode = (rating_mode or "SFW").upper()
        self.query_text = (query_text or "").strip()
        self._conn = None
        self._is_cancelled = False
        self.result_paths = []

    def stop(self):
        self._is_cancelled = True
        c = self._conn
        if c is not None:
            try:
                c.interrupt()
            except Exception:
                pass

    @staticmethod
    def resolve_dataset_paths(conn, base_paths, rating_mode="SFW", query_text=""):
        """Synchronously resolves matching paths for a given scope, rating mode, and query."""
        from query_parser import (
            parse_search_query, resolve_matching_paths, SearchQuery,
            NSFW_ALL_FILTER_TAGS, SENSITIVE_ECCHI_TAGS,
        )
        cursor = conn.cursor()
        rating_mode = (rating_mode or "SFW").upper()
        query_text = (query_text or "").strip()

        # 1. Determine base universe
        if base_paths:
            candidates = list(base_paths)
        else:
            cursor.execute("SELECT path FROM file_index")
            candidates = [r[0] for r in cursor.fetchall()]
            if not candidates:
                cursor.execute("SELECT DISTINCT path FROM file_tags WHERE tag_name != '__none__' AND category != 99")
                candidates = [r[0] for r in cursor.fetchall()]

        if not candidates:
            return []

        # Fast-path: no rating filter and no query text -> return base paths untouched
        if rating_mode == "ALL" and not query_text:
            return candidates

        # 2. Apply query_parser if query_text or standard rating filter is active
        parsed = parse_search_query(query_text) if query_text else None
        qp_rating = "SFW" if rating_mode == "GENERAL" else rating_mode
        if parsed is not None:
            if rating_mode != "ALL":
                parsed.rating = qp_rating
            matched = resolve_matching_paths(conn, parsed, active_rating=qp_rating)
        else:
            matched = resolve_matching_paths(conn, SearchQuery(), active_rating=qp_rating)

        # Plain keywords inside query_text match filename OR tag_name
        if parsed is not None and parsed.keywords:
            kw_sets = []
            for kw in parsed.keywords:
                kw_low = kw.lower()
                cursor.execute(
                    "SELECT DISTINCT path FROM file_tags WHERE tag_name = ? OR tag_name LIKE ?",
                    (kw_low, f"%{kw_low}%"),
                )
                tag_hits = {r[0] for r in cursor.fetchall()}
                fn_hits = {p for p in candidates if kw_low in os.path.basename(p).lower()}
                kw_sets.append(tag_hits | fn_hits)
            kw_matched = set.intersection(*kw_sets) if kw_sets else set()
            matched = kw_matched if matched is None else (matched & kw_matched)

        # File type / size filters from query_text
        if parsed is not None and (parsed.file_types or parsed.min_size or parsed.max_size):
            filtered_meta = set()
            for p in candidates:
                if matched is not None and p not in matched:
                    continue
                if parsed.file_types:
                    ext = os.path.splitext(p)[1].lower().lstrip(".")
                    if ext not in parsed.file_types:
                        continue
                if parsed.min_size or parsed.max_size:
                    try:
                        sz = os.path.getsize(p)
                    except Exception:
                        continue
                    if parsed.min_size and sz < parsed.min_size:
                        continue
                    if parsed.max_size and sz > parsed.max_size:
                        continue
                filtered_meta.add(p)
            matched = filtered_meta

        # Strict GENERAL rating = SFW minus Sensitive/Ecchi tags
        if rating_mode == "GENERAL":
            sens_ph = ",".join(["?"] * len(SENSITIVE_ECCHI_TAGS))
            cursor.execute(
                f"SELECT DISTINCT path FROM file_tags WHERE tag_name IN ({sens_ph})",
                SENSITIVE_ECCHI_TAGS,
            )
            sens_set = {r[0] for r in cursor.fetchall()}
            nsfw_ph = ",".join(["?"] * len(NSFW_ALL_FILTER_TAGS))
            cursor.execute(
                f"SELECT DISTINCT path FROM file_tags WHERE tag_name IN ({nsfw_ph})",
                NSFW_ALL_FILTER_TAGS,
            )
            nsfw_set = {r[0] for r in cursor.fetchall()}
            if matched is not None:
                matched = matched - sens_set - nsfw_set
            else:
                matched = set(candidates) - sens_set - nsfw_set

        if matched is None:
            return candidates
        return [p for p in candidates if p in matched]

    def run(self):
        resolved = []
        conn = None
        try:
            conn = sqlite3.connect(self.db_file, timeout=10.0)
            self._conn = conn
            if not self._is_cancelled:
                resolved = self.resolve_dataset_paths(
                    conn, self.base_paths, self.rating_mode, self.query_text
                )
        except Exception:
            if not self._is_cancelled and self.rating_mode == "ALL" and not self.query_text:
                resolved = list(self.base_paths)
        finally:
            self._conn = None
            if conn is not None:
                try: conn.close()
                except Exception: pass

        if not self._is_cancelled:
            self.result_paths = list(resolved)
            self.finished.emit(self.req_id, resolved)


class DatasetExporterDialog(MinimizableDialog):
    """
    One-Click Dataset Exporter & File Copier for Kohya_ss / Stable Diffusion LoRA / Colab training.
    Supports Multi-Select scope, 5-level Rating filter, Character/Series/Tag query filter,
    Images+.txt / Copy Images Only / .txt Only modes, Tag Blacklist, and Cancel.
    """
    def __init__(self, parent=None, file_paths=None, default_dir="", db_file=DB_FILE,
                 selected_paths=None, initial_mode="DATASET", initial_rating=None, initial_query=""):
        super().__init__(parent)
        self.db_file = db_file or DB_FILE
        self.view_file_paths = list(file_paths or [])
        self.selected_file_paths = list(selected_paths or [])
        self.initial_file_paths = list(self.selected_file_paths or self.view_file_paths)
        self.output_dir = default_dir or ""
        self.worker = None
        self._last_exported_dir = ""
        self._req_counter = 0
        self._resolved_paths = []
        self._candidates_loaded = False
        self._count_worker = None
        self._is_closing = False

        self.setWindowTitle("📦 Dataset Exporter & Training Copy (ส่งออกรูปภาพ / ชุดข้อมูลเทรนโมเดล)")
        self.resize(700, 620)
        self.setStyleSheet("""
            QDialog { background-color: #121216; color: #e5e7eb; }
            QGroupBox {
                border: 1px solid #2d2d38;
                border-radius: 8px;
                margin-top: 10px;
                padding-top: 12px;
                font-weight: bold;
                color: #60a5fa;
            }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; }
            QLineEdit, QComboBox {
                background-color: #1e1e2a; color: #f3f4f6;
                border: 1px solid #374151; border-radius: 6px; padding: 6px 8px;
            }
            QLineEdit:focus, QComboBox:focus { border: 1px solid #3b82f6; }
            QPushButton {
                background-color: #252538; color: #f3f4f6;
                border: 1px solid #3b82f6; border-radius: 6px;
                padding: 7px 14px; font-weight: bold;
            }
            QPushButton:hover { background-color: #3b82f6; color: white; }
            QPushButton:disabled { background-color: #1a1a22; border-color: #2d2d36; color: #64748b; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        lbl_title = QLabel("📦 Export AI Dataset / Copy Training Images (ไม่แก้ไขไฟล์ต้นฉบับในคลัง)")
        lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #38bdf8;")
        layout.addWidget(lbl_title)

        # --- Group 1: Source Scope & Filter Conditions ---
        filter_group = QGroupBox("🎯 แหล่งที่มาและเงื่อนไขคัดกรอง (Scope && Filter Conditions)")
        flt_layout = QVBoxLayout(filter_group)
        flt_layout.setSpacing(8)

        self.scope_group = QButtonGroup(self)
        self.rb_scope_selected = QRadioButton(f"☑️ เฉพาะภาพที่เลือก ({len(self.selected_file_paths):,} ไฟล์)")
        self.rb_scope_view = QRadioButton(
            f"🔎 ภาพทั้งหมดในหน้าปัจจุบัน ({len(self.view_file_paths):,} ไฟล์)"
            if self.view_file_paths else "📚 ภาพทั้งหมดในคลัง (Entire Library)"
        )
        self.scope_group.addButton(self.rb_scope_selected)
        self.scope_group.addButton(self.rb_scope_view)

        scope_row = QHBoxLayout()
        scope_row.setSpacing(14)
        if self.selected_file_paths:
            self.rb_scope_selected.setChecked(True)
            scope_row.addWidget(self.rb_scope_selected)
            if self.view_file_paths and len(self.view_file_paths) != len(self.selected_file_paths):
                scope_row.addWidget(self.rb_scope_view)
        else:
            self.rb_scope_view.setChecked(True)
            self.rb_scope_selected.setVisible(False)
            scope_row.addWidget(self.rb_scope_view)
        scope_row.addStretch()
        flt_layout.addLayout(scope_row)

        self.rb_scope_selected.toggled.connect(self._schedule_count_refresh)
        self.rb_scope_view.toggled.connect(self._schedule_count_refresh)

        rating_row = QHBoxLayout()
        lbl_rat = QLabel("ระดับความปลอดภัย (Rating):")
        lbl_rat.setFixedWidth(165)
        rating_row.addWidget(lbl_rat)
        self.combo_rating = QComboBox()
        self.combo_rating.addItem("🛡️ SFW Only (General + Sensitive — ปลอดภัยสำหรับ Colab)", "SFW")
        self.combo_rating.addItem("🟢 General Only (ใสสะอาด 100%)", "GENERAL")
        self.combo_rating.addItem("🟡 Sensitive / Ecchi Only", "SENSITIVE")
        self.combo_rating.addItem("🔞 NSFW Only (18+ / Questionable + Explicit)", "NSFW")
        self.combo_rating.addItem("🌐 All Ratings (ไม่กรองเรท)", "ALL")
        default_rat = (initial_rating or ("ALL" if self.selected_file_paths else "SFW")).upper()
        r_idx = self.combo_rating.findData(default_rat)
        self.combo_rating.setCurrentIndex(r_idx if r_idx >= 0 else 0)
        self.combo_rating.currentIndexChanged.connect(self._schedule_count_refresh)
        rating_row.addWidget(self.combo_rating, 1)
        flt_layout.addLayout(rating_row)

        query_row = QHBoxLayout()
        lbl_q = QLabel("กรองตัวละคร / ซีรีส์ / แท็ก:")
        lbl_q.setFixedWidth(165)
        query_row.addWidget(lbl_q)
        self.input_filter_query = QLineEdit(initial_query or "")
        self.input_filter_query.setPlaceholderText("เช่น char:hatsune_miku, series:blue_archive solo -monochrome (เว้นว่าง = ไม่กรองเพิ่ม)")
        self.input_filter_query.textChanged.connect(self._schedule_count_refresh)
        query_row.addWidget(self.input_filter_query, 1)
        flt_layout.addLayout(query_row)

        self.lbl_count = QLabel("⏳ กำลังคำนวณจำนวนไฟล์ที่พร้อมส่งออก...")
        self.lbl_count.setStyleSheet("color: #34d399; font-weight: bold; font-size: 13px; padding-top: 2px;")
        flt_layout.addWidget(self.lbl_count)

        layout.addWidget(filter_group)

        # --- Group 2: Export Mode & Caption Options ---
        opt_group = QGroupBox("⚙️ รูปแบบการส่งออกและการตั้งค่าแท็ก (Export && Caption Options)")
        opt_layout = QVBoxLayout(opt_group)
        opt_layout.setSpacing(8)

        mode_row = QHBoxLayout()
        lbl_mode = QLabel("รูปแบบการส่งออก:")
        lbl_mode.setFixedWidth(165)
        mode_row.addWidget(lbl_mode)
        self.combo_export_mode = QComboBox()
        self.combo_export_mode.addItem("📦 Images + .txt Captions (ชุดข้อมูลเทรน LoRA / Kohya_ss)", "DATASET")
        self.combo_export_mode.addItem("🖼️ Copy Images Only (คัดลอกเฉพาะไฟล์ภาพ ไม่สร้าง .txt)", "COPY_ONLY")
        self.combo_export_mode.addItem("📝 .txt Captions Only (สร้างเฉพาะไฟล์แท็กข้างไฟล์เดิม)", "TXT_ONLY")
        m_idx = self.combo_export_mode.findData((initial_mode or "DATASET").upper())
        self.combo_export_mode.setCurrentIndex(m_idx if m_idx >= 0 else 0)
        self.combo_export_mode.currentIndexChanged.connect(self._on_export_mode_changed)
        mode_row.addWidget(self.combo_export_mode, 1)
        opt_layout.addLayout(mode_row)

        self.chk_spaces = QCheckBox("🔤 แปลง _ เป็นเว้นวรรค (เช่น hatsune_miku -> hatsune miku สำหรับ Kohya_ss)")
        self.chk_spaces.setChecked(True)
        opt_layout.addWidget(self.chk_spaces)

        prefix_row = QHBoxLayout()
        lbl_pre = QLabel("Trigger Words (คั่นด้วย ,):")
        lbl_pre.setFixedWidth(165)
        prefix_row.addWidget(lbl_pre)
        self.input_prefix = QLineEdit()
        self.input_prefix.setPlaceholderText("เช่น miku_lora, masterpiece, best quality (เว้นว่างได้)")
        prefix_row.addWidget(self.input_prefix, 1)
        opt_layout.addLayout(prefix_row)

        excl_row = QHBoxLayout()
        lbl_excl = QLabel("ตัดแท็กที่ไม่เอา (Blacklist):")
        lbl_excl.setFixedWidth(165)
        excl_row.addWidget(lbl_excl)
        self.input_exclude_tags = QLineEdit()
        self.input_exclude_tags.setPlaceholderText("เช่น watermark, signature, monochrome, comic, speech_bubble (เว้นว่างได้)")
        excl_row.addWidget(self.input_exclude_tags, 1)
        opt_layout.addLayout(excl_row)

        thresh_row = QHBoxLayout()
        lbl_conf = QLabel("ความมั่นใจแท็กขั้นต่ำ:")
        lbl_conf.setFixedWidth(165)
        thresh_row.addWidget(lbl_conf)
        self.slider_conf = QSlider(Qt.Orientation.Horizontal)
        self.slider_conf.setRange(20, 85)
        self.slider_conf.setValue(35)
        self.lbl_conf_val = QLabel("0.35")
        self.lbl_conf_val.setStyleSheet("color: #38bdf8; font-weight: bold; min-width: 36px;")
        self.slider_conf.valueChanged.connect(lambda v: self.lbl_conf_val.setText(f"{v/100:.2f}"))
        thresh_row.addWidget(self.slider_conf, 1)
        thresh_row.addWidget(self.lbl_conf_val)
        opt_layout.addLayout(thresh_row)

        dir_row = QHBoxLayout()
        lbl_dir = QLabel("โฟลเดอร์ปลายทาง:")
        lbl_dir.setFixedWidth(165)
        dir_row.addWidget(lbl_dir)
        self.input_dir = QLineEdit(self.output_dir)
        self.input_dir.setPlaceholderText("เลือกโฟลเดอร์สำหรับบันทึกภาพ / Dataset...")
        dir_row.addWidget(self.input_dir, 1)
        self.btn_browse = QPushButton("📂 เลือกโฟลเดอร์...")
        self.btn_browse.clicked.connect(self.browse_dir)
        dir_row.addWidget(self.btn_browse)
        opt_layout.addLayout(dir_row)

        layout.addWidget(opt_group)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.lbl_status = QLabel("พร้อมส่งออกข้อมูล...")
        self.lbl_status.setStyleSheet("color: #9ca3af;")
        layout.addWidget(self.lbl_status)

        btn_row = QHBoxLayout()
        self.btn_export = QPushButton("🚀 เริ่มส่งออก Dataset (Images + .txt)")
        self.btn_export.setStyleSheet("background-color: #059669; border-color: #10b981; color: white; padding: 8px 18px;")
        self.btn_export.clicked.connect(self.start_export)
        btn_row.addWidget(self.btn_export)

        self.btn_cancel = QPushButton("🛑 หยุด (Cancel)")
        self.btn_cancel.setStyleSheet(
            "QPushButton { background-color: #991b1b; border-color: #ef4444; color: white; padding: 8px 14px; }"
            "QPushButton:hover { background-color: #dc2626; }"
            "QPushButton:disabled { background-color: #1a1a22; border-color: #2d2d36; color: #64748b; }"
        )
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self.cancel_export)
        btn_row.addWidget(self.btn_cancel)

        self.btn_open_out = QPushButton("📂 เปิดโฟลเดอร์ปลายทาง")
        self.btn_open_out.setVisible(False)
        self.btn_open_out.clicked.connect(self._open_output_folder)
        btn_row.addWidget(self.btn_open_out)

        btn_row.addStretch()
        btn_close = QPushButton("ปิด (Close)")
        btn_close.clicked.connect(self.close)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

        self._filter_debounce = QTimer(self)
        self._filter_debounce.setSingleShot(True)
        self._filter_debounce.setInterval(200)
        self._filter_debounce.timeout.connect(self._start_async_count)

        self._on_export_mode_changed()
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)
        safe_single_shot(0, self, self._start_async_count)

    def _active_base_paths(self):
        if self.selected_file_paths and self.rb_scope_selected.isChecked():
            return self.selected_file_paths
        return self.view_file_paths

    def _on_export_mode_changed(self):
        mode = self.combo_export_mode.currentData() or "DATASET"
        uses_captions = (mode != "COPY_ONLY")
        needs_dir = (mode != "TXT_ONLY")
        self.chk_spaces.setEnabled(uses_captions)
        self.input_prefix.setEnabled(uses_captions)
        self.input_exclude_tags.setEnabled(uses_captions)
        self.slider_conf.setEnabled(uses_captions)
        self.input_dir.setEnabled(needs_dir)
        self.btn_browse.setEnabled(needs_dir)
        if mode == "COPY_ONLY":
            self.btn_export.setText("📁 เริ่มคัดลอกไฟล์ภาพ (Copy Images)")
        elif mode == "TXT_ONLY":
            self.btn_export.setText("📝 เริ่มสร้างไฟล์แท็ก (.txt Only)")
        else:
            self.btn_export.setText("🚀 เริ่มส่งออก Dataset (Images + .txt)")

    def _schedule_count_refresh(self):
        self._candidates_loaded = False
        self._resolved_paths = []
        self.lbl_count.setText("⏳ กำลังคำนวณจำนวนไฟล์ที่ตรงเงื่อนไข...")
        self._filter_debounce.start()

    def _start_async_count(self):
        self._stop_count_worker()
        self._req_counter += 1
        req_id = self._req_counter
        base_paths = self._active_base_paths()
        rating_mode = self.combo_rating.currentData() or "SFW"
        query_text = self.input_filter_query.text().strip()

        if base_paths and rating_mode == "ALL" and not query_text:
            self._on_candidates_loaded(req_id, list(base_paths))
            return

        self._count_worker = _DatasetCountWorker(
            req_id, self.db_file, base_paths, rating_mode=rating_mode, query_text=query_text
        )
        self._count_worker.finished.connect(self._on_candidates_loaded)
        self._count_worker.start()

    @pyqtSlot(int, list)
    def _on_candidates_loaded(self, req_id, resolved_paths):
        if req_id != self._req_counter:
            return
        self._resolved_paths = list(resolved_paths or [])
        self._candidates_loaded = True
        base_paths = self._active_base_paths()
        if base_paths:
            self.lbl_count.setText(
                f"📊 ตรงตามเงื่อนไขพร้อมส่งออก: {len(self._resolved_paths):,} / {len(base_paths):,} ไฟล์"
            )
        else:
            self.lbl_count.setText(f"📊 ตรงตามเงื่อนไขพร้อมส่งออก: {len(self._resolved_paths):,} ไฟล์")

    def _stop_count_worker(self):
        w = self._count_worker
        self._count_worker = None
        if w is not None:
            try:
                w.finished.disconnect(self._on_candidates_loaded)
            except Exception:
                pass
            if w.isRunning():
                w.stop()
                if not w.wait(300):
                    try:
                        w.setParent(None)
                    except Exception:
                        pass
                    _DETACHED_COMPONENT_THREADS.add(w)
                    try:
                        w.finished.connect(
                            lambda t=w: (_DETACHED_COMPONENT_THREADS.discard(t), t.deleteLater())
                        )
                    except Exception:
                        pass

    def _cleanup_export_workers(self):
        self._is_closing = True
        if hasattr(self, "_filter_debounce"):
            self._filter_debounce.stop()
        self._stop_count_worker()
        if self.worker is not None:
            try:
                self.worker.signals.progress.disconnect(self.on_progress)
            except Exception:
                pass
            try:
                self.worker.signals.finished.disconnect(self.on_finished)
            except Exception:
                pass
            try:
                self.worker.stop()
            except Exception:
                pass

    def closeEvent(self, event):
        self._cleanup_export_workers()
        super().closeEvent(event)

    def reject(self):
        self._cleanup_export_workers()
        super().reject()

    def browse_dir(self):
        d = QFileDialog.getExistingDirectory(self, "เลือกโฟลเดอร์สำหรับบันทึกภาพ / Dataset", self.input_dir.text())
        if d:
            self.input_dir.setText(d)

    def _open_output_folder(self):
        target = self._last_exported_dir or self.input_dir.text().strip()
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def cancel_export(self):
        if self.worker is not None:
            self.worker.stop()
            self.btn_cancel.setEnabled(False)
            self.lbl_status.setText("🛑 กำลังหยุดการส่งออก...")

    def start_export(self):
        mode = self.combo_export_mode.currentData() or "DATASET"
        copy_images = (mode in ("DATASET", "COPY_ONLY"))
        write_captions = (mode in ("DATASET", "TXT_ONLY"))

        out_dir = self.input_dir.text().strip()
        if copy_images and not out_dir:
            QMessageBox.warning(self, "แจ้งเตือน", "กรุณาเลือกโฟลเดอร์ปลายทางสำหรับบันทึกไฟล์")
            return
        if hasattr(self, "_filter_debounce"):
            self._filter_debounce.stop()
        if not self._candidates_loaded:
            cw = self._count_worker
            if cw is not None and cw.isRunning() and cw.wait(4000):
                self._resolved_paths = list(getattr(cw, "result_paths", []))
                self._candidates_loaded = True
            else:
                self._stop_count_worker()
                conn = sqlite3.connect(self.db_file, timeout=10.0)
                try:
                    self._resolved_paths = _DatasetCountWorker.resolve_dataset_paths(
                        conn,
                        self._active_base_paths(),
                        rating_mode=self.combo_rating.currentData() or "SFW",
                        query_text=self.input_filter_query.text().strip(),
                    )
                    self._candidates_loaded = True
                finally:
                    conn.close()
        if not self._resolved_paths:
            QMessageBox.warning(self, "แจ้งเตือน", "ไม่พบไฟล์ที่ตรงตามเงื่อนไขสำหรับส่งออก")
            return

        from workers import DatasetExportWorker
        self.btn_export.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.btn_open_out.setVisible(False)
        self.progress_bar.setValue(0)
        self.lbl_status.setText(
            "⏳ กำลังคัดลอกไฟล์รูปภาพ..." if mode == "COPY_ONLY" else "⏳ กำลังส่งออกไฟล์รูปภาพและ .txt captions..."
        )

        self.worker = DatasetExportWorker(
            file_paths=self._resolved_paths,
            output_dir=out_dir,
            db_file=self.db_file,
            min_confidence=self.slider_conf.value() / 100.0,
            format_spaces=self.chk_spaces.isChecked(),
            prefix_tags=self.input_prefix.text().strip(),
            copy_images=copy_images,
            write_captions=write_captions,
            exclude_tags=self.input_exclude_tags.text().strip(),
        )
        self.worker.signals.progress.connect(self.on_progress)
        self.worker.signals.finished.connect(self.on_finished)
        QThreadPool.globalInstance().start(self.worker)

    @pyqtSlot(int, int, str)
    def on_progress(self, cur, tot, fname):
        if getattr(self, "_is_closing", False):
            return
        pct = int((cur / tot) * 100) if tot > 0 else 0
        self.progress_bar.setValue(pct)
        self.lbl_status.setText(f"กำลังดำเนินการ ({cur:,}/{tot:,}): {fname}")

    @pyqtSlot(int, str)
    def on_finished(self, count, out_dir):
        if getattr(self, "_is_closing", False):
            return
        was_cancelled = bool(self.worker and self.worker.was_cancelled)
        self.worker = None
        self.btn_export.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self._last_exported_dir = out_dir or ""
        if out_dir and os.path.isdir(out_dir):
            self.btn_open_out.setVisible(True)

        if was_cancelled:
            self.lbl_status.setText(f"🛑 หยุดการส่งออกแล้ว (ดำเนินการไปแล้ว {count:,} ไฟล์)")
            QMessageBox.information(
                self, "หยุดการส่งออกแล้ว",
                f"หยุดการทำงานแล้ว (คัดลอก/ส่งออกไปแล้ว {count:,} ไฟล์)"
            )
        else:
            self.progress_bar.setValue(100)
            self.lbl_status.setText(f"✅ เสร็จสมบูรณ์ทั้งหมด {count:,} ไฟล์ ไปยัง {out_dir}")
            QMessageBox.information(
                self, "ส่งออกข้อมูลสำเร็จ",
                f"ดำเนินการส่งออก/คัดลอกจำนวน {count:,} ไฟล์ เรียบร้อยแล้ว!\n(ไฟล์ต้นฉบับในคลังเดิมไม่ถูกแก้ไข)"
            )


class DuplicateFinderDialog(MinimizableDialog):
    """
    Perceptual Hash (dHash) Duplicate & Similar Artwork Finder Dialog.
    Detects identical and visually similar artworks across folders.
    """
    def __init__(self, parent=None, root_path=None, db_file=DB_FILE):
        super().__init__(parent)
        self.root_path = root_path
        self.db_file = db_file or DB_FILE
        self.worker = None
        self.duplicate_groups = []
        self.deleted_paths = []
        self.affected_artists = set()
        self._is_closing = False

        self.setWindowTitle("🔍 Duplicate & Similar Artwork Finder (ค้นหาภาพซ้ำด้วย Perceptual dHash)")
        self.resize(820, 620)
        self.setStyleSheet("""
            QDialog { background-color: #121216; color: #e5e7eb; }
            QListWidget {
                background-color: #181822; color: #f3f4f6;
                border: 1px solid #2d2d38; border-radius: 8px; padding: 6px;
                font-size: 12px;
            }
            QListWidget::item { padding: 6px; border-bottom: 1px solid #222230; }
            QListWidget::item:selected { background-color: #2563eb; color: white; }
            QPushButton {
                background-color: #252538; color: #f3f4f6;
                border: 1px solid #3b82f6; border-radius: 6px;
                padding: 6px 12px; font-weight: bold;
            }
            QPushButton:hover { background-color: #3b82f6; color: white; }
            QComboBox {
                background-color: #1e1e2a; color: white;
                border: 1px solid #374151; border-radius: 6px; padding: 5px;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        lbl_title = QLabel("🔍 ค้นหาภาพซ้ำและภาพที่คล้ายกัน (64-bit Perceptual dHash)")
        lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #60a5fa;")
        layout.addWidget(lbl_title)

        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("ความละเอียดการเทียบภาพ:"))
        self.combo_dist = QComboBox()
        self.combo_dist.addItem("🎯 เหมือนกันเป๊ะ 100% (Hamming Distance = 0)", 0)
        self.combo_dist.addItem("🔍 ภาพเดียวกันแต่ต่างขนาด/การบีบอัด (Distance <= 2)", 2)
        self.combo_dist.addItem("✨ ภาพคล้ายคลึง / Variations (Distance <= 4) [แนะนำ]", 4)
        self.combo_dist.addItem("🌐 ค้นหากว้าง (Distance <= 6)", 6)
        self.combo_dist.setCurrentIndex(1)
        top_row.addWidget(self.combo_dist, 1)

        self.btn_scan = QPushButton("🚀 เริ่มสแกนหาภาพซ้ำ (Start Scan)")
        self.btn_scan.setStyleSheet("background-color: #059669; color: white;")
        self.btn_scan.clicked.connect(self.start_scan)
        top_row.addWidget(self.btn_scan)
        layout.addLayout(top_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.lbl_status = QLabel("กดปุ่ม 'เริ่มสแกนหาภาพซ้ำ' เพื่อคำนวณ dHash และเปรียบเทียบภาพในคลัง")
        self.lbl_status.setStyleSheet("color: #9ca3af;")
        layout.addWidget(self.lbl_status)

        self.list_results = QListWidget()
        self.list_results.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list_results.itemDoubleClicked.connect(self.on_item_double_clicked)
        layout.addWidget(self.list_results, 1)

        footer = QHBoxLayout()
        btn_preview = QPushButton("🖼️ เปิดดูใน Lightbox")
        btn_preview.clicked.connect(self.open_selected_in_lightbox)
        footer.addWidget(btn_preview)

        btn_explorer = QPushButton("📂 แสดงใน Explorer")
        btn_explorer.clicked.connect(self.open_selected_in_explorer)
        footer.addWidget(btn_explorer)

        btn_delete = QPushButton("🗑️ ลบไฟล์ที่เลือกออกจากดิสก์")
        btn_delete.setStyleSheet("background-color: #7f1d1d; border-color: #ef4444; color: #fecaca;")
        btn_delete.clicked.connect(self.delete_selected_files)
        footer.addWidget(btn_delete)

        footer.addStretch()
        btn_close = QPushButton("ปิด (Close)")
        btn_close.clicked.connect(self.close)
        footer.addWidget(btn_close)
        layout.addLayout(footer)
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def start_scan(self):
        from workers import DuplicateScannerWorker
        self.btn_scan.setEnabled(False)
        self.list_results.clear()
        self.progress_bar.setValue(0)
        self.lbl_status.setText("⏳ กำลังคำนวณ Perceptual dHash และค้นหาภาพซ้ำ...")

        dist = self.combo_dist.currentData()
        self.worker = DuplicateScannerWorker(
            root_path=self.root_path,
            db_file=self.db_file,
            max_hamming_distance=dist if dist is not None else 2
        )
        self.worker.signals.progress.connect(self.on_progress)
        self.worker.signals.finished.connect(self.on_finished)
        QThreadPool.globalInstance().start(self.worker)

    @pyqtSlot(int, int, str)
    def on_progress(self, cur, tot, fname):
        if getattr(self, "_is_closing", False):
            return
        pct = int((cur / tot) * 100) if tot > 0 else 0
        self.progress_bar.setValue(pct)
        self.lbl_status.setText(f"กำลังตรวจสอบ ({cur:,}/{tot:,}): {fname}")

    @pyqtSlot(list)
    def on_finished(self, groups):
        if getattr(self, "_is_closing", False):
            return
        self.btn_scan.setEnabled(True)
        self.progress_bar.setValue(100)
        self.duplicate_groups = groups or []
        self.list_results.clear()

        if not self.duplicate_groups:
            self.lbl_status.setText("✨ ไม่พบภาพซ้ำในคลังรูปภาพของคุณ")
            return

        total_dups = sum(len(g) for g in self.duplicate_groups)
        self.lbl_status.setText(f"✅ พบกลุ่มภาพซ้ำ/คล้ายกันทั้งหมด {len(self.duplicate_groups):,} กลุ่ม (รวม {total_dups:,} ไฟล์) - ดับเบิลคลิกเพื่อดูภาพ")

        for g_idx, group in enumerate(self.duplicate_groups, 1):
            hdr = QListWidgetItem(f"━━━ 📁 กลุ่มที่ #{g_idx} ({len(group)} ไฟล์ที่คล้ายกัน) ━━━")
            hdr.setFlags(Qt.ItemFlag.NoItemFlags)
            hdr.setForeground(QColor("#60a5fa"))
            self.list_results.addItem(hdr)

            for rank, (path, size, mtime, dhash) in enumerate(group):
                tag = "👑 [ไฟล์ใหญ่สุด/ต้นฉบับ]" if rank == 0 else "📄 [ไฟล์ซ้ำ/ขนาดเล็กกว่า]"
                folder_name = os.path.basename(os.path.dirname(path))
                item = QListWidgetItem(f"   {tag} {os.path.basename(path)}  ({format_size(size)})  — โฟลเดอร์: {folder_name}  [dHash: {dhash}]")
                item.setData(Qt.ItemDataRole.UserRole, path)
                self.list_results.addItem(item)

    def on_item_double_clicked(self, item):
        path = item.data(Qt.ItemDataRole.UserRole)
        if path and os.path.exists(path):
            from lightbox_viewer import LightboxViewerDialog
            dlg = LightboxViewerDialog([path], 0, self, db_file=self.db_file)
            dlg.exec()

    def open_selected_in_lightbox(self):
        paths = [
            it.data(Qt.ItemDataRole.UserRole)
            for it in self.list_results.selectedItems()
            if it.data(Qt.ItemDataRole.UserRole) and os.path.exists(it.data(Qt.ItemDataRole.UserRole))
        ]
        if paths:
            from lightbox_viewer import LightboxViewerDialog
            dlg = LightboxViewerDialog(paths, 0, self, db_file=self.db_file)
            dlg.exec()

    def open_selected_in_explorer(self):
        for it in self.list_results.selectedItems():
            p = it.data(Qt.ItemDataRole.UserRole)
            if p and os.path.exists(p):
                show_in_file_manager(p)
                break

    def delete_selected_files(self):
        selected_items = [it for it in self.list_results.selectedItems() if it.data(Qt.ItemDataRole.UserRole)]
        if not selected_items:
            return
        reply = QMessageBox.question(
            self, "ยืนยันการลบไฟล์ซ้ำ",
            f"คุณต้องการลบไฟล์ที่เลือกจำนวน {len(selected_items)} ไฟล์ ออกจากดิสก์ถาวรใช่หรือไม่?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        deleted = 0
        conn = None
        try:
            conn = sqlite3.connect(self.db_file, timeout=15.0)
            cursor = conn.cursor()
            for it in selected_items:
                p = it.data(Qt.ItemDataRole.UserRole)
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                        cursor.execute("DELETE FROM file_index WHERE path = ?", (p,))
                        cursor.execute("DELETE FROM file_thumbnails WHERE path = ?", (p,))
                        cursor.execute("DELETE FROM file_tags WHERE path = ?", (p,))
                        self.deleted_paths.append(p)
                        parent_dir = os.path.dirname(p)
                        aid = os.path.basename(parent_dir)
                        if aid:
                            self.affected_artists.add(aid)
                        row = self.list_results.row(it)
                        self.list_results.takeItem(row)
                        deleted += 1
                    except Exception:
                        pass
            # Refresh affected folder counts & invalidate covers in thumbnails
            if self.affected_artists:
                from config import ALL_MEDIA_EXT
                for aid in self.affected_artists:
                    try:
                        # Find parent folder from deleted paths matching this aid
                        sample = next((dp for dp in self.deleted_paths if os.path.basename(os.path.dirname(dp)) == aid), None)
                        pdir = os.path.dirname(sample) if sample else None
                        if pdir and os.path.isdir(pdir):
                            st = os.stat(pdir)
                            cnt = sum(
                                1 for e in os.scandir(pdir)
                                if not e.name.startswith('.') and os.path.splitext(e.name)[1].lower() in ALL_MEDIA_EXT
                            )
                            cursor.execute(
                                "UPDATE thumbnails SET image_data = NULL, file_count = ?, folder_mtime = ? WHERE artist_id = ?",
                                (cnt, st.st_mtime, aid),
                            )
                    except Exception:
                        pass
            conn.commit()
            if deleted > 0:
                from database import invalidate_tag_stats_cache
                invalidate_tag_stats_cache(self.db_file)
        finally:
            if conn is not None:
                try: conn.close()
                except Exception: pass
        self.lbl_status.setText(f"🗑️ ลบไฟล์ซ้ำเรียบร้อยแล้ว {deleted} ไฟล์")

    def _cleanup_dup_worker(self):
        self._is_closing = True
        if self.worker is not None:
            try:
                self.worker.signals.progress.disconnect(self.on_progress)
            except Exception:
                pass
            try:
                self.worker.signals.finished.disconnect(self.on_finished)
            except Exception:
                pass
            try:
                self.worker.stop()
            except Exception:
                pass

    def closeEvent(self, event):
        self._cleanup_dup_worker()
        super().closeEvent(event)

    def reject(self):
        self._cleanup_dup_worker()
        super().reject()


class CorruptFileDialog(MinimizableDialog):
    """
    Read-only Media Integrity / Corrupt File Checker dialog.
    Scans images, GIFs, Ugoira ZIPs, and videos without modifying or deleting any file,
    and supports exporting findings to CSV.
    """
    def __init__(self, parent=None, root_path=None):
        super().__init__(parent)
        self.root_path = root_path or ""
        self.worker = None
        self.corrupt_files = []  # [(path, problem), ...]
        self._is_closing = False

        self.setWindowTitle("🩺 Corrupt File Checker (ตรวจไฟล์เสียแบบอ่านอย่างเดียว)")
        self.resize(800, 560)
        self.setStyleSheet("""
            QDialog { background-color: #121216; color: #e5e7eb; }
            QListWidget {
                background-color: #181822; color: #f3f4f6;
                border: 1px solid #2d2d38; border-radius: 8px; padding: 6px;
                font-size: 12px;
            }
            QListWidget::item { padding: 6px; border-bottom: 1px solid #222230; }
            QListWidget::item:selected { background-color: #2563eb; color: white; }
            QPushButton {
                background-color: #252538; color: #f3f4f6;
                border: 1px solid #3b82f6; border-radius: 6px;
                padding: 6px 12px; font-weight: bold;
            }
            QPushButton:hover { background-color: #3b82f6; color: white; }
            QPushButton:disabled { background-color: #1a1a22; border-color: #2d2d36; color: #64748b; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        lbl_title = QLabel("🩺 ตรวจหาไฟล์ภาพ / วิดีโอ / Ugoira ที่เสียหาย (ไม่แก้ไขหรือลบไฟล์ต้นฉบับ)")
        lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #38bdf8;")
        layout.addWidget(lbl_title)

        top_row = QHBoxLayout()
        self.input_root = QLineEdit(self.root_path)
        self.input_root.setPlaceholderText("เลือกโฟลเดอร์ที่ต้องการตรวจ...")
        top_row.addWidget(self.input_root, 1)

        self.btn_browse = QPushButton("📂 Browse...")
        self.btn_browse.clicked.connect(self._browse_root)
        top_row.addWidget(self.btn_browse)

        self.btn_scan = QPushButton("🚀 เริ่มตรวจไฟล์เสีย")
        self.btn_scan.setStyleSheet("background-color: #059669; border-color: #10b981; color: white;")
        self.btn_scan.clicked.connect(self.start_scan)
        top_row.addWidget(self.btn_scan)

        self.btn_stop = QPushButton("⏹️ หยุด")
        self.btn_stop.setStyleSheet("background-color: #991b1b; border-color: #ef4444; color: white;")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_scan)
        top_row.addWidget(self.btn_stop)
        layout.addLayout(top_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.lbl_status = QLabel("กดปุ่ม 'เริ่มตรวจไฟล์เสีย' เพื่อตรวจสอบแบบอ่านอย่างเดียว")
        self.lbl_status.setStyleSheet("color: #9ca3af;")
        layout.addWidget(self.lbl_status)

        self.list_results = QListWidget()
        self.list_results.itemDoubleClicked.connect(self._on_item_double_clicked)
        layout.addWidget(self.list_results, 1)

        footer = QHBoxLayout()
        self.btn_explorer = QPushButton("📂 แสดงใน Explorer")
        self.btn_explorer.clicked.connect(self._open_selected_in_explorer)
        footer.addWidget(self.btn_explorer)

        self.btn_export_csv = QPushButton("📄 Export CSV...")
        self.btn_export_csv.setEnabled(False)
        self.btn_export_csv.clicked.connect(self.export_csv)
        footer.addWidget(self.btn_export_csv)

        footer.addStretch()
        btn_close = QPushButton("ปิด (Close)")
        btn_close.clicked.connect(self.close)
        footer.addWidget(btn_close)
        layout.addLayout(footer)

        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def _browse_root(self):
        folder = QFileDialog.getExistingDirectory(self, "เลือกโฟลเดอร์ที่ต้องการตรวจสอบ", self.input_root.text())
        if folder:
            self.root_path = folder
            self.input_root.setText(folder)

    def start_scan(self):
        target = self.input_root.text().strip()
        if not target or not os.path.isdir(target):
            QMessageBox.warning(self, "โฟลเดอร์ไม่ถูกต้อง", "กรุณาเลือกโฟลเดอร์ที่มีอยู่จริงก่อนเริ่มตรวจสอบ")
            return
        from workers import CorruptScannerWorker
        self.root_path = target
        self.corrupt_files = []
        self.list_results.clear()
        self.progress_bar.setValue(0)
        self.btn_scan.setEnabled(False)
        self.btn_browse.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_export_csv.setEnabled(False)
        self.lbl_status.setText("⏳ กำลังรวบรวมรายชื่อไฟล์และตรวจสอบความสมบูรณ์...")

        self.worker = CorruptScannerWorker(target)
        self.worker.signals.progress.connect(self.on_progress)
        self.worker.signals.finished.connect(self.on_finished)
        QThreadPool.globalInstance().start(self.worker)

    def stop_scan(self):
        if self.worker is not None:
            self.worker.stop()
            self.btn_stop.setEnabled(False)
            self.lbl_status.setText("🛑 กำลังหยุดการตรวจสอบ...")

    @pyqtSlot(int, int, str)
    def on_progress(self, cur, tot, fname):
        if getattr(self, "_is_closing", False):
            return
        pct = int((cur / tot) * 100) if tot > 0 else 0
        self.progress_bar.setValue(pct)
        self.lbl_status.setText(f"กำลังตรวจ ({cur:,}/{tot:,}): {fname}")

    @pyqtSlot(list, int)
    def on_finished(self, bad_files, total_checked):
        if getattr(self, "_is_closing", False):
            return
        self.worker = None
        self.btn_scan.setEnabled(True)
        self.btn_browse.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.corrupt_files = list(bad_files or [])
        self.progress_bar.setValue(100)
        self.list_results.clear()

        if not self.corrupt_files:
            self.btn_export_csv.setEnabled(False)
            self.lbl_status.setText(f"✅ ตรวจเสร็จแล้ว {total_checked:,} ไฟล์ — ไม่พบไฟล์เสียหาย!")
            return

        self.btn_export_csv.setEnabled(True)
        self.lbl_status.setText(
            f"⚠️ ตรวจแล้ว {total_checked:,} ไฟล์ — พบไฟล์เสีย {len(self.corrupt_files):,} ไฟล์ (ดับเบิลคลิกเพื่อเปิดใน Explorer)"
        )
        for path, problem in self.corrupt_files:
            item = QListWidgetItem(f"❌ {os.path.basename(path)}  —  [{problem}]  ({os.path.dirname(path)})")
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.list_results.addItem(item)

    def _on_item_double_clicked(self, item):
        p = item.data(Qt.ItemDataRole.UserRole)
        if p and os.path.exists(p):
            show_in_file_manager(p)

    def _open_selected_in_explorer(self):
        cur = self.list_results.currentItem()
        if cur is not None:
            self._on_item_double_clicked(cur)

    def export_csv(self, output_path=None):
        import csv
        if not self.corrupt_files:
            return False
        target = output_path
        if not target:
            default_csv = os.path.join(self.root_path or os.getcwd(), "corrupt_files.csv")
            target, _ = QFileDialog.getSaveFileName(self, "Save Corrupt Files Report (CSV)", default_csv, "CSV Files (*.csv)")
        if not target:
            return False
        with open(target, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["path", "problem"])
            writer.writerows(self.corrupt_files)
        self.lbl_status.setText(f"📄 บันทึกรายงานแล้ว: {target} ({len(self.corrupt_files):,} ไฟล์)")
        return True

    def _cleanup_corrupt_worker(self):
        self._is_closing = True
        if self.worker is not None:
            try:
                self.worker.signals.progress.disconnect(self.on_progress)
            except Exception:
                pass
            try:
                self.worker.signals.finished.disconnect(self.on_finished)
            except Exception:
                pass
            try:
                self.worker.stop()
            except Exception:
                pass

    def closeEvent(self, event):
        self._cleanup_corrupt_worker()
        super().closeEvent(event)

    def reject(self):
        self._cleanup_corrupt_worker()
        super().reject()


class FlowLayout(QLayout):
    """Lightweight horizontal wrapping layout for tag chips and active filter pills."""
    def __init__(self, parent=None, margin=0, h_spacing=6, v_spacing=6):
        super().__init__(parent)
        self._items = []
        self._h_space = h_spacing
        self._v_space = v_spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def __del__(self):
        while self.count():
            self.takeAt(0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def clear_widgets(self):
        while self.count():
            item = self.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _do_layout(self, rect, test_only):
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = eff.x()
        y = eff.y()
        line_h = 0
        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden() and not test_only:
                continue
            hint = item.sizeHint()
            next_x = x + hint.width() + self._h_space
            if next_x - self._h_space > eff.right() and line_h > 0:
                x = eff.x()
                y = y + line_h + self._v_space
                next_x = x + hint.width() + self._h_space
                line_h = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_h = max(line_h, hint.height())
        return y + line_h - rect.y() + m.bottom()


class QuickInspectorPanel(QFrame):
    """Collapsible right-side inspector drawer showing artwork/folder preview, metadata, and clickable tag chips."""
    tag_clicked = pyqtSignal(str)
    open_lightbox_requested = pyqtSignal(str)
    favorite_toggled = pyqtSignal(str)
    scan_folder_requested = pyqtSignal(str, str)
    close_requested = pyqtSignal()

    def __init__(self, parent=None, db_file=DB_FILE):
        super().__init__(parent)
        self.setObjectName("QuickInspectorPanel")
        self.db_file = db_file
        self.current_mode = None  # 'file' | 'folder' | None
        self.current_path = None
        self.current_artist_name = None
        self.setMinimumWidth(270)
        self.setMaximumWidth(420)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        lbl_hdr = QLabel("ℹ️ Quick Inspector")
        lbl_hdr.setStyleSheet("font-size: 13px; font-weight: bold; color: #93c5fd; background: transparent; border: none;")
        hdr.addWidget(lbl_hdr)
        hdr.addStretch()
        self.btn_close = QPushButton("✕")
        self.btn_close.setFixedSize(24, 24)
        self.btn_close.setToolTip("Close Inspector (I)")
        self.btn_close.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #9ca3af; font-weight: bold; padding: 0px; }"
            "QPushButton:hover { color: #ffffff; background: #2d2d38; border-radius: 4px; }"
        )
        self.btn_close.clicked.connect(self.close_requested.emit)
        hdr.addWidget(self.btn_close)
        root.addLayout(hdr)

        # Scrollable content
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        content = QWidget()
        content.setStyleSheet("background: transparent;")
        self.body_layout = QVBoxLayout(content)
        self.body_layout.setContentsMargins(0, 0, 4, 0)
        self.body_layout.setSpacing(10)

        # Preview image box
        self.lbl_preview = QLabel("คลิกเลือกภาพหรือโฟลเดอร์\nเพื่อดูรายละเอียดและแท็ก")
        self.lbl_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_preview.setFixedHeight(192)
        self.lbl_preview.setStyleSheet(
            "QLabel { background-color: #0e0e13; border: 1px solid #262630; border-radius: 8px; color: #6b7280; padding: 6px; }"
        )
        self.body_layout.addWidget(self.lbl_preview)

        # Title & Meta
        self.lbl_title = QLabel("No selection")
        self.lbl_title.setWordWrap(True)
        self.lbl_title.setStyleSheet("font-size: 13px; font-weight: bold; color: #f3f4f6; background: transparent;")
        self.body_layout.addWidget(self.lbl_title)

        self.lbl_rating = QLabel("")
        self.lbl_rating.setVisible(False)
        self.body_layout.addWidget(self.lbl_rating)

        self.lbl_meta = QLabel("")
        self.lbl_meta.setWordWrap(True)
        self.lbl_meta.setStyleSheet("font-size: 12px; color: #9ca3af; background: transparent;")
        self.body_layout.addWidget(self.lbl_meta)

        # Quick action buttons
        act_row = QHBoxLayout()
        act_row.setSpacing(6)
        self.btn_fav = QPushButton("☆ Fav")
        self.btn_fav.setStyleSheet("padding: 5px 8px; font-size: 12px;")
        self.btn_fav.clicked.connect(self._on_fav_clicked)
        act_row.addWidget(self.btn_fav)

        self.btn_primary = QPushButton("🔍 Lightbox")
        self.btn_primary.setStyleSheet("padding: 5px 8px; font-size: 12px;")
        self.btn_primary.clicked.connect(self._on_primary_clicked)
        act_row.addWidget(self.btn_primary)

        self.btn_explorer = QPushButton("📂 Open")
        self.btn_explorer.setStyleSheet("padding: 5px 8px; font-size: 12px;")
        self.btn_explorer.clicked.connect(self._on_explorer_clicked)
        act_row.addWidget(self.btn_explorer)
        self.body_layout.addLayout(act_row)

        # Tags section
        self.tags_container = QWidget()
        self.tags_container.setStyleSheet("background: transparent;")
        self.tags_outer_layout = QVBoxLayout(self.tags_container)
        self.tags_outer_layout.setContentsMargins(0, 4, 0, 0)
        self.tags_outer_layout.setSpacing(8)
        self.body_layout.addWidget(self.tags_container)

        self.body_layout.addStretch()
        scroll.setWidget(content)
        root.addWidget(scroll)

        self.clear_inspection()

    def _clear_tags_container(self):
        while self.tags_outer_layout.count():
            item = self.tags_outer_layout.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _add_tag_group(self, heading, tags_list, prefix, bg_hex, border_hex, text_hex, max_items=24):
        if not tags_list:
            return
        group_widget = QWidget()
        group_widget.setStyleSheet("background: transparent;")
        gl = QVBoxLayout(group_widget)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(5)

        lbl = QLabel(heading)
        lbl.setStyleSheet("font-size: 11px; font-weight: bold; color: #9ca3af; background: transparent;")
        gl.addWidget(lbl)

        chips_host = QWidget()
        chips_host.setStyleSheet("background: transparent;")
        fl = FlowLayout(chips_host, margin=0, h_spacing=5, v_spacing=5)
        chip_css = (
            f"QPushButton {{ background-color: {bg_hex}; border: 1px solid {border_hex}; "
            f"border-radius: 10px; padding: 2px 8px; color: {text_hex}; font-size: 11px; font-weight: 600; }}"
            f"QPushButton:hover {{ border: 1px solid #ffffff; color: #ffffff; }}"
        )
        for t in tags_list[:max_items]:
            tag_name = t[0] if isinstance(t, (tuple, list)) else str(t)
            if not tag_name or tag_name == "__none__":
                continue
            btn = QPushButton(tag_name.replace("_", " "))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"Click to search: {prefix}{tag_name}")
            btn.setStyleSheet(chip_css)
            query = f"{prefix}{tag_name}"
            btn.clicked.connect(lambda _checked=False, q=query: self.tag_clicked.emit(q))
            fl.addWidget(btn)
        if len(tags_list) > max_items:
            more = QLabel(f"+{len(tags_list) - max_items} more")
            more.setStyleSheet("font-size: 11px; color: #6b7280; padding: 2px 4px;")
            fl.addWidget(more)

        gl.addWidget(chips_host)
        self.tags_outer_layout.addWidget(group_widget)

    def clear_inspection(self):
        self.current_mode = None
        self.current_path = None
        self.current_artist_name = None
        self.lbl_preview.setPixmap(QPixmap())
        self.lbl_preview.setText("คลิกเลือกภาพหรือโฟลเดอร์\nเพื่อดูรายละเอียดและแท็ก")
        self.lbl_title.setText("ไม่ได้เลือกรายการ")
        self.lbl_rating.setVisible(False)
        self.lbl_meta.setText("คลิก 1 ครั้งที่รูปภาพเพื่อดูแท็กและกดค้นหาทันที")
        self.btn_fav.setVisible(False)
        self.btn_primary.setVisible(False)
        self.btn_explorer.setVisible(False)
        self._clear_tags_container()

    def _set_preview_pixmap(self, pix):
        if pix and not pix.isNull():
            scaled = pix.scaled(
                238, 180,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.lbl_preview.setText("")
            self.lbl_preview.setPixmap(scaled)
        else:
            self.lbl_preview.setPixmap(QPixmap())
            self.lbl_preview.setText("No preview")

    def inspect_file(self, file_path, icon=None, db_file=None):
        from database import get_file_tags

        self.current_mode = "file"
        self.current_path = file_path
        self.current_artist_name = None
        active_db = db_file or self.db_file

        fname = os.path.basename(file_path) if file_path else ""
        self.lbl_title.setText(fname or "Unknown File")

        # Preview: try cached thumbnail from icon first, or load file thumbnail safely
        pix = None
        if icon is not None and not icon.isNull():
            pix = icon.pixmap(240, 240)
        if (pix is None or pix.isNull()) and file_path and os.path.exists(file_path):
            p = QPixmap(file_path)
            if not p.isNull():
                pix = p
        self._set_preview_pixmap(pix)

        # File stats
        meta_parts = []
        date_parts = []
        if file_path and os.path.exists(file_path):
            try:
                st = os.stat(file_path)
                meta_parts.append(f"📦 {format_size(st.st_size)}")
                m_str = format_timestamp(st.st_mtime)
                c_str = format_timestamp(get_file_ctime(st))
                if m_str:
                    date_parts.append(f"📅 Modified: {m_str}")
                if c_str:
                    date_parts.append(f"🕒 Created: {c_str}")
            except Exception:
                pass
            ext = os.path.splitext(file_path)[1].lower()
            if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"):
                try:
                    from PIL import Image
                    with Image.open(file_path) as im:
                        meta_parts.append(f"📐 {im.width}×{im.height}")
                except Exception:
                    pass
            parent_name = os.path.basename(os.path.dirname(file_path))
            if parent_name:
                meta_parts.append(f"📁 {parent_name}")
        meta_lines = []
        if meta_parts:
            meta_lines.append("  •  ".join(meta_parts))
        if date_parts:
            meta_lines.extend(date_parts)
        self.lbl_meta.setText("\n".join(meta_lines) if meta_lines else (file_path or ""))

        # Tags & Rating from DB
        tags = get_file_tags(active_db, file_path) if file_path else {}
        has_rating = any(cat in (5, 9) for _, cat, _ in (tags or {}).get("all", []))
        rating = (tags or {}).get("rating") if has_rating else None
        is_fav = bool((tags or {}).get("is_favorite"))

        if rating:
            r_low = str(rating).lower()
            if r_low == "general":
                self.lbl_rating.setText("🟢 SFW (General)")
                self.lbl_rating.setStyleSheet(
                    "background: #064e3b; color: #a7f3d0; border: 1px solid #10b981; border-radius: 6px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
            elif r_low == "sensitive":
                self.lbl_rating.setText("⚠️ Sensitive / Ecchi")
                self.lbl_rating.setStyleSheet(
                    "background: #78350f; color: #fde68a; border: 1px solid #f59e0b; border-radius: 6px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
            else:
                self.lbl_rating.setText(f"🔞 NSFW ({r_low.title()})")
                self.lbl_rating.setStyleSheet(
                    "background: #7f1d1d; color: #fecaca; border: 1px solid #ef4444; border-radius: 6px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
                )
            self.lbl_rating.setVisible(True)
        else:
            self.lbl_rating.setVisible(False)

        self.btn_fav.setVisible(True)
        self.btn_fav.setText("⭐ Favorited" if is_fav else "☆ Fav")
        self.btn_primary.setVisible(True)
        self.btn_primary.setText("🔍 Lightbox")
        self.btn_explorer.setVisible(True)
        self.btn_explorer.setText("📂 Folder")

        self._clear_tags_container()
        chars = (tags or {}).get("characters") or []
        series = (tags or {}).get("series") or []
        custom = (tags or {}).get("custom") or []
        general = (tags or {}).get("general") or []

        self._add_tag_group("👤 Characters (คลิกเพื่อค้นหา)", chars, "char:", "#312e81", "#6366f1", "#e0e7ff", max_items=12)
        self._add_tag_group("🎬 Series / Copyright", series, "series:", "#064e3b", "#10b981", "#d1fae5", max_items=8)
        self._add_tag_group("🏷️ Custom Tags", custom, "tag:", "#78350f", "#f59e0b", "#fef3c7", max_items=12)
        self._add_tag_group("🔖 General Tags", general, "tag:", "#1f2937", "#4b5563", "#e5e7eb", max_items=24)

        if not (chars or series or custom or general):
            empty = QLabel("ยังไม่มีแท็ก AI สำหรับไฟล์นี้")
            empty.setStyleSheet("font-size: 12px; color: #6b7280; padding: 4px 0px;")
            self.tags_outer_layout.addWidget(empty)

    def inspect_folder(self, folder_path, artist_id, display_name, file_count=0, icon=None, mtime=0.0, ctime=0.0):
        self.current_mode = "folder"
        self.current_path = folder_path
        self.current_artist_name = display_name or str(artist_id)

        self.lbl_title.setText(self.current_artist_name)
        self.lbl_rating.setVisible(False)
        if (not mtime or not ctime) and folder_path and os.path.isdir(folder_path):
            try:
                st = os.stat(folder_path)
                if not mtime:
                    mtime = st.st_mtime
                if not ctime:
                    ctime = get_file_ctime(st)
            except Exception:
                pass
        meta_lines = [f"🆔 Artist ID: {artist_id}   •   🖼️ {file_count:,} files"]
        m_str = format_timestamp(mtime)
        c_str = format_timestamp(ctime)
        if m_str:
            meta_lines.append(f"📅 Modified: {m_str}")
        if c_str:
            meta_lines.append(f"🕒 Created: {c_str}")
        self.lbl_meta.setText("\n".join(meta_lines))

        pix = icon.pixmap(240, 240) if (icon is not None and not icon.isNull()) else None
        self._set_preview_pixmap(pix)

        self.btn_fav.setVisible(False)
        self.btn_primary.setVisible(True)
        self.btn_primary.setText("🤖 AI Scan")
        self.btn_explorer.setVisible(True)
        self.btn_explorer.setText("📂 Explorer")

        self._clear_tags_container()
        self._add_tag_group(
            "🔎 Quick Filter",
            [str(artist_id)],
            "artist:",
            "#1e3a8a",
            "#3b82f6",
            "#dbeafe",
            max_items=1,
        )

    def _on_fav_clicked(self):
        if self.current_mode == "file" and self.current_path:
            self.favorite_toggled.emit(self.current_path)

    def _on_primary_clicked(self):
        if self.current_mode == "file" and self.current_path:
            self.open_lightbox_requested.emit(self.current_path)
        elif self.current_mode == "folder" and self.current_path:
            self.scan_folder_requested.emit(self.current_path, self.current_artist_name or "")

    def _on_explorer_clicked(self):
        if self.current_path and os.path.exists(self.current_path):
            show_in_file_manager(self.current_path)


class RelocateLibraryDialog(MinimizableDialog):
    """Dialog to update stored library path prefixes in SQLite when moving folders or drives."""
    def __init__(self, parent=None, current_root="", db_file=DB_FILE):
        super().__init__(parent)
        self.db_file = db_file
        self.new_root_selected = None
        self.setWindowTitle("📂 Relocate Library Path (ย้ายตำแหน่งคลังไฟล์)")
        self.resize(580, 300)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)

        banner = QLabel(
            "<b style='color:#93c5fd; font-size:14px;'>📂 ย้ายตำแหน่งคลังรูปภาพโดยไม่เสียแท็ก AI &amp; Favorites</b><br>"
            "<span style='color:#9ca3af; font-size:12px;'>"
            "ใช้เมื่อย้ายโฟลเดอร์ Pixiv ไปไดรฟ์ใหม่หรือเครื่องใหม่ — ระบบจะแก้ Prefix ของ Path ในฐานข้อมูลทันที "
            "โดยไม่ต้องสแกน AI ใหม่ทั้งคลัง"
            "</span>"
        )
        banner.setWordWrap(True)
        banner.setStyleSheet(
            "background-color: #161822; border: 1px solid #2b344d; border-radius: 8px; padding: 12px;"
        )
        layout.addWidget(banner)

        row_old = QHBoxLayout()
        lbl_old = QLabel("Path เดิม (Old):")
        lbl_old.setFixedWidth(115)
        self.old_path_input = QLineEdit(current_root or "")
        self.old_path_input.setPlaceholderText("เช่น F:/Resilio Sync/Pixiv")
        row_old.addWidget(lbl_old)
        row_old.addWidget(self.old_path_input)
        layout.addLayout(row_old)

        row_new = QHBoxLayout()
        lbl_new = QLabel("Path ใหม่ (New):")
        lbl_new.setFixedWidth(115)
        self.new_path_input = QLineEdit()
        self.new_path_input.setPlaceholderText("เช่น G:/ArtArchive/Pixiv")
        btn_browse = QPushButton("Browse...")
        btn_browse.clicked.connect(self._browse_new_path)
        row_new.addWidget(lbl_new)
        row_new.addWidget(self.new_path_input)
        row_new.addWidget(btn_browse)
        layout.addLayout(row_new)

        self.lbl_status = QLabel("💡 แนะนำ: สำรองไฟล์ pixiv_artists.db ไว้ก่อนหากไม่แน่ใจเรื่อง Path")
        self.lbl_status.setStyleSheet("color: #9ca3af; font-size: 12px;")
        self.lbl_status.setWordWrap(True)
        layout.addWidget(self.lbl_status)

        layout.addStretch()

        btns = QHBoxLayout()
        btns.addStretch()
        btn_cancel = QPushButton("ยกเลิก")
        btn_cancel.clicked.connect(self.reject)
        self.btn_apply = QPushButton("✅ อัปเดต Path ในฐานข้อมูล")
        self.btn_apply.setStyleSheet(
            "QPushButton { background-color: #0d9488; border: 1px solid #14b8a6; color: #ffffff; font-weight: bold; padding: 7px 16px; }"
            "QPushButton:hover { background-color: #14b8a6; }"
        )
        self.btn_apply.clicked.connect(self._apply_relocate)
        btns.addWidget(btn_cancel)
        btns.addWidget(self.btn_apply)
        layout.addLayout(btns)
        for _b in self.findChildren(QPushButton):
            _b.setAutoDefault(False)
            _b.setDefault(False)

    def _browse_new_path(self):
        folder = QFileDialog.getExistingDirectory(self, "เลือกโฟลเดอร์คลังรูปภาพใหม่")
        if folder:
            self.new_path_input.setText(folder)

    def _apply_relocate(self):
        from database import relocate_library_paths

        old_p = self.old_path_input.text().strip()
        new_p = self.new_path_input.text().strip()
        if not old_p or not new_p:
            QMessageBox.warning(self, "ข้อมูลไม่ครบ", "กรุณาระบุทั้ง Path เดิมและ Path ใหม่")
            return

        reply = QMessageBox.question(
            self,
            "ยืนยันการย้าย Path คลังไฟล์",
            f"ระบบจะเปลี่ยน Path Prefix ในฐานข้อมูลจาก:\n  {old_p}\nเป็น:\n  {new_p}\n\nต้องการดำเนินการต่อหรือไม่?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            res = relocate_library_paths(self.db_file, old_p, new_p)
            self.new_root_selected = new_p
            QMessageBox.information(
                self,
                "ย้าย Path สำเร็จ",
                f"อัปเดตฐานข้อมูลเรียบร้อยแล้ว!\n\n"
                f"• file_index: {res['file_index']:,} แถว\n"
                f"• file_tags: {res['file_tags']:,} แถว\n"
                f"• file_thumbnails: {res['file_thumbnails']:,} แถว",
            )
            self.accept()
        except Exception as e:
            QMessageBox.critical(self, "ผิดพลาด", f"ไม่สามารถอัปเดต Path ได้:\n{e}")


class ThumbnailItemDelegate(QStyledItemDelegate):
    """
    Custom high-DPI gallery item delegate that smoothly scales thumbnails across
    the entire 120px-320px zoom range (including upscaling 240px cached covers cleanly)
    and guarantees a crisp, always-visible 2-line title below every thumbnail.
    """
    def __init__(self, parent=None, thumb_size=180):
        super().__init__(parent)
        self.thumb_size = int(thumb_size)

    def set_thumb_size(self, size: int):
        self.thumb_size = max(120, min(320, int(size)))

    def sizeHint(self, option, index):
        s = self.thumb_size
        return QSize(s + 16, s + 56)

    def paint(self, painter: QPainter, option, index, is_checked: bool = False, show_checkbox: bool = False):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        s = self.thumb_size
        cell = option.rect
        card = cell.adjusted(3, 3, -3, -3)

        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hover = bool(option.state & QStyle.StateFlag.State_MouseOver)

        # Card background & hover/selection highlight
        path = QPainterPath()
        path.addRoundedRect(QRectF(card), 8.0, 8.0)
        if is_checked:
            painter.fillPath(path, QBrush(QColor("#172554")))
            painter.setPen(QPen(QColor("#3b82f6"), 2.0))
            painter.drawPath(path)
        elif is_selected:
            painter.fillPath(path, QBrush(QColor("#1e3a8a")))
            painter.setPen(QPen(QColor("#60a5fa"), 1.5))
            painter.drawPath(path)
        elif is_hover:
            painter.fillPath(path, QBrush(QColor("#20202a")))
            painter.setPen(QPen(QColor("#3b82f6"), 1.2))
            painter.drawPath(path)
        else:
            painter.fillPath(path, QBrush(QColor("#17171d")))
            painter.setPen(QPen(QColor("#23232c"), 1.0))
            painter.drawPath(path)

        # Thumbnail square area
        img_side = min(s, card.width() - 10)
        img_x = card.left() + (card.width() - img_side) // 2
        img_y = card.top() + 5
        img_rect = QRect(img_x, img_y, img_side, img_side)

        icon = index.data(Qt.ItemDataRole.DecorationRole)
        pm = QPixmap()
        if isinstance(icon, QIcon) and not icon.isNull():
            avail = icon.availableSizes()
            src_sz = max(avail, key=lambda sz: sz.width() * sz.height()) if avail else QSize(240, 240)
            pm = icon.pixmap(src_sz)
        elif isinstance(icon, QPixmap) and not icon.isNull():
            pm = icon
        elif isinstance(icon, QImage) and not icon.isNull():
            pm = QPixmap.fromImage(icon)
        if not pm.isNull():
            # Preserve aspect ratio while scaling smoothly up OR down to fill img_rect
            scaled_sz = pm.size().scaled(img_side, img_side, Qt.AspectRatioMode.KeepAspectRatio)
            dx = img_rect.left() + (img_side - scaled_sz.width()) // 2
            dy = img_rect.top() + (img_side - scaled_sz.height()) // 2
            target_rect = QRect(dx, dy, scaled_sz.width(), scaled_sz.height())
            clip_path = QPainterPath()
            clip_path.addRoundedRect(QRectF(target_rect), 5.0, 5.0)
            painter.save()
            painter.setClipPath(clip_path)
            painter.drawPixmap(target_rect, pm)
            painter.restore()

        # Multi-Select Checkbox Badge (top-right corner so it NEVER collides with top-left GIF/Play badges)
        if is_checked or show_checkbox:
            cb_size = 22
            cb_rect = QRectF(card.right() - cb_size - 7, card.top() + 8, cb_size, cb_size)
            cb_path = QPainterPath()
            cb_path.addRoundedRect(cb_rect, 6.0, 6.0)
            if is_checked:
                painter.fillPath(cb_path, QBrush(QColor("#2563eb")))
                painter.setPen(QPen(QColor("#93c5fd"), 1.5))
                painter.drawPath(cb_path)
                chk_pen = QPen(QColor("#ffffff"), 2.3)
                chk_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                chk_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(chk_pen)
                x0, y0 = cb_rect.left(), cb_rect.top()
                chk = QPainterPath()
                chk.moveTo(x0 + 5.5, y0 + 11.5)
                chk.lineTo(x0 + 9.5, y0 + 15.5)
                chk.lineTo(x0 + 16.8, y0 + 6.8)
                painter.drawPath(chk)
            else:
                painter.fillPath(cb_path, QBrush(QColor(15, 23, 42, 180)))
                painter.setPen(QPen(QColor(226, 232, 240, 210), 1.5))
                painter.drawPath(cb_path)

        # Title area (always visible directly beneath thumbnail, clean 2-line wrapping with zero overflow)
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        text_top = img_rect.bottom() + 4
        text_h = max(18, card.bottom() - text_top - 3)
        text_rect = QRect(card.left() + 6, text_top, max(10, card.width() - 12), text_h)

        painter.save()
        painter.setClipRect(text_rect)
        painter.setPen(QColor("#ffffff" if (is_selected or is_checked) else "#e5e7eb"))
        fm = option.fontMetrics
        max_w = text_rect.width()
        line_h = fm.height()

        if fm.horizontalAdvance(text) <= max_w or text_h < line_h * 2 - 2:
            line1 = fm.elidedText(text, Qt.TextElideMode.ElideRight, max_w)
            painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop), line1)
        else:
            # Find clean split point for line 1 (prefer space/underscore/hyphen near end, else wrap anywhere)
            split_idx = len(text)
            for i in range(1, len(text) + 1):
                if fm.horizontalAdvance(text[:i]) > max_w:
                    split_idx = max(1, i - 1)
                    break
            # Prefer breaking at a separator in the back half of line 1
            best_sep = -1
            for sep in (" ", "_", "-"):
                pos = text.rfind(sep, max(1, split_idx // 2), split_idx)
                if pos > best_sep:
                    best_sep = pos
            if best_sep > 0:
                line1 = text[:best_sep + (0 if text[best_sep] == " " else 1)].rstrip()
                rem = text[best_sep + 1:].lstrip()
            else:
                line1 = text[:split_idx]
                rem = text[split_idx:].lstrip()

            line2 = fm.elidedText(rem, Qt.TextElideMode.ElideRight, max_w)
            r1 = QRect(text_rect.left(), text_rect.top(), max_w, line_h)
            r2 = QRect(text_rect.left(), text_rect.top() + line_h, max_w, max(line_h, text_h - line_h))
            painter.drawText(r1, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter), line1)
            painter.drawText(r2, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter), line2)

        painter.restore()
        painter.restore()


class VirtualGridView(QAbstractScrollArea):
    """
    True O(1) math-based virtualized gallery grid capable of smooth 60+ FPS continuous
    zooming, resizing, and scrolling even with 277,000+ artworks.
    Provides a drop-in QListView-compatible API for PixKura's Folders, All Files, and Detail views.
    """
    clicked = pyqtSignal(QModelIndex)
    doubleClicked = pyqtSignal(QModelIndex)
    zoom_wheel_requested = pyqtSignal(int)
    selection_changed = pyqtSignal(int)

    def __init__(self, parent=None, thumb_size=180):
        super().__init__(parent)
        self._model = None
        self._thumb_size = max(120, min(320, int(thumb_size)))
        self._icon_size = QSize(self._thumb_size, self._thumb_size)
        self._grid_size = QSize(self._thumb_size + 20, self._thumb_size + 60)
        self._spacing = 6
        self._pad = 10
        self._current_row = -1
        self._hover_row = -1
        self._multi_select_enabled = False
        self._select_mode = False
        self._selected_rows = set()
        self._selection_anchor = -1
        self._delegate = ThumbnailItemDelegate(self, thumb_size=self._thumb_size)

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setStyleSheet("QAbstractScrollArea { background-color: #121214; border: none; }")

    # --- QListView drop-in compatibility API ---
    def setModel(self, model):
        if self._model is not None:
            for sig_name in ("modelReset", "layoutAboutToBeChanged", "layoutChanged", "rowsInserted", "rowsRemoved", "dataChanged"):
                try:
                    getattr(self._model, sig_name).disconnect()
                except Exception:
                    pass
        self._model = model
        self._current_row = -1
        self._hover_row = -1
        self._selected_rows.clear()
        self._selection_anchor = -1
        self._pending_layout_selected_ids = None
        self._pending_layout_anchor_id = None
        if self._model is not None:
            self._model.modelReset.connect(self._on_model_reset)
            self._model.layoutAboutToBeChanged.connect(self._on_model_layout_about_to_change)
            self._model.layoutChanged.connect(self._on_model_layout_changed)
            self._model.rowsInserted.connect(self._on_model_structure_changed)
            self._model.rowsRemoved.connect(self._on_model_structure_changed)
            self._model.dataChanged.connect(self._on_model_data_changed)
        self._update_scrollbar()
        self.viewport().update()

    # --- Multi-Select API ---
    def set_multi_select_enabled(self, enabled: bool):
        self._multi_select_enabled = bool(enabled)
        if not self._multi_select_enabled:
            self._select_mode = False
            if self._selected_rows:
                self._selected_rows.clear()
                self._selection_anchor = -1
                self.selection_changed.emit(0)
        self.viewport().update()

    def set_select_mode(self, active: bool):
        if not self._multi_select_enabled:
            return
        self._select_mode = bool(active)
        self.viewport().update()

    def is_select_mode(self) -> bool:
        return bool(self._select_mode)

    def selected_rows(self):
        total = self._row_count()
        return sorted(r for r in self._selected_rows if 0 <= r < total)

    def selected_paths(self):
        if self._model is None:
            return []
        paths = []
        for r in self.selected_rows():
            item = self._model.get_item_data(r)
            if item and item.get('id'):
                paths.append(item['id'])
        return paths

    def selected_count(self) -> int:
        return len(self._selected_rows)

    def select_all(self):
        if not self._multi_select_enabled:
            return
        total = self._row_count()
        self._selected_rows = set(range(total))
        if total > 0 and self._selection_anchor < 0:
            self._selection_anchor = 0
        self.viewport().update()
        self.selection_changed.emit(len(self._selected_rows))

    def clear_selection(self):
        changed = bool(self._selected_rows)
        self._selected_rows.clear()
        self._selection_anchor = -1
        self.viewport().update()
        if changed:
            self.selection_changed.emit(0)

    def invert_selection(self):
        if not self._multi_select_enabled:
            return
        total = self._row_count()
        all_rows = set(range(total))
        self._selected_rows = all_rows - self._selected_rows
        self.viewport().update()
        self.selection_changed.emit(len(self._selected_rows))

    def _on_model_reset(self, *_args):
        had_sel = bool(self._selected_rows)
        self._selected_rows.clear()
        self._selection_anchor = -1
        self._current_row = -1
        self._hover_row = -1
        self._update_scrollbar()
        self.viewport().update()
        if had_sel:
            self.selection_changed.emit(0)

    def model(self):
        return self._model

    def setItemDelegate(self, delegate):
        if delegate is not None:
            self._delegate = delegate
            self.viewport().update()

    def itemDelegate(self):
        return self._delegate

    def iconSize(self) -> QSize:
        return QSize(self._icon_size)

    def setIconSize(self, sz: QSize):
        self._icon_size = QSize(sz)
        self._thumb_size = max(120, min(320, sz.width()))
        if isinstance(self._delegate, ThumbnailItemDelegate):
            self._delegate.set_thumb_size(self._thumb_size)

    def gridSize(self) -> QSize:
        return QSize(self._grid_size)

    def setGridSize(self, sz: QSize):
        if sz == self._grid_size:
            return
        self._grid_size = QSize(sz)
        self._update_scrollbar()
        self.viewport().update()

    def set_zoom_size(self, size: int):
        """O(1) continuous zoom preserving the exact artwork currently at the top of the viewport."""
        s = max(120, min(320, int(size)))
        if s == self._thumb_size and self._grid_size == QSize(s + 20, s + 60):
            return

        # Capture anchor item & fractional row offset BEFORE changing cell geometry
        sb = self.verticalScrollBar()
        scroll_y = sb.value()
        old_cols = self._columns()
        old_cell_h = max(1, self._grid_size.height())
        anchor_item = 0
        frac_row = 0.0
        if scroll_y > 0:
            y_eff = max(0, scroll_y - self._pad)
            old_row = y_eff // old_cell_h
            frac_row = (y_eff % old_cell_h) / float(old_cell_h)
            anchor_item = old_row * old_cols

        self._thumb_size = s
        self._icon_size = QSize(s, s)
        self._grid_size = QSize(s + 20, s + 60)
        if isinstance(self._delegate, ThumbnailItemDelegate):
            self._delegate.set_thumb_size(s)

        self._update_scrollbar()

        if scroll_y > 0:
            new_cols = self._columns()
            new_cell_h = max(1, self._grid_size.height())
            new_row = anchor_item // new_cols
            new_y = int(self._pad + (new_row + frac_row) * new_cell_h)
            sb.setValue(max(0, min(sb.maximum(), new_y)))

        self.viewport().update()

    def setSpacing(self, spacing: int):
        self._spacing = max(0, int(spacing))

    def setViewMode(self, _mode):
        pass

    def setResizeMode(self, _mode):
        pass

    def setUniformItemSizes(self, _flag):
        pass

    def setWordWrap(self, _flag):
        pass

    def currentIndex(self) -> QModelIndex:
        if self._model is not None and 0 <= self._current_row < self._model.rowCount():
            return self._model.index(self._current_row, 0)
        return QModelIndex()

    def scrollTo(self, index: QModelIndex, hint=None):
        if self._model is None or not index.isValid():
            return
        row_idx = index.row()
        if row_idx < 0 or row_idx >= self._model.rowCount():
            return
        cols = self._columns()
        grid_row = row_idx // cols
        cell_h = max(1, self._grid_size.height())
        item_top = self._pad + grid_row * cell_h
        item_bottom = item_top + cell_h
        sb = self.verticalScrollBar()
        vh = max(1, self.viewport().height())
        if hint is not None and hint == QAbstractItemView.ScrollHint.PositionAtTop:
            sb.setValue(max(0, min(sb.maximum(), item_top)))
        elif item_top < sb.value():
            sb.setValue(max(0, item_top))
        elif item_bottom > sb.value() + vh:
            sb.setValue(max(0, min(sb.maximum(), item_bottom - vh)))

    # --- O(1) Virtual Grid Math ---
    def _row_count(self) -> int:
        return self._model.rowCount() if self._model is not None else 0

    def _columns(self) -> int:
        vw = max(1, self.viewport().width() - self._pad * 2)
        cw = max(1, self._grid_size.width())
        return max(1, vw // cw)

    def _update_scrollbar(self):
        total = self._row_count()
        cols = self._columns()
        grid_rows = (total + cols - 1) // cols if total > 0 else 0
        cell_h = max(1, self._grid_size.height())
        total_h = self._pad * 2 + grid_rows * cell_h
        vh = max(1, self.viewport().height())
        sb = self.verticalScrollBar()
        sb.setPageStep(vh)
        sb.setSingleStep(max(36, cell_h // 4))
        sb.setRange(0, max(0, total_h - vh))

    def _item_rect(self, item_idx: int, cols: int, scroll_y: int) -> QRect:
        r = item_idx // cols
        c = item_idx % cols
        cw = self._grid_size.width()
        ch = self._grid_size.height()
        x = self._pad + c * cw
        y = self._pad + r * ch - scroll_y
        return QRect(x, y, cw - 4, ch - 4)

    def indexAt(self, pos: QPoint) -> QModelIndex:
        if self._model is None:
            return QModelIndex()
        total = self._model.rowCount()
        if total == 0:
            return QModelIndex()
        cols = self._columns()
        cw = max(1, self._grid_size.width())
        ch = max(1, self._grid_size.height())
        x = pos.x() - self._pad
        y = pos.y() + self.verticalScrollBar().value() - self._pad
        if x < 0 or y < 0:
            return QModelIndex()
        col = x // cw
        row = y // ch
        if col >= cols:
            return QModelIndex()
        idx = row * cols + col
        if 0 <= idx < total:
            # Verify cursor is inside actual card area (not dead margin to right of card)
            if (x % cw) <= (cw - 4) and (y % ch) <= (ch - 4):
                return self._model.index(idx, 0)
        return QModelIndex()

    def _on_model_layout_about_to_change(self, *_args):
        if self._model is not None and self._selected_rows:
            self._pending_layout_selected_ids = set(self.selected_paths())
            anchor_item = self._model.get_item_data(self._selection_anchor) if self._selection_anchor >= 0 else None
            self._pending_layout_anchor_id = anchor_item.get('id') if anchor_item else None
        else:
            self._pending_layout_selected_ids = None
            self._pending_layout_anchor_id = None

    def _on_model_layout_changed(self, *_args):
        if self._model is not None and self._pending_layout_selected_ids is not None:
            new_rows = set()
            if hasattr(self._model, "get_row_by_id"):
                for pid in self._pending_layout_selected_ids:
                    r = self._model.get_row_by_id(pid)
                    if r >= 0:
                        new_rows.add(r)
                if self._pending_layout_anchor_id:
                    self._selection_anchor = self._model.get_row_by_id(self._pending_layout_anchor_id)
                else:
                    self._selection_anchor = -1
            before = len(self._selected_rows)
            self._selected_rows = new_rows
            self._pending_layout_selected_ids = None
            self._pending_layout_anchor_id = None
            if len(self._selected_rows) != before:
                self.selection_changed.emit(len(self._selected_rows))
        self._on_model_structure_changed()

    def _on_model_structure_changed(self, *_args):
        total = self._row_count()
        if self._current_row >= total:
            self._current_row = -1
        if self._hover_row >= total:
            self._hover_row = -1
        if self._selected_rows:
            before = len(self._selected_rows)
            self._selected_rows = {r for r in self._selected_rows if 0 <= r < total}
            if len(self._selected_rows) != before:
                self.selection_changed.emit(len(self._selected_rows))
        self._update_scrollbar()
        self.viewport().update()

    def _on_model_data_changed(self, *_args):
        self.viewport().update()

    # --- Rendering & Events ---
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_scrollbar()
        self.viewport().update()

    def scrollContentsBy(self, dx, dy):
        self.viewport().update()

    def paintEvent(self, event):
        painter = QPainter(self.viewport())
        painter.fillRect(event.rect(), QColor("#121214"))

        total = self._row_count()
        if total == 0 or self._model is None:
            return

        cols = self._columns()
        ch = max(1, self._grid_size.height())
        scroll_y = self.verticalScrollBar().value()
        vh = self.viewport().height()

        first_row = max(0, (scroll_y - self._pad) // ch)
        last_row = min((total - 1) // cols, (scroll_y + vh - self._pad) // ch + 1)

        base_opt = QStyleOptionViewItem()
        base_opt.initFrom(self)
        base_opt.font = self.font()
        base_opt.fontMetrics = self.fontMetrics()

        has_any_sel = bool(self._selected_rows)
        for gr in range(first_row, last_row + 1):
            start_i = gr * cols
            end_i = min(total, start_i + cols)
            for i in range(start_i, end_i):
                rect = self._item_rect(i, cols, scroll_y)
                if not rect.intersects(event.rect()):
                    continue
                opt = QStyleOptionViewItem(base_opt)
                opt.rect = rect
                state = QStyle.StateFlag.State_Enabled
                if i == self._current_row:
                    state |= QStyle.StateFlag.State_Selected
                if i == self._hover_row:
                    state |= QStyle.StateFlag.State_MouseOver
                opt.state = state
                idx = self._model.index(i, 0)
                is_checked = self._multi_select_enabled and (i in self._selected_rows)
                show_cb = self._multi_select_enabled and (
                    self._select_mode or has_any_sel or (i == self._hover_row)
                )
                self._delegate.paint(painter, opt, idx, is_checked=is_checked, show_checkbox=show_cb)

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.ToolTip and self._model is not None:
            idx = self.indexAt(event.pos())
            if idx.isValid():
                tip = self._model.data(idx, Qt.ItemDataRole.ToolTipRole)
                if tip:
                    QToolTip.showText(event.globalPos(), str(tip), self.viewport())
                    return True
            QToolTip.hideText()
            return True
        return super().viewportEvent(event)

    def mouseMoveEvent(self, event):
        idx = self.indexAt(event.position().toPoint())
        new_hover = idx.row() if idx.isValid() else -1
        if new_hover != self._hover_row:
            self._hover_row = new_hover
            self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hover_row != -1:
            self._hover_row = -1
            self.viewport().update()
        super().leaveEvent(event)

    def _is_point_in_checkbox(self, row: int, pos: QPoint) -> bool:
        if not self._multi_select_enabled or row < 0:
            return False
        cols = self._columns()
        scroll_y = self.verticalScrollBar().value()
        rect = self._item_rect(row, cols, scroll_y)
        card = rect.adjusted(3, 3, -3, -3)
        cb_hit = QRect(card.right() - 32, card.top() + 4, 30, 30)
        return cb_hit.contains(pos)

    def mousePressEvent(self, event):
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        if idx.isValid():
            row = idx.row()
            self._current_row = row
            mods = event.modifiers()
            if event.button() == Qt.MouseButton.LeftButton:
                if self._multi_select_enabled:
                    is_ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
                    is_shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
                    hit_cb = self._is_point_in_checkbox(row, pos)
                    if is_shift:
                        anchor = self._selection_anchor if self._selection_anchor >= 0 else 0
                        lo, hi = min(anchor, row), max(anchor, row)
                        if not is_ctrl:
                            self._selected_rows = set(range(lo, hi + 1))
                        else:
                            self._selected_rows.update(range(lo, hi + 1))
                        self.viewport().update()
                        self.selection_changed.emit(len(self._selected_rows))
                    elif is_ctrl or self._select_mode or hit_cb:
                        if row in self._selected_rows:
                            self._selected_rows.discard(row)
                        else:
                            self._selected_rows.add(row)
                        self._selection_anchor = row
                        self.viewport().update()
                        self.selection_changed.emit(len(self._selected_rows))
                    else:
                        had_sel = bool(self._selected_rows)
                        if had_sel:
                            self._selected_rows.clear()
                            self.selection_changed.emit(0)
                        self._selection_anchor = row
                        self.viewport().update()
                else:
                    self.viewport().update()
                self.clicked.emit(idx)
            elif event.button() == Qt.MouseButton.RightButton:
                self.viewport().update()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid():
                row = idx.row()
                if self._multi_select_enabled and (self._select_mode or self._is_point_in_checkbox(row, pos)):
                    self._current_row = row
                    if row in self._selected_rows:
                        self._selected_rows.discard(row)
                    else:
                        self._selected_rows.add(row)
                    self._selection_anchor = row
                    self.viewport().update()
                    self.selection_changed.emit(len(self._selected_rows))
                    event.accept()
                    return
                self._current_row = row
                self.viewport().update()
                self.doubleClicked.emit(idx)
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta != 0:
                self.zoom_wheel_requested.emit(20 if delta > 0 else -20)
                event.accept()
                return
        delta = event.angleDelta().y()
        if delta != 0:
            sb = self.verticalScrollBar()
            step = int(-delta / 120.0 * max(70, self._grid_size.height() // 3))
            sb.setValue(max(0, min(sb.maximum(), sb.value() + step)))
            event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event):
        total = self._row_count()
        if total == 0 or self._model is None:
            super().keyPressEvent(event)
            return
        key = event.key()
        mods = event.modifiers()
        if self._multi_select_enabled:
            if key == Qt.Key.Key_A and (mods & Qt.KeyboardModifier.ControlModifier):
                self.select_all()
                return
            if key == Qt.Key.Key_Escape and self._selected_rows:
                self.clear_selection()
                return
        cols = self._columns()
        cur = self._current_row
        new_row = cur
        if key == Qt.Key.Key_Right:
            new_row = min(total - 1, cur + 1) if cur >= 0 else 0
        elif key == Qt.Key.Key_Left:
            new_row = max(0, cur - 1) if cur >= 0 else 0
        elif key == Qt.Key.Key_Down:
            new_row = min(total - 1, cur + cols) if cur >= 0 else 0
        elif key == Qt.Key.Key_Up:
            new_row = max(0, cur - cols) if cur >= 0 else 0
        elif key == Qt.Key.Key_Home:
            new_row = 0
        elif key == Qt.Key.Key_End:
            new_row = total - 1
        elif key == Qt.Key.Key_PageDown:
            sb = self.verticalScrollBar()
            sb.setValue(min(sb.maximum(), sb.value() + sb.pageStep()))
            return
        elif key == Qt.Key.Key_PageUp:
            sb = self.verticalScrollBar()
            sb.setValue(max(0, sb.value() - sb.pageStep()))
            return
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and cur >= 0:
            self.doubleClicked.emit(self._model.index(cur, 0))
            return
        else:
            super().keyPressEvent(event)
            return

        if new_row != cur and 0 <= new_row < total:
            self._current_row = new_row
            idx = self._model.index(new_row, 0)
            self.scrollTo(idx)
            self.viewport().update()
            self.clicked.emit(idx)
