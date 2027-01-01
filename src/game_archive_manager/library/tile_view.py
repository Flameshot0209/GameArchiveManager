"""Read-only front-cover tile presentation using the existing library snapshot.

One model item per logical game, painted on demand; no widget per game and no
file, database, network or preference mutation. Version badge previews are
session-only. The list and tiles share the same ephemeral FrontCoverArt instance.
"""
from __future__ import annotations

from collections import Counter
from html import escape

from PySide6.QtCore import Qt, QSize, QRect, QEvent
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QListWidget, QListWidgetItem,
    QStyledItemDelegate, QStyle, QStyleOptionViewItem, QToolTip,
)

from .front_cover_art import FrontCoverArt
from .console_aliases import matches_search
from .tile_badges import badge_layout, cover_rect

_GAME = Qt.ItemDataRole.UserRole
_PREFERRED = _GAME + 1
_SEARCH = _GAME + 2
_LINES = _GAME + 3
_COVER = _GAME + 4
_VERSIONS = _GAME + 5
_DISPLAYED = _GAME + 6
_PREVIEW_LINES = _GAME + 7
_PAGE = _GAME + 8
_BASE_TOOLTIP = _GAME + 9
_PACKAGE_PROGRESS = _GAME + 10
_PLATFORMS = _GAME + 11

_TILE_WIDTH = 220
_TILE_HEIGHT = 426


def _version_label(version):
    platform = str(version.get("platform") or "Unknown platform")
    edition = str(version.get("edition") or "").strip()
    return f"{platform} — {edition}" if edition else platform


def _copies(version):
    return max(0, int(version.get("physical_copies") or 0))


def _owners(version):
    return [(str(row["owner"]), row["quantity"])
            for row in version.get("physical_owners") or []
            if row.get("owner") and isinstance(row.get("quantity"), int)
            and not isinstance(row["quantity"], bool) and row["quantity"] > 0]


def _origin(version):
    if version.get("verified") is not True:
        return "Not archived"
    return {"import": "Imported verification (spreadsheet record)",
            "application": "Application verification (recorded check)"}.get(
                version.get("origin"), "Recorded verification (origin unknown)")


def _tile_data(game):
    versions = list(game.get("versions") or [])
    title = str(game.get("title") or "")
    preferred = [v for v in versions if v.get("is_preferred") is True]
    chosen = preferred[0] if len(preferred) == 1 else None
    vid = chosen.get("id") if chosen else None
    if (not isinstance(vid, str) or not vid.strip()
            or sum(v.get("id") == vid for v in versions) != 1):
        chosen, vid = None, None
    count = sum(v.get("verified") is True for v in versions)
    origins = Counter(v.get("origin") for v in versions if v.get("verified") is True)
    imported = origins["import"]
    application = origins["application"]
    unknown = count - imported - application
    owners = Counter()
    for v in versions:
        for name, quantity in _owners(v):
            owners[name] += quantity
    copies = sum(_copies(v) for v in versions)
    owner_text = ", ".join(f"{name}: {qty}" for name, qty in sorted(owners.items(), key=lambda x: x[0].casefold()))
    lines = (
        f"Preferred: {_version_label(chosen)}" if chosen else "Preferred: not established",
        f"{count}/{len(versions)} recorded verified" if versions else "Not archived",
        f"Imported: {imported}  App: {application}  Other: {unknown}",
        f"Physical copies: {copies}",
        f"Owners: {owner_text}" if owners else "Owners: not recorded",
    )
    fragments = [title, str(game.get("preferred_platform") or "")]
    details = [title, *lines, "",
               "Verification status is historical, not a current file or hash check."]
    for version in versions:
        label = _version_label(version)
        fragments.extend([label, "Preferred" if version.get("is_preferred") else ""])
        details.extend(["", label, f"Version ID: {version.get('id', '')}",
                        _origin(version), f"Physical copies: {_copies(version)}"])
        details.extend(f"{name}: {quantity}" for name, quantity in _owners(version))
    # Qt tooltips may interpret HTML; escape user-controlled titles and owners.
    tooltip = "<p>" + "<br>".join(escape(line) for line in details) + "</p>"
    return vid, lines, tuple(fragments), tooltip


def _badge_versions(game, preferred):
    versions = list(game.get("versions") or [])
    counts = Counter(v.get("id") for v in versions if isinstance(v.get("id"), str))
    platform_counts = Counter(str(v.get("platform") or "Unknown platform") for v in versions)
    sequence = Counter()
    result = []
    for version in versions:
        vid = version.get("id")
        if not isinstance(vid, str) or not vid.strip() or counts[vid] != 1:
            continue
        platform = str(version.get("platform") or "Unknown platform")
        sequence[platform] += 1
        label = _version_label(version)
        short = (f"{sequence[platform]} {label}" if platform_counts[platform] > 1 else label)
        status = {"import": "Imported verified", "application": "Application verified"}.get(
            version.get("origin"), "Recorded verified") if version.get("verified") is True else "Not archived"
        result.append((vid, short, label, status, _copies(version), _origin(version)))
    # Keep preferred at the top of the first column, even during another preview.
    return tuple(sorted(result, key=lambda row: row[0] != preferred))


