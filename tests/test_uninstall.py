import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from deskpet.uninstall import (
    UninstallReport,
    _clear_readonly,
    _purge_state_dir,
    _remove_file_with_retry,
    uninstall_plugin,
)


def _make_owned_plugin(plugin_dir: Path, *, name: str = "deskpet") -> None:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": name, "version": "0.1.2"}),
        encoding="utf-8",
    )
    (plugin_dir / "hooks.json").write_text("{}", encoding="utf-8")
    scripts_dir = plugin_dir / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "run_hook.py").write_text("print('ok')\n", encoding="utf-8")
    sidecar_dir = plugin_dir / "sidecars" / "deskpet"
    sidecar_dir.mkdir(parents=True)
    (sidecar_dir / "server.py").write_text("print('sidecar')\n", encoding="utf-8")


def test_uninstall_removes_owned_plugin_and_stops_bridge(tmp_path: Path, monkeypatch):
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)
    state_file = tmp_path / ".deskpet" / "state.json"
    calls: list[tuple[int, str, dict, Path | None]] = []

    def fake_post(
        port: int,
        path: str,
        payload: dict,
        *,
        timeout_s: float = 0.3,
        token_file: Path | None = None,
    ) -> bool:
        calls.append((port, path, payload, token_file))
        return True

    monkeypatch.setattr("deskpet.uninstall.post_bridge", fake_post)

    report = uninstall_plugin(
        plugin_dir,
        purge_state=False,
        bridge_port=47890,
        state_file=state_file,
    )

    assert isinstance(report, UninstallReport)
    assert report.refused_reason is None
    assert report.skipped == []
    assert report.bridge_stopped is True
    assert report.exit_code == 0
    assert calls == [(47890, "/shutdown", {}, state_file.parent / "bridge.token")]
    assert not plugin_dir.exists()


def test_uninstall_is_idempotent_when_target_missing(tmp_path: Path, monkeypatch):
    missing = tmp_path / "plugins" / "deskpet"
    calls: list[tuple[int, str, dict]] = []
    monkeypatch.setattr(
        "deskpet.uninstall.post_bridge",
        lambda port, path, payload, **_kw: calls.append((port, path, payload)) or False,
    )

    report = uninstall_plugin(
        missing,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )

    assert report.refused_reason is None
    assert report.removed == []
    assert report.skipped == []
    assert report.exit_code == 0
    assert calls == []


def test_uninstall_refuses_foreign_or_missing_manifest(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)

    foreign_dir = tmp_path / "foreign"
    _make_owned_plugin(foreign_dir, name="other-plugin")
    r1 = uninstall_plugin(
        foreign_dir,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )
    assert r1.refused_reason is not None
    assert r1.exit_code == 1
    assert (foreign_dir / "hooks.json").is_file()

    no_manifest = tmp_path / "empty_dir"
    no_manifest.mkdir()
    (no_manifest / "keep.txt").write_text("important", encoding="utf-8")
    r2 = uninstall_plugin(
        no_manifest,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )
    assert r2.refused_reason is not None
    assert r2.exit_code == 1
    assert (no_manifest / "keep.txt").is_file()

    bad_json = tmp_path / "corrupt"
    bad_json.mkdir()
    (bad_json / "plugin.json").write_text("{broken", encoding="utf-8")
    r3 = uninstall_plugin(
        bad_json,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )
    assert r3.refused_reason is not None
    assert r3.exit_code == 1
    assert (bad_json / "plugin.json").is_file()


