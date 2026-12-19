from __future__ import annotations

import errno
import multiprocessing
import os
import stat
import time
from pathlib import Path

import pytest

from deskpet.fs_safety import (
    advisory_file_lock,
    atomic_write_text,
    ensure_private_dir,
    ensure_safe_parent_dir,
    is_symlink_or_junction,
    read_regular_file_text,
)


def _increment_counter_worker(lock_path_str: str, counter_path_str: str) -> None:
    lock_path = Path(lock_path_str)
    counter_path = Path(counter_path_str)
    with advisory_file_lock(lock_path, timeout_s=5.0):
        current = int(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else 0
        time.sleep(0.002)
        atomic_write_text(counter_path, str(current + 1))


def _hold_lock_worker(lock_path_str: str, ready_event, release_event) -> None:
    with advisory_file_lock(Path(lock_path_str), timeout_s=2.0):
        ready_event.set()
        release_event.wait(timeout=5.0)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions check")
def test_ensure_private_dir_enforces_0o700_under_0o022_umask(tmp_path: Path):
    target = tmp_path / "nested" / ".deskpet"
    old_umask = os.umask(0o022)
    try:
        ensure_private_dir(target, mode=0o700)
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700


def test_ensure_private_dir_rejects_symlink_and_symlinked_ancestor(tmp_path: Path):
    real_dir = tmp_path / "real"
    (real_dir / "existing_nested").mkdir(parents=True)
    sym_dir = tmp_path / "sym"
    try:
        os.symlink(real_dir, sym_dir, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    with pytest.raises(OSError):
        ensure_private_dir(sym_dir)

    with pytest.raises(OSError):
        ensure_private_dir(sym_dir / "nested")

    with pytest.raises(OSError):
        ensure_private_dir(sym_dir / "existing_nested")


def test_atomic_write_text_enforces_0o600_and_rejects_symlinks(tmp_path: Path):
    state_dir = tmp_path / "private"
    target = state_dir / "state.json"

    if os.name == "posix":
        old_umask = os.umask(0o022)
        try:
            atomic_write_text(target, '{"ok": true}')
        finally:
            os.umask(old_umask)
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    else:
        atomic_write_text(target, '{"ok": true}')

    assert target.read_text(encoding="utf-8") == '{"ok": true}'

    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    sym_file = state_dir / "link.json"
    try:
        os.symlink(outside, sym_file)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    with pytest.raises(OSError):
        atomic_write_text(sym_file, "overwrite")
    assert outside.read_text(encoding="utf-8") == "keep"


def test_read_regular_file_text_enforces_type_symlink_and_size_caps(tmp_path: Path):
    regular = tmp_path / "exact.txt"
    regular.write_text("abcd", encoding="utf-8")
    content, st = read_regular_file_text(regular, max_bytes=4)
    assert content == "abcd"
    assert st.st_size == 4

    oversized = tmp_path / "too_big.txt"
    oversized.write_text("abcde", encoding="utf-8")
    with pytest.raises(OSError) as exc_info:
        read_regular_file_text(oversized, max_bytes=4)
    assert exc_info.value.errno == errno.EFBIG

    sym = tmp_path / "link.txt"
    try:
        os.symlink(regular, sym)
    except OSError:
        sym = None
    if sym is not None:
        with pytest.raises(OSError):
            read_regular_file_text(sym, max_bytes=16)

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.fifo"
        os.mkfifo(fifo)
        start = time.monotonic()
        with pytest.raises(OSError):
            read_regular_file_text(fifo, max_bytes=16)
        assert time.monotonic() - start < 1.0


def test_advisory_file_lock_serializes_multiprocess_updates_without_loss(tmp_path: Path):
    lock_path = tmp_path / ".deskpet" / ".state.lock"
    counter_path = tmp_path / ".deskpet" / "counter.txt"
    ctx = multiprocessing.get_context("spawn")
    workers = 25
    procs = [
        ctx.Process(
            target=_increment_counter_worker,
            args=(str(lock_path), str(counter_path)),
        )
        for _ in range(workers)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=15)
        assert proc.exitcode == 0

    assert int(counter_path.read_text(encoding="utf-8")) == workers


def test_advisory_file_lock_times_out_when_lock_is_held(tmp_path: Path):
    lock_path = tmp_path / ".deskpet" / ".state.lock"
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_lock_worker, args=(str(lock_path), ready, release))
    holder.start()
    try:
        assert ready.wait(timeout=5.0)
        start = time.monotonic()
        with pytest.raises(TimeoutError), advisory_file_lock(lock_path, timeout_s=0.05):
            pass
        assert time.monotonic() - start < 1.0
    finally:
        release.set()
        holder.join(timeout=5.0)
        assert holder.exitcode == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions check")
def test_ensure_private_dir_tightens_existing_0o755_dir_without_altering_parent(tmp_path: Path):
    parent = tmp_path / "outer"
    parent.mkdir(mode=0o755)
    os.chmod(parent, 0o755)  # noqa: S103 - intentionally permissive before tightening check
    target = parent / ".deskpet"
    target.mkdir(mode=0o755)
    os.chmod(target, 0o755)  # noqa: S103 - intentionally permissive before tightening check

    ensure_private_dir(target, mode=0o700)

    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755


def test_ensure_private_dir_and_atomic_write_reject_existing_child_under_symlink_or_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    real_dir = tmp_path / "real"
    existing_child = real_dir / "existing"
    existing_child.mkdir(parents=True)

    sym_parent = tmp_path / "sym_parent"
    try:
        os.symlink(real_dir, sym_parent, target_is_directory=True)
    except OSError:
        sym_parent = None

    if sym_parent is not None:
        with pytest.raises(OSError) as exc_info:
            ensure_private_dir(sym_parent / "existing")
        assert exc_info.value.errno == errno.ELOOP

        with pytest.raises(OSError) as write_exc:
            atomic_write_text(sym_parent / "existing" / "state.json", "{}")
        assert write_exc.value.errno == errno.ELOOP
        assert not (existing_child / "state.json").exists()

    # Mocked Windows junction detection on both target and ancestor
    junction_dir = tmp_path / "junction_dir"
    junction_child = junction_dir / "child"
    junction_child.mkdir(parents=True)
    monkeypatch.setattr(
        Path,
        "is_junction",
        lambda self: self == junction_dir,
        raising=False,
    )
    assert is_symlink_or_junction(junction_dir) is True
    assert is_symlink_or_junction(real_dir) is False

    with pytest.raises(OSError) as j_exc:
        ensure_private_dir(junction_dir)
    assert j_exc.value.errno == errno.ELOOP

    with pytest.raises(OSError) as j_child_exc:
        ensure_private_dir(junction_child)
    assert j_child_exc.value.errno == errno.ELOOP


def test_allowed_system_symlink_permits_macos_var(monkeypatch: pytest.MonkeyPatch):
    from deskpet import fs_safety

    monkeypatch.setattr(fs_safety.sys, "platform", "darwin")
    real_resolve = Path.resolve

    def fake_resolve(self: Path, *args, **kwargs) -> Path:
        if self == Path("/var"):
            return Path("/private/var")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    assert fs_safety._is_allowed_system_symlink(Path("/var")) is True
    assert fs_safety._is_allowed_system_symlink(Path("/custom")) is False


def test_verify_and_harden_existing_dir_handles_symlink_non_dir_and_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from types import SimpleNamespace

    from deskpet import fs_safety

    target_dir = tmp_path / "dir"
    target_dir.mkdir()
    regular_file = tmp_path / "file.txt"
    regular_file.write_text("hi", encoding="utf-8")

    # Symlink rejection inside _verify_and_harden_existing_dir
    monkeypatch.setattr(fs_safety, "is_symlink_or_junction", lambda p: p == target_dir)
    with pytest.raises(OSError) as sym_exc:
        fs_safety._verify_and_harden_existing_dir(target_dir, 0o700)
    assert sym_exc.value.errno == errno.ELOOP
    monkeypatch.undo()

    # Non-directory fstat check on POSIX
    if os.name == "posix":
        monkeypatch.setattr(
            fs_safety.os,
            "fstat",
            lambda _fd: SimpleNamespace(st_mode=stat.S_IFREG | 0o600),
        )
        with pytest.raises(NotADirectoryError):
            fs_safety._verify_and_harden_existing_dir(target_dir, 0o700)
        monkeypatch.undo()

    # Non-POSIX (Windows) lstat branch
    monkeypatch.setattr(fs_safety.os, "name", "nt")
    fs_safety._verify_and_harden_existing_dir(target_dir, 0o700)
    with pytest.raises(NotADirectoryError):
        fs_safety._verify_and_harden_existing_dir(regular_file, 0o700)


def test_ensure_private_dir_handles_non_dir_parent_symlink_race_and_mkdir_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import fs_safety

    # Existing non-directory ancestor
    blocker = tmp_path / "blocker.txt"
    blocker.write_text("not a dir", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        ensure_private_dir(blocker / "nested")

    # FileExistsError race during os.mkdir
    raced_dir = tmp_path / "raced"
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777):
        real_mkdir(path, mode)
        raise FileExistsError(errno.EEXIST, "already exists", str(path))

    monkeypatch.setattr(fs_safety.os, "mkdir", racing_mkdir)
    ensure_private_dir(raced_dir, mode=0o700)
    assert raced_dir.is_dir()
    monkeypatch.undo()

    # Symlinked parent appearing after reject_symlink_ancestors
    sym_parent = tmp_path / "sym_race_parent"
    sym_parent.mkdir()
    monkeypatch.setattr(fs_safety, "reject_symlink_ancestors", lambda _p: None)
    monkeypatch.setattr(fs_safety, "is_symlink_or_junction", lambda p: p == sym_parent)
    with pytest.raises(OSError) as exc_info:
        ensure_private_dir(sym_parent / "child")
    assert exc_info.value.errno == errno.ELOOP


def test_replace_file_with_retry_retries_permission_error_and_rejects_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import fs_safety

    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("new", encoding="utf-8")

    # Rejects symlinked dst
    monkeypatch.setattr(fs_safety, "is_symlink_or_junction", lambda p: p == dst)
    with pytest.raises(OSError) as sym_exc:
        fs_safety.replace_file_with_retry(src, dst)
    assert sym_exc.value.errno == errno.ELOOP
    monkeypatch.undo()

    # Succeeds after transient PermissionError retries
    monkeypatch.setattr(fs_safety.time, "sleep", lambda _s: None)
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(s, d):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError("file locked")
        return real_replace(s, d)

    monkeypatch.setattr(fs_safety.os, "replace", flaky_replace)
    fs_safety.replace_file_with_retry(src, dst)
    assert attempts["count"] == 3
    assert dst.read_text(encoding="utf-8") == "new"

    # Re-raises PermissionError after exhausting retries
    src2 = tmp_path / "src2.txt"
    src2.write_text("newer", encoding="utf-8")
    monkeypatch.setattr(
        fs_safety.os,
        "replace",
        lambda _s, _d: (_ for _ in ()).throw(PermissionError("still locked")),
    )
    with pytest.raises(PermissionError):
        fs_safety.replace_file_with_retry(src2, dst)


def test_atomic_write_text_rejects_directory_and_cleans_up_temp_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import fs_safety

    target_dir = tmp_path / "target_dir"
    target_dir.mkdir()
    with pytest.raises(IsADirectoryError):
        atomic_write_text(target_dir, "data")

    # Cleans up temporary file when replace fails
    work_dir = tmp_path / "work"
    target_file = work_dir / "state.json"
    monkeypatch.setattr(
        fs_safety,
        "replace_file_with_retry",
        lambda _s, _d: (_ for _ in ()).throw(PermissionError("locked")),
    )
    with pytest.raises(PermissionError):
        atomic_write_text(target_file, "{}")
    assert list(work_dir.glob(".tmp-*")) == []
    monkeypatch.undo()

    # Closes raw fd and unlinks temp file if fchmod fails before fdopen
    if os.name == "posix":
        monkeypatch.setattr(
            fs_safety.os,
            "fchmod",
            lambda _fd, _mode: (_ for _ in ()).throw(OSError(errno.EPERM, "denied")),
        )
        with pytest.raises(OSError):
            atomic_write_text(work_dir / "state2.json", "{}")
        assert list(work_dir.glob(".tmp-*")) == []


def test_read_regular_file_bytes_rejects_negative_limit_nofollow_fallback_and_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from types import SimpleNamespace

    from deskpet import fs_safety

    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"0123456789")

    with pytest.raises(ValueError, match="non-negative"):
        fs_safety.read_regular_file_bytes(sample, max_bytes=-1)

    # Fallback symlink check when O_NOFOLLOW is unavailable
    monkeypatch.delattr(fs_safety.os, "O_NOFOLLOW", raising=False)
    monkeypatch.setattr(fs_safety, "is_symlink_or_junction", lambda p: p == sample)
    with pytest.raises(OSError) as sym_exc:
        fs_safety.read_regular_file_bytes(sample, max_bytes=16)
    assert sym_exc.value.errno == errno.ELOOP
    monkeypatch.undo()

    # File growing past max_bytes between fstat and read loop
    monkeypatch.setattr(
        fs_safety.os,
        "fstat",
        lambda _fd: SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_size=2),
    )
    with pytest.raises(OSError) as grow_exc:
        fs_safety.read_regular_file_bytes(sample, max_bytes=4)
    assert grow_exc.value.errno == errno.EFBIG


