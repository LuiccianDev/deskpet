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
