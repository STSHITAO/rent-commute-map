"""Immutable release paths, file hashes and atomic pointer writes."""

import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import PurePosixPath
from tempfile import NamedTemporaryFile


def release_id_valid(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) is not None


def checksum(path):
    with path.open("rb") as file:
        digest = hashlib.sha256()
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def safe_artifact(directory, relative):
    if (
        not isinstance(relative, str) or "\\" in relative or ":" in relative
        or any(part in ("", ".", "..") for part in relative.split("/"))
    ):
        raise ValueError("INVALID_RELATIVE_ARTIFACT_PATH")
    parts = PurePosixPath(relative).parts
    if not parts or PurePosixPath(relative).is_absolute():
        raise ValueError("INVALID_RELATIVE_ARTIFACT_PATH")
    path = directory
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("RELEASE_ARTIFACT_SYMLINK")
    if not path.resolve().is_relative_to(directory.resolve()):
        raise ValueError("ARTIFACT_PATH_ESCAPES_RELEASE")
    return path


def file_descriptor(path):
    return {"size_bytes": path.stat().st_size, "sha256": checksum(path)}


def atomic_json(path, data):
    content = (json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n").encode()
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
        temporary = type(path)(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        except OSError:
            file.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def locked_file(path):
    """Fail cleanly when another process is changing the same publication pointer."""
    with path.open("a+b") as file:
        if os.name == "nt":
            import msvcrt

            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
