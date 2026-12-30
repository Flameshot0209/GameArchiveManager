"""Explicit, relocatable identity and exclusive lease for an archive destination.

The app does not scan or adopt existing payloads. A selected destination has a
small marker and a separately leased lock for this library namespace. A closed
copy or drive-letter change retains the marker, not the old absolute path.
"""
from __future__ import annotations

import json
import os
import re
from uuid import uuid4

from .pipeline_archive import _check_path, _read, _write

_ID = re.compile(r"[0-9a-f]{32}")


class DestinationAnchor:
    def __init__(self, root, layout_id, *, create=False, role="destination"):
        if role not in ("destination", "staging"):
            raise ValueError("Invalid storage anchor role")
        identity_key = role + "_id"
        if not isinstance(layout_id, str) or not _ID.fullmatch(layout_id):
            raise ValueError("Invalid application namespace")
        self.root = _check_path(root)
        if not self.root.is_dir():
            raise ValueError("Explicit destination directory must exist")
        self.marker = self.root / f".gam-{role}-{layout_id}.json"
        path = self.root / f".gam-{role}-{layout_id}.lock"
        if path.exists() or path.is_symlink():
            _check_path(path, file=True)
        self._lock = path.open("a+b")
        self._closed = False
        try:
            self._lock.seek(0, 2)
            if not self._lock.tell():
                self._lock.write(b"0")
                self._lock.flush()
            self._lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("Another application owns this destination") from exc
            if not self.marker.exists():
                if not create:
                    raise ValueError("Destination marker is missing")
                _write(self.marker, {"format": 1, "layout_id": layout_id,
                                     identity_key: uuid4().hex})
            marker = _read(self.marker)
            if (type(marker) is not dict or set(marker) != {"format", "layout_id", identity_key}
                    or marker["format"] != 1 or marker["layout_id"] != layout_id
                    or not isinstance(marker[identity_key], str)
                    or not _ID.fullmatch(marker[identity_key])):
                raise ValueError("Invalid destination marker")
            self.binding = marker
            st = self.root.stat()
            self._root_identity = (st.st_dev, st.st_ino)
        except BaseException:
            self.close()
            raise

    def verify(self):
        if self._closed:
            raise ValueError("Destination lease is closed")
        st = _check_path(self.root).stat()
        if ((st.st_dev, st.st_ino) != self._root_identity
                or _read(self.marker) != self.binding):
            raise ValueError("Destination changed while open")
        return dict(self.binding)

    def close(self):
        if not self._closed:
            self._closed = True
            self._lock.close()
