"""Atomic file replacement with exact temporary ownership."""

import os
import stat
import uuid
from pathlib import Path
from typing import Callable

from src.adapters.atomic_cleanup import cleanup_atomic_publication


def atomic_write_text(
    path: Path,
    text: str,
    *,
    mode: int,
    byte_limit: int,
    before_replace: Callable[[], None] | None = None,
) -> None:
    raw = text.encode("utf-8")
    if len(raw) > byte_limit:
        raise ValueError(f"publication exceeds {byte_limit} bytes")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError("publication target is a symlink")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor: int | None = None
    temporary_identity: tuple[int, int] | None = None
    primary_error: BaseException | None = None
    try:
        descriptor = os.open(temporary, flags, 0o600)
        temporary_identity, validation_error = _inspect_publication_temporary(
            descriptor,
            temporary,
        )
        if validation_error is not None:
            raise validation_error
        os.fchmod(descriptor, mode)
        view = memoryview(raw)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short publication write")
            view = view[written:]
        os.fdatasync(descriptor)
        os.close(descriptor)
        descriptor = None
        if before_replace is not None:
            before_replace()
        os.replace(temporary, path)
        directory_fd = os.open(
            path.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        cleanup_atomic_publication(
            temporary,
            descriptor,
            temporary_identity,
            primary_error,
        )


def _inspect_publication_temporary(
    descriptor: int,
    temporary: Path,
) -> tuple[tuple[int, int] | None, OSError | None]:
    """Inspect both ownership views, retaining one exact identity if proven."""
    descriptor_identity: tuple[int, int] | None = None
    path_identity: tuple[int, int] | None = None
    first_error: OSError | None = None

    try:
        descriptor_stat = os.fstat(descriptor)
        if not stat.S_ISREG(descriptor_stat.st_mode):
            raise OSError("publication temporary descriptor is not a regular file")
        descriptor_identity = (descriptor_stat.st_dev, descriptor_stat.st_ino)
    except OSError as exc:
        first_error = exc

    try:
        opened_stat = os.lstat(temporary)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise OSError("publication temporary target is not a regular file")
        path_identity = (opened_stat.st_dev, opened_stat.st_ino)
    except OSError as exc:
        if first_error is None:
            first_error = exc

    if (
        descriptor_identity is not None
        and path_identity is not None
        and descriptor_identity != path_identity
        and first_error is None
    ):
        first_error = OSError("publication temporary descriptor changed")

    identity = descriptor_identity if descriptor_identity is not None else path_identity
    return identity, first_error
