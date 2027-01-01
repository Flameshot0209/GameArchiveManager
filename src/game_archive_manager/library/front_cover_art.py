"""Ephemeral front artwork keyed only by exact stable version IDs.

The caller supplies already-loaded pixmaps. No paths, URL lookup, external
identifiers, persistence or inferred title/console matching is supported.
"""
from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap


class FrontCoverArt:
    """Session-only artwork shared by presentation widgets."""

    def __init__(self, artwork: Mapping[str, QPixmap] | None = None):
        if artwork is not None and not isinstance(artwork, Mapping):
            raise TypeError("Front covers require a version-ID to QPixmap mapping.")
        self._images = {}
        self._icons = {}
        self._placeholder = None
        for vid, image in (artwork or {}).items():
            if not isinstance(vid, str) or not vid.strip() or not isinstance(image, QPixmap):
                raise TypeError("Front covers require nonempty version IDs and QPixmap values.")
            if not image.isNull():
                self._images[vid] = QPixmap(image)

    def replace_versions(self, version_ids, images):
        replacement=FrontCoverArt(images)
        if not set(replacement._images)<=set(version_ids):
            raise ValueError("Unexpected cover identity")
        for vid in version_ids:
            self._images.pop(vid,None)
            self._icons.pop(vid,None)
        self._images.update(replacement._images)

    def snapshot(self):
        """Share already validated display pixels, never placeholder identities."""
        return {vid: QPixmap(image) for vid, image in self._images.items()}

    def has_cover(self, version_id):
        return isinstance(version_id, str) and version_id in self._images

    def pixmap(self, version_id):
        """Return an independent in-memory image or a neutral missing-art image."""
        if self.has_cover(version_id):
            return QPixmap(self._images[version_id])
        if self._placeholder is None:
            image = QPixmap(120, 180)
            image.fill(QColor("#283443"))
            painter = QPainter(image)
            painter.setPen(QPen(QColor("#708195"), 2))
            painter.drawRect(6, 6, 107, 167)
            painter.drawText(image.rect(), Qt.AlignmentFlag.AlignCenter, "No cover")
            painter.end()
            self._placeholder = image
        return QPixmap(self._placeholder)

    def icon(self, version_id):
        # Cache only known IDs and one placeholder, never inferred aliases.
        key = version_id if self.has_cover(version_id) else None
        if key not in self._icons:
            self._icons[key] = QIcon(self.pixmap(key).scaled(
                36, 54, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        return QIcon(self._icons[key])
