"""Shared safe local file I/O primitives with POSIX permissions and cross-process locking."""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

DEFAULT_PRIVATE_DIR_MODE = 0o700
DEFAULT_PRIVATE_FILE_MODE = 0o600
DEFAULT_LOCK_TIMEOUT_S = 5.0
DEFAULT_LOCK_POLL_INTERVAL_S = 0.005
_READ_CHUNK_BYTES = 65536
_MACOS_SYSTEM_SYMLINKS = frozenset({Path("/var"), Path("/" + "tmp"), Path("/etc")})


def is_symlink_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a symlink or Windows directory junction."""
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _is_allowed_system_symlink(path: Path) -> bool:
    """Allow standard macOS root-level OS symlinks such as /var -> /private/var."""
    if sys.platform == "darwin" and path in _MACOS_SYSTEM_SYMLINKS:
        with contextlib.suppress(OSError):
            return path.resolve() == Path("/private") / path.name
    return False


def reject_symlink_ancestors(path: Path) -> None:
    """Raise ELOOP if ``path`` or any existing ancestor is a symlink or junction."""
    abs_path = Path(os.path.abspath(path))
    for ancestor in (abs_path, *abs_path.parents):
        if ancestor == ancestor.parent:
            break
        if is_symlink_or_junction(ancestor) and not _is_allowed_system_symlink(ancestor):
            raise OSError(errno.ELOOP, "Refusing symlinked directory or ancestor", str(ancestor))


def _verify_and_harden_existing_dir(
    path: Path,
    mode: int = DEFAULT_PRIVATE_DIR_MODE,
    *,
    harden: bool = True,
) -> None:
    """Verify ``path`` is a non-symlink directory and optionally enforce ``mode`` on POSIX."""
    allow_system_symlink = not harden and _is_allowed_system_symlink(path)
    if is_symlink_or_junction(path) and not allow_system_symlink:
        raise OSError(errno.ELOOP, "Refusing symlinked directory", str(path))

    target_path = path.resolve() if allow_system_symlink else path

    if os.name == "posix":
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC

        fd = os.open(target_path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, "Path is not a directory", str(path))
            if harden and stat.S_IMODE(st.st_mode) != mode:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, mode)
                else:  # pragma: no cover - exotic POSIX fallback
                    os.chmod(path, mode)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
        return

    st = target_path.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, "Path is not a directory", str(path))


def replace_file_with_retry(src: Path, dst: Path) -> None:
    """Atomically replace ``dst`` with ``src`` without following symlinks, retrying on Windows."""
    for attempt in range(3):
        if is_symlink_or_junction(dst):
            raise OSError(errno.ELOOP, "Refusing symlinked target file", str(dst))
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.01)


def ensure_private_dir(path: Path, *, mode: int = DEFAULT_PRIVATE_DIR_MODE) -> None:
    """Ensure ``path`` is a non-symlink directory, enforcing ``mode`` on POSIX."""
    reject_symlink_ancestors(path)

    if path.exists():
        _verify_and_harden_existing_dir(path, mode)
        return

    missing: list[Path] = []
    current = path
    while not current.exists() and not is_symlink_or_junction(current):
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent

    if is_symlink_or_junction(current) and not _is_allowed_system_symlink(current):
        raise OSError(errno.ELOOP, "Refusing symlinked parent directory", str(current))
    if current.exists() and not current.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, "Parent path is not a directory", str(current))

    for directory in reversed(missing):
        try:
            os.mkdir(directory, mode)
        except FileExistsError:
            _verify_and_harden_existing_dir(directory, mode)
        else:
            _verify_and_harden_existing_dir(directory, mode)


def ensure_safe_parent_dir(path: Path) -> None:
    """Ensure ``path`` is a non-symlink directory without modifying existing permissions."""
    reject_symlink_ancestors(path)

    if path.exists():
        _verify_and_harden_existing_dir(path, harden=False)
        return

    missing: list[Path] = []
    current = path
    while not current.exists() and not is_symlink_or_junction(current):
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent

    if is_symlink_or_junction(current) and not _is_allowed_system_symlink(current):
        raise OSError(errno.ELOOP, "Refusing symlinked parent directory", str(current))
    if current.exists() and not current.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, "Parent path is not a directory", str(current))

    for directory in reversed(missing):
        try:
            os.mkdir(directory)
        except FileExistsError:
            _verify_and_harden_existing_dir(directory, harden=False)
        else:
            _verify_and_harden_existing_dir(directory, harden=False)


def atomic_write_bytes(
    path: Path,
    content: bytes,
    *,
    dir_mode: int = DEFAULT_PRIVATE_DIR_MODE,
    file_mode: int = DEFAULT_PRIVATE_FILE_MODE,
    prefix: str = ".tmp-",
    suffix: str = ".tmp",
) -> None:
    """Atomically write raw bytes to ``path`` without following symlinks or junctions."""
    ensure_private_dir(path.parent, mode=dir_mode)
    if is_symlink_or_junction(path):
        raise OSError(errno.ELOOP, "Refusing symlinked target file", str(path))
    if path.exists() and path.is_dir():
        raise IsADirectoryError(errno.EISDIR, "Target path is a directory", str(path))

    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=suffix)
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, file_mode)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(content)
        replace_file_with_retry(tmp_path, path)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            if tmp_path.exists() or is_symlink_or_junction(tmp_path):
                tmp_path.unlink(missing_ok=True)


def atomic_write_text(
    path: Path,
    content: str,
    *,
    dir_mode: int = DEFAULT_PRIVATE_DIR_MODE,
    file_mode: int = DEFAULT_PRIVATE_FILE_MODE,
    prefix: str = ".tmp-",
    suffix: str = ".tmp",
    encoding: str = "utf-8",
) -> None:
    """Atomically write UTF-8 text to ``path`` without following symlinks."""
    atomic_write_bytes(
        path,
        content.encode(encoding),
        dir_mode=dir_mode,
        file_mode=file_mode,
        prefix=prefix,
        suffix=suffix,
    )


def read_regular_file_bytes(path: Path, *, max_bytes: int) -> tuple[bytes, os.stat_result]:
    """Read a regular non-symlink file up to ``max_bytes`` without blocking on FIFOs."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")

    if not hasattr(os, "O_NOFOLLOW") and is_symlink_or_junction(path):
        raise OSError(errno.ELOOP, "Refusing symlinked file", str(path))

    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Not a regular file", str(path))
        if st.st_size > max_bytes:
            raise OSError(errno.EFBIG, f"File exceeds {max_bytes} byte limit", str(path))

        chunks: list[bytes] = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)

        if total > max_bytes:
            raise OSError(errno.EFBIG, f"File exceeds {max_bytes} byte limit", str(path))
        return b"".join(chunks), st
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def read_regular_file_text(
    path: Path,
    *,
    max_bytes: int,
    encoding: str = "utf-8",
) -> tuple[str, os.stat_result]:
    """Read and decode a regular non-symlink file up to ``max_bytes``."""
    raw, st = read_regular_file_bytes(path, max_bytes=max_bytes)
    return raw.decode(encoding), st


def _try_acquire_fd_lock(fd: int) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return False
            raise
    if msvcrt is not None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                return False
            raise
    return True  # pragma: no cover - unsupported platform fallback


def _release_fd_lock(fd: int) -> None:
    if fcntl is not None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def advisory_file_lock(
    lock_path: Path,
    *,
    timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_LOCK_POLL_INTERVAL_S,
    dir_mode: int = DEFAULT_PRIVATE_DIR_MODE,
    file_mode: int = DEFAULT_PRIVATE_FILE_MODE,
) -> Iterator[None]:
    """Acquire a bounded cross-process advisory exclusive lock on ``lock_path``."""
    ensure_private_dir(lock_path.parent, mode=dir_mode)
    if is_symlink_or_junction(lock_path):
        raise OSError(errno.ELOOP, "Refusing symlinked lock file", str(lock_path))

    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC

    fd = os.open(lock_path, flags, file_mode)
    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Lock path is not a regular file", str(lock_path))
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.fchmod(fd, file_mode)

        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            if _try_acquire_fd_lock(fd):
                locked = True
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring file lock: {lock_path}")
            time.sleep(poll_interval_s)

        yield
    finally:
        if locked:
            _release_fd_lock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)
