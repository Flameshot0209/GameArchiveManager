"""Conservative title interpretation and legacy status import rules.

This file contains no file operations, database connections or approval actions.
Decisions remain explicit, and a spreadsheet's Verified is not a file hash.
"""
from __future__ import annotations

from difflib import SequenceMatcher
import re

_EDITION_TERMS = frozenset({
    'royal', 'reload', 'remake', 'remastered', 'remaster', 'redux', 'deluxe',
    'definitive', 'ultimate', 'anniversary', 'enhanced', 'edition', 'complete',
    'collection', 'goty', 'hd', 'directors', 'director', 'cut',
})
_ROMAN = frozenset({'i','ii','iii','iv','v','vi','vii','viii','ix','x','xi','xii','xiii','xiv','xv','xvi'})
_PROGRESS = re.compile(r'^\s*(?:\d{1,3}(?:\.\d+)?\s*%|(?:downloading|download in progress|in progress|partial|paused|interrupted|failed|error|queued|retry|resuming|incomplete)(?:\b.*)?)\s*$',re.I)
_PERCENT = re.compile(r'^\s*(\d{1,3}(?:\.\d+)?)\s*%\s*$')


def import_status_intent(value: str) -> str:
    """Interpret statuses. Historic partials are pending; never claim verified."""
    state = ' '.join(value.strip().casefold().replace('_',' ').replace('?','').split())
    if state in {'yes','true','complete','completed','verified','1'}:
        return 'imported_verified'
    if state in {'no','false','pending','not started','0'}:
        return 'pending'
    percent = _PERCENT.fullmatch(state)
    if percent:
        # 100% transfer does not demonstrate successful extraction/verification.
        return 'pending' if float(percent.group(1)) <= 100 else 'review_status'
    if _PROGRESS.fullmatch(state):
        return 'pending'
    return 'review_status'


def legacy_incomplete(value: str) -> bool:
    """A migrated, abandoned download candidate—not permission to delete."""
    state = value.strip().casefold()
    return import_status_intent(state) == 'pending' and state not in {
        'no','false','pending','not started','0'
    }


def _edition_base(words: list[str]) -> list[str]:
    """Strip a known trailing edition marker; do not strip the whole title."""
    if len(words) < 2:
        return words
    position = len(words)
    while position > 1 and words[position-1] in _EDITION_TERMS:
        position -= 1
    if position >= 4 and words[position-4:position] == ['game','of','the','year']:
        position -= 4
    if position >= 2 and words[position-2:position] in (['final','mix'], ['hd','remix']):
        position -= 2
    return words[:position] if position > 0 else words


def _num(token: str) -> str | None:
    if token.isdecimal():
        return str(int(token))
    if token in _ROMAN:
        return str({'i':1,'ii':2,'iii':3,'iv':4,'v':5,'vi':6,'vii':7,'viii':8,
                    'ix':9,'x':10,'xi':11,'xii':12,'xiii':13,'xiv':14,
                    'xv':15,'xvi':16}[token])
    return None


def _sequel_difference(left: list[str], right: list[str]) -> bool:
    """Distinct ordinal sequels where remaining words are identical."""
    def stripped(w):
        return [v for v in w if _num(v) is None]
    if stripped(left) != stripped(right):
        return False
    ln = tuple(_num(v) for v in left if _num(v) is not None)
    rn = tuple(_num(v) for v in right if _num(v) is not None)
    return ln != rn and bool(ln or rn) and len(stripped(left)) >= 1


def title_relation(key_a: str, key_b: str) -> str:
    """Return 'distinct_sequel', 'distinct_title', 'possible_match', or 'unrelated'.

    Values must be normalized, lowercase, space-separated title keys. A
    distinction never authorizes merging or an import; it only removes a
    specific false-positive fuzzy warning. Unknown cases remain reviewable.
    """
    if not key_a or not key_b or key_a == key_b:
        return 'unrelated'
    aa, bb = key_a.split(), key_b.split()
    ab, bb2 = _edition_base(aa), _edition_base(bb)
    if ab == bb2 and (aa != bb):
        return 'possible_match'
    if tuple(_num(w) or w for w in ab) == tuple(_num(w) or w for w in bb2):
        return 'possible_match'
    if _sequel_difference(ab, bb2):
        return 'distinct_sequel'
    if key_a.removeprefix('the ') == key_b.removeprefix('the '):
        return 'possible_match'
    # Titles that differ at one meaningful subtitle word can be clearly
    # distinct even with 90% shared characters (Arkham Asylum vs City).
    if len(ab) == len(bb2) and len(ab) >= 3:
        changed = [(a,b) for a,b in zip(ab,bb2) if a != b]
        if len(changed) == 1 and any(a == b for a,b in zip(ab,bb2)):
            a,b = changed[0]
            if (len(a) >= 4 and len(b) >= 4 and
                SequenceMatcher(None,a,b,autojunk=False).ratio() < .55):
                return 'distinct_title'
    if (len(key_a) < 6 or len(key_b) < 6):
        return 'unrelated'
    return ('possible_match' if SequenceMatcher(None,key_a,key_b,autojunk=False).ratio() >= .88
            else 'unrelated')
