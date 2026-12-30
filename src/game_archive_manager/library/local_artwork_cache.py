"""Disposable local front-cover cache foundation.

No network, file discovery, production cache location, or library database
writes. The caller supplies explicitly selected image bytes and read-only
library records. Each session owns a temporary sidecar SQLite database;
connections reopen that database to demonstrate durable, reusable storage
within the session. Closing discards only that session's cache.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage, QImageReader, QPixmap

_MAX_BYTES = 12 * 1024 * 1024
_MAX_DIMENSION = 4096
_MAX_PIXELS = 12_000_000
_CACHE_WIDTH = 480
_CACHE_HEIGHT = 720


def _digest(data):
    return sha256(data).hexdigest()


@dataclass(frozen=True)
class ArtworkVersion:
    version_id: str
    game_id: str
    title: str
    platform: str
    edition: str


def _identity(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Artwork requires a nonempty stable identity.")
    return value


def _versions(games):
    result = {}
    game_ids = set()
    for game in games:
        gid = _identity(game.get("id"))
        if gid in game_ids:
            raise ValueError("Duplicate logical-game identity.")
        game_ids.add(gid)
        title = _identity(game.get("title"))
        for version in game.get("versions") or ():
            vid = _identity(version.get("id"))
            if vid in result:
                raise ValueError("Duplicate version identity; artwork review is ambiguous.")
            platform = _identity(version.get("platform"))
            edition = version.get("edition")
            if edition is None:
                edition = ""
            if not isinstance(edition, str):
                raise ValueError("Invalid edition label.")
            result[vid] = ArtworkVersion(vid, gid, title, platform, edition)
    return result


def _decode(raw):
    """Bound resource use and decode only supported raster image formats."""
    if type(raw) is not bytes or not raw or len(raw) > _MAX_BYTES:
        raise ValueError("Choose a nonempty PNG or JPEG image within the byte limit.")
    buffer = QBuffer()
    buffer.setData(QByteArray(raw))
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        raise ValueError("Could not open image data.")
    reader = QImageReader(buffer)
    reader.setDecideFormatFromContent(True)
    if not reader.canRead() or bytes(reader.format()).lower() not in (b"png", b"jpeg", b"jpg"):
        raise ValueError("Only decodable PNG and JPEG front-cover images are supported.")
    size = reader.size()
    width, height = size.width(), size.height()
    if (width <= 0 or height <= 0 or max(width, height) > _MAX_DIMENSION
            or width * height > _MAX_PIXELS):
        raise ValueError("Image dimensions exceed the supported bounds.")
    if reader.imageCount() > 1:
        raise ValueError("Animated or multi-image artwork is not supported.")
    reader.setAutoTransform(True)
    image = reader.read()
    if image.isNull() or image.width() * image.height() > _MAX_PIXELS:
        raise ValueError("Image could not be decoded within the supported bounds.")
    return image


def _normalize(raw):
    original = _decode(raw)
    if original.width() > _CACHE_WIDTH or original.height() > _CACHE_HEIGHT:
        original = original.scaled(_CACHE_WIDTH, _CACHE_HEIGHT,
                                   Qt.AspectRatioMode.KeepAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
    # Make a fresh image, not a metadata-bearing copy of the source.
    image = QImage(original.size(), QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    from PySide6.QtGui import QPainter
    painter = QPainter(image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.drawImage(0, 0, original)
    painter.end()
    out = QBuffer()
    if not out.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(out, "PNG"):
        raise ValueError("Could not encode normalized front cover.")
    png = bytes(out.data())
    if len(png) > _MAX_BYTES:
        raise ValueError("Normalized image exceeds the byte limit.")
    return png, image.width(), image.height()


@dataclass(frozen=True)
class ArtworkAssignment:
    version: ArtworkVersion
    revision: int
    image_sha256: str
    source_sha256: str
    source_label: str
    recorded_at: str


@dataclass(frozen=True)
class ArtworkReview:
    version: ArtworkVersion
    prior: ArtworkAssignment | None
    source_label: str
    source_sha256: str
    image_sha256: str
    width: int
    height: int
    _session_token: object = field(repr=False)
    _source_bytes: bytes = field(repr=False)
    _png: bytes = field(repr=False)
    storage_notice: str = "Only the disposable artwork cache changes; no library or archive writes."

    def as_text(self):
        v = self.version
        previous = self.prior.image_sha256 if self.prior else "No prior assignment"
        return "\n".join((
            "MANUAL FRONT-COVER ASSIGNMENT — REVIEW ONLY",
            f"{v.title} — {v.platform} — {v.edition or '(unspecified edition)'}",
            f"Game ID: {v.game_id}", f"Version ID: {v.version_id}",
            f"Selected source label: {self.source_label}",
            f"Source SHA-256: {self.source_sha256}",
            f"Normalized image SHA-256: {self.image_sha256}",
            f"Cache dimensions: {self.width} × {self.height}",
            f"Previous cover: {previous}",
            "Confirm the image depicts the correct front cover and you may use it.",
            self.storage_notice,
        ))


@dataclass(frozen=True)
class ArtworkLoad:
    images: dict
    issues: tuple[str, ...]


_SCHEMA = """
CREATE TABLE images (
    digest TEXT PRIMARY KEY, png BLOB NOT NULL
);
CREATE TABLE assignments (
    version_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision > 0),
    game_id TEXT NOT NULL, title TEXT NOT NULL, platform TEXT NOT NULL, edition TEXT NOT NULL,
    image_sha256 TEXT NOT NULL REFERENCES images(digest),
    source_sha256 TEXT NOT NULL, source_label TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY(version_id, revision)
);
"""


class _ArtworkCache:
    """Shared exact-version review and transactional assignment behavior."""

    _storage_notice = "Only the disposable artwork cache changes; no library or archive writes."

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self._closed = True

    def _verify_store(self, db):
        """Additional storage-specific checks, including inside the write lock."""

    def _before_assignment(self, db):
        """Optional validated backup and snapshot before a non-idempotent write."""

    def _after_assignment(self, db, checkpoint, result, png):
        """Optional storage-specific transaction postconditions."""

    def _ensure_open(self):
        if self._closed:
            raise RuntimeError("Disposable artwork session is closed.")
        # The internal file must still exist; a deleted cache is not silently recreated.
        if (not self._path.is_file() or self._path.is_symlink()
                or self._path.parent.resolve() != self._path.parent):
            raise ValueError("Disposable artwork cache is missing or invalid.")
        stat = self._path.stat()
        if (stat.st_dev, stat.st_ino) != self._file_id or stat.st_nlink != 1:
            raise ValueError("Disposable artwork cache file identity changed.")

    @staticmethod
    def _schema_rows(db):
        return tuple(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))

    def _connect(self, *, write=False):
        self._ensure_open()
        db = sqlite3.connect(self._path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                             uri=True, timeout=10)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if self._schema_rows(db) != self._schema:
                raise ValueError("Unsupported artwork cache schema.")
            self._verify_store(db)
            if not write:
                db.execute("PRAGMA query_only=ON")
            return db
        except Exception:
            db.close()
            raise

    @staticmethod
    def _history(db, vid):
        rows = db.execute(
            "SELECT version_id,game_id,title,platform,edition,revision,image_sha256,"
            "source_sha256,source_label,recorded_at FROM assignments "
            "WHERE version_id=? ORDER BY revision", (vid,)
        ).fetchall()
        return tuple(ArtworkAssignment(ArtworkVersion(*row[:5]), *row[5:]) for row in rows)

    def history(self, version_id):
        with closing(self._connect()) as db:
            return self._history(db, _identity(version_id))

    def _review(self, db, versions, version_id, source_bytes, source_label):
        if version_id not in versions:
            raise ValueError("Select an exact version in the current library snapshot.")
        if (not isinstance(source_label, str) or not source_label.strip()
                or len(source_label) > 255 or any(ord(c) < 32 for c in source_label)
                or "/" in source_label or "\\" in source_label):
            raise ValueError("Provide a source filename or label, not a path.")
        png, width, height = _normalize(source_bytes)
        history = self._history(db, version_id)
        return ArtworkReview(versions[version_id], history[-1] if history else None,
                             source_label, _digest(source_bytes), _digest(png),
                             width, height, self._token, source_bytes, png, self._storage_notice)

    def preview_assignment(self, games, version_id, source_bytes, *, source_label):
        versions = _versions(games)
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            return self._review(db, versions, _identity(version_id), source_bytes, source_label)

    def preview_image(self, review):
        """Independent pixmap for human review; never loads a different version."""
        self._ensure_open()
        if type(review) is not ArtworkReview or review._session_token is not self._token:
            raise ValueError("Review belongs to another artwork session.")
        if _digest(review._png) != review.image_sha256:
            raise ValueError("Artwork review image changed.")
        return QPixmap.fromImage(_decode(review._png))

    def assign(self, games, review, *, confirmed=False, front_cover_confirmed=False,
               rights_confirmed=False):
        if confirmed is not True or front_cover_confirmed is not True or rights_confirmed is not True:
            raise PermissionError("Explicit assignment, front-cover identity and usage-rights confirmation required.")
        if type(review) is not ArtworkReview or review._session_token is not self._token:
            raise ValueError("Review belongs to another artwork session.")
        versions = _versions(games)
        with closing(self._connect(write=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if self._schema_rows(db) != self._schema:
                    raise ValueError("Unsupported artwork cache schema.")
                self._verify_store(db)
                current = self._review(db, versions, review.version.version_id,
                                       review._source_bytes, review.source_label)
                if current != review:
                    raise ValueError("Artwork assignment or version identity changed; review again.")
                prior = current.prior
                existing = db.execute("SELECT png FROM images WHERE digest=?",
                                      (review.image_sha256,)).fetchone()
                if existing is not None and existing[0] != review._png:
                    raise ValueError("Existing cached image does not match its digest.")
                if prior is not None and (
                    prior.version == review.version and prior.image_sha256 == review.image_sha256
                    and prior.source_sha256 == review.source_sha256
                    and prior.source_label == review.source_label
                ):
                    if existing is None:
                        raise ValueError("Previously assigned cache image is missing.")
                    db.commit()
                    return prior
                checkpoint = self._before_assignment(db)
                if existing is None:
                    db.execute("INSERT INTO images VALUES (?,?)", (review.image_sha256, review._png))
                revision = prior.revision + 1 if prior else 1
                v = review.version
                when = datetime.now(timezone.utc).isoformat()
                result = ArtworkAssignment(v, revision, review.image_sha256,
                                           review.source_sha256, review.source_label, when)
                db.execute("INSERT INTO assignments VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    v.version_id, revision, v.game_id, v.title, v.platform, v.edition,
                    result.image_sha256, result.source_sha256, result.source_label, when,
                ))
                if self._history(db, v.version_id)[-1] != result:
                    raise ValueError("Artwork assignment postcondition failed.")
                if db.execute("PRAGMA foreign_key_check").fetchall():
                    raise ValueError("Artwork cache integrity check failed.")
                self._after_assignment(db, checkpoint, result, review._png)
                db.commit()
                return result
            except Exception:
                db.rollback()
                raise

    def matches_assignment_identity(self, assignment, version):
        return assignment.version == version

    def load(self, games):
        """Return exact current-identity images and explicit unavailable warnings.

        Changed or absent identities are not silently reassigned. Cache image
        damage is isolated to affected versions; no database or cache repair.
        Call from the Qt GUI thread when constructing pixmaps.
        """
        versions = _versions(games)
        images, issues, decoded = {}, [], {}
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            for vid, version in versions.items():
                history = self._history(db, vid)
                if not history:
                    continue
                assignment = history[-1]
                if not self.matches_assignment_identity(assignment, version):
                    issues.append(f"{vid}: saved artwork identity changed; review required.")
                    continue
                digest = assignment.image_sha256
                try:
                    if digest not in decoded:
                        row = db.execute("SELECT png FROM images WHERE digest=?", (digest,)).fetchone()
                        if row is None or type(row[0]) is not bytes or _digest(row[0]) != digest:
                            raise ValueError("Missing or damaged cached image.")
                        image = _decode(row[0])
                        if image.width() > _CACHE_WIDTH or image.height() > _CACHE_HEIGHT:
                            raise ValueError("Cached image dimensions are invalid.")
                        decoded[digest] = QPixmap.fromImage(image)
                    pixmap = decoded[digest]
                    if pixmap.isNull():
                        raise ValueError("Could not create cached cover pixmap.")
                    images[vid] = QPixmap(pixmap)
                except ValueError as exc:
                    issues.append(f"{vid}: {exc}")
        return ArtworkLoad(images, tuple(issues))


class DisposableArtworkCache(_ArtworkCache):
    """Explicitly isolated cache discarded on close (existing UI behavior)."""

    def __init__(self, *, runtime_run=None, development_mode=False):
        self._owned = None
        self._temp = None
        self.retained_directory = None
        self._token = object()
        self._closed = False
        self._file_id = None
        if runtime_run is None:
            self._temp = TemporaryDirectory(prefix="gam-artwork-review-")
            self._path = Path(self._temp.name) / "front_covers.sqlite3"
        else:
            from ..core.runtime_owned_directory import RuntimeOwnedDirectory
            self._owned = RuntimeOwnedDirectory.create(runtime_run, "gam-artwork-review-",
                development_mode=development_mode, confirmed=True)
            self._path, self._file_id = self._owned.create_file("front_covers.sqlite3")
        try:
            with closing(sqlite3.connect(self._path)) as db, db:
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript(_SCHEMA)
                self._schema = self._schema_rows(db)
            if self._owned is not None:
                self._owned.checked_file("front_covers.sqlite3", self._file_id)
            else:
                stat = self._path.stat()
                self._file_id = (stat.st_dev, stat.st_ino)
        except Exception:
            self.close()
            raise

    def _ensure_open(self):
        if self._owned is not None and not self._closed:
            self._owned.checked_file("front_covers.sqlite3", self._file_id)
        super()._ensure_open()

    def _verify_store(self, db):
        if self._owned is not None:
            self._ensure_open()

    def _after_assignment(self, db, checkpoint, result, png):
        if self._owned is not None:
            self._ensure_open()

    def close(self):
        if not self._closed:
            self._closed = True
            if self._temp is not None:
                self._temp.cleanup()
            elif self._owned is not None:
                if not self._owned.remove_single_file("front_covers.sqlite3", self._file_id):
                    self.retained_directory = self._owned.path