def _versions(index_or_item):
    return {row[0]: row for row in (index_or_item.data(_VERSIONS) or ())}


def _badge_caption(region, index, layout):
    versions = _versions(index)
    preferred, active = index.data(_PREFERRED), index.data(_DISPLAYED)
    if region.kind == "page":
        return f"Next {layout.page + 1}/{layout.pages}"
    if region.kind == "stack":
        label = versions[active][1] if active in versions else "Versions"
        return ("★ " if active is not None and active == preferred else "") + f"{len(versions)} ▾ {label}"
    return ("★ " if region.version_id == preferred else "") + versions[region.version_id][1]


class LibraryTileDelegate(QStyledItemDelegate):
    """Paint only visible tiles, with a bounded aspect-preserving cover."""

    def sizeHint(self, option, index):
        width = self.parent().gridSize().width()
        return QSize(max(1, width - 8), _TILE_HEIGHT - 8)

    def paint(self, painter, option, index):
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = option.rect.adjusted(4, 4, -4, -4)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.setPen(QColor("#6EA9F3" if selected else "#34465D"))
        painter.setBrush(QColor("#243F61" if selected else "#1B2636"))
        painter.drawRoundedRect(rect, 9, 9)

        cover = cover_rect(option.rect)
        painter.fillRect(cover, QColor("#101824"))
        image = index.data(_COVER)
        if image is not None and not image.isNull():
            size = image.size().scaled(cover.size(), Qt.AspectRatioMode.KeepAspectRatio)
            target = QRect(0, 0, size.width(), size.height())
            target.moveCenter(cover.center())
            painter.drawPixmap(target, image, image.rect())

        view = self.parent()
        layout = view.badge_regions(index, option.rect)
        active = index.data(_DISPLAYED)
        for badge in layout.regions:
            box = badge.rect
            if badge.kind == "stack" and not view.is_expanded(index.row()):
                # Draw offset card edges behind the visible top-card control.
                painter.setPen(QColor("#6B829D"))
                painter.setBrush(QColor("#263B55"))
                for dy in (6, 3):
                    painter.drawRoundedRect(box.translated(0, dy), 5, 5)
            selected_version = ((badge.kind == "version" and badge.version_id == active)
                                or (badge.kind == "stack" and active is not None))
            painter.setBrush(QColor("#145BA0" if selected_version else "#263B55"))
            painter.setPen(QColor("#B6E2FF" if selected_version else "#7C9ABB"))
            painter.drawRoundedRect(box, 5, 5)
            font = QFont(option.font)
            font.setPixelSize(11)
            font.setBold(selected_version)
            painter.setFont(font)
            painter.setPen(QColor("#FFFFFF"))
            text_rect = box.adjusted(4, 0, -4, 0)
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter,
                painter.fontMetrics().elidedText(_badge_caption(badge, index, layout),
                                                Qt.TextElideMode.ElideRight, text_rect.width()))

        left, width = rect.left() + 10, max(1, rect.width() - 20)
        title_rect = QRect(left, cover.bottom() + 9, width, 24)
        font = QFont(option.font)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#F6F9FF"))
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
                                                         Qt.TextElideMode.ElideRight, width))
        font.setBold(False)
        painter.setFont(font)
        lines = tuple(index.data(_LINES) or ()) + tuple(index.data(_PREVIEW_LINES) or ())
        for i, line in enumerate(lines):
            row = QRect(left, title_rect.bottom() + 3 + i * 19, width, 19)
            painter.setPen(QColor("#D5E2F4" if i in (1, 3) else "#AFC1D9"))
            painter.drawText(row, Qt.AlignmentFlag.AlignVCenter,
                             painter.fontMetrics().elidedText(line, Qt.TextElideMode.ElideRight, width))
        if option.state & QStyle.StateFlag.State_HasFocus:
            focus = QStyleOptionViewItem(option)
            focus.rect = rect.adjusted(2, 2, -2, -2)
            painter.setPen(QColor("#8FC3FF"))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(focus.rect, 7, 7)
        painter.restore()