def test_advisory_file_lock_error_and_msvcrt_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from types import SimpleNamespace

    from deskpet import fs_safety

    # fcntl error branches
    class FakeFcntl:
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        def __init__(self, exc: Exception | None = None):
            self.exc = exc

        def flock(self, _fd, _flags):
            if self.exc is not None:
                raise self.exc

    monkeypatch.setattr(fs_safety, "fcntl", FakeFcntl(BlockingIOError()))
    assert fs_safety._try_acquire_fd_lock(1) is False

    monkeypatch.setattr(fs_safety, "fcntl", FakeFcntl(OSError(errno.EACCES, "busy")))
    assert fs_safety._try_acquire_fd_lock(1) is False

    monkeypatch.setattr(fs_safety, "fcntl", FakeFcntl(OSError(errno.EBADF, "bad fd")))
    with pytest.raises(OSError) as bad_fcntl:
        fs_safety._try_acquire_fd_lock(1)
    assert bad_fcntl.value.errno == errno.EBADF

    # msvcrt lock/unlock/error branches
    calls: list[tuple[int, int, int]] = []

    class FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        def __init__(self, exc: Exception | None = None):
            self.exc = exc

        def locking(self, fd, mode, nbytes):
            calls.append((fd, mode, nbytes))
            if self.exc is not None:
                raise self.exc

    monkeypatch.setattr(fs_safety, "fcntl", None)
    monkeypatch.setattr(fs_safety.os, "lseek", lambda _fd, _pos, _how: 0)

    monkeypatch.setattr(fs_safety, "msvcrt", FakeMsvcrt())
    assert fs_safety._try_acquire_fd_lock(7) is True
    fs_safety._release_fd_lock(7)
    assert calls == [(7, FakeMsvcrt.LK_NBLCK, 1), (7, FakeMsvcrt.LK_UNLCK, 1)]

    monkeypatch.setattr(fs_safety, "msvcrt", FakeMsvcrt(OSError(errno.EACCES, "locked")))
    assert fs_safety._try_acquire_fd_lock(7) is False

    monkeypatch.setattr(fs_safety, "msvcrt", FakeMsvcrt(OSError(errno.EBADF, "bad fd")))
    with pytest.raises(OSError) as bad_msvcrt:
        fs_safety._try_acquire_fd_lock(7)
    assert bad_msvcrt.value.errno == errno.EBADF
    monkeypatch.undo()

    # advisory_file_lock symlink and non-regular file guards
    lock_path = tmp_path / "locks" / ".state.lock"
    monkeypatch.setattr(fs_safety, "is_symlink_or_junction", lambda p: p == lock_path)
    with pytest.raises(OSError) as sym_lock, advisory_file_lock(lock_path):
        pass
    assert sym_lock.value.errno == errno.ELOOP
    monkeypatch.undo()

    real_fstat = os.fstat

    def non_regular_lock_fstat(fd: int):
        st = real_fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            return st
        return SimpleNamespace(st_mode=stat.S_IFIFO | 0o600)

    monkeypatch.setattr(fs_safety.os, "fstat", non_regular_lock_fstat)
    try:
        with pytest.raises(OSError) as nonreg_lock, advisory_file_lock(lock_path):
            pass
        assert nonreg_lock.value.errno == errno.EINVAL
    finally:
        monkeypatch.undo()


