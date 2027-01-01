"""Once per installed version/provider policy, retry previously missing artwork.

The artwork dispatcher lease and identity lock serialize this marker with
enqueueing. Publish only before starting a worker, so interrupted publication
can be retried without duplicate completed work. Older builds can still open
the unchanged queue schema.
"""
from hashlib import sha256
import json
import os
import re

from .. import __version__
from ..core.portable_bootstrap import check_path

POLICY_REVISION = "libretro-exact-catalog-4"
MARKER = "artwork-retry.json"
PENDING = "artwork-retry.pending"


def revision():
    return sha256(f"{__version__}:{POLICY_REVISION}".encode("utf8")).hexdigest()


def read_marker(path, layout_id):
    try:
        path = check_path(path, file=True)
    except FileNotFoundError:
        return None
    if path.stat().st_size > 1024:
        raise ValueError("Unknown artwork retry marker")
    raw = path.read_bytes()
    value = json.loads(raw.decode("ascii"))
    if (type(value) is not dict or set(value) != {"format", "layout_id", "revision"}
            or type(value["format"]) is not int or value["format"] != 1
            or value["layout_id"] != layout_id
            or not isinstance(value["revision"], str)
            or not re.fullmatch("[0-9a-f]{64}", value["revision"])):
        raise ValueError("Unknown artwork retry marker")
    return value, raw


def _paths(layout):
    directory = check_path(layout.directory("queues"))
    return directory / MARKER, directory / PENDING


def needs_retry(layout):
    marker, pending = _paths(layout)
    current = read_marker(marker, layout.layout_id)
    interrupted = read_marker(pending, layout.layout_id)
    # A valid pending file proves the queue transaction finished previously.
    if interrupted is not None:
        os.replace(pending, marker)
        current = interrupted
    return current is None or current[0]["revision"] != revision()


def mark_retried(layout):
    marker, pending = _paths(layout)
    read_marker(marker, layout.layout_id)
    raw = json.dumps({"format": 1, "layout_id": layout.layout_id,
                      "revision": revision()}, sort_keys=True).encode("ascii")
    with pending.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, marker)
