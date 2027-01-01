"""Independent, read-only expandable package-and-games Qt view.

No import/write buttons. The caller selects a SQLite library; nothing is
changed by searching, selecting, expanding, or closing the window.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QTreeWidget,
    QTreeWidgetItem, QTextEdit, QSplitter, QHeaderView, QPushButton,
)

from .package_database import read_package_tree, packages_for_game


class PackageTreeWindow(QWidget):
    def __init__(self, database_path: str | Path, parent=None, *, generated_placement=None, include_personal=False, manage_personal=None):
        super().__init__(parent)
        self.database_path = Path(database_path)
        self._generated_placement = generated_placement
        self.include_personal = include_personal is True
        self._manage_personal=manage_personal if self.include_personal else None
        if generated_placement is not None:
            from .generated_library_placement import GeneratedLibraryPlacement
            if type(generated_placement) is not GeneratedLibraryPlacement:
                raise ValueError("Exact generated library placement required.")
        self.setWindowTitle('Game Archive Manager — Package Relationships (Read Only)')
        self.resize(1180, 720)
        self.setMinimumSize(620, 380)

        outer = QVBoxLayout(self)
        heading = QLabel('Package Library — Expandable Contents')
        heading.setObjectName('packageTitle')
        outer.addWidget(heading)
        self.subtitle = QLabel('Read-only multi-game collections. Standalone release/title aliases are not packages.')
        if self.include_personal:
            heading.setText("Collections")
            self.subtitle.setText("Select a collection or one of its games to rename or delete it. Source packages are read-only.")
        outer.addWidget(self.subtitle)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Filter packages or individual game titles...')
        outer.addWidget(self.search)
        if self._manage_personal is not None:
            from .workspace_tabs import compact_button
            controls=QHBoxLayout()
            self.rename_collection=QPushButton("Rename Collection...",self)
            self.delete_collection=QPushButton("Delete Collection...",self)
            self.rename_collection.setObjectName("renamePersonalCollection")
            self.delete_collection.setObjectName("deletePersonalCollection")
            for button,operation in ((self.rename_collection,"rename"),(self.delete_collection,"delete")):
                compact_button(button)
                button.setEnabled(False)
                button.clicked.connect(lambda _checked=False,op=operation:self._manage_selected(op))
                controls.addWidget(button)
            controls.addStretch()
            outer.addLayout(controls)
        self.summary = QLabel('')
        outer.addWidget(self.summary)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.table = QTreeWidget()
        self.table.setHeaderLabels(('Package / Included Game', 'Console', 'Source Status', 'Relationship'))
        self.table.setAlternatingRowColors(True)
        self.table.setUniformRowHeights(True)
        self.table.setRootIsDecorated(True)
        self.table.setSortingEnabled(False)
        header = self.table.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(1, 95)
        self.table.setColumnWidth(2, 120)
        self.table.setColumnWidth(3, 170)
        self.details = QTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlainText('Select a package or game for details.')
        self.splitter.addWidget(self.table)
        self.splitter.addWidget(self.details)
        self.splitter.setSizes((850, 280))
        outer.addWidget(self.splitter, 1)
        self.rows = self._read_rows()
        self._checked_database()
        self._populate()
        self.search.textChanged.connect(self._filter)
        self.table.currentItemChanged.connect(self._select_item)
        self.table.itemSelectionChanged.connect(self._update_collection_buttons)
        self.setStyleSheet('''
            QWidget { background: #172434; color: #e8edf4; font-size: 12px; }
            QTreeWidget, QTextEdit { background: #202e42; color: #f1f6fd;
                alternate-background-color: #293b54; border: 1px solid #47617d; }
            QTreeWidget::item:selected { background: #2e7db0; color: white; }
            QHeaderView::section { background: #304761; color: white; padding: 8px;
                border: 1px solid #3d5571; }
            QLineEdit { background: #273951; border: 1px solid #546b88;
                padding: 9px; border-radius: 5px; }
            QLabel#packageTitle { font-size: 20px; font-weight: bold; }
        ''')

    def _read_rows(self):
        path=self._checked_database()
        rows=read_package_tree(path)
        if self.include_personal:
            from .user_collections import read_personal_tree
            rows=tuple(sorted((*rows,*read_personal_tree(path)),key=lambda r:r["name"].casefold()))
        return rows

    def refresh(self):
        selected=self._personal_selection()
        expanded={self.table.topLevelItem(i).data(0,Qt.ItemDataRole.UserRole)[1]["id"]
                  for i in range(self.table.topLevelItemCount()) if self.table.topLevelItem(i).isExpanded()}
        self.rows=self._read_rows()
        self._populate()
        self._filter(self.search.text())
        for i in range(self.table.topLevelItemCount()):
            item=self.table.topLevelItem(i)
            if item.data(0,Qt.ItemDataRole.UserRole)[1]["id"] in expanded:
                item.setExpanded(True)
            if selected is not None and item.data(0,Qt.ItemDataRole.UserRole)[1]["id"]==selected["id"] and not item.isHidden():
                self.table.setCurrentItem(item)
        self._update_collection_buttons()

    def set_placement(self, placement):
        """Refresh the connected generated view, preserving its search."""
        source = placement.require_library()
        rows = read_package_tree(source)
        placement.require_library()
        self.database_path = source
        self._generated_placement = placement
        self.rows = rows
        self._populate()
        self._filter(self.search.text())

    def _checked_database(self):
        if self._generated_placement is not None:
            return self._generated_placement.require_library(self.database_path)
        return self.database_path

    def _populate(self):
        self.table.clear()
        links = 0
        for pkg in self.rows:
            top = QTreeWidgetItem(self.table, (
                pkg['name'], pkg['platform'], f"{len(pkg['children'])} games", pkg['evidence'].replace('_',' ')))
            top.setData(0, Qt.ItemDataRole.UserRole, ('package', pkg))
            for child in pkg['children']:
                links += 1
                item = QTreeWidgetItem(top, (
                    child['title'], child['platform'], child['original_status'],
                    'Personal collection' if child.get('personal') else 'Included in package'))
                item.setData(0, Qt.ItemDataRole.UserRole, ('game', child))
        self.summary.setText(f"{len(self.rows)} multi-game collections • {links} included-game links — expand a collection to see its games")

    def _filter(self, value: str):
        needle = ' '.join(value.casefold().split())
        for i in range(self.table.topLevelItemCount()):
            top = self.table.topLevelItem(i)
            pkg_match = needle in ' '.join(top.text(c).casefold() for c in range(4))
            any_child = False
            for j in range(top.childCount()):
                child = top.child(j)
                matched = pkg_match or needle in ' '.join(child.text(c).casefold() for c in range(4))
                child.setHidden(not matched)
                any_child = any_child or matched
            top.setHidden(not (pkg_match or any_child))
            if needle and any_child:
                top.setExpanded(True)
        self._update_collection_buttons()

    def _update_collection_buttons(self):
        if self._manage_personal is not None:
            enabled=self._personal_selection() is not None
            self.rename_collection.setEnabled(enabled)
            self.delete_collection.setEnabled(enabled)

    def _personal_selection(self):
        item=self.table.currentItem()
        if item is None or item.isHidden() or not item.isSelected():
            return None
        if item.parent() is not None:
            item=item.parent()
        if item.isHidden():
            return None
        payload=item.data(0,Qt.ItemDataRole.UserRole)
        if payload and payload[0]=="package" and payload[1].get("personal"):
            return payload[1]
        return None

    def _manage_selected(self,operation):
        selected=self._personal_selection()
        if selected is not None:
            self._manage_personal(operation,selected["id"])

    def _select_item(self, current, previous):
        if self._manage_personal is not None:
            enabled=self._personal_selection() is not None
            self.rename_collection.setEnabled(enabled)
            self.delete_collection.setEnabled(enabled)
        if current is None:
            self.details.setPlainText('Select a package or game for details.')
            return
        payload = current.data(0, Qt.ItemDataRole.UserRole)
        if not payload:
            return
        kind, data = payload
        if self._generated_placement is not None:
            try:
                self._checked_database()
            except (ValueError, OSError) as exc:
                self.details.setPlainText(f"Generated collection scope unavailable: {exc}")
                return
        if kind == 'package':
            names = '\n'.join('  • '+m['title']+' ('+m['platform']+')' for m in data['children'])
            self.details.setPlainText(
                f"Collection / Group: {data['name']}\nConsole: {data['platform']}\n"
                f"Evidence: {data['evidence']}\nStorage basis: {data['storage_relationship']}\n\n"
                f"Included logical games:\n{names}\n\n"
                'Grouping does not prove that all games share one physical archive.')
        elif data.get("personal"):
            self.details.setPlainText(f"Game: {data['title']}\nPreferred console: {data['platform']}\n\nPersonal grouping only. No archive relationship or verification is implied.")
        else:
            try:
                packages = packages_for_game(self._checked_database(), data['game_id'])
                self._checked_database()
            except (ValueError, OSError) as exc:
                self.details.setPlainText(f"Collection query refused: {exc}")
                return
            lines = '\n'.join('  • '+p['name']+' ('+p['platform']+')' for p in packages)
            self.details.setPlainText(
                f"Game: {data['title']}\nConsole: {data['platform']}\n"
                f"Source status: {data['original_status']}\n"
                f"Source row: {data['source_row']}\n\nIncluded in packages:\n{lines}\n\n"
                'Historical status does not imply application hash verification.')