def test_ensure_safe_parent_dir_preserves_existing_mode_and_creates_nested_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import fs_safety

    existing = tmp_path / "existing_parent"
    existing.mkdir()
    if os.name == "posix":
        os.chmod(existing, 0o755)  # noqa: S103 - intentionally testing preserved 0o755 parent mode
        monkeypatch.setattr(
            fs_safety.os,
            "fchmod",
            lambda _fd, _mode: (_ for _ in ()).throw(PermissionError(errno.EPERM, "denied")),
        )
        monkeypatch.setattr(
            fs_safety.os,
            "chmod",
            lambda _p, _mode: (_ for _ in ()).throw(PermissionError(errno.EPERM, "denied")),
        )

    ensure_safe_parent_dir(existing)
    if os.name == "posix":
        assert stat.S_IMODE(existing.stat().st_mode) == 0o755

    nested = tmp_path / "a" / "b" / "c"
    if os.name == "posix":
        old_umask = os.umask(0o022)
        try:
            ensure_safe_parent_dir(nested)
        finally:
            os.umask(old_umask)
        assert nested.is_dir()
        assert stat.S_IMODE(nested.stat().st_mode) == 0o755
        assert stat.S_IMODE(nested.parent.stat().st_mode) == 0o755
    else:
        ensure_safe_parent_dir(nested)
        assert nested.is_dir()

    # FileExistsError race during os.mkdir re-verifies without chmodding
    raced_dir = tmp_path / "raced_parent"
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777):
        real_mkdir(path, mode)
        raise FileExistsError(errno.EEXIST, "already exists", str(path))

    monkeypatch.setattr(fs_safety.os, "mkdir", racing_mkdir)
    ensure_safe_parent_dir(raced_dir)
    assert raced_dir.is_dir()