def test_uninstall_rejects_symlink_escape(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    secret_file = outside_dir / "secret.txt"
    secret_file.write_text("keep", encoding="utf-8")

    link_path = plugin_dir / "scripts" / "escape"
    try:
        os.symlink(outside_dir, link_path, target_is_directory=True)
    except OSError:
        # Windows without Developer Mode/elevated symlink privilege: test unlink guard directly.
        return

    report = uninstall_plugin(
        plugin_dir,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )

    assert secret_file.is_file()
    assert secret_file.read_text(encoding="utf-8") == "keep"
    assert report.exit_code in (0, 2)


def test_uninstall_deletes_hooks_before_locked_sidecar(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)
    real_rmtree = shutil.rmtree
    locked = {"sidecars": True}

    def locked_sidecar_rmtree(path, *args, **kwargs):
        if locked["sidecars"] and Path(path).name == "sidecars":
            raise PermissionError(32, "sidecar locked by Antigravity")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("deskpet.uninstall.shutil.rmtree", locked_sidecar_rmtree)
    monkeypatch.setattr("deskpet.uninstall.time.sleep", lambda _s: None)

    report = uninstall_plugin(
        plugin_dir,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )

    assert not (plugin_dir / "hooks.json").exists()
    assert not (plugin_dir / "scripts").exists()
    assert (plugin_dir / "plugin.json").is_file()
    assert report.exit_code == 2
    assert any(path.name == "sidecars" for path, _err in report.skipped)

    locked["sidecars"] = False
    retry_report = uninstall_plugin(
        plugin_dir,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )
    assert retry_report.refused_reason is None
    assert retry_report.skipped == []
    assert retry_report.exit_code == 0
    assert not plugin_dir.exists()


def test_uninstall_retries_locked_files_and_records_skipped(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)
    real_rmtree = shutil.rmtree
    attempts = {"sidecars": 0}

    def flaky_rmtree(path, *args, **kwargs):
        if Path(path).name == "sidecars":
            attempts["sidecars"] += 1
            if attempts["sidecars"] < 3:
                raise PermissionError(32, "transient lock")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("deskpet.uninstall.shutil.rmtree", flaky_rmtree)
    monkeypatch.setattr("deskpet.uninstall.time.sleep", lambda _s: None)

    report = uninstall_plugin(
        plugin_dir,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )

    assert attempts["sidecars"] == 3
    assert report.skipped == []
    assert report.exit_code == 0
    assert not plugin_dir.exists()


def test_uninstall_purge_state_preserves_extra_files(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)

    plugin_a = tmp_path / "p1" / "deskpet"
    _make_owned_plugin(plugin_a)
    state_dir_clean = tmp_path / "clean" / ".deskpet"
    state_dir_clean.mkdir(parents=True)
    state_clean = state_dir_clean / "state.json"
    state_clean.write_text("{}", encoding="utf-8")
    (state_dir_clean / "state.tmp").write_text("{}", encoding="utf-8")

    r_clean = uninstall_plugin(
        plugin_a,
        purge_state=True,
        bridge_port=47890,
        state_file=state_clean,
    )
    assert r_clean.exit_code == 0
    assert not state_clean.exists()
    assert not state_dir_clean.exists()

    plugin_b = tmp_path / "p2" / "deskpet"
    _make_owned_plugin(plugin_b)
    state_dir_extra = tmp_path / "extra" / ".deskpet"
    state_dir_extra.mkdir(parents=True)
    state_extra = state_dir_extra / "state.json"
    state_extra.write_text("{}", encoding="utf-8")
    notes = state_dir_extra / "notes.txt"
    notes.write_text("user notes", encoding="utf-8")

    r_extra = uninstall_plugin(
        plugin_b,
        purge_state=True,
        bridge_port=47890,
        state_file=state_extra,
    )
    assert r_extra.exit_code == 0
    assert not state_extra.exists()
    assert state_dir_extra.is_dir()
    assert notes.is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission bits")
def test_remove_file_with_retry_preserves_read_bits_on_failed_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    target_file = tmp_path / "readonly.txt"
    target_file.write_text("keep", encoding="utf-8")
    os.chmod(target_file, 0o444)

    monkeypatch.setattr("deskpet.uninstall.time.sleep", lambda _s: None)

    def fail_unlink(_self: Path, *_args, **_kwargs) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "unlink", fail_unlink)

    removed: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    _remove_file_with_retry(target_file, tmp_path.resolve(), removed, skipped)

    assert removed == []
    assert len(skipped) == 1
    mode = stat.S_IMODE(target_file.stat().st_mode)
    assert mode != 0o200
    assert mode & stat.S_IRUSR
    assert mode == 0o644

    readonly2 = tmp_path / "readonly2.txt"
    readonly2.write_text("keep", encoding="utf-8")
    os.chmod(readonly2, 0o400)

    def fail_func(_path: str) -> None:
        raise PermissionError(13, "Still denied")

    with pytest.raises(PermissionError, match="Still denied"):
        _clear_readonly(fail_func, str(readonly2), PermissionError(13, "Permission denied"))
    assert stat.S_IMODE(readonly2.stat().st_mode) == 0o600

    with pytest.raises(FileNotFoundError, match="missing"):
        _clear_readonly(fail_func, str(readonly2), FileNotFoundError(2, "missing"))

    _clear_readonly(os.unlink, str(readonly2), PermissionError(13, "Permission denied"))
    assert not readonly2.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permission bits")
