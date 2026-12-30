import re
import random
from PyQt6.QtCore import Qt, QAbstractListModel, QModelIndex
from PyQt6.QtGui import QIcon
from pixkura.core.utils import format_timestamp
from pixkura.core.i18n import tr

class ThumbnailListModel(QAbstractListModel):
    def __init__(self, data=None, parent=None):
        super().__init__(parent)
        self._data = data or []  
        # O(1) lookup map from item_id -> row_index
        self._id_map = {item['id']: idx for idx, item in enumerate(self._data) if isinstance(item, dict) and 'id' in item}
        self.sort_mode = 0  

    def rowCount(self, parent=QModelIndex()):
        if parent.isValid():
            return 0
        return len(self._data)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid(): return None
        row = index.row()
        if row < 0 or row >= len(self._data): return None

        item = self._data[row]
        
        if role == Qt.ItemDataRole.DisplayRole:
            if item.get('type') == 'FOLDER':
                return f"{item.get('name')} ({item.get('count', 0)})"
            return item.get('name')
        elif role == Qt.ItemDataRole.DecorationRole:
            return item.get('icon')
        elif role == Qt.ItemDataRole.UserRole:
            return item.get('id')
        elif role == Qt.ItemDataRole.UserRole + 1:
            return item.get('type')
        elif role == Qt.ItemDataRole.UserRole + 2:
            return item.get('count', 0)
        elif role == Qt.ItemDataRole.UserRole + 3:
            return item.get('mtime', 0.0)
        elif role == Qt.ItemDataRole.UserRole + 4:
            return item.get('ctime', 0.0)
        elif role == Qt.ItemDataRole.ToolTipRole:
            name = item.get('name', '')
            m_str = format_timestamp(item.get('mtime'))
            c_str = format_timestamp(item.get('ctime'))
            date_lines = []
            if m_str:
                date_lines.append(tr("model.modified", ts=m_str))
            if c_str:
                date_lines.append(tr("model.created", ts=c_str))

            if item.get('type') == 'FOLDER':
                lines = [f"📁 {name}", tr("model.folder_files", count=item.get('count', 0))] + date_lines
                return "\n".join(lines)
            
            # Check cached tooltip or fetch dynamically from DB
            if 'tags_info' not in item:
                path = item.get('id', '')
                try:
                    from pixkura.data.database import get_file_tags
                    from pixkura.core.config import DB_FILE
                    tags = get_file_tags(DB_FILE, path)
                    if tags and tags.get('all'):
                        lines = [f"📄 {name}"] + date_lines
                        if tags.get('characters'):
                            chars_str = ", ".join([f"{c[0].replace('_', ' ').title()} ({int(c[1]*100)}%)" for c in tags['characters']])
                            lines.append(tr("model.character", chars=chars_str))
                        if tags.get('series'):
                            series_str = ", ".join([f"{s[0].replace('_', ' ').title()}" for s in tags['series']])
                            lines.append(tr("model.series", series=series_str))
                        if tags.get('general'):
                            gen_tags = ", ".join([g[0] for g in tags['general'][:10]])
                            lines.append(tr("model.tags", tags=gen_tags))
                        has_rating = any(cat in (5, 9) for _, cat, _ in tags.get('all', []))
                        if has_rating and tags.get('rating'):
                            lines.append(tr("model.rating", rating=tags['rating'].title()))
                        item['tags_info'] = "\n".join(lines)
                    else:
                        lines = [f"📄 {name}"] + date_lines + [tr("model.no_ai_tags")]
                        item['tags_info'] = "\n".join(lines)
                except Exception:
                    item['tags_info'] = "\n".join([name] + date_lines) if date_lines else name

            return item.get('tags_info', name)

            
        return None

    def natural_keys(self, text):
        if not text:
            return []
        # Split strictly on ASCII digits [0-9]+ so superscripts like '²'/'³' never raise ValueError in int()
        return [(0, int(c)) if (c.isascii() and c.isdigit()) else (1, c.lower()) for c in re.split(r'([0-9]+)', str(text)) if c]

    def get_row_by_id(self, item_id):
        return self._id_map.get(item_id, -1)

    def sort(self, mode, order=Qt.SortOrder.AscendingOrder):
        self.sort_mode = mode
        self.layoutAboutToBeChanged.emit()
        old_persistent = self.persistentIndexList()
        old_ids = [
            (self._data[idx.row()].get('id') if 0 <= idx.row() < len(self._data) and isinstance(self._data[idx.row()], dict) else None)
            for idx in old_persistent
        ]
        try:
            if mode == 8: # random
                random.shuffle(self._data)
            elif mode == 0: # Name (A-Z)
                self._data.sort(key=lambda item: self.natural_keys(item.get('name', '')))
            elif mode == 1: # Name (Z-A)
                self._data.sort(key=lambda item: self.natural_keys(item.get('name', '')), reverse=True)
            elif mode == 2: # Count/Size (High->Low)
                self._data.sort(key=lambda item: (-(item.get('count') or 0), self.natural_keys(item.get('name', ''))))
            elif mode == 3: # Count/Size (Low->High)
                self._data.sort(key=lambda item: ((item.get('count') or 0), self.natural_keys(item.get('name', ''))))
            elif mode == 4: # Date Modified (New->Old)
                self._data.sort(key=lambda item: (-(item.get('mtime') or 0.0), self.natural_keys(item.get('name', ''))))
            elif mode == 5: # Date Modified (Old->New)
                self._data.sort(key=lambda item: ((item.get('mtime') or 0.0), self.natural_keys(item.get('name', ''))))
            elif mode == 6: # Date Created (New->Old)
                self._data.sort(key=lambda item: (-(item.get('ctime') or 0.0), self.natural_keys(item.get('name', ''))))
            elif mode == 7: # Date Created (Old->New)
                self._data.sort(key=lambda item: ((item.get('ctime') or 0.0), self.natural_keys(item.get('name', ''))))
        finally:
            # Rebuild O(1) ID map and remap persistent indexes even if a sort key fails
            self._id_map = {item['id']: idx for idx, item in enumerate(self._data) if isinstance(item, dict) and 'id' in item}
            if old_persistent:
                new_persistent = [
                    self.index(self._id_map[oid], idx.column()) if oid in self._id_map else QModelIndex()
                    for idx, oid in zip(old_persistent, old_ids)
                ]
                self.changePersistentIndexList(old_persistent, new_persistent)
            self.layoutChanged.emit()

    def update_data(self, new_data):
        self.beginResetModel()
        self._data = new_data
        self._id_map = {item['id']: idx for idx, item in enumerate(self._data) if isinstance(item, dict) and 'id' in item}
        self.endResetModel()

    def append_items(self, new_items):
        if not new_items: return
        start_idx = len(self._data)
        self.beginInsertRows(QModelIndex(), start_idx, start_idx + len(new_items) - 1)
        for idx, item in enumerate(new_items, start=start_idx):
            if isinstance(item, dict) and 'id' in item:
                self._id_map[item['id']] = idx
        self._data.extend(new_items)
        self.endInsertRows()

    def remove_ids(self, ids_to_remove):
        if not ids_to_remove:
            return
        drop = set(ids_to_remove)
        if not any(isinstance(item, dict) and item.get('id') in drop for item in self._data):
            return
        self.beginResetModel()
        self._data = [item for item in self._data if not (isinstance(item, dict) and item.get('id') in drop)]
        self._id_map = {item['id']: idx for idx, item in enumerate(self._data) if isinstance(item, dict) and 'id' in item}
        self.endResetModel()

    def clear_tooltip_cache(self):
        for it in self._data:
            if isinstance(it, dict):
                it.pop('tags_info', None)

    def update_icon(self, index_row, new_icon):
        if 0 <= index_row < len(self._data):
            self._data[index_row]['icon'] = new_icon
            idx = self.index(index_row, 0)
            self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])

    def get_item_data(self, index_row):
        if 0 <= index_row < len(self._data):
            return self._data[index_row]
        return None
