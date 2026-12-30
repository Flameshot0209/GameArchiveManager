"""Strict byte-copy primitive shared by package and offline maintenance."""
import os
from .portable_bootstrap import check_path, _checked_stat


def copy_tree(source, target):
    source = check_path(source)
    target.mkdir()
    def on_error(error):
        raise error
    for directory, dirs, files in os.walk(source, followlinks=False, onerror=on_error):
        parent = check_path(directory)
        output = target / parent.relative_to(source)
        for name in dirs:
            child = check_path(parent / name)
            (output / child.name).mkdir()
        for name in files:
            child, before = _checked_stat(parent / name, file=True)
            with child.open("rb") as inp, (output / name).open("xb") as out:
                opened = os.fstat(inp.fileno())
                if (opened.st_dev, opened.st_ino, opened.st_size) != (before.st_dev, before.st_ino, before.st_size):
                    raise ValueError("Package copy input changed")
                count = 0
                for block in iter(lambda: inp.read(1024*1024), b""):
                    count += len(block)
                    if count > before.st_size:
                        raise ValueError("Package copy input grew")
                    out.write(block)
                out.flush()
                os.fsync(out.fileno())
            _, after = _checked_stat(child, file=True)
            if count != before.st_size or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                    before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                raise ValueError("Package copy input changed")
