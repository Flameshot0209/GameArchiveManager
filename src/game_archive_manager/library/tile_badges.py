"""Geometry shared by tile badge painting, hit testing and hover handling.

The overlay is confined to a stable front-cover panel. Five-high columns grow
right-to-left. A bounded page control keeps all versions reachable when the
panel cannot accommodate every column, even at narrow viewport widths.
"""
from __future__ import annotations

from dataclasses import dataclass
from PySide6.QtCore import QRect


@dataclass(frozen=True)
class BadgeRegion:
    kind: str
    rect: QRect
    version_id: str | None = None


@dataclass(frozen=True)
class BadgeLayout:
    regions: tuple[BadgeRegion, ...]
    page: int = 0
    pages: int = 1


def cover_rect(item_rect):
    rect = item_rect.adjusted(4, 4, -4, -4)
    # A stable 2:3 cover panel avoids moving hit targets as artwork changes.
    width = max(1, min(154, rect.width() - 20))
    return QRect(rect.center().x() - width // 2, rect.top() + 10, width, 232)


def badge_layout(cover, versions, *, expanded=False, page=0):
    """Return the exact painted/hit-tested controls; no state changes."""
    ids = tuple(versions)
    if not ids or cover.width() < 24 or cover.height() < 48:
        return BadgeLayout(())
    inner = cover.adjusted(4, 4, -4, -4)
    gap, height = 4, 25
    right, top = inner.right(), inner.top()
    width = min(104, inner.width())

    def region(kind, x_right, y, w, vid=None):
        return BadgeRegion(kind, QRect(x_right - w + 1, y, w, height), vid)

    if len(ids) <= 2:
        return BadgeLayout(tuple(region("version", right, top + i * (height + gap), width, vid)
                                 for i, vid in enumerate(ids)))
    # Header stays at exactly the same location collapsed or expanded.
    header = region("stack", right, top, width)
    if not expanded:
        return BadgeLayout((header,))
    # 72px minimum when space permits; on narrow tiles a single elided column
    # remains available with the full label in the tooltip / accessible text.
    columns = max(1, min((inner.width() + gap) // (70 + gap), (len(ids) + 4) // 5))
    column_width = min(104, (inner.width() - gap * (columns - 1)) // columns)
    capacity = 5 * columns
    pages = (len(ids) + capacity - 1) // capacity
    page = max(0, min(int(page), pages - 1))
    result = [header]
    for i, vid in enumerate(ids[page * capacity:(page + 1) * capacity]):
        column, row = divmod(i, 5)
        result.append(region("version", right - column * (column_width + gap),
                             top + (row + 1) * (height + gap), column_width, vid))
    if pages > 1:
        result.append(region("page", right, top + 6 * (height + gap), width))
    # The standard panel is 232px high. For a nonstandard shorter input,
    # never create partially visible or out-of-panel hit targets.
    return BadgeLayout(tuple(r for r in result if cover.contains(r.rect)), page, pages)