def test_ensure_safe_parent_dir_rejects_non_dir_symlinks_and_junctions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import fs_safety

    blocker = tmp_path / "blocker.txt"
    blocker.write_text("not a dir", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        ensure_safe_parent_dir(blocker)

    with pytest.raises(NotADirectoryError):
        ensure_safe_parent_dir(blocker / "nested")

    real_dir = tmp_path / "real"
    (real_dir / "existing").mkdir(parents=True)
    sym_dir = tmp_path / "sym"
    try:
        os.symlink(real_dir, sym_dir, target_is_directory=True)
    except OSError:
        sym_dir = None

    if sym_dir is not None:
        for candidate in (sym_dir, sym_dir / "nested", sym_dir / "existing"):
            with pytest.raises(OSError) as sym_exc:
                ensure_safe_parent_dir(candidate)
            assert sym_exc.value.errno == errno.ELOOP

    # Symlinked parent appearing after reject_symlink_ancestors
    sym_race_parent = tmp_path / "sym_race_parent"
    sym_race_parent.mkdir()
    monkeypatch.setattr(fs_safety, "reject_symlink_ancestors", lambda _p: None)
    monkeypatch.setattr(fs_safety, "is_symlink_or_junction", lambda p: p == sym_race_parent)
    with pytest.raises(OSError) as race_exc:
        ensure_safe_parent_dir(sym_race_parent / "child")
    assert race_exc.value.errno == errno.ELOOP
    monkeypatch.undo()

    # Mocked Windows junction detection on both target and ancestor
    junction_dir = tmp_path / "junction_parent"
    junction_child = junction_dir / "child"
    junction_child.mkdir(parents=True)
    monkeypatch.setattr(
        Path,
        "is_junction",
        lambda self: self == junction_dir,
        raising=False,
    )
    with pytest.raises(OSError) as j_exc:
        ensure_safe_parent_dir(junction_dir)
    assert j_exc.value.errno == errno.ELOOP

    with pytest.raises(OSError) as j_child_exc:
        ensure_safe_parent_dir(junction_child)
    assert j_child_exc.value.errno == errno.ELOOP


def test_ensure_safe_parent_dir_allows_macos_system_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import fs_safety

    real_target = tmp_path / "private_tmp"
    real_target.mkdir()
    sym_tmp = tmp_path / "tmp_link"
    try:
        os.symlink(real_target, sym_tmp, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    monkeypatch.setattr(fs_safety, "_is_allowed_system_symlink", lambda p: p == sym_tmp)
    ensure_safe_parent_dir(sym_tmp)
