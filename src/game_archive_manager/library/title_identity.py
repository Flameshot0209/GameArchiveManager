"""Conservative title comparison without changing source or stored names.

Only a final qualifier naming the row's actual console is redundant. Edition,
region, remake and sequel text remains part of the identity. This module has
no import-workflow dependencies so readers and transactional writers can share
the same rule without circular imports.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_SUFFIX = re.compile(r"\s*\(([^()]+)\)\s*$", re.I)


def _norm(value: str) -> str:
    return " ".join(value.casefold().split())


def logical_title(title: str, console: str) -> str:
    """Remove only a trailing '(same-console)' or '(same-console version)'."""
    value = " ".join(title.split())
    found = _SUFFIX.search(value)
    if found:
        suffix = _norm(found.group(1))
        platform = _norm(console)
        if platform and suffix in {platform, f"{platform} version"}:
            return value[:found.start()].rstrip()
    return value


def title_key(title: str, platform: str) -> str:
    """Compare trusted logical names using case and whitespace only."""
    return _norm(logical_title(title, platform))


def version_key(title: str, platform: str) -> tuple[str, str]:
    """A collision concerns both the logical name and the actual console."""
    return title_key(title, platform), _norm(platform)


def game_title_keys(title: str, platforms: Iterable[str]) -> frozenset[str]:
    """Carry a game's trusted name across all of its actual console versions.

    A stored '(PS2 version)' label remains redundant after a reviewed PS3
    version is attached to that same game. Keep the original key as well.
    """
    return frozenset({_norm(title), *(title_key(title, p) for p in platforms)})
