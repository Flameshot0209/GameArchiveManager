# Game Archive Manager (GAM)

GAM is a Windows desktop application for managing a personal, lawfully acquired game archive.
This source snapshot is a development/acceptance build, not an official v1.0 release.

## Source and license

GAM source and project-owned assets are licensed under GNU GPL version 3 only (see LICENSE).
Third-party libraries and software retain their own licenses. No game images, BIOS files,
user libraries, signing private keys, or development-machine data are distributed here.

Reviewed development source commit: 8d8dc29176571960a0677a54eedd922523002c88

## Development

Use Python 3.14 on a compatible Windows system. In a new checkout:

    python -m venv .venv
    .venv\Scripts\python -m pip install -r requirements-dev.txt
    .venv\Scripts\python -m pytest -q

Some tests are Windows-specific. Use isolated test data and do not point development runs
at an existing archive. Do not assume this source checkout is an approved release build.

## Packaging and authenticated updates

The package builder is in src/game_archive_manager/core/runtime_package.py.
It uses a reviewed wheelhouse, pinned versions/hashes, and the official pinned Windows
embedded Python archive. Inspect its command-line help:

    python -m game_archive_manager.core.runtime_package --help

The Standard and Portable export/build functions are in core/portable_distribution.py,
with native launcher and setup sources under assets/branding. The offline signing tool
is tools/prepare_signed_release.py. It requires the separate owner-held release key;
the public key is pinned in the reviewed source. Modified or independently built
software must not impersonate the official signed release channel.

Official binary publication is pending third-party redistribution and release qualification.
