DARK_STYLESHEET = """
/* Global styling */
QWidget {
    background-color: #121214;
    color: #e5e7eb;
    font-family: 'Segoe UI', 'Arial', sans-serif;
    font-size: 13px;
}

/* Headers and labels */
QLabel {
    color: #f3f4f6;
    font-weight: 500;
}

/* Text Input Fields */
QLineEdit {
    background-color: #1a1a1f;
    border: 1px solid #2d2d34;
    border-radius: 6px;
    padding: 6px 12px;
    color: #f3f4f6;
    selection-background-color: #3b82f6;
}

QLineEdit:focus {
    border: 1px solid #3b82f6;
    background-color: #1c1c24;
}

/* Buttons */
QPushButton {
    background-color: #1e1e24;
    border: 1px solid #2d2d34;
    border-radius: 6px;
    padding: 6px 16px;
    color: #f3f4f6;
    font-weight: 600;
}

QPushButton:hover {
    background-color: #25252e;
    border: 1px solid #3b82f6;
}

QPushButton:pressed {
    background-color: #3b82f6;
    color: #ffffff;
}

QPushButton:disabled {
    background-color: #121214;
    border: 1px solid #202024;
    color: #4b5563;
}

/* Specific buttons with accents */
QPushButton#btn_back {
    background-color: #ef4444;
    border: 1px solid #dc2626;
    color: #ffffff;
}

QPushButton#btn_back:hover {
    background-color: #f87171;
}

QPushButton#btn_update {
    background-color: #8b5cf6;
    border: 1px solid #7c3aed;
    color: #ffffff;
}

QPushButton#btn_update:hover {
    background-color: #a78bfa;
}

QPushButton#btn_ai_tag {
    background-color: #0d9488;
    border: 1px solid #14b8a6;
    color: #ffffff;
}

QPushButton#btn_ai_tag:hover {
    background-color: #14b8a6;
}

QPushButton#btn_dashboard {
    background-color: #6366f1;
    border: 1px solid #818cf8;
    color: #ffffff;
}

QPushButton#btn_dashboard:hover {
    background-color: #818cf8;
}

QPushButton#btn_download {
    background-color: #1d4ed8;
    border: 1px solid #3b82f6;
    color: #ffffff;
}

QPushButton#btn_download:hover {
    background-color: #2563eb;
}

QToolButton#btn_tools {
    background-color: #1e1e24;
    border: 1px solid #2d2d34;
    border-radius: 6px;
    padding: 6px 24px 6px 14px;
    color: #f3f4f6;
    font-weight: 600;
}

QToolButton#btn_tools:hover {
    background-color: #25252e;
    border: 1px solid #3b82f6;
}

QToolButton#btn_tools::menu-indicator {
    subcontrol-position: right center;
    subcontrol-origin: padding;
    right: 6px;
}

QPushButton#btn_lang {
    background-color: #1e1e24;
    border: 1px solid #2d2d34;
    border-radius: 6px;
    padding: 6px 10px;
    color: #93c5fd;
    font-weight: 600;
    min-width: 58px;
}

QPushButton#btn_lang:hover {
    background-color: #25252e;
    border: 1px solid #3b82f6;
    color: #dbeafe;
}

QPushButton#btn_sfw_lock {
    background-color: #1e1e24;
    border: 1px solid #2d2d34;
    color: #d1d5db;
    padding: 5px 12px;
}

QPushButton#btn_sfw_lock:hover {
    border: 1px solid #10b981;
    color: #ffffff;
}

QPushButton#btn_sfw_lock:checked {
    background-color: #065f46;
    border: 1px solid #10b981;
    color: #ecfdf5;
}

QPushButton#btn_sfw_lock:checked:hover {
    background-color: #047857;
}

QPushButton#btn_nsfw_lock {
    background-color: #1e1e24;
    border: 1px solid #2d2d34;
    color: #d1d5db;
    padding: 5px 12px;
}

QPushButton#btn_nsfw_lock:hover {
    border: 1px solid #ef4444;
    color: #ffffff;
}

QPushButton#btn_nsfw_lock:checked {
    background-color: #7f1d1d;
    border: 1px solid #ef4444;
    color: #fee2e2;
}

QPushButton#btn_nsfw_lock:checked:hover {
    background-color: #991b1b;
}

QPushButton#btn_select_mode {
    background-color: #1e1e24;
    border: 1px solid #2d2d34;
    color: #d1d5db;
    padding: 5px 12px;
}

QPushButton#btn_select_mode:hover {
    border: 1px solid #3b82f6;
    color: #ffffff;
}

QPushButton#btn_select_mode:checked {
    background-color: #1d4ed8;
    border: 1px solid #60a5fa;
    color: #eff6ff;
}

QPushButton#btn_select_mode:checked:hover {
    background-color: #2563eb;
}

QFrame#selection_bar {
    background-color: #111c33;
    border: 1px solid #2563eb;
    border-radius: 8px;
}

QFrame#selection_bar QLabel {
    background: transparent;
    border: none;
    color: #dbeafe;
    font-weight: 600;
}

QFrame#selection_bar QPushButton {
    background-color: #1e293b;
    border: 1px solid #334155;
    color: #e2e8f0;
    padding: 4px 10px;
    border-radius: 6px;
    font-size: 12px;
}

QFrame#selection_bar QPushButton:hover {
    background-color: #334155;
    border-color: #60a5fa;
    color: #ffffff;
}

QFrame#selection_bar QPushButton:disabled {
    background-color: #151b26;
    border-color: #1f2937;
    color: #64748b;
}

QFrame#selection_bar QPushButton#btn_sel_copy {
    background-color: #2563eb;
    border: 1px solid #3b82f6;
    color: #ffffff;
    font-weight: 600;
}

QFrame#selection_bar QPushButton#btn_sel_copy:hover {
    background-color: #1d4ed8;
}

QFrame#selection_bar QPushButton#btn_sel_copy:disabled {
    background-color: #1e293b;
    border-color: #334155;
    color: #64748b;
}

QFrame#selection_bar QPushButton#btn_sel_export {
    background-color: #059669;
    border: 1px solid #10b981;
    color: #ffffff;
    font-weight: 600;
}

QFrame#selection_bar QPushButton#btn_sel_export:hover {
    background-color: #047857;
}

QFrame#selection_bar QPushButton#btn_sel_export:disabled {
    background-color: #1e293b;
    border-color: #334155;
    color: #64748b;
}

QPushButton#btn_inspector {
    background-color: #1e1e24;
    border: 1px solid #2d2d34;
    color: #d1d5db;
    padding: 5px 12px;
}

QPushButton#btn_inspector:hover {
    border: 1px solid #3b82f6;
    color: #ffffff;
}

QPushButton#btn_inspector:checked {
    background-color: #1e3a8a;
    border: 1px solid #60a5fa;
    color: #eff6ff;
}

/* Menus (Tools Dropdown & Context Menus) */
QMenu {
    background-color: #18181f;
    border: 1px solid #32323e;
    border-radius: 8px;
    padding: 6px;
    color: #f3f4f6;
}

QMenu::item {
    padding: 7px 22px 7px 14px;
    border-radius: 5px;
    margin: 1px 0px;
}

QMenu::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}

QMenu::item:disabled {
    color: #6b7280;
}

QMenu::separator {
    height: 1px;
    background: #2d2d38;
    margin: 5px 8px;
}

/* Active Filter Chips */
QPushButton[filterChip="true"] {
    background-color: #1e293b;
    border: 1px solid #3b82f6;
    border-radius: 11px;
    padding: 2px 10px;
    color: #dbeafe;
    font-size: 12px;
    font-weight: 600;
}

QPushButton[filterChip="true"]:hover {
    background-color: #7f1d1d;
    border: 1px solid #f87171;
    color: #ffffff;
}

QPushButton[filterChip="sfw"] {
    background-color: #064e3b;
    border: 1px solid #10b981;
    border-radius: 11px;
    padding: 2px 10px;
    color: #d1fae5;
    font-size: 12px;
    font-weight: 600;
}

QPushButton[filterChip="sfw"]:hover {
    background-color: #7f1d1d;
    border: 1px solid #f87171;
    color: #ffffff;
}

QPushButton[filterChip="clear"] {
    background-color: transparent;
    border: 1px solid #4b5563;
    border-radius: 11px;
    padding: 2px 10px;
    color: #9ca3af;
    font-size: 11px;
    font-weight: 600;
}

QPushButton[filterChip="clear"]:hover {
    background-color: #374151;
    color: #ffffff;
    border: 1px solid #9ca3af;
}

/* Splitter handle */
QSplitter::handle {
    background-color: #22222a;
    width: 3px;
}

QSplitter::handle:hover {
    background-color: #3b82f6;
}

/* Status Bar Zoom Slider */
QSlider#thumb_zoom_slider::groove:horizontal {
    height: 4px;
    background: #2d2d38;
    border-radius: 2px;
}

QSlider#thumb_zoom_slider::sub-page:horizontal {
    background: #3b82f6;
    border-radius: 2px;
}

QSlider#thumb_zoom_slider::handle:horizontal {
    background: #60a5fa;
    border: 1px solid #93c5fd;
    width: 12px;
    height: 12px;
    margin: -4px 0;
    border-radius: 6px;
}

QSlider#thumb_zoom_slider::handle:horizontal:hover {
    background: #93c5fd;
}

/* Quick Inspector Panel */
QFrame#QuickInspectorPanel {
    background-color: #15151a;
    border: 1px solid #282832;
    border-radius: 8px;
}


/* Radio Buttons */
QRadioButton {
    spacing: 8px;
    color: #9ca3af;
}

QRadioButton::indicator {
    width: 16px;
    height: 16px;
    border-radius: 8px;
    border: 2px solid #4b5563;
    background: transparent;
}

QRadioButton::indicator:checked {
    border: 2px solid #3b82f6;
    background: #3b82f6;
}

QRadioButton:hover {
    color: #f3f4f6;
}

/* ComboBox */
QComboBox {
    background-color: #1a1a1f;
    border: 1px solid #2d2d34;
    border-radius: 6px;
    padding: 5px 25px 5px 12px;
    color: #f3f4f6;
    min-width: 100px;
}

QComboBox:hover {
    border: 1px solid #3b82f6;
}

QComboBox:editable {
    background-color: #1a1a1f;
    color: #f3f4f6;
}

QComboBox QLineEdit {
    background: transparent;
    border: none;
    color: #f3f4f6;
    padding: 0px;
}

QComboBox QAbstractItemView {
    background-color: #16161f;
    border: 1px solid #3b82f6;
    border-radius: 6px;
    padding: 4px;
    outline: 0;
    selection-background-color: #3b82f6;
    selection-color: #ffffff;
}

QComboBox QAbstractItemView::item {
    color: #f3f4f6;
    padding: 6px 12px;
    min-height: 24px;
    border-radius: 4px;
}

QComboBox QAbstractItemView::item:hover {
    background-color: #252538;
}

QComboBox QAbstractItemView::item:selected {
    background-color: #3b82f6;
    color: #ffffff;
}

/* Specific ScrollBar inside ComboBox Popup */
QComboBox QAbstractItemView QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 4px 2px 4px 0px;
    border: none;
}

QComboBox QAbstractItemView QScrollBar::handle:vertical {
    background: #374151;
    min-height: 25px;
    border-radius: 4px;
}

QComboBox QAbstractItemView QScrollBar::handle:vertical:hover {
    background: #3b82f6;
}

QComboBox QAbstractItemView QScrollBar::add-line:vertical,
QComboBox QAbstractItemView QScrollBar::sub-line:vertical,
QComboBox QAbstractItemView QScrollBar::add-page:vertical,
QComboBox QAbstractItemView QScrollBar::sub-page:vertical {
    height: 0px;
    background: transparent;
    border: none;
}

QComboBox QAbstractItemView QScrollBar:horizontal {
    height: 0px;
    width: 0px;
    border: none;
}

/* List Widgets (Grid Items) */
QListWidget {
    background-color: #121214;
    border: 1px solid #1a1a1f;
    padding: 10px;
}

QListWidget::item {
    background-color: #1a1a1f;
    border-radius: 8px;
    color: #e5e7eb;
    padding: 10px;
    border: 1px solid #25252b;
}

QListWidget::item:hover {
    background-color: #202029;
    border: 1px solid #3b82f6;
}

QListWidget::item:selected {
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #1e3a8a, stop:1 #3b82f6);
    color: #ffffff;
    border: 1px solid #60a5fa;
}

/* ScrollBar Styling */
QScrollBar:vertical {
    background: #121214;
    width: 8px;
    margin: 0px;
    border: none;
}

QScrollBar::handle:vertical {
    background: #2d2d34;
    min-height: 25px;
    border-radius: 4px;
}

QScrollBar::handle:vertical:hover {
    background: #3b82f6;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    height: 0px;
    background: transparent;
    border: none;
}

QScrollBar:horizontal {
    background: #121214;
    height: 8px;
    margin: 0px;
    border: none;
}

QScrollBar::handle:horizontal {
    background: #2d2d34;
    min-width: 25px;
    border-radius: 4px;
}

QScrollBar::handle:horizontal:hover {
    background: #3b82f6;
}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    width: 0px;
    background: transparent;
    border: none;
}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}

/* Progress Bar */
QProgressBar {
    background-color: #1a1a1f;
    border: 1px solid #2d2d34;
    border-radius: 4px;
    text-align: center;
    color: #ffffff;
    font-weight: bold;
    height: 16px;
}

QProgressBar::chunk {
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #06b6d4, stop:1 #3b82f6);
    border-radius: 3px;
}

/* Status Bar */
QStatusBar {
    background-color: #1a1a1f;
    border-top: 1px solid #2d2d34;
    color: #9ca3af;
}
"""
