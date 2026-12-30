"""Restrict live spreadsheet imports to the validated owned database and backup."""
from pathlib import Path

from ..core.application_layout import ApplicationLayout
from .pipeline_archive import _check_path


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino


class ApplicationImportStorage:
    def __init__(self, layout, database, backups):
        self.layout = layout
        self.database = Path(database)
        self.backups = Path(backups)
        self.original = _identity(_check_path(self.database, file=True))
        self.backup_id = None
        self.validate()

    def validate(self):
        if (type(self.layout) is not ApplicationLayout
                or ApplicationLayout._open(self.layout.root, self.layout.mode, create=False) != self.layout
                or self.database != self.layout.library_database()
                or _identity(_check_path(self.database, file=True)) != self.original
                or self.backups.parent != self.layout.directory("library")
                or not self.backups.name.startswith("import-backup-")):
            raise ValueError("Active library import storage identity changed")
        # Each import dialog has a fresh randomly named backup directory.
        if self.backups.exists() or self.backups.is_symlink():
            _check_path(self.backups)
            if not self.backups.is_dir() or self.backup_id != _identity(self.backups):
                raise ValueError("Unrecognized import backup directory; preserve for review")
            for item in self.backups.iterdir():
                if item.name != "master_library.pre_import.sqlite3":
                    raise ValueError("Unexpected import backup contents; preserve for review")
                _check_path(item, file=True)
        return True

    def prepare(self):
        self.validate()
        if self.backup_id is None:
            self.backups.mkdir()
            self.backup_id = _identity(_check_path(self.backups))
        return True
