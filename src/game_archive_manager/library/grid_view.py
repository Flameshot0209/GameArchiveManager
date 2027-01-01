"""Read-only Master Library tree view.

One top-level row represents one logical game. Expanding it reveals each
console version with its own archived/physical state. The widget is deliberately
independent of persistence and imports; callers provide already-read mappings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QStackedWidget, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)


from .front_cover_art import FrontCoverArt
from .tile_view import MasterLibraryTiles
from .console_aliases import matches_search
from .library_filters import matches_record_filters, facets
from .filter_button import FilterButton


_PREFERRED_VERSION_ROLE = Qt.ItemDataRole.UserRole + 1

HEADERS = ("Game Title / Console Version", "Preferred Console", "Archived", "Physical Copies", "Versions", "Collections")


class MasterLibraryGrid(QWidget):
    """A read-only, searchable, expandable view of logical game records.

    Input example::
        [{"id": "g1", "title": "A Game", "preferred_platform": "PS2",
          "versions": [{"id": "v1", "platform": "PS2", "verified": True,
                        "origin": "import", "physical_copies": 2}]}]

    No database, filesystem, or network operations occur in this widget.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("masterLibraryGrid")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(5)

        title = QLabel("Master Library")
        title.setObjectName("libraryGridTitle")
        layout.addWidget(title)

        self.subtitle = QLabel("One game per row. Select the arrow beside a game to view its console versions.")
        self.subtitle.setObjectName("libraryGridSubtitle")
        self.subtitle.setWordWrap(True)
        self.tree_help = self.subtitle.text()
        title.setToolTip(self.tree_help)
        self.subtitle.hide()
        layout.addWidget(self.subtitle)

        self.search = QLineEdit()
        self.search.setObjectName("librarySearch")
        self.search.setPlaceholderText("Search games or consoles...")
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("Search games or consoles")
        self.search_row = QHBoxLayout()
        self.search_row.addWidget(self.search, 1)
        self.filters = FilterButton(self)
        self.filters.changed.connect(lambda: self._filter(self.search.text()))
        self.search_row.addWidget(self.filters)
        layout.addLayout(self.search_row)

        self._front_covers = FrontCoverArt()
        self.cover_toggle = QCheckBox("Show front covers")
        self.cover_toggle.setObjectName("showLibraryFrontCovers")
        self.cover_toggle.setToolTip("Show supplied per-version front artwork; missing art uses a neutral placeholder. No lookup or download.")
        self.cover_toggle.setStyleSheet("color: #B4C5DB;")
        controls = self.view_controls = QHBoxLayout()
        self.view_selector = QComboBox()
        self.view_selector.setObjectName("libraryViewSelector")
        self.view_selector.setAccessibleName("Master Library presentation")
        self.view_selector.addItems(["List View", "Tile View"])
        self.view_selector.setStyleSheet("QComboBox { color: #EFF4FD; background: #25334A; padding: 6px; }")
        controls.addWidget(self.view_selector)
        controls.addWidget(self.cover_toggle)
        controls.addStretch(1)
        layout.addLayout(controls)

        self.tree = QTreeWidget()
        self.tree.setObjectName("libraryTree")
        self.tree.setColumnCount(len(HEADERS))
        self.tree.setHeaderLabels(HEADERS)
        self.tree.setRootIsDecorated(True)
        self.tree.setItemsExpandable(True)
        self.tree.setIndentation(23)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setAccessibleName("Master Library games and console versions")
        header = self.tree.header()
        header.setStretchLastSection(False)
        # Qt otherwise measures up to 1000 rows per column on each reparent,
        # resize and tab switch. Keep the identical delegates and resize mode,
        # while bounding the sample to avoid repeated full-catalog chip sizing.
        header.setResizeContentsPrecision(128)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, len(HEADERS)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.tiles = MasterLibraryTiles(self)
        self.views = QStackedWidget()
        self.views.addWidget(self.tree)
        self.views.addWidget(self.tiles)
        layout.addWidget(self.views, 1)

        self.empty_message = QLabel("No games to display. Import your game list when the importer is connected.")
        self.empty_message.setObjectName("libraryGridEmpty")
        self.empty_message.setWordWrap(True)
        layout.addWidget(self.empty_message)

        self.footer = QLabel("0 games  |  0 console versions")
        self.footer.setObjectName("libraryGridFooter")
        layout.addWidget(self.footer)

        self.search.textChanged.connect(self._filter)
        self.view_selector.currentIndexChanged.connect(self._switch_view)
        self.cover_toggle.toggled.connect(self._refresh_covers)
        self.tree.itemExpanded.connect(self._update_cover_row)
        self.tree.itemCollapsed.connect(self._update_cover_row)
        self.set_library([])
        self.setStyleSheet("""
            QWidget#masterLibraryGrid { background: #222831; }
            QLabel#libraryGridTitle {
                color: #f0f2f5; font-family: 'Segoe UI';
                font-size: 20px; font-weight: 600;
            }
            QLabel#libraryGridSubtitle, QLabel#libraryGridEmpty,
            QLabel#libraryGridFooter {
                color: #bac3cd; font-family: 'Segoe UI'; font-size: 12px;
            }
            QLineEdit#librarySearch {
                background: #323944; color: #f2f4f7; border: 1px solid #596271;
                border-radius: 7px; padding: 9px 11px;
                font-family: 'Segoe UI'; font-size: 13px;
            }
            QLineEdit#librarySearch:focus { border: 1px solid #8daacb; }
            QTreeWidget#libraryTree {
                background: #262d36; alternate-background-color: #2b333e;
                color: #e7ebf1; border: 1px solid #434b57;
                border-radius: 7px; font-family: 'Segoe UI'; font-size: 12px;
                outline: 0;
            }
            QTreeWidget#libraryTree::item { min-height: 30px; }
            QTreeWidget#libraryTree::item:selected { background: #37506b; }
            QHeaderView::section {
                background: #343d49; color: #e7ebf1;
                border: none; border-right: 1px solid #414b57;
                padding: 8px 9px; font-family: 'Segoe UI';
                font-size: 12px; font-weight: 600;
            }
        """)

        # Presentation layer only; the tree model remains unchanged.
        from .grid_theme import apply_library_theme
        apply_library_theme(self)

    def set_library(self, games: Sequence[Mapping], *, front_covers: Mapping[str, QPixmap] | None = None):
        """Replace displayed records and their explicitly supplied in-memory artwork.

        Artwork never carries over implicitly to a newly loaded library.
        Neither this method nor the cover toggle changes library records.
        """
        artwork = FrontCoverArt(front_covers)
        self._front_covers = artwork
        self.tree.clear()
        self._package_status = {}
        self._package_rows = {}
        self._filter_records = {game.get("id"): game for game in games}
        self._active_downloads = getattr(self, "_active_downloads", set())
        self.filters.set_records(games)
        self.tiles.set_library(games, artwork)
        total_versions = 0
        rows = []
        for game in games:
            total_versions += len(game.get('versions') or [])
            rows.append(self._make_game_row(game))
        self.tree.addTopLevelItems(rows)
        from .grid_theme import decorate_library_rows
        decorate_library_rows(self.tree)
        self._refresh_covers()
        self._filter(self.search.text())
        self.footer.setText(f"{self.tree.topLevelItemCount()} games  |  {total_versions} console versions")
        self.empty_message.setVisible(self.tree.topLevelItemCount() == 0)

    def _make_game_row(self, game):
        title = str(game.get("title") or "")
        preferred = str(game.get("preferred_platform") or "")
        versions = list(game.get("versions") or [])
        verified_count = sum(1 for v in versions if v.get("verified") is True)
        total_copies = sum(max(0, int(v.get("physical_copies") or 0)) for v in versions)
        summary = f"{verified_count}/{len(versions)} verified" if versions else "Not archived"
        parent = QTreeWidgetItem([
            title, preferred or "—", summary, str(total_copies), str(len(versions)),
            ", ".join(game.get("collections") or []),
        ])
        # A long collection list can exceed the bounded autosizing sample.
        # Retain the complete text and expose it without widening every row.
        parent.setToolTip(5, parent.text(5))
        parent.setData(0, Qt.ItemDataRole.UserRole, game.get("id"))
        preferred_ids = [v.get("id") for v in versions if v.get("is_preferred") is True]
        # Never guess an edition from the console label or first row.
        preferred_id = preferred_ids[0] if len(preferred_ids) == 1 else None
        parent.setData(0, _PREFERRED_VERSION_ROLE, preferred_id)
        parent.setData(0, Qt.ItemDataRole.UserRole + 2, [preferred, *(v.get("platform", "") for v in versions)])
        parent.setFlags(parent.flags() & ~Qt.ItemFlag.ItemIsEditable)
        for v in versions:
            version_platform = str(v.get("platform") or "Unknown platform")
            edition = str(v.get("edition") or "").strip()
            display_name = version_platform if not edition else f"{version_platform} — {edition}"
            verified = v.get("verified") is True
            child = QTreeWidgetItem(parent, [
                display_name, "Preferred" if v.get("is_preferred") else "",
                "Verified" if verified else "Not archived",
                str(max(0, int(v.get("physical_copies") or 0))), "—",
            ])
            child.setData(0, Qt.ItemDataRole.UserRole, v.get("id"))
            child.setFlags(child.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if verified:
                origin = str(v.get("origin") or "unknown").lower()
                note = (
                    "Imported verification: recorded from a spreadsheet; file may not have been checked."
                    if origin == "import" else
                    "Application verification: checked by Game Archive Manager."
                    if origin == "application" else
                    "Verified status recorded; verification origin not specified."
                )
                child.setToolTip(2, note)
            self._package_rows[v.get("id")]=(parent,child,summary,child.text(2),child.toolTip(2))
        parent.setExpanded(False)
        return parent

    def replace_game(self, gid, record, *, front_covers=None):
        """Replace only the affected logical row and tile; keep unrelated Qt items."""
        from PySide6.QtCore import QSignalBlocker
        role = Qt.ItemDataRole.UserRole
        old=self._filter_records.get(gid)
        old_ids={v["id"] for v in (old or {}).get("versions",())}
        new_ids={v["id"] for v in (record or {}).get("versions",())}
        if record is not None and record.get("id")!=gid:
            raise ValueError("Mismatched library game")
        old_root=next((self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())
                       if self.tree.topLevelItem(i).data(0,role)==gid),None)
        current=self.tree.currentItem()
        selected=current.data(0,role) if current is not None and current.isSelected() else None
        expanded=old_root is not None and old_root.isExpanded()
        scroll=self.tree.verticalScrollBar().value()
        self._front_covers.replace_versions(old_ids|new_ids,front_covers or {})
        root = None
        with QSignalBlocker(self.tree), QSignalBlocker(self.tiles):
            if old_root is not None:
                self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(old_root))
            for vid in old_ids:
                self._package_rows.pop(vid,None)
            if record is None:
                self._filter_records.pop(gid,None)
            else:
                self._filter_records[gid]=record
                root=self._make_game_row(record)
                key=(str(record.get("title","")).casefold(),gid)
                pos=next((i for i in range(self.tree.topLevelItemCount())
                          if (self.tree.topLevelItem(i).text(0).casefold(), self.tree.topLevelItem(i).data(0,role))>key),
                         self.tree.topLevelItemCount())
                self.tree.insertTopLevelItem(pos,root)
                root.setExpanded(expanded)
                from .grid_theme import decorate_game_row
                decorate_game_row(root)
                self._update_cover_row(root)
                for row in [root]+[root.child(j) for j in range(root.childCount())]:
                    if row.data(0,role)==selected:
                        self.tree.setCurrentItem(row)
        self.tree.verticalScrollBar().setValue(scroll)
        with QSignalBlocker(self.tiles):
            tile = self.tiles.replace_game(gid,record,self._front_covers)
        if old is None or record is None or facets(old)!=facets(record):
            self.filters.set_records(self._filter_records.values())
        if root is not None:
            allowed = matches_record_filters(record, self.filters.selected, self._active_downloads)
            query = self.search.text().strip().casefold()
            self._filter_row(root, query, allowed)
            self.tiles.filter_item(tile, query, allowed)

        self.tree.verticalScrollBar().setValue(scroll)
        # Reapply active job display to the new row without losing unrelated progress.
        statuses=dict(self._package_status)
        if old_ids|new_ids:
            for vid in old_ids|new_ids:
                self._package_status.pop(vid,None)
            self.set_package_progress(statuses)
        self.footer.setText(f"{len(self._filter_records)} games  |  {sum(len(g.get('versions',())) for g in self._filter_records.values())} console versions")
        self.empty_message.setVisible(not self._filter_records)

    def set_package_progress(self, statuses):
        """Update shared job indicators without rebuilding or changing archive records."""
        from html import escape
        changed=set(statuses)|set(getattr(self,"_package_status",{}))
        if statuses==getattr(self,"_package_status",{}):
            return
        for vid in changed:
            row=getattr(self,"_package_rows",{}).get(vid)
            if row is None:
                continue
            parent,child,summary,base,note=row
            status=statuses.get(vid)
            # Verified remains historical truth, even if another member needs review.
            child.setText(2,status if status and base!="Verified" else base)
            if status:
                child.setToolTip(2,"<p>"+escape(status)+"</p><p>Recorded status: "+escape(base)+"</p><p>"+escape(note)+"</p>")
            else:
                child.setToolTip(2,note)
            if parent.data(0,_PREFERRED_VERSION_ROLE)==vid:
                parent.setText(2,status if status and base!="Verified" else summary)
                parent.setToolTip(2,"<p>"+escape(status)+"</p>" if status else "")
        self._package_status=dict(statuses)
        self.tiles.set_package_progress(statuses)

    def replace_preserving_view(self, games):
        """Refresh generated archive status without losing the active browse context."""
        from .tile_view import _GAME, _DISPLAYED
        role = Qt.ItemDataRole.UserRole
        roots = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        expanded = {r.data(0, role) for r in roots if r.isExpanded()}
        selected = self.tree.currentItem()
        tree_key = selected.data(0, role) if selected is not None and selected.isSelected() else None
        tile = self.tiles.currentItem()
        tile_key = tile.data(_GAME) if tile is not None and tile.isSelected() else None
        previews = {self.tiles.item(i).data(_GAME): self.tiles.item(i).data(_DISPLAYED)
                    for i in range(self.tiles.count())}
        scrolls = [w.verticalScrollBar().value() for w in (self.tree, self.tiles)]
        self.set_library(games)
        for i in range(self.tree.topLevelItemCount()):
            root = self.tree.topLevelItem(i)
            root.setExpanded(root.data(0, role) in expanded)
            for row in [root] + [root.child(j) for j in range(root.childCount())]:
                if row.data(0, role) == tree_key and not root.isHidden():
                    self.tree.setCurrentItem(row)
        for i in range(self.tiles.count()):
            item = self.tiles.item(i)
            key = item.data(_GAME)
            if key in previews:
                self.tiles.preview_version(item, previews[key])
            if key == tile_key and not item.isHidden():
                self.tiles.setCurrentItem(item)
        for w, value in zip((self.tree, self.tiles), scrolls):
            w.verticalScrollBar().setValue(value)

    def update_version_covers(self, version_ids, artwork):
        """Update only the affected cover icons and tiles, preserving row identity."""
        ids = set(version_ids)
        self._front_covers.replace_versions(ids, artwork)
        parents = {}
        for vid in ids:
            row = self._package_rows.get(vid)
            if row is not None:
                parent = row[0]
                parents[id(parent)] = parent
        for parent in parents.values():
            self._update_cover_row(parent)
        self.tiles.update_version_covers(ids, self._front_covers)

    def set_front_covers(self, artwork: Mapping[str, QPixmap] | None):
        """Replace only the ephemeral artwork for the currently displayed snapshot."""
        self._front_covers = FrontCoverArt(artwork)
        self.tiles.set_front_covers(self._front_covers)
        self._refresh_covers()

    def _refresh_covers(self, *_):
        enabled = self.cover_toggle.isChecked()
        # Expanded parents remain compact; children and collapsed parents may
        # need extra height. Restore the original uniform rows when disabled.
        self.tree.setUniformRowHeights(not enabled)
        self.tree.setIconSize(QSize(36, 54) if enabled else QSize(16, 16))
        for index in range(self.tree.topLevelItemCount()):
            self._update_cover_row(self.tree.topLevelItem(index))
        self.tree.doItemsLayout()
        self.tree.viewport().update()

    def _update_cover_row(self, item):
        if item.parent() is not None:
            return
        enabled = self.cover_toggle.isChecked()
        if enabled and not item.isExpanded() and item.childCount():
            item.setIcon(0, self._front_covers.icon(item.data(0, _PREFERRED_VERSION_ROLE)))
        else:
            item.setIcon(0, QIcon())
        for index in range(item.childCount()):
            child = item.child(index)
            child.setIcon(0, self._front_covers.icon(child.data(0, Qt.ItemDataRole.UserRole))
                          if enabled else QIcon())
        self.tree.viewport().update()

    def _switch_view(self, index):
        self.views.setCurrentIndex(index)
        self.cover_toggle.setVisible(index == 0)
        self.subtitle.setText(
            "One game per row. Select the arrow beside a game to view its console versions."
            if index == 0 else
            "One tile per logical game. Click a cover badge to preview a version; saved preference stays unchanged. Ctrl+Left/Right previews versions; Space expands stacks."
        )

    def set_active_downloads(self, version_ids):
        version_ids = set(version_ids)
        if version_ids != self._active_downloads:
            self._active_downloads = version_ids
            self._filter(self.search.text())

    def _filter_row(self, parent, query, allowed):
        fragments = [parent.text(0), parent.text(1)]
        for child_index in range(parent.childCount()):
            child = parent.child(child_index)
            fragments.extend([child.text(0), child.text(1)])
        visible = allowed and matches_search(query, fragments, parent.data(0, Qt.ItemDataRole.UserRole + 2) or [])
        parent.setHidden(not visible)
        if query and visible:
            parent.setExpanded(True)

    def _filter(self, text: str):
        allowed = {gid for gid, record in self._filter_records.items()
                   if matches_record_filters(record, self.filters.selected, self._active_downloads)}
        self.tiles.set_filter(text, allowed_ids=allowed)
        query = text.strip().casefold()
        for index in range(self.tree.topLevelItemCount()):
            parent = self.tree.topLevelItem(index)
            self._filter_row(parent, query, parent.data(0, Qt.ItemDataRole.UserRole) in allowed)