class MasterLibraryTiles(QListWidget):
    """Alternative view of the same games, with read-only selection."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hover_row = None
        self._pinned_row = None
        self._pressed_badge = None
        self.setObjectName("libraryTiles")
        self.setAccessibleName("Master Library front-cover tiles")
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setWrapping(True)
        self.setUniformItemSizes(True)
        self.setGridSize(QSize(_TILE_WIDTH, _TILE_HEIGHT))
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setDragEnabled(False)
        self.setAcceptDrops(False)
        self.setItemDelegate(LibraryTileDelegate(self))
        self.setStyleSheet("QListWidget#libraryTiles { background: #101824; color: #EFF4FD; border: 1px solid #34465D; }")
        self._art = FrontCoverArt()
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setAccessibleDescription("Use Ctrl+Left or Ctrl+Right to preview versions of the selected tile. Space expands or collapses a badge stack; Ctrl+PageDown advances its badge page.")

    def set_library(self, games, artwork):
        self._art = artwork
        self._hover_row = self._pinned_row = self._pressed_badge = None
        self.clear()
        for game in games:
            self.addItem(self._make_tile(game))

    def _make_tile(self, game):
        preferred, lines, fragments, tooltip = _tile_data(game)
        item = QListWidgetItem(str(game.get("title") or ""))
        item.setData(_GAME, game.get("id"))
        item.setData(_PREFERRED, preferred)
        item.setData(_SEARCH, fragments)
        item.setData(_PLATFORMS, [game.get("preferred_platform"), *(v.get("platform") for v in game.get("versions", []))])
        item.setData(_LINES, lines)
        item.setData(_VERSIONS, _badge_versions(game, preferred))
        item.setData(_PAGE, 0)
        item.setData(_BASE_TOOLTIP, tooltip)
        self._apply_preview(item, preferred)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)

        return item

    def replace_game(self,gid,record,artwork):
        self._art=artwork
        scroll=self.verticalScrollBar().value()
        previous=next((self.item(i) for i in range(self.count()) if self.item(i).data(_GAME)==gid),None)
        selected=previous is not None and previous.isSelected()
        preview=previous.data(_DISPLAYED) if previous is not None else None
        old_preferred=previous.data(_PREFERRED) if previous is not None else None
        if previous is not None:
            self.takeItem(self.row(previous))
        self._hover_row=self._pinned_row=self._pressed_badge=None
        item = None
        if record is not None:
            item=self._make_tile(record)
            key=(item.text().casefold(),gid)
            pos=next((i for i in range(self.count()) if
                       (self.item(i).text().casefold(),self.item(i).data(_GAME))>key),self.count())
            self.insertItem(pos,item)
            if preview!=old_preferred and preview in _versions(item):
                self._apply_preview(item,preview)
            if selected:
                self.setCurrentItem(item)
        self.verticalScrollBar().setValue(scroll)
        return item

    def update_version_covers(self, version_ids, artwork):
        self._art = artwork
        for i in range(self.count()):
            item = self.item(i)
            displayed = item.data(_DISPLAYED)
            if displayed in version_ids:
                item.setData(_COVER, artwork.pixmap(displayed))

    def set_front_covers(self, artwork):
        self._art = artwork
        for i in range(self.count()):
            item = self.item(i)
            item.setData(_COVER, artwork.pixmap(item.data(_DISPLAYED)))

    def set_package_progress(self,statuses):
        for i in range(self.count()):
            item=self.item(i)
            relevant={vid:statuses[vid] for vid in _versions(item) if vid in statuses}
            if relevant!=item.data(_PACKAGE_PROGRESS) and (relevant or item.data(_PACKAGE_PROGRESS)):
                item.setData(_PACKAGE_PROGRESS,relevant)
                self._apply_preview(item,item.data(_DISPLAYED))

    def _apply_preview(self, item, vid):
        row = _versions(item).get(vid)
        preview = (f"Viewing: {row[2]}", f"{row[3]} · Copies: {row[4]}") if row else (
            "Viewing: no version selected", "Choose a version badge" if _versions(item) else "No versions recorded")
        status=(item.data(_PACKAGE_PROGRESS) or {}).get(vid)
        if status and row:
            preview=(preview[0],status)
        item.setData(_DISPLAYED, vid)
        item.setData(_COVER, self._art.pixmap(vid))
        item.setData(_PREVIEW_LINES, preview)
        item.setData(Qt.ItemDataRole.AccessibleTextRole,
                     item.text() + " — " + "; ".join(tuple(item.data(_LINES)) + preview))
        text = item.data(_BASE_TOOLTIP)
        item.setToolTip(text + "<p>" + "<br>".join(escape(line) for line in preview)
                        + "<br>Preview only — saved preference unchanged.</p>")

    def preview_version(self, item, vid):
        """Select an exact member of this tile, without changing saved preference."""
        if item is None or item.listWidget() is not self or item.isHidden() or vid not in _versions(item):
            return False
        self._apply_preview(item, vid)
        return True

    def is_expanded(self, row):
        return row == self._hover_row or row == self._pinned_row

    def badge_regions(self, index, rect=None):
        if rect is None:
            rect = self.visualRect(index)
        return badge_layout(cover_rect(rect), _versions(index),
                            expanded=self.is_expanded(index.row()), page=index.data(_PAGE) or 0)

    def _hit(self, pos):
        index = self.indexAt(pos)
        if not index.isValid():
            return None
        layout = self.badge_regions(index)
        for badge in layout.regions:
            if badge.rect.contains(pos):
                return index.row(), badge.kind, badge.version_id
        return None

    def _clear_hover(self):
        if getattr(self, "_hover_row", None) is not None:
            self._hover_row = None
            self.viewport().update()

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        pos = event.position().toPoint()
        index = self.indexAt(pos)
        row = None
        if index.isValid() and len(_versions(index)) > 2:
            if index.row() == self._hover_row and cover_rect(self.visualRect(index)).contains(pos):
                row = index.row()
            elif any(b.kind == "stack" and b.rect.contains(pos)
                     for b in self.badge_regions(index).regions):
                row = index.row()
        if row != self._hover_row:
            self._hover_row = row
            self.viewport().update()

    def mousePressEvent(self, event):
        self._pressed_badge = self._hit(event.position().toPoint()) if event.button() == Qt.MouseButton.LeftButton else None
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        hit = self._hit(event.position().toPoint())
        pressed, self._pressed_badge = self._pressed_badge, None
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton and hit is not None and hit == pressed:
            row, kind, vid = hit
            item = self.item(row)
            if item is not None and not item.isHidden():
                self.setCurrentItem(item)
                if kind == "version":
                    self.preview_version(item, vid)
                elif kind == "stack":
                    self._toggle_stack(row)
                elif kind == "page":
                    self._advance_page(item)

    def _toggle_stack(self, row):
        if self._pinned_row == row:
            self._pinned_row = None
            self._hover_row = None
        else:
            self._pinned_row = row
        self.viewport().update()

    def _advance_page(self, item):
        index = self.indexFromItem(item)
        layout = self.badge_regions(index)
        if layout.pages > 1:
            item.setData(_PAGE, (layout.page + 1) % layout.pages)

    def keyPressEvent(self, event):
        item = self.currentItem()
        if item is not None and not item.isHidden():
            versions = tuple(_versions(item))
            if versions and event.modifiers() == Qt.KeyboardModifier.ControlModifier:
                if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
                    active = item.data(_DISPLAYED)
                    step = 1 if event.key() == Qt.Key.Key_Right else -1
                    offset = versions.index(active) + step if active in versions else (0 if step == 1 else -1)
                    self.preview_version(item, versions[offset % len(versions)])
                    event.accept()
                    return
                if event.key() == Qt.Key.Key_PageDown and len(versions) > 2:
                    self._pinned_row = self.row(item)
                    self._advance_page(item)
                    self.viewport().update()
                    event.accept()
                    return
            if event.key() == Qt.Key.Key_Space and event.modifiers() == Qt.KeyboardModifier.NoModifier and len(versions) > 2:
                self._toggle_stack(self.row(item))
                event.accept()
                return
        super().keyPressEvent(event)

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.Leave:
            self._clear_hover()
        elif event.type() == QEvent.Type.ToolTip:
            hit = self._hit(event.pos())
            if hit is not None:
                row, kind, vid = hit
                item = self.item(row)
                if kind == "version":
                    version = _versions(item)[vid]
                    label = f"{version[2]} — ID: {vid}"
                    if vid == item.data(_PREFERRED):
                        label += " (saved preferred)"
                    if vid == item.data(_DISPLAYED):
                        label += " (currently displayed)"
                    label += f"\n{version[5]} · Physical copies: {version[4]}"
                elif kind == "stack":
                    label = "Expand or collapse version badges. Preview selection never changes the saved preference."
                else:
                    label = "Show the next group of version badges."
                QToolTip.showText(event.globalPos(), "<p>" + escape(label).replace("\n", "<br>") + "</p>", self.viewport())
                return True
        return super().viewportEvent(event)

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self._clear_hover()

    def filter_item(self, item, query, allowed):
        if item is not None:
            item.setHidden(not allowed or not matches_search(query, item.data(_SEARCH), item.data(_PLATFORMS)))

    def set_filter(self, query, *, allowed_ids=None):
        self._hover_row = self._pinned_row = self._pressed_badge = None
        query = query.strip().casefold()
        for i in range(self.count()):
            item = self.item(i)
            self.filter_item(item, query, allowed_ids is None or item.data(_GAME) in allowed_ids)
        self.viewport().update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep one fully visible column in narrow windows, without affecting
        # the other view. Wide windows wrap normally at the preferred width.
        self._clear_hover()
        self._pressed_badge = None
        width = max(1, min(_TILE_WIDTH, self.viewport().width()))
        size = QSize(width, _TILE_HEIGHT)
        if self.gridSize() != size:
            self.setGridSize(size)