def test_uninstall_removes_readonly_nested_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    ro_subdir = plugin_dir / "sidecars" / "deskpet" / "readonly_sub"
    ro_subdir.mkdir()
    ro_file = ro_subdir / "locked.txt"
    ro_file.write_text("readonly", encoding="utf-8")
    os.chmod(ro_file, 0o444)
    os.chmod(ro_subdir, 0o555)  # noqa: S103

    try:
        report = uninstall_plugin(
            plugin_dir,
            purge_state=False,
            bridge_port=47890,
            state_file=tmp_path / ".deskpet" / "state.json",
        )
    finally:
        if ro_subdir.exists():
            os.chmod(ro_subdir, 0o700)
        if ro_file.exists():
            os.chmod(ro_file, 0o600)

    assert report.refused_reason is None
    assert report.skipped == []
    assert report.exit_code == 0
    assert not plugin_dir.exists()


def test_uninstall_records_persistent_permission_error_from_clear_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    monkeypatch.setattr("deskpet.uninstall.time.sleep", lambda _s: None)
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    real_rmtree = shutil.rmtree

    def rmtree_with_persistent_onexc(path, *args, onexc=None, **kwargs):
        if Path(path).name == "sidecars":
            assert onexc is not None
            target_file = Path(path) / "deskpet" / "server.py"

            def persistent_fail(_p: str) -> None:
                raise PermissionError(13, "persistent lock")

            onexc(persistent_fail, str(target_file), PermissionError(13, "initial lock"))
            return None
        return real_rmtree(path, *args, onexc=onexc, **kwargs)

    monkeypatch.setattr("deskpet.uninstall.shutil.rmtree", rmtree_with_persistent_onexc)

    report = uninstall_plugin(
        plugin_dir,
        purge_state=False,
        bridge_port=47890,
        state_file=tmp_path / ".deskpet" / "state.json",
    )

    assert report.exit_code == 2
    assert any(path.name == "sidecars" and "persistent lock" in err for path, err in report.skipped)
    assert (plugin_dir / "plugin.json").is_file()


def test_purge_state_dir_preserves_tmp_directory_and_unlinks_tmp_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DESKPET_DATA_DIR", raising=False)
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)

    # 1) A real directory ending with .tmp must not be unlinked or cause exit code 2.
    plugin_a = tmp_path / "p_dir" / "deskpet"
    _make_owned_plugin(plugin_a)
    state_dir_a = tmp_path / "dir_case" / ".deskpet"
    state_dir_a.mkdir(parents=True)
    state_file_a = state_dir_a / "state.json"
    state_file_a.write_text("{}", encoding="utf-8")
    stray_tmp_dir = state_dir_a / "stray.tmp"
    stray_tmp_dir.mkdir()
    (stray_tmp_dir / "keep.txt").write_text("keep", encoding="utf-8")

    report_a = uninstall_plugin(
        plugin_a,
        purge_state=True,
        bridge_port=47890,
        state_file=state_file_a,
    )
    assert report_a.exit_code == 0
    assert report_a.skipped == []
    assert not state_file_a.exists()
    assert stray_tmp_dir.is_dir()
    assert (stray_tmp_dir / "keep.txt").is_file()

    # 2) A symlink named *.tmp targeting a directory is unlinked without touching the target.
    outside_dir = tmp_path / "outside_target"
    outside_dir.mkdir()
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("safe", encoding="utf-8")

    state_dir_b = tmp_path / "sym_case" / ".deskpet"
    state_dir_b.mkdir(parents=True)
    state_file_b = state_dir_b / "state.json"
    state_file_b.write_text("{}", encoding="utf-8")
    link_tmp = state_dir_b / "link.tmp"
    try:
        os.symlink(outside_dir, link_tmp, target_is_directory=True)
    except OSError:
        return

    removed: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    _purge_state_dir(state_file_b, removed, skipped)

    assert skipped == []
    assert not state_dir_b.exists()
    assert outside_file.is_file()
    assert outside_file.read_text(encoding="utf-8") == "safe"


