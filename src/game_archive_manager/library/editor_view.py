"""Explicit development-only title editing and read-only reconciliation previews.

Opening a panel never initializes/migrates a library. Production writes remain
unavailable unless a caller explicitly enables the reviewed development sandbox.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
import sqlite3
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QSplitter, QTreeWidget, QTreeWidgetItem,
    QLabel, QLineEdit, QComboBox, QFormLayout, QPushButton, QMessageBox,
    QGroupBox, QCheckBox, QTabWidget, QDialog, QPlainTextEdit, QScrollArea, QFrame,
)

from .editor_rename import LibraryTitleEditor
from .game_evidence import (
    read_game_evidence, read_game_evidence_pair, describe_game_differences,
)
from .title_aliases import read_aliases
from .title_reconciliation import scan_library_titles


STYLE = '''
QWidget#titleEditor, QWidget#titleEditorBody { background: #142235; color: #eaf1fa; font-size: 12px; }
QLabel { color: #eaf1fa; }
QCheckBox { color: #eaf1fa; }
QGroupBox { border: 1px solid #38516d; border-radius: 6px; margin-top: 13px;
    padding: 12px 9px 9px 9px; font-weight: 600; color: #eaf1fa; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; }
QTreeWidget { background: #1b2d44; alternate-background-color: #243851;
    color: #eaf1fa; border: 1px solid #38516d; border-radius: 4px;
    selection-background-color: #18639b; }
QLineEdit, QComboBox { background: #223954; color: white; border: 1px solid #49759f;
    border-radius: 4px; padding: 7px; min-height: 19px; }
QPushButton { background: #245f9b; color: white; border: 1px solid #5483b7;
    border-radius: 5px; padding: 8px 11px; }
QPushButton:disabled { color: #98a5b6; background: #25374c; border-color: #3e5974; }
QSplitter::handle { background: #456489; }
'''


class TitleEditorPanel(QWidget):
    def __init__(self, database_path, backup_directory, parent=None, *,
                 development_mode=False, on_sandbox_requested=None, storage_context=None):
        super().__init__(parent)
        self.setObjectName('titleEditor')
        self.setStyleSheet(STYLE)
        self.service = LibraryTitleEditor(database_path, backup_directory,
                                          development_mode=development_mode, **(
                                              {} if storage_context is None else {"storage_context": storage_context}))
        self.development_mode = development_mode is True
        self._sandbox_request = on_sandbox_requested
        self.sandbox_button = None
        self._game_details_dialog = None
        self._game_details_text = None
        self._compare_games_dialog = None
        self._compare_games_texts = None
        self._compare_difference_summary = None
        self._compare_copy_status = None
        self.setWindowTitle('Game Archive Manager — Title Editor (Development Preview)')
        self.resize(1140, 690)
        self._build()
        self.refresh()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content.setObjectName('titleEditorBody')
        content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.content_scroll.setWidget(content)
        outer.addWidget(self.content_scroll)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(8, 8, 8, 8)
        heading = QLabel('Master Library — Title Editor & Reconciliation')
        heading.setStyleSheet('font-weight: 700; font-size: 20px;')
        layout.addWidget(heading)
        mode = ('DEVELOPMENT WRITES ENABLED — use disposable data only.'
                if self.development_mode else 'READ ONLY — editing is disabled.')
        self.destination = QLabel(f'{mode}\nDatabase: {self.service.database_path}')
        self.destination.setStyleSheet('color: #ffbf69; font-weight: 600;')
        self.destination.setWordWrap(True)
        layout.addWidget(self.destination)
        if not self.development_mode and callable(self._sandbox_request):
            self.sandbox_button = QPushButton('Try Editing a Temporary Copy...')
            self.sandbox_button.setObjectName('openDisposableTitleEditor')
            self.sandbox_button.setToolTip(
                'Opens an editable temporary SQLite snapshot. '
                'The connected library stays unchanged; edits are discarded on close.'
            )
            self.sandbox_button.clicked.connect(self._sandbox_request)
            layout.addWidget(self.sandbox_button)
        search_row = QHBoxLayout()
        self.search_row = search_row
        search_row.addWidget(QLabel('Find game:'))
        self.title_search = QLineEdit()
        self.title_search.setObjectName('titleEditorSearch')
        self.title_search.setPlaceholderText('Search title, alias, console, or edition')
        self.title_search.setClearButtonEnabled(True)
        self.title_search.textChanged.connect(self._filter_games)
        search_row.addWidget(self.title_search, 1)
        from .filter_button import FilterButton
        self.filters = FilterButton(self)
        self.filters.changed.connect(self._filter_games)
        search_row.addWidget(self.filters)
        self.search_status = QLabel('Showing all games')
        self.search_status.setObjectName('titleEditorSearchStatus')
        search_row.addWidget(self.search_status)
        layout.addLayout(search_row)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Logical game / Console version', 'Type'])
        self.tree.setColumnWidth(0, 210)
        self.tree.setAlternatingRowColors(True)
        self.tree.itemSelectionChanged.connect(self._selection_changed)
        self.splitter.addWidget(self.tree)
        self.tabs = QTabWidget()
        edit_page = QWidget()
        edit_layout = QVBoxLayout(edit_page)
        self.selected = QLabel('Select a logical game on the left.')
        self.selected.setWordWrap(True)
        edit_layout.addWidget(self.selected)
        self.inspect_game_button = QPushButton('Inspect Game Details...')
        self.inspect_game_button.setObjectName('inspectGameDetails')
        self.inspect_game_button.setToolTip(
            'Read current stable game/version IDs and accepted alias scopes. '
            'Never modifies the connected library or sandbox.'
        )
        self.inspect_game_button.clicked.connect(self._inspect_selected_game)
        edit_layout.addWidget(self.inspect_game_button)
        rename_group = QGroupBox('Rename logical game')
        form = QFormLayout(rename_group)
        self.new_name = QLineEdit()
        self.new_name.setPlaceholderText('Preferred game title')
        form.addRow('New name:', self.new_name)
        self.remember_old_title = QCheckBox('Keep the previous title as an alias')
        self.remember_old_title.setChecked(True)
        self.remember_old_title.setToolTip('Uncheck when separate games intentionally share the old name.')
        form.addRow(self.remember_old_title)
        self.rename_button = QPushButton('Confirm Rename')
        self.rename_button.clicked.connect(self._rename)
        form.addRow(self.rename_button)
        edit_layout.addWidget(rename_group)
        alias_group = QGroupBox('Remember source / alternate title')
        form = QFormLayout(alias_group)
        self.alias_name = QLineEdit()
        self.alias_name.setPlaceholderText('Accepted source spelling')
        form.addRow('Source name:', self.alias_name)
        self.alias_platform = QComboBox()
        self.alias_platform.setEditable(True)
        self.alias_platform.addItems(['All consoles', 'DS', 'Wii', 'PS2', 'PS3', 'PSP', 'GBA', 'GameCube'])
        form.addRow('Console scope:', self.alias_platform)
        self.alias_button = QPushButton('Confirm Alias')
        self.alias_button.clicked.connect(self._add_alias)
        form.addRow(self.alias_button)
        edit_layout.addWidget(alias_group)
        self.aliases_label = QLabel('Stored source aliases: none')
        self.aliases_label.setWordWrap(True)
        edit_layout.addWidget(self.aliases_label)
        edit_layout.addStretch(1)
        self.transfer_notice = QLabel('Renaming keeps existing IDs and links. Game merging and version transfers are unavailable.')
        self.transfer_notice.setWordWrap(True)
        edit_layout.addWidget(self.transfer_notice)
        self.tabs.addTab(edit_page, 'Edit Titles')
        self._build_recommendations()
        self.splitter.addWidget(self.tabs)
        self.splitter.setSizes([360, 540])
        self.splitter.setChildrenCollapsible(False)
        layout.addWidget(self.splitter, 1)
        self.status = QLabel('Every edit requires a preview, confirmation and validated backup.')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self._selection_changed()

    def _build_recommendations(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.scan_status = QLabel('Recommendations never apply changes automatically.')
        self.scan_status.setWordWrap(True)
        layout.addWidget(self.scan_status)
        filter_row = QHBoxLayout()
        self.recommendation_search = QLineEdit()
        self.recommendation_search.setObjectName('recommendationSearch')
        self.recommendation_search.setPlaceholderText(
            'Find recommendation by game, console, kind or reason'
        )
        self.recommendation_search.setClearButtonEnabled(True)
        self.recommendation_search.textChanged.connect(self._filter_recommendations)
        filter_row.addWidget(self.recommendation_search, 1)
        self.recommendation_state_filter = QComboBox()
        self.recommendation_state_filter.setObjectName('recommendationStateFilter')
        self.recommendation_state_filter.addItem('All states', '')
        for state in ('To Review', 'Review Later',
                      'Saved Review Later — evidence changed'):
            self.recommendation_state_filter.addItem(state, state)
        self.recommendation_state_filter.currentIndexChanged.connect(
            self._filter_recommendations
        )
        filter_row.addWidget(self.recommendation_state_filter)
        self.recommendation_state_filter.setVisible(False)
        layout.addLayout(filter_row)
        kind_row = QHBoxLayout()
        kind_row.addWidget(QLabel('Recommendation type:'))
        self.recommendation_kind_filter = QComboBox()
        self.recommendation_kind_filter.setObjectName('recommendationKindFilter')
        self.recommendation_kind_filter.setToolTip(
            'Filter by the recorded reconciliation kind. Available types '
            'are taken from the current scan, including saved historical review.'
        )
        self.recommendation_kind_filter.addItem('All types', '')
        self.recommendation_kind_filter.currentIndexChanged.connect(
            self._filter_recommendations
        )
        kind_row.addWidget(self.recommendation_kind_filter, 1)
        self.recommendation_kind_row = QWidget()
        self.recommendation_kind_row.setLayout(kind_row)
        layout.addWidget(self.recommendation_kind_row)
        self.recommendation_kind_row.setVisible(False)
        self.recommendation_count = QLabel('Showing all recommendations')
        self.recommendation_count.setObjectName('recommendationFilterCount')
        layout.addWidget(self.recommendation_count)
        self.recommendations = QTreeWidget()
        self.recommendations.setHeaderLabels(['Recommendation', 'State'])
        self.recommendations.setColumnWidth(0, 380)
        self.recommendations.itemSelectionChanged.connect(self._recommendation_selected)
        layout.addWidget(self.recommendations, 1)
        self.recommendation_details = QLabel('Select a recommendation to review its evidence.')
        self.recommendation_details.setTextFormat(Qt.TextFormat.PlainText)
        self.recommendation_details.setWordWrap(True)
        layout.addWidget(self.recommendation_details)

        # Simple correction is the primary review path. The user explicitly
        # chooses the preferred title; never infer which game is incorrect.
        quick_row = QHBoxLayout()
        quick_row.addWidget(QLabel('Correct title:'))
        self.quick_correct_title = QComboBox()
        self.quick_correct_title.setObjectName('quickCorrectTitle')
        self.quick_correct_title.setToolTip(
            'Choose the spelling to keep. Only a confirmed, unambiguous '
            'rename in the disposable editor can be applied.'
        )
        self.quick_correct_title.addItem('Choose the correct title...', '')
        quick_row.addWidget(self.quick_correct_title, 1)
        self.apply_correction_button = QPushButton('Apply Correction')
        self.apply_correction_button.setObjectName('applyTitleCorrection')
        self.apply_correction_button.setEnabled(False)
        self.apply_correction_button.clicked.connect(
            self._apply_title_correction
        )
        quick_row.addWidget(self.apply_correction_button)
        layout.addLayout(quick_row)
        self.quick_correction_notice = QLabel(
            'Select a possible title typo and choose the correct spelling.'
        )
        self.quick_correction_notice.setObjectName('quickCorrectionNotice')
        self.quick_correction_notice.setWordWrap(True)
        layout.addWidget(self.quick_correction_notice)
        self.review_conflicting_games_button = QPushButton('Compare Both Games...')
        self.review_conflicting_games_button.setObjectName('reviewConflictingGames')
        self.review_conflicting_games_button.setToolTip(
            'Read the two existing game records side by side. '
            'This does not merge games or change library data.'
        )
        self.review_conflicting_games_button.hide()
        self.review_conflicting_games_button.clicked.connect(
            self._compare_recommendation_games
        )
        layout.addWidget(self.review_conflicting_games_button)
        # Wire signals only after *all* callback dependencies exist.
        # Adding the first QComboBox item can emit currentIndexChanged.
        self.quick_correct_title.currentIndexChanged.connect(
            self._quick_correction_changed
        )

        # Keep legacy in-depth inspection/decision tools available, but out
        # of the way until explicitly requested.
        self.advanced_review_toggle = QCheckBox('Show advanced review tools')
        self.advanced_review_toggle.setObjectName('advancedReviewToggle')
        layout.addWidget(self.advanced_review_toggle)
        self.advanced_review_widget = QWidget()
        self.advanced_review_widget.setObjectName('advancedReviewTools')
        advanced_layout = QVBoxLayout(self.advanced_review_widget)
        form = QFormLayout()
        self.recommendation_target = QComboBox()
        form.addRow('Target game:', self.recommendation_target)
        self.decision_reason = QLineEdit()
        self.decision_reason.setPlaceholderText('Optional reason to remember')
        form.addRow('Decision note:', self.decision_reason)
        advanced_layout.addLayout(form)
        navigation_row = QHBoxLayout()
        row = QHBoxLayout()
        self.view_target_button = QPushButton('View Target Game')
        self.view_target_button.setObjectName('viewRecommendationTarget')
        self.view_target_button.setToolTip(
            'Inspect the chosen logical game without changing the database. '
            'This action is available in read-only Title Review.'
        )
        self.view_target_button.clicked.connect(self._view_recommendation_target)
        self.inspect_recommendation_button = QPushButton('Inspect Target Details...')
        self.inspect_recommendation_button.setObjectName('inspectRecommendationTarget')
        self.inspect_recommendation_button.setToolTip(
            'Read current game/version IDs and alias scopes for this '
            'recommendation target, without editing or leaving Recommendations.'
        )
        self.inspect_recommendation_button.clicked.connect(
            self._inspect_recommendation_target
        )
        self.compare_games_button = QPushButton('Compare Both Games...')
        self.compare_games_button.setObjectName('compareRecommendationGames')
        self.compare_games_button.setToolTip(
            'Review the two separate game identities side by side, '
            'without merging or editing either game.'
        )
        self.compare_games_button.clicked.connect(self._compare_recommendation_games)
        self.recommendation_rename = QPushButton('Rename…')
        self.recommendation_alias = QPushButton('Add Alias…')
        self.keep_separate_button = QPushButton('Keep Separate')
        self.review_later_button = QPushButton('Review Later')
        self.recommendation_rename.clicked.connect(self._prepare_recommended_rename)
        self.recommendation_alias.clicked.connect(self._prepare_recommended_alias)
        self.keep_separate_button.clicked.connect(self._keep_separate)
        self.review_later_button.clicked.connect(self._review_later)
        for button in (self.view_target_button, self.inspect_recommendation_button,
                       self.compare_games_button, self.recommendation_rename,
                       self.recommendation_alias, self.keep_separate_button,
                       self.review_later_button):
            button.setEnabled(False)
        navigation_row.addWidget(self.view_target_button)
        navigation_row.addWidget(self.inspect_recommendation_button)
        navigation_row.addWidget(self.compare_games_button)
        advanced_layout.addLayout(navigation_row)
        for button in (self.recommendation_rename, self.recommendation_alias,
                       self.keep_separate_button, self.review_later_button):
            row.addWidget(button)
        advanced_layout.addLayout(row)
        layout.addWidget(self.advanced_review_widget)
        self.advanced_review_widget.setVisible(False)
        self.advanced_review_toggle.toggled.connect(
            self.advanced_review_widget.setVisible
        )
        self.advanced_review_toggle.toggled.connect(
            self.recommendation_kind_row.setVisible
        )
        self.advanced_review_toggle.toggled.connect(
            self.recommendation_state_filter.setVisible
        )
        rescan = QPushButton('Refresh Recommendations')
        rescan.clicked.connect(self._rescan)
        layout.addWidget(rescan)
        self.tabs.addTab(page, 'Recommendations')
        self.tabs.currentChanged.connect(self._refresh_visible_recommendations)

    def refresh(self, selected_id=None):
        """Refresh the read-only tree; keep the current search term in place."""
        self.service.checked_database()
        self.tree.clear()
        versions_by_game = defaultdict(list)
        aliases_by_game = defaultdict(list)
        # Read version and alias evidence once for large libraries. The
        # connection is strictly read-only and never initializes any tables.
        with closing(sqlite3.connect(
            self.service.checked_database().as_uri() + '?mode=ro', uri=True
        )) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            for version_id, gid, platform, edition in db.execute(
                'SELECT id,game_id,platform,edition FROM game_versions '
                'ORDER BY platform COLLATE NOCASE,id'
            ):
                versions_by_game[gid].append((version_id, platform, edition))
            for gid, name, scope in read_aliases(db):
                aliases_by_game[gid].append((name, scope))
            from .library_filters import collection_memberships
            collections = collection_memberships(db)
        games = self.service.games()
        self._game_summaries={gid:(gid,title,count) for gid,title,count in games}
        self._filter_records = {gid: {
            "versions": [{"platform": platform} for _, platform, _ in versions_by_game[gid]],
            "collections": collections.get(gid, ()),
            "has_aliases": bool(aliases_by_game[gid]),
        } for gid, _, _ in games}
        self.filters.set_records(self._filter_records.values(), editor=True)
        for gid, title, count in games:
            item=self._make_game_row(gid,title,count,versions_by_game,aliases_by_game)
            self.tree.addTopLevelItem(item)
            if gid == selected_id:
                self.tree.setCurrentItem(item)
                item.setExpanded(True)
        if not self.tree.selectedItems() and self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
        self._filter_games()
        self._refresh_recommendations()

    def _make_game_row(self,gid,title,count,versions_by_game,aliases_by_game):
        item = QTreeWidgetItem([f'{title}  ({count} console versions)', 'Game'])
        item.setData(0, Qt.ItemDataRole.UserRole, gid)
        search_fields = [title]
        for version_id, platform, edition in versions_by_game[gid]:
            child = QTreeWidgetItem([
                platform + (f' — {edition}' if edition else ''), 'Console version'
            ])
            child.setData(0, Qt.ItemDataRole.UserRole, gid)
            child.setData(0, Qt.ItemDataRole.UserRole + 1, version_id)
            item.addChild(child)
            search_fields.extend((platform, edition))
        if aliases_by_game[gid]:
            search_fields.extend(name for name, _ in aliases_by_game[gid])
            search_fields.extend(scope for _, scope in aliases_by_game[gid])
            item.setToolTip(0, 'Accepted aliases: ' + ', '.join(
                name + (f' [{scope}]' if scope else ' [all consoles]')
                for name, scope in aliases_by_game[gid]
            ))
        item.setData(0, Qt.ItemDataRole.UserRole + 4, list(aliases_by_game[gid]))
        item.setData(0, Qt.ItemDataRole.UserRole + 3, [platform for _, platform, _ in versions_by_game[gid]])
        item.setData(0, Qt.ItemDataRole.UserRole + 2,
                     ' '.join(search_fields).casefold())
        return item

    def replace_game_record(self,gid,record,previous=None):
        """Refresh the affected editor identity without rescanning unrelated games."""
        from PySide6.QtCore import QSignalBlocker
        role=Qt.ItemDataRole.UserRole
        before_identity=(previous or {}).get("title"),tuple(v["id"] for v in (previous or {}).get("versions",()))
        after_identity=(record or {}).get("title"),tuple(v["id"] for v in (record or {}).get("versions",()))
        structural=(before_identity[0]!=after_identity[0] or set(before_identity[1])!=set(after_identity[1]))
        current=self.tree.currentItem()
        selection=(current.data(0,role),current.data(0,role+1)) if current is not None and current.isSelected() else None
        old=next((self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())
                  if self.tree.topLevelItem(i).data(0,role)==gid),None)
        expanded=old is not None and old.isExpanded()
        scroll=self.tree.verticalScrollBar().value()
        if record is None:
            self._game_summaries.pop(gid,None)
            self._filter_records.pop(gid,None)
        else:
            aliases=tuple(self.service.aliases(gid))
            versions=tuple(sorted(((v["id"],v["platform"],v.get("edition","")) for v in record["versions"]),
                                  key=lambda v:(v[1].casefold(),v[0])))
            self._game_summaries[gid]=(gid,record["title"],len(versions))
            self._filter_records[gid]={"versions":[{"platform":v[1]} for v in versions],
                                       "collections":record.get("collections",()),"has_aliases":bool(aliases)}
        if record is not None and old is not None:
            structural = structural or tuple(tuple(a) for a in (old.data(0,role+4) or ())) != aliases
        if structural or old is None:
            with QSignalBlocker(self.tree):
                if old is not None:
                    self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(old))
                if record is not None:
                    item=self._make_game_row(gid,record["title"],len(versions),{gid:versions},{gid:aliases})
                    key=(record["title"].casefold(),gid)
                    pos=next((i for i in range(self.tree.topLevelItemCount()) if
                              (self._game_summaries[self.tree.topLevelItem(i).data(0,role)][1].casefold(),
                               self.tree.topLevelItem(i).data(0,role))>key),self.tree.topLevelItemCount())
                    self.tree.insertTopLevelItem(pos,item)
                    item.setExpanded(expanded)
                    for row in [item]+[item.child(j) for j in range(item.childCount())]:
                        if (row.data(0,role),row.data(0,role+1))==selection:
                            self.tree.setCurrentItem(row)
        self.filters.set_records(self._filter_records.values(),editor=True)
        self._filter_games()
        self.tree.verticalScrollBar().setValue(scroll)
        # Recommendation evidence can change after structural or preference changes.
        # Do not perform the expensive scan while its tab is hidden.
        if structural or {v["id"] for v in (previous or {}).get("versions",()) if v.get("is_preferred")}!={v["id"] for v in (record or {}).get("versions",()) if v.get("is_preferred")}:
            self._recommendations_dirty=True
            if self.tabs.tabText(self.tabs.currentIndex())=="Recommendations":
                self._refresh_recommendations()

    def _refresh_visible_recommendations(self,index):
        if getattr(self,"_recommendations_dirty",False) and self.tabs.tabText(index)=="Recommendations":
            self._refresh_recommendations()

    def _filter_games(self, _text=None):
        """Filter visible tree entries only; never mutate the underlying DB."""
        query = ' '.join(self.title_search.text().casefold().split())
        total = self.tree.topLevelItemCount()
        shown = 0
        for index in range(total):
            item = self.tree.topLevelItem(index)
            terms = item.data(0, Qt.ItemDataRole.UserRole + 2) or ''
            from .console_aliases import matches_search
            matches = matches_search(query, (terms,), item.data(0, Qt.ItemDataRole.UserRole + 3) or [])
            from .library_filters import matches_record_filters
            record = self._filter_records.get(item.data(0, Qt.ItemDataRole.UserRole), {})
            matches = matches and matches_record_filters(record, self.filters.selected, editor=True)
            item.setHidden(not matches)
            if matches:
                shown += 1
                if query and any(query in item.child(i).text(0).casefold()
                                 for i in range(item.childCount())):
                    item.setExpanded(True)
        self.search_status.setText(f'Showing {shown} of {total} games')
        # A hidden selection must never remain an enabled edit target.
        if self.tree.selectedItems() and self._game_id() is None:
            self.tree.clearSelection()
        self._selection_changed()

    def _game_id(self):
        items = self.tree.selectedItems()
        if not items:
            return None
        item = items[0]
        if item.isHidden() or (item.parent() and item.parent().isHidden()):
            return None
        return item.data(0, Qt.ItemDataRole.UserRole)

    def _selection_changed(self):
        gid = self._game_id()
        if getattr(self.service, '_storage_context', None) is not None:
            try:
                self.service.checked_database()
            except (ValueError, OSError) as exc:
                self.inspect_game_button.setEnabled(False)
                self.rename_button.setEnabled(False)
                self.alias_button.setEnabled(False)
                self.status.setText(f"Generated title scope unavailable: {exc}")
                return
        enabled = bool(gid) and self.development_mode
        self.inspect_game_button.setEnabled(bool(gid))
        self.rename_button.setEnabled(enabled)
        self.alias_button.setEnabled(enabled)
        if not gid:
            self.selected.setText('Select a logical game on the left.')
            self.aliases_label.setText('Stored source aliases: none')
            return
        match = getattr(self,'_game_summaries',{}).get(gid)
        if match:
            self.selected.setText(f'{match[1]} — {match[2]} console versions')
            self.new_name.setText(match[1])
        aliases = self.service.aliases(gid)
        self.aliases_label.setText('Stored source aliases: ' + (', '.join(
            title + (f' [{scope}]' if scope else ' [any console]') for title, scope in aliases)
            if aliases else 'none'))

    def _inspect_selected_game(self):
        """Show read-only title/version/alias metadata for the visible game."""
        gid = self._game_id()
        if gid is None:
            return False
        return self._show_game_details(gid)

    def _show_game_details(self, gid):
        """Read a fresh snapshot for either inspection entry point."""
        try:
            content = read_game_evidence(
                self.service.checked_database(), gid
            ).as_text()
            self.service.checked_database()
        except Exception as exc:
            self.status.setText(
                'Game inspection unavailable; no library edit was requested.'
            )
            QMessageBox.warning(self, 'Game details unavailable', str(exc))
            return False
        if self._game_details_dialog is None:
            dialog = QDialog(self)
            dialog.setWindowTitle('Game Archive Manager — Game Details')
            dialog.resize(690, 475)
            layout = QVBoxLayout(dialog)
            notice = QLabel(
                'READ-ONLY DETAILS — title and alias records are not '
                'proof of ownership or archive verification.'
            )
            notice.setWordWrap(True)
            layout.addWidget(notice)
            display = QPlainTextEdit()
            display.setObjectName('gameDetailsText')
            display.setReadOnly(True)
            layout.addWidget(display)
            close = QPushButton('Close Details')
            close.clicked.connect(dialog.close)
            layout.addWidget(close)
            self._game_details_dialog = dialog
            self._game_details_text = display
        self._game_details_text.setPlainText(content)
        self._game_details_dialog.show()
        self._game_details_dialog.raise_()
        self._game_details_dialog.activateWindow()
        return True

    def _confirm(self, title, text):
        if not self.development_mode:
            self.status.setText('Read-only preview: development editing is disabled.')
            return False
        return QMessageBox.question(self, title,
            text + f'\nDatabase: {self.service.database_path}\nA validated pre-edit backup is required.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def _after_write(self, result, label, selected_id=None):
        message = (f'{label} saved. Backup: {result.backup_path}' if result.changed
                   else f'{label}: already recorded; no changes or backup needed.')
        try:
            self.refresh(selected_id=selected_id)
        except Exception as exc:
            self.status.setText(message + ' Display refresh failed; refresh again before another edit.')
            QMessageBox.warning(self, 'Saved; display refresh failed', str(exc))
            return
        self.status.setText(message)

    def _rename(self):
        gid = self._game_id()
        if not gid:
            return
        try:
            remember = self.remember_old_title.isChecked()
            preview = self.service.preview_rename(gid, self.new_name.text(), remember_old_title=remember)
            if not preview.change_needed:
                self.status.setText('The selected game already has that name. No changes or backup needed.')
                return
            alias_note = ('The previous name will be kept as a source alias.' if remember
                          else 'The previous name will not become an alias.')
            if not self._confirm('Confirm Game Rename',
                f'Rename {preview.old_title!r} to {preview.new_title!r}?\n'
                f'{preview.version_count} console versions remain linked.\n{alias_note}'):
                return
            result = self.service.rename_game(gid, preview.new_title, confirmed=True,
                remember_old_title=remember, expected_old_title=preview.old_title,
                expected_state=preview.state_token)
        except Exception as exc:
            QMessageBox.warning(self, 'Rename declined', str(exc))
            self.status.setText('Rename declined. No change was committed.')
            return
        self._after_write(result, 'Rename', gid)

    def _add_alias(self):
        gid = self._game_id()
        if not gid:
            return
        scope = self.alias_platform.currentText().strip()
        if scope.casefold() == 'all consoles':
            scope = ''
        try:
            preview = self.service.preview_alias(gid, self.alias_name.text(), platform=scope)
            if not self._confirm('Confirm Source Alias',
                f'Associate {preview.source_title!r} with the selected game?\nConsole scope: {scope or "Any"}'):
                return
            result = self.service.add_source_alias(gid, preview.source_title,
                platform=scope, confirmed=True, expected_state=preview.state_token)
        except Exception as exc:
            QMessageBox.warning(self, 'Alias declined', str(exc))
            self.status.setText('Alias declined. No change was committed.')
            return
        self.alias_name.clear()
        self._after_write(result, 'Alias', gid)

    def _refresh_recommendations(self):
        report = scan_library_titles(self.service.checked_database())
        self.recommendations.clear()
        for state, items in (('To Review', report.recommendations), ('Review Later', report.deferred)):
            for entry in items:
                names = ' / '.join(game.title for game in entry.games)
                item = QTreeWidgetItem([names, state])
                item.setData(0, Qt.ItemDataRole.UserRole, entry)
                item.setData(0, Qt.ItemDataRole.UserRole + 3, entry.kind)
                terms = [names, state, entry.kind, entry.reason,
                         entry.deferred_reason or '']
                for game in entry.games:
                    for version in game.versions:
                        terms.extend((version.platform, version.edition))
                item.setData(0, Qt.ItemDataRole.UserRole + 2,
                             ' '.join(str(term or '') for term in terms).casefold())
                self.recommendations.addTopLevelItem(item)
        obsolete_ids = {record.decision_id for record in report.obsolete_deferred}
        for record in self.service.deferred():
            if record.decision_id in obsolete_ids:
                evidence = json.loads(record.evidence_json)
                names = ' / '.join(game['title'] for game in evidence['games'])
                item = QTreeWidgetItem([names, 'Saved Review Later — evidence changed'])
                # Historical evidence is readable, never a new edit command.
                item.setData(0, Qt.ItemDataRole.UserRole + 1, record)
                item.setData(0, Qt.ItemDataRole.UserRole + 3, record.kind)
                terms = [names, item.text(1), record.kind, record.reason]
                for game in evidence['games']:
                    for version in game['versions']:
                        terms.extend((version['platform'], version['edition']))
                item.setData(0, Qt.ItemDataRole.UserRole + 2,
                             ' '.join(str(term or '') for term in terms).casefold())
                self.recommendations.addTopLevelItem(item)
        if report.complete:
            self.scan_status.setText('Advisory scan complete for selected candidates; it is not exhaustive title verification. Deferred items stay visible.')
        else:
            self.scan_status.setText('INCOMPLETE SCAN — some games need further review; do not treat this as a clean library.')
        self._rebuild_recommendation_type_options()
        self._filter_recommendations()
        self._recommendations_dirty=False

    def _rebuild_recommendation_type_options(self):
        """Use recorded scan kinds; preserve a choice only while it still exists."""
        selector = self.recommendation_kind_filter
        previous = selector.currentData() or ''
        kinds = set()
        for index in range(self.recommendations.topLevelItemCount()):
            item = self.recommendations.topLevelItem(index)
            recorded = item.data(0, Qt.ItemDataRole.UserRole + 3)
            if isinstance(recorded, str) and recorded:
                kinds.add(recorded)
        signals_were_blocked = selector.blockSignals(True)
        try:
            selector.clear()
            selector.addItem('All types', '')
            for kind in sorted(kinds, key=str.casefold):
                selector.addItem(kind.replace('_', ' ').title(), kind)
            index = selector.findData(previous)
            selector.setCurrentIndex(index if index >= 0 else 0)
        finally:
            selector.blockSignals(signals_were_blocked)

    def _filter_recommendations(self, _value=None):
        """Only change row visibility; a hidden row is never an edit target."""
        query = ' '.join(self.recommendation_search.text().casefold().split())
        state = self.recommendation_state_filter.currentData() or ''
        kind = self.recommendation_kind_filter.currentData() or ''
        total = self.recommendations.topLevelItemCount()
        visible = 0
        for index in range(total):
            item = self.recommendations.topLevelItem(index)
            terms = item.data(0, Qt.ItemDataRole.UserRole + 2) or ''
            matches = ((not query or query in terms)
                       and (not state or item.text(1) == state)
                       and (not kind or item.data(
                           0, Qt.ItemDataRole.UserRole + 3
                       ) == kind))
            item.setHidden(not matches)
            visible += int(matches)
        self.recommendation_count.setText(
            f'Showing {visible} of {total} recommendations'
        )
        if any(item.isHidden() for item in self.recommendations.selectedItems()):
            self.recommendations.clearSelection()
        self._recommendation_selected()

    def _rescan(self):
        try:
            self._refresh_recommendations()
        except Exception as exc:
            QMessageBox.warning(self, 'Recommendations unavailable', str(exc))
            self.scan_status.setText('Recommendations could not be refreshed. No edit was requested.')

    def _recommendation(self):
        items = self.recommendations.selectedItems()
        if not items or items[0].isHidden():
            return None
        return items[0].data(0, Qt.ItemDataRole.UserRole)

    def _current_recommendation(self):
        """Do not authorize old displayed evidence with a newly issued preview."""
        selected = self._recommendation()
        if selected is None:
            return None
        try:
            current = scan_library_titles(self.service.checked_database())
            self.service.checked_database()
            for entry in (*current.recommendations, *current.deferred):
                if (entry.kind == selected.kind and entry.game_ids == selected.game_ids
                        and entry.evidence_signature == selected.evidence_signature):
                    return entry
            raise ValueError('Recommendation evidence changed. Refresh Recommendations and review it again.')
        except Exception as exc:
            QMessageBox.warning(self, 'Recommendation needs review', str(exc))
            self.status.setText('Recommendation declined: refresh and review the current evidence. No change was committed.')
            return None

    def _recommendation_selected(self):
        entry = self._recommendation()
        enabled = entry is not None and self.development_mode
        self.recommendation_target.clear()
        if entry:
            for game in entry.games:
                self.recommendation_target.addItem(f'{game.title} [{game.game_id}]', game.game_id)
            evidence = '; '.join(f'{game.title}: ' + ', '.join(
                f'{version.platform} {version.edition} [{version.version_id}]'.strip()
                for version in game.versions) for game in entry.games)
            deferred = (f'\nDeferred: {entry.deferred_reason}' if entry.deferred_at else '')
            self.recommendation_details.setText(entry.reason + '\n' + evidence + deferred)
        else:
            selected = self.recommendations.selectedItems()
            history = (selected[0].data(0, Qt.ItemDataRole.UserRole + 1)
                       if selected and not selected[0].isHidden() else None)
            if history is not None:
                self._show_deferred_history(history)
            else:
                self.recommendation_details.setText('Select a recommendation to review its evidence.')
        self.view_target_button.setEnabled(entry is not None)
        self.inspect_recommendation_button.setEnabled(entry is not None)
        self.compare_games_button.setEnabled(
            entry is not None and len(entry.game_ids) == 2
            and len(set(entry.game_ids)) == 2
        )
        self.recommendation_rename.setEnabled(enabled)
        self.recommendation_alias.setEnabled(enabled)
        self.keep_separate_button.setEnabled(enabled and len(entry.game_ids) == 2 if entry else False)
        self.review_later_button.setEnabled(enabled)
        self._populate_quick_correction(entry)

    def _populate_quick_correction(self, entry):
        """Offer only title spellings relevant to a current typo candidate."""
        dropdown = self.quick_correct_title
        was_blocked = dropdown.blockSignals(True)
        try:
            dropdown.clear()
            dropdown.addItem('Choose the correct title...', '')
            if entry is not None:
                if entry.kind == 'similar_title_review' and len(entry.games) == 2:
                    for game in entry.games:
                        if dropdown.findData(game.title) < 0:
                            dropdown.addItem(game.title, game.title)
                elif (len(entry.games) == 1 and
                      entry.kind in ('title_format', 'console_qualifier')
                      and entry.proposed_title):
                    dropdown.addItem(entry.proposed_title, entry.proposed_title)
            dropdown.setCurrentIndex(0)
        finally:
            dropdown.blockSignals(was_blocked)
        self._quick_correction_changed()

    @staticmethod
    def _quick_correction_target(entry, preferred):
        """Choose the other *existing* logical game, never a merged identity."""
        if entry is None or not isinstance(preferred, str) or not preferred:
            return None
        if entry.kind == 'similar_title_review' and len(entry.games) == 2:
            correct = [game for game in entry.games if game.title == preferred]
            if len(correct) != 1:
                return None
            return next(
                (game for game in entry.games if game.game_id != correct[0].game_id),
                None,
            )
        if (len(entry.games) == 1 and
                entry.kind in ('title_format', 'console_qualifier') and
                preferred == entry.proposed_title):
            return entry.games[0]
        return None

    def _quick_correction_changed(self, _value=None):
        """Preview without writing; explain duplicate-ID title conflicts."""
        self.apply_correction_button.setEnabled(False)
        self.review_conflicting_games_button.hide()
        entry = self._recommendation()
        preferred = self.quick_correct_title.currentData()
        target = self._quick_correction_target(entry, preferred)
        if target is None:
            self.quick_correction_notice.setText(
                'Choose a preferred spelling for a possible typo. '
                'Other reconciliation issues remain in advanced review.'
            )
            return
        try:
            plan = self.service.preview_rename(
                target.game_id, preferred, remember_old_title=True
            )
        except Exception as exc:
            reason = str(exc)
            if 'already belongs to a different game' in reason:
                self.quick_correction_notice.setText(
                    'That preferred title already belongs to another '
                    'logical game. Renaming would create an ambiguous '
                    'duplicate. The two game records need separate identity '
                    'review; no change or merge was made.'
                )
                if (entry is not None and len(set(entry.game_ids)) == 2):
                    self.review_conflicting_games_button.show()
            else:
                self.quick_correction_notice.setText(
                    'Correction unavailable: ' + reason + '. '
                    'No game was changed.'
                )
            return
        if not plan.change_needed:
            self.quick_correction_notice.setText(
                'The selected logical game already uses that title.'
            )
            return
        if not self.development_mode:
            self.quick_correction_notice.setText(
                f'Proposed correction: {plan.old_title} → {plan.new_title}. '
                'This is read-only. Try an editable temporary copy to apply.'
            )
            return
        self.quick_correction_notice.setText(
            f'Correct {plan.old_title} → {plan.new_title}? '
            'The original spelling will be retained as a source alias. '
            'An explicit confirmation and validated backup are required.'
        )
        self.apply_correction_button.setEnabled(True)

    def _apply_title_correction(self):
        """Single confirmed correction through the existing guarded writer."""
        # A disabled action can still be called programmatically (including
        # during headless tests). Refuse it before a preview or any modal Qt
        # warning: collisions are explained inline, not opened as dialogs.
        if (not self.development_mode or self._recommendation() is None
                or not self.apply_correction_button.isEnabled()):
            return False
        current = self._current_recommendation()
        if current is None:
            return False
        preferred = self.quick_correct_title.currentData()
        target = self._quick_correction_target(current, preferred)
        if target is None:
            return False
        try:
            plan = self.service.preview_rename(
                target.game_id, preferred, remember_old_title=True
            )
            if not plan.change_needed:
                self._quick_correction_changed()
                return False
            if not self._confirm(
                'Confirm Title Correction',
                f'Correct {plan.old_title!r} to {plan.new_title!r}?\n'
                f'Stable game ID: {plan.game_id}\n'
                f'{plan.version_count} console versions keep their existing IDs.\n'
                'The previous spelling is kept as an accepted source alias.'
            ):
                return False
            result = self.service.rename_game(
                target.game_id, plan.new_title, confirmed=True,
                remember_old_title=True, expected_old_title=plan.old_title,
                expected_state=plan.state_token
            )
        except Exception as exc:
            QMessageBox.warning(
                self, 'Correction not applied',
                f'The correction was blocked; no change was made.\n{exc}'
            )
            self.status.setText('Title correction declined or blocked.')
            return False
        self._after_write(result, 'Title correction', target.game_id)
        return result.changed

    def _show_deferred_history(self, record):
        evidence = json.loads(record.evidence_json)
        games = '\n'.join(
            f"{game['title']} [{game['id']}]: " + ', '.join(
                f"{version['platform']} {version['edition']} [{version['id']}]".strip()
                for version in game['versions']) for game in evidence['games'])
        aliases = '; '.join(
            f"{alias['title']} [{alias['platform'] or 'any console'}] -> {alias['game_id']}"
            for alias in evidence.get('aliases', ())) or 'none'
        self.recommendation_details.setText(
            'SAVED REVIEW LATER — historical evidence; edit actions are disabled.\n'
            f'Kind: {record.kind}\nSaved: {record.created_at}\nReason: {record.reason}\n'
            f'{games}\nAccepted aliases at that time: {aliases}\n'
            f'Evidence signature: {record.evidence_signature}\n'
            'Review a current recommendation separately before making another decision.')

    def _inspect_recommendation_target(self):
        """Inspect the selected current recommendation game without editing."""
        if self._recommendation() is None:
            return False
        entry = self._current_recommendation()
        if entry is None:
            return False
        gid = self.recommendation_target.currentData()
        if gid not in entry.game_ids:
            self.status.setText(
                'That target is no longer part of the current recommendation. '
                'Refresh Recommendations before inspecting it.'
            )
            return False
        return self._show_game_details(gid)

    def _compare_recommendation_games(self):
        """Compare both current identities; never auto-merge matching names."""
        selected = self._recommendation()
        if selected is None or len(selected.game_ids) != 2:
            return False
        current = self._current_recommendation()
        if current is None or len(current.game_ids) != 2:
            return False
        if len(set(current.game_ids)) != 2:
            return False
        try:
            games = read_game_evidence_pair(
                self.service.checked_database(), tuple(current.game_ids)
            )
            self.service.checked_database()
        except Exception as exc:
            self.status.setText(
                'Comparison unavailable. Refresh Recommendations; '
                'no database change was requested.'
            )
            QMessageBox.warning(self, 'Game comparison unavailable', str(exc))
            return False
        if self._compare_games_dialog is None:
            dialog = QDialog(self)
            dialog.setObjectName('recommendationComparisonDialog')
            dialog.setWindowTitle('Game Archive Manager — Compare Logical Games')
            dialog.resize(1020, 740)
            layout = QVBoxLayout(dialog)
            warning = QLabel(
                'READ-ONLY COMPARISON — similar names do not prove these '
                'are the same game. No merge, version transfer, alias or '
                'other edit can be performed in this window.'
            )
            warning.setWordWrap(True)
            layout.addWidget(warning)
            summary = QPlainTextEdit()
            summary.setObjectName('comparisonDifferenceSummary')
            summary.setReadOnly(True)
            summary.setMinimumHeight(220)
            summary.setToolTip(
                'Read-only comparison of existing title, console and alias '
                'records. Similar labels never authorize a merge.'
            )
            layout.addWidget(summary, 2)
            self._compare_difference_summary = summary
            columns = QHBoxLayout()
            displays = []
            for n in ('Game A', 'Game B'):
                column = QVBoxLayout()
                column.addWidget(QLabel(n))
                details = QPlainTextEdit()
                details.setReadOnly(True)
                details.setObjectName(
                    'comparisonGameA' if n == 'Game A' else 'comparisonGameB'
                )
                column.addWidget(details)
                columns.addLayout(column, 1)
                displays.append(details)
            layout.addLayout(columns, 3)
            copy_report = QPushButton('Copy Comparison Report')
            copy_report.setObjectName('copyComparisonReport')
            copy_report.setToolTip(
                'Copy the currently displayed read-only snapshot, including '
                'both game IDs, version IDs and the comparison summary.'
            )
            copy_report.clicked.connect(self._copy_comparison_report)
            layout.addWidget(copy_report)
            copy_status = QLabel('')
            copy_status.setObjectName('comparisonCopyStatus')
            copy_status.setWordWrap(True)
            layout.addWidget(copy_status)
            self._compare_copy_status = copy_status
            close = QPushButton('Close Comparison')
            close.clicked.connect(dialog.close)
            layout.addWidget(close)
            self._compare_games_dialog = dialog
            self._compare_games_texts = tuple(displays)
        for display, game in zip(self._compare_games_texts, games):
            display.setPlainText(game.as_text())
        self._compare_difference_summary.setPlainText(
            describe_game_differences(*games)
        )
        self._compare_copy_status.setText('')
        self._compare_games_dialog.show()
        self._compare_games_dialog.raise_()
        self._compare_games_dialog.activateWindow()
        return True

    @staticmethod
    def _write_verified_clipboard(report: str, clipboard=None) -> bool:
        """Verify Windows/Qt accepted the whole text before claiming success.

        The optional clipboard allows deterministic locked-backend tests.
        """
        try:
            if clipboard is None:
                clipboard = QApplication.clipboard()
            clipboard.setText(report)
            return clipboard.text() == report
        except Exception:
            # An OS clipboard lock must not be mistaken for successful copy.
            return False

    def _copy_comparison_report(self):
        """Copy displayed evidence only; never query or write a library."""
        if (self._compare_games_dialog is None
                or self._compare_difference_summary is None
                or self._compare_games_texts is None
                or not self._compare_games_dialog.isVisible()):
            return False
        sections = (
            'GAME ARCHIVE MANAGER — READ-ONLY COMPARISON SNAPSHOT',
            'This copied metadata does not prove game identity or file integrity.',
            self._compare_difference_summary.toPlainText(),
            'GAME A',
            self._compare_games_texts[0].toPlainText(),
            'GAME B',
            self._compare_games_texts[1].toPlainText(),
        )
        report = '\n\n'.join(sections)
        verified = self._write_verified_clipboard(report)
        if verified:
            self._compare_copy_status.setText(
                'Comparison report copied to clipboard.'
            )
        else:
            self._compare_copy_status.setText(
                'Clipboard copy could not be verified. '
                'Another application may be using the clipboard; try again.'
            )
        return verified

    def _view_recommendation_target(self):
        """Navigate to a current game's existing tree row without editing.

        Read-only Title Review can use this action. Hidden or stale
        recommendation evidence is never treated as an eligible target.
        """
        if self._recommendation() is None:
            return False
        entry = self._current_recommendation()
        if entry is None:
            return False
        gid = self.recommendation_target.currentData()
        if gid not in entry.game_ids:
            self.status.setText(
                'The selected game is no longer in this recommendation. '
                'Refresh Recommendations and choose a current target.'
            )
            return False
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            if item.data(0, Qt.ItemDataRole.UserRole) != gid:
                continue
            if item.isHidden():
                self.title_search.clear()
            self.tree.setCurrentItem(item)
            self.tabs.setCurrentIndex(0)
            self.status.setText(
                'Viewing the selected logical game. No edit or decision was made.'
            )
            return True
        self.status.setText(
            'That logical game is no longer in the current title list. '
            'Refresh the editor before viewing it.'
        )
        return False

    def _prepare_recommended_edit(self, alias):
        entry = self._current_recommendation()
        if entry is None or not self.development_mode:
            return
        gid = self.recommendation_target.currentData()
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            if item.data(0, Qt.ItemDataRole.UserRole) == gid:
                # Preparing an edit must reveal its target even if an earlier
                # title search had filtered the logical game out of view.
                if item.isHidden():
                    self.title_search.clear()
                self.tree.setCurrentItem(item)
                break
        target = next(game for game in entry.games if game.game_id == gid)
        proposed = entry.proposed_title or target.title
        if alias:
            self.alias_name.setText(proposed)
            self.alias_platform.setCurrentText('All consoles')
            self.alias_name.setFocus()
        else:
            self.new_name.setText(proposed)
            self.new_name.setFocus()
        self.tabs.setCurrentIndex(0)
        self.status.setText('Review the title and console scope, then choose Confirm Rename or Confirm Alias. No change has been made.')

    def _prepare_recommended_rename(self):
        self._prepare_recommended_edit(False)

    def _prepare_recommended_alias(self):
        self._prepare_recommended_edit(True)

    def _keep_separate(self):
        entry = self._recommendation()
        if entry is None or len(entry.game_ids) != 2:
            return
        reason = self.decision_reason.text().strip()
        try:
            preview = self.service.preview_keep_separate(*entry.game_ids, reason=reason)
            # Freeze the database before validating displayed recommendation
            # evidence. Any intervening write then invalidates this original token.
            if self._current_recommendation() is None:
                return
            if not self._confirm('Confirm Keep Separate',
                'Keep these two logical games separate? Their IDs, versions and memberships stay unchanged.'):
                return
            result = self.service.keep_separate(*entry.game_ids, reason=reason, confirmed=True,
                                                expected_state=preview.state_token)
        except Exception as exc:
            QMessageBox.warning(self, 'Decision declined', str(exc))
            self.status.setText('Keep Separate declined. No change was committed.')
            return
        self._after_write(result, 'Keep Separate', self._game_id())

    def _review_later(self):
        entry = self._recommendation()
        if entry is None:
            return
        reason = self.decision_reason.text().strip()
        try:
            preview = self.service.preview_review_later(entry.game_ids, entry.kind,
                                                       entry.evidence_signature, reason=reason)
            if self._current_recommendation() is None:
                return
            if not self._confirm('Confirm Review Later',
                'Keep this recommendation visible for later review? Changed evidence can bring it back to active review.'):
                return
            result = self.service.review_later(entry.game_ids, entry.kind, entry.evidence_signature,
                reason=reason, confirmed=True, expected_state=preview.state_token)
        except Exception as exc:
            QMessageBox.warning(self, 'Decision declined', str(exc))
            self.status.setText('Review Later declined. No change was committed.')
            return
        self._after_write(result, 'Review Later', self._game_id())
