"""Open a fixed name inside a story worktree without ever following a link.

An agent's checkout is copied back into the story's worktree, links
included, so core must not open a name like ``agent.log`` with a plain
``open()``. Every primitive here walks the relative name one component at a
time with ``O_NOFOLLOW`` relative to the worktree's descriptor, then checks
the opened descriptor is a regular file. A refusal raises
``WorktreeFileRefused``, an ``OSError``, so existing ``except OSError``
fallbacks treat a link exactly like a missing file.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

__all__ = ["WorktreeFileRefused", "is_regular_file", "mtime", "open_read", "open_write", "stat_regular"]

logger = logging.getLogger("pipeline")

_REFUSED_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.ENXIO})


class WorktreeFileRefused(OSError):
    """The named worktree file is a link, a non-regular file, or escapes the worktree."""


def _refuse(worktree: Any, name: Any) -> WorktreeFileRefused:
    # Log the worktree directory name and the relative name only: never the
    # link target and never file content.
    logger.warning(
        "refused to open a non-regular or linked worktree file",
        extra={"worktree_dir": Path(str(worktree)).name, "relative_name": str(name)[:200]},
    )
    return WorktreeFileRefused(errno.EPERM, "worktree file refused")


def _parts(worktree: Any, name: Any) -> list[str]:
    if not isinstance(name, str) or not name or "\0" in name or name.startswith("/"):
        raise _refuse(worktree, name)
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise _refuse(worktree, name)
    return parts


@contextmanager
def _parent_fd(worktree: Any, name: Any) -> Iterator[tuple[int, str]]:
    """Yield (descriptor of the leaf's parent directory, leaf name)."""
    parts = _parts(worktree, name)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    fd = os.open(os.fspath(worktree), dir_flags)
    try:
        for part in parts[:-1]:
            try:
                nxt = os.open(part, dir_flags | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in _REFUSED_ERRNOS:
                    raise _refuse(worktree, name) from None
                raise
            os.close(fd)
            fd = nxt
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _open_regular(worktree: Any, name: Any, flags: int) -> int:
    """Descriptor for a regular file at ``name``; the caller owns closing it.

    ``O_TRUNC`` is applied only after the descriptor is known to be a
    regular file, never as part of the open.
    """
    truncate = bool(flags & os.O_TRUNC)
    flags &= ~os.O_TRUNC
    with _parent_fd(worktree, name) as (dirfd, leaf):
        try:
            fd = os.open(leaf, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o666, dir_fd=dirfd)
        except OSError as exc:
            if exc.errno in _REFUSED_ERRNOS:
                raise _refuse(worktree, name) from None
            raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise _refuse(worktree, name)
    os.set_blocking(fd, True)  # O_NONBLOCK was only to keep a FIFO from hanging the open
    if truncate:
        os.ftruncate(fd, 0)
    return fd


def open_read(worktree: Any, name: str) -> IO[bytes]:
    """Open ``<worktree>/<name>`` for binary reading; refuse anything but a regular file."""
    return os.fdopen(_open_regular(worktree, name, os.O_RDONLY), "rb")


def open_write(worktree: Any, name: str, *, append: bool, **text_kwargs: Any) -> IO[Any]:
    """Open ``<worktree>/<name>`` for appending (or truncating) as text.

    The file is created when missing, as ``open()`` would. Goes through the
    builtin ``open`` with a no-follow opener, so ``text_kwargs`` (``encoding``,
    ``errors``) behave exactly as they do for a plain ``open``.
    """
    def opener(_path: str, flags: int) -> int:
        return _open_regular(worktree, name, flags)

    return open(os.path.join(os.fspath(worktree), name), "a" if append else "w", opener=opener, **text_kwargs)


def is_regular_file(worktree: Any, name: str) -> bool:
    """True only for a regular file reached without a link; never raises."""
    try:
        stat_regular(worktree, name)
    except OSError:
        return False
    return True


def mtime(worktree: Any, name: str) -> float:
    """Modification time of a regular file; a link or non-file raises ``OSError``."""
    return stat_regular(worktree, name).st_mtime


def stat_regular(worktree: Any, name: str) -> os.stat_result:
    """``lstat`` of a regular file; a link or non-file raises ``OSError``."""
    with _parent_fd(worktree, name) as (dirfd, leaf):
        st = os.stat(leaf, dir_fd=dirfd, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise _refuse(worktree, name)
    return st