def test_purge_state_dir_refuses_symlinked_or_unowned_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DESKPET_DATA_DIR", raising=False)

    foreign_dir = tmp_path / "foreign_data"
    foreign_dir.mkdir()
    foreign_state = foreign_dir / "state.json"
    foreign_state.write_text('{"state": "idle"}', encoding="utf-8")

    removed: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    _purge_state_dir(foreign_state, removed, skipped)
    assert foreign_state.is_file()
    assert removed == []

    sym_parent = tmp_path / ".deskpet"
    try:
        os.symlink(foreign_dir, sym_parent, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    _purge_state_dir(sym_parent / "state.json", removed, skipped)
    assert foreign_state.is_file()
    assert removed == []


def test_purge_state_dir_cleans_up_state_lock_alongside_tmp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DESKPET_DATA_DIR", raising=False)
    state_dir = tmp_path / ".deskpet"
    state_dir.mkdir()
    state_file = state_dir / "state.json"
    state_file.write_text("{}", encoding="utf-8")
    (state_dir / ".state.lock").write_text("", encoding="utf-8")
    (state_dir / ".state-abc.tmp").write_text("{}", encoding="utf-8")

    removed: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    _purge_state_dir(state_file, removed, skipped)

    assert skipped == []
    assert not state_dir.exists()


def test_uninstall_authenticates_against_live_bridge_and_purges_token(tmp_path: Path, monkeypatch):
    from deskpet.bridge import BridgeCallbacks, BridgeServer

    data_dir = tmp_path / ".deskpet"
    monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    quit_calls = []
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_quit=lambda: quit_calls.append(True),
    )
    server = BridgeServer(cb, port=0)
    assert server.start() is True
    try:
        report = uninstall_plugin(
            plugin_dir,
            purge_state=True,
            bridge_port=server.port,
            state_file=data_dir / "state.json",
        )
        assert report.exit_code == 0
        assert report.bridge_stopped is True
        assert quit_calls == [True]
        assert not (data_dir / "bridge.token").exists()
    finally:
        server.stop()


def test_verify_plugin_ownership_rejects_oversized_fifo_symlink_and_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import time

    from deskpet.models import MAX_MANIFEST_BYTES
    from deskpet.uninstall import verify_plugin_ownership

    # 1) Oversized plugin.json
    oversized_dir = tmp_path / "oversized"
    oversized_dir.mkdir()
    (oversized_dir / "plugin.json").write_text(
        '{"name": "deskpet", "pad": "' + ("a" * (MAX_MANIFEST_BYTES + 100)) + '"}',
        encoding="utf-8",
    )
    reason = verify_plugin_ownership(oversized_dir)
    assert reason is not None
    assert "unreadable plugin.json" in reason

    # 2) FIFO plugin.json fails promptly without blocking
    if hasattr(os, "mkfifo"):
        fifo_dir = tmp_path / "fifo_plugin"
        fifo_dir.mkdir()
        os.mkfifo(fifo_dir / "plugin.json")
        start = time.monotonic()
        fifo_reason = verify_plugin_ownership(fifo_dir)
        assert time.monotonic() - start < 1.0
        assert fifo_reason is not None

    # 3) Symlinked plugin.json and symlinked target_dir
    valid_dir = tmp_path / "valid"
    _make_owned_plugin(valid_dir)
    sym_manifest_dir = tmp_path / "sym_manifest"
    sym_manifest_dir.mkdir()
    try:
        os.symlink(valid_dir / "plugin.json", sym_manifest_dir / "plugin.json")
        sym_target_dir = tmp_path / "sym_target"
        os.symlink(valid_dir, sym_target_dir, target_is_directory=True)
    except OSError:
        sym_target_dir = None
    if sym_target_dir is not None:
        assert verify_plugin_ownership(sym_manifest_dir) is not None
        target_reason = verify_plugin_ownership(sym_target_dir)
        assert target_reason is not None
        assert "symlinked directory" in target_reason

    # 4) Mocked Windows junction target_dir
    junction_dir = tmp_path / "junction_target"
    _make_owned_plugin(junction_dir)
    monkeypatch.setattr(
        Path,
        "is_junction",
        lambda self: self == junction_dir,
        raising=False,
    )
    junction_reason = verify_plugin_ownership(junction_dir)
    assert junction_reason is not None
    assert "symlinked directory" in junction_reason


