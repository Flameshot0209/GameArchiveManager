"""Presentation-only visual theme for the Master Library grid.

No database, filesystem, download, or game metadata operations.  All labels
remain stored in the original Qt item model, so accessibility, export and
existing behavioral tests remain unaffected.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem, QStyledItemDelegate


PALETTE = {
    "verified": ("#133B35", "#37E1A6", "#206855"),
    "pending": ("#42351B", "#FFC15D", "#765A26"),
    "inactive": ("#313C4A", "#BCC9DA", "#4A5B70"),
    "failed": ("#472628", "#FF8B8B", "#803D47"),
    "platform": ("#1A3760", "#83B9FF", "#28548A"),
    "preferred": ("#183C58", "#71CBFF", "#2B6789"),
}


def archive_tone(text: str) -> str:
    """Presentation only: use underlying archived wording, never alter status."""
    cleaned = (text or "").strip().casefold()
    if cleaned == "verified":
        return "verified"
    if cleaned.startswith("failed") or cleaned.startswith("error") or cleaned.startswith("package needs review"):
        return "failed"
    if cleaned.startswith("not archived") or cleaned.startswith("pending") or cleaned.startswith("package "):
        return "pending"
    if cleaned.endswith(" verified") and "/" in cleaned:
        head, _, _ = cleaned.partition(" ")
        numbers = head.split("/")
        if len(numbers) == 2 and all(x.isdigit() for x in numbers):
            done, total = (int(x) for x in numbers)
            if total > 0 and done == total:
                return "verified"
            return "pending"
    return "inactive"


class ColorPillDelegate(QStyledItemDelegate):
    """Draw a readable chip without changing the QTreeWidgetItem text/data."""

    def __init__(self, kind: str, parent=None):
        super().__init__(parent)
        if kind not in ("console", "archive"):
            raise ValueError("Unsupported chip kind")
        self.kind = kind

    def _pill(self, index):
        label = str(index.data(Qt.ItemDataRole.DisplayRole) or "").strip()
        if not label or label == "—":
            return None
        if self.kind == "archive":
            return label, archive_tone(label), True
        if label.casefold() == "preferred":
            return "★ Preferred", "preferred", False
        return label, "platform", False

    def sizeHint(self, option, index):
        base = super().sizeHint(option, index)
        pill = self._pill(index)
        if pill is None:
            return base
        text, _, has_dot = pill
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        font = QFont(opt.font)
        font.setWeight(QFont.Weight.DemiBold)
        # Match paint's bold font, pill padding and 8px cell margin on each
        # side. Otherwise ResizeToContents clips status words on Windows.
        fm = QFontMetrics(font)
        return QSize(max(base.width(), fm.horizontalAdvance(text) + (55 if has_dot else 42)),
                     max(base.height(), 38))

    def paint(self, painter: QPainter, option, index):
        pill = self._pill(index)
        if pill is None:
            super().paint(painter, option, index)
            return

        text, tone, has_dot = pill
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = option.widget.style() if option.widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, option.widget)

        bg_hex, fg_hex, border_hex = PALETTE[tone]
        rect = option.rect.adjusted(8, 6, -8, -6)
        font = QFont(opt.font)
        font.setWeight(QFont.Weight.DemiBold)
        painter.save()
        painter.setFont(font)
        fm = painter.fontMetrics()
        width = fm.horizontalAdvance(text) + (39 if has_dot else 26)
        width = min(width, max(0, rect.width()))
        height = min(27, max(0, rect.height()))
        if width <= 0 or height <= 0:
            painter.restore()
            return
        left = rect.left()
        top = rect.top() + (rect.height() - height) // 2
        chip = rect.__class__(left, top, width, height)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(border_hex), 1))
        painter.setBrush(QColor(bg_hex))
        painter.drawRoundedRect(chip, 7, 7)
        x = chip.left() + 12
        if has_dot:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(fg_hex))
            painter.drawEllipse(x, chip.center().y() - 4, 8, 8)
            x += 17
        painter.setPen(QColor(fg_hex))
        painter.drawText(
            chip.__class__(x, chip.top(), max(0, chip.right() - x - 5), chip.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            text,
        )
        painter.restore()


def apply_library_theme(view):
    """Apply visuals only; call once when constructing MasterLibraryGrid."""
    view.setStyleSheet("""
        QWidget#masterLibraryGrid { background: qlineargradient(x1:0,y1:0,x2:0,y2:1,
            stop:0 #151F2C, stop:1 #101824); }
        QLabel#libraryGridTitle {
            color: #F6F9FF; font-family: 'Segoe UI'; font-size: 24px; font-weight: 700;
        }
        QLabel#libraryGridSubtitle, QLabel#libraryGridEmpty {
            color: #B4C5DB; font-family: 'Segoe UI'; font-size: 13px;
        }
        QLabel#libraryGridFooter {
            color: #90A9C9; font-family: 'Segoe UI'; font-size: 12px;
        }
        QLineEdit#librarySearch {
            background: #25334A; color: #F4F8FF; border: 1px solid #466080;
            border-radius: 9px; padding: 11px 13px;
            font-family: 'Segoe UI'; font-size: 13px;
            selection-background-color: #2469C3;
        }
        QLineEdit#librarySearch:focus { border: 2px solid #3998FF; }
        QTreeWidget#libraryTree {
            background: #1B2636; alternate-background-color: #223044;
            color: #EFF4FD; border: 1px solid #34465D;
            border-radius: 9px; font-family: 'Segoe UI'; font-size: 13px;
            selection-background-color: #1E4F8A; outline: 0;
        }
        QTreeWidget#libraryTree::item { min-height: 40px; border-bottom: 1px solid #2B3B50; }
        QTreeWidget#libraryTree::item:hover { background: #2B405E; }
        QTreeWidget#libraryTree::item:selected { background: #1D579D; color: #FFFFFF; }
        QHeaderView::section {
            background: #293A52; color: #DFEBFB;
            border: none; border-right: 1px solid #334965;
            padding: 11px 10px; font-family: 'Segoe UI';
            font-size: 12px; font-weight: 700;
        }
        QTreeWidget#libraryTree QScrollBar:vertical {
            background: #192637; width: 11px;
        }
        QTreeWidget#libraryTree QScrollBar::handle:vertical {
            background: #4A6586; border-radius: 4px; min-height: 28px;
        }
    """)
    view._console_chip_delegate = ColorPillDelegate("console", view.tree)
    view._archive_chip_delegate = ColorPillDelegate("archive", view.tree)
    view.tree.setItemDelegateForColumn(1, view._console_chip_delegate)
    view.tree.setItemDelegateForColumn(2, view._archive_chip_delegate)


def decorate_library_rows(tree):
    """Emphasize the logical game rows while preserving all model values."""
    for index in range(tree.topLevelItemCount()):
        decorate_game_row(tree.topLevelItem(index))


def decorate_game_row(game):
    font = game.font(0)
    font.setWeight(QFont.Weight.DemiBold)
    game.setFont(0, font)
    game.setForeground(0, QBrush(QColor("#F5F9FF")))
    for child_index in range(game.childCount()):
        child = game.child(child_index)
        child.setForeground(0, QBrush(QColor("#BBD1EC")))
