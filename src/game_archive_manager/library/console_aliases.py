"""Shared console identity for user-facing search (not database identity)."""
import re

_GROUPS = {
    "PS1": ("PS", "PSX", "PlayStation", "PlayStation 1", "Sony PlayStation"),
    "PS2": ("PlayStation 2", "Sony PlayStation 2"),
    "PS3": ("PlayStation 3", "Sony PlayStation 3"),
    "PS4": ("PlayStation 4", "Sony PlayStation 4"),
    "PS5": ("PlayStation 5", "Sony PlayStation 5"),
    "PSP": ("PlayStation Portable", "Sony PSP"),
    "PS Vita": ("PlayStation Vita", "Vita"),
    "GBA": ("Game Boy Advance", "Nintendo Game Boy Advance"),
    "GB": ("Game Boy", "Nintendo Game Boy"),
    "GBC": ("Game Boy Color", "Nintendo Game Boy Color"),
    "DS": ("Nintendo DS", "DS Lite", "NDS", "DSi"),
    "3DS": ("Nintendo 3DS", "New Nintendo 3DS", "2DS", "N3DS"),
    "GameCube": ("Nintendo GameCube", "GC", "NGC", "Game Cube"),
    "Wii": ("Nintendo Wii",),
    "Wii U": ("Nintendo Wii U",),
    "Switch": ("Nintendo Switch", "NS"),
    "Xbox": ("Original Xbox", "Microsoft Xbox", "Xbox Original"),
    "Xbox 360": ("Microsoft Xbox 360", "X360"),
    "Xbox One": ("Microsoft Xbox One",),
    "PC": ("Windows", "Personal Computer", "Windows PC"),
    "NES": ("Nintendo Entertainment System",),
    "SNES": ("Super Nintendo", "Super Nintendo Entertainment System"),
    "N64": ("Nintendo 64",),
}
def _key(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())

_ALIASES = {_key(alias): canonical for canonical, aliases in _GROUPS.items()
            for alias in (canonical, *aliases)}

def canonical_console(value):
    return _ALIASES.get(_key(value))

def matches_search(query, fragments, platforms):
    query = " ".join(query.casefold().split())
    if not query:
        return True
    canonical = canonical_console(query)
    if canonical:
        return any(canonical_console(platform) == canonical for platform in platforms)
    return any(query in " ".join(str(value).casefold().split()) for value in fragments)

def supported_consoles():
    """Canonical console labels, in the shared selection order."""
    return tuple(_GROUPS)