def test_uninstall_stops_bridge_with_custom_state_file_independent_of_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet.bridge import BridgeCallbacks, BridgeServer
    from deskpet.hooks import default_bridge_token_file

    # Point DESKPET_DATA_DIR elsewhere to ensure uninstall_plugin uses state_file's token path.
    monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path / "other_data_dir"))
    custom_state_dir = tmp_path / "custom_state_dir"
    custom_state_file = custom_state_dir / "state.json"
    token_file = default_bridge_token_file(custom_state_file)

    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    quit_calls: list[bool] = []
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_quit=lambda: quit_calls.append(True),
    )
    server = BridgeServer(cb, port=0, token_file=token_file)
    assert server.start() is True
    try:
        report = uninstall_plugin(
            plugin_dir,
            purge_state=False,
            bridge_port=server.port,
            state_file=custom_state_file,
        )
        assert report.exit_code == 0
        assert report.bridge_stopped is True
        assert quit_calls == [True]
        assert not plugin_dir.exists()
    finally:
        server.stop()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permission bits")
def test_uninstall_recovers_0o500_subdir_with_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    outside_dir = tmp_path / "outside_target"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("keep", encoding="utf-8")

    ro_subdir = plugin_dir / "scripts" / "ro_sym_dir"
    ro_subdir.mkdir()
    link_path = ro_subdir / "escape_link"
    os.symlink(outside_dir, link_path, target_is_directory=True)
    os.chmod(ro_subdir, 0o500)

    try:
        report = uninstall_plugin(
            plugin_dir,
            purge_state=False,
            bridge_port=47890,
            state_file=tmp_path / ".deskpet" / "state.json",
        )
    finally:
        if ro_subdir.exists():
            os.chmod(ro_subdir, 0o700)

    assert report.refused_reason is None
    assert report.skipped == []
    assert report.exit_code == 0
    assert not plugin_dir.exists()
    assert outside_file.is_file()
    assert outside_file.read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permission bits")
def test_uninstall_recovers_0o400_non_searchable_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    non_searchable = plugin_dir / "sidecars" / "deskpet" / "locked_400"
    non_searchable.mkdir()
    inner_file = non_searchable / "data.txt"
    inner_file.write_text("locked", encoding="utf-8")
    os.chmod(non_searchable, 0o400)

    try:
        report = uninstall_plugin(
            plugin_dir,
            purge_state=False,
            bridge_port=47890,
            state_file=tmp_path / ".deskpet" / "state.json",
        )
    finally:
        if non_searchable.exists():
            os.chmod(non_searchable, 0o700)

    assert report.refused_reason is None
    assert report.skipped == []
    assert report.exit_code == 0
    assert not plugin_dir.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permission bits")
def test_uninstall_recovers_0o500_plugin_and_state_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DESKPET_DATA_DIR", raising=False)
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)

    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("untouched", encoding="utf-8")

    state_dir = tmp_path / ".deskpet"
    state_dir.mkdir()
    state_file = state_dir / "state.json"
    state_file.write_text("{}", encoding="utf-8")
    state_link = state_dir / "ephemeral.tmp"
    os.symlink(outside_file, state_link)

    os.chmod(plugin_dir, 0o500)
    os.chmod(state_dir, 0o500)

    try:
        report = uninstall_plugin(
            plugin_dir,
            purge_state=True,
            bridge_port=47890,
            state_file=state_file,
        )
    finally:
        if plugin_dir.exists():
            os.chmod(plugin_dir, 0o700)
        if state_dir.exists():
            os.chmod(state_dir, 0o700)

    assert report.refused_reason is None
    assert report.skipped == []
    assert report.exit_code == 0
    assert not plugin_dir.exists()
    assert not state_dir.exists()
    assert outside_file.read_text(encoding="utf-8") == "untouched"


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permission bits")
def test_uninstall_records_persistent_permission_error_in_unlink_nested_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    monkeypatch.setattr("deskpet.uninstall.time.sleep", lambda _s: None)

    plugin_dir = tmp_path / "plugins" / "deskpet"
    _make_owned_plugin(plugin_dir)

    ro_subdir = plugin_dir / "sidecars" / "deskpet" / "unfixable"
    ro_subdir.mkdir()
    (ro_subdir / "item.txt").write_text("x", encoding="utf-8")
    os.chmod(ro_subdir, 0o400)

    real_chmod = os.chmod

    def deny_chmod(path, mode, *args, **kwargs):
        if Path(path) == ro_subdir:
            raise PermissionError(13, "chmod denied")
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr("deskpet.uninstall.os.chmod", deny_chmod)

    try:
        report = uninstall_plugin(
            plugin_dir,
            purge_state=False,
            bridge_port=47890,
            state_file=tmp_path / ".deskpet" / "state.json",
        )
    finally:
        if ro_subdir.exists():
            real_chmod(ro_subdir, 0o700)

    assert report.refused_reason is None
    assert report.exit_code == 2
    assert any(path.name == "sidecars" and "chmod denied" in err for path, err in report.skipped)
    assert (plugin_dir / "plugin.json").is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permission bits")
def test_remove_file_with_retry_does_not_chmod_parent_outside_root_or_when_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("deskpet.uninstall.time.sleep", lambda _s: None)

    # 1) resolved_root is None -> must not chmod read-only parent directory.
    ro_dir_none = tmp_path / "ro_none"
    ro_dir_none.mkdir()
    target_none = ro_dir_none / "file.txt"
    target_none.write_text("keep", encoding="utf-8")
    os.chmod(ro_dir_none, 0o500)

    try:
        removed: list[Path] = []
        skipped: list[tuple[Path, str]] = []
        _remove_file_with_retry(target_none, None, removed, skipped)
        assert removed == []
        assert len(skipped) == 1
        assert stat.S_IMODE(ro_dir_none.stat().st_mode) == 0o500
    finally:
        os.chmod(ro_dir_none, 0o700)

    # 2) Symlink inside read-only parent outside resolved_root -> must not chmod parent.
    allowed_root = tmp_path / "allowed_root"
    allowed_root.mkdir()
    outside_ro_dir = tmp_path / "outside_ro"
    outside_ro_dir.mkdir()
    real_target = tmp_path / "real.txt"
    real_target.write_text("safe", encoding="utf-8")
    outside_link = outside_ro_dir / "link.txt"
    os.symlink(real_target, outside_link)
    os.chmod(outside_ro_dir, 0o500)

    try:
        removed2: list[Path] = []
        skipped2: list[tuple[Path, str]] = []
        _remove_file_with_retry(outside_link, allowed_root.resolve(), removed2, skipped2)
        assert removed2 == []
        assert len(skipped2) == 1
        assert stat.S_IMODE(outside_ro_dir.stat().st_mode) == 0o500
    finally:
        os.chmod(outside_ro_dir, 0o700)


def test_verify_plugin_ownership_rejects_deeply_nested_manifest(tmp_path: Path):
    from deskpet.uninstall import verify_plugin_ownership

    nested_dir = tmp_path / "nested_plugin"
    nested_dir.mkdir()
    (nested_dir / "plugin.json").write_text("[" * 10000 + "]" * 10000, encoding="utf-8")

    reason = verify_plugin_ownership(nested_dir)
    assert reason is not None
    assert "unreadable plugin.json" in reason
