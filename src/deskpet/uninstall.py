"""Safe, idempotent Antigravity plugin and state uninstaller."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from deskpet.fs_safety import is_symlink_or_junction, read_regular_file_text
from deskpet.hooks import default_bridge_token_file
from deskpet.models import MAX_MANIFEST_BYTES


def post_bridge(
    port: int,
    path: str,
    payload: dict,
    *,
    timeout_s: float = 0.3,
    token: str | None = None,
    token_file: Path | None = None,
) -> bool:
    """Lazy proxy to deskpet.bridge.post_bridge to keep CLI startup fast."""
    from deskpet.bridge import post_bridge as _post_bridge

    return _post_bridge(
        port,
        path,
        payload,
        timeout_s=timeout_s,
        token=token,
        token_file=token_file,
    )


_RETRY_ATTEMPTS = 3
_RETRY_DELAY_S = 0.1


@dataclass(frozen=True)
class UninstallReport:
    """Outcome summary produced by uninstall_plugin()."""

    target: Path
    removed: list[Path] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    bridge_stopped: bool = False
    refused_reason: str | None = None

    @property
    def exit_code(self) -> int:
        if self.refused_reason:
            return 1
        if self.skipped:
            return 2
        return 0


def verify_plugin_ownership(target_dir: Path) -> str | None:
    """Return an error reason if ``target_dir`` is not a deskpet-owned plugin directory."""
    if is_symlink_or_junction(target_dir):
        return f"Refusing to remove symlinked directory: {target_dir}"
    if not target_dir.is_dir():
        return f"Target is not a directory: {target_dir}"
    manifest_path = target_dir / "plugin.json"
    if is_symlink_or_junction(manifest_path):
        return f"Refusing to remove {target_dir}: missing deskpet plugin.json"
    try:
        raw_text, _st = read_regular_file_text(manifest_path, max_bytes=MAX_MANIFEST_BYTES)
        data = json.loads(raw_text)
    except FileNotFoundError:
        return f"Refusing to remove {target_dir}: missing deskpet plugin.json"
    except (OSError, ValueError, RecursionError) as exc:
        return f"Refusing to remove {target_dir}: unreadable plugin.json ({exc})"
    if not isinstance(data, dict) or data.get("name") != "deskpet":
        return f"Refusing to remove {target_dir}: plugin.json is not owned by deskpet"
    return None


_verify_ownership = verify_plugin_ownership


def _unlink_symlink_or_junction(path: Path) -> None:
    if hasattr(path, "is_junction") and path.is_junction():
        path.rmdir()
    else:
        path.unlink(missing_ok=True)


def _add_owner_write_bit(path: Path | str) -> None:
    p = Path(path)
    if is_symlink_or_junction(p):
        return
    st = os.lstat(p)
    if stat.S_ISLNK(st.st_mode):
        return
    current_mode = stat.S_IMODE(st.st_mode)
    extra_bits = (
        stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR if stat.S_ISDIR(st.st_mode) else stat.S_IWUSR
    )
    new_mode = current_mode | extra_bits
    if new_mode != current_mode:
        os.chmod(p, new_mode)


def _restore_parent_dir_perms(path: Path, resolved_root: Path | None) -> None:
    if resolved_root is None:
        return
    parent = path.parent
    if is_symlink_or_junction(parent):
        return
    if not parent.resolve().is_relative_to(resolved_root):
        return
    _add_owner_write_bit(parent)


def _clear_readonly(func, path: str, exc: BaseException) -> None:
    if not isinstance(exc, PermissionError):
        raise exc
    with contextlib.suppress(OSError):
        _add_owner_write_bit(path)
    parent = os.path.dirname(path)
    if parent:
        with contextlib.suppress(OSError):
            _add_owner_write_bit(parent)
    func(path)


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _unlink_nested_symlinks(root: Path) -> None:
    _add_owner_write_bit(root)
    for dirpath, dirnames, filenames in os.walk(
        root,
        topdown=True,
        followlinks=False,
        onerror=_raise_walk_error,
    ):
        current = Path(dirpath)
        _add_owner_write_bit(current)
        kept_dirs: list[str] = []
        for dname in dirnames:
            candidate = current / dname
            if is_symlink_or_junction(candidate):
                _unlink_symlink_or_junction(candidate)
            else:
                _add_owner_write_bit(candidate)
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in filenames:
            candidate = current / fname
            if is_symlink_or_junction(candidate):
                _unlink_symlink_or_junction(candidate)


def _remove_file_with_retry(
    path: Path,
    resolved_root: Path | None,
    removed: list[Path],
    skipped: list[tuple[Path, str]],
) -> None:
    if not path.exists() and not is_symlink_or_junction(path):
        return
    if is_symlink_or_junction(path):
        try:
            _unlink_symlink_or_junction(path)
            removed.append(path)
        except PermissionError:
            with contextlib.suppress(OSError):
                _restore_parent_dir_perms(path, resolved_root)
            try:
                _unlink_symlink_or_junction(path)
                removed.append(path)
            except OSError as retry_exc:
                skipped.append((path, str(retry_exc)))
        except OSError as exc:
            skipped.append((path, str(exc)))
        return
    if resolved_root is not None and not path.resolve().is_relative_to(resolved_root):
        skipped.append((path, "Path escapes target plugin directory"))
        return

    last_exc: OSError | None = None
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            path.unlink()
            removed.append(path)
            return
        except PermissionError as exc:
            last_exc = exc
            with contextlib.suppress(OSError):
                _add_owner_write_bit(path)
            with contextlib.suppress(OSError):
                _restore_parent_dir_perms(path, resolved_root)
            try:
                path.unlink()
                removed.append(path)
                return
            except OSError as retry_exc:
                last_exc = retry_exc
            if attempt < _RETRY_ATTEMPTS - 1:
                time.sleep(_RETRY_DELAY_S)
        except OSError as exc:
            last_exc = exc
            if attempt < _RETRY_ATTEMPTS - 1:
                time.sleep(_RETRY_DELAY_S)
    skipped.append((path, str(last_exc)))


def _remove_tree_with_retry(
    path: Path,
    resolved_root: Path,
    removed: list[Path],
    skipped: list[tuple[Path, str]],
) -> None:
    if not path.exists() and not is_symlink_or_junction(path):
        return
    if is_symlink_or_junction(path):
        try:
            _unlink_symlink_or_junction(path)
            removed.append(path)
        except PermissionError:
            with contextlib.suppress(OSError):
                _restore_parent_dir_perms(path, resolved_root)
            try:
                _unlink_symlink_or_junction(path)
                removed.append(path)
            except OSError as retry_exc:
                skipped.append((path, str(retry_exc)))
        except OSError as exc:
            skipped.append((path, str(exc)))
        return
    if not path.resolve().is_relative_to(resolved_root):
        skipped.append((path, "Directory escapes target plugin directory"))
        return

    last_exc: OSError | None = None
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            _unlink_nested_symlinks(path)
            shutil.rmtree(path, onexc=_clear_readonly)
            removed.append(path)
            return
        except OSError as exc:
            last_exc = exc
            if attempt < _RETRY_ATTEMPTS - 1:
                time.sleep(_RETRY_DELAY_S)
    skipped.append((path, str(last_exc)))


def _is_ephemeral_state_entry(entry: Path) -> bool:
    if entry.suffix != ".tmp" and entry.name != ".state.lock":
        return False
    return is_symlink_or_junction(entry) or entry.is_file()


def _purge_state_dir(
    state_file: Path,
    removed: list[Path],
    skipped: list[tuple[Path, str]],
) -> None:
    parent = state_file.parent
    if not parent.is_dir() or is_symlink_or_junction(parent):
        return

    env_dir = os.environ.get("DESKPET_DATA_DIR", "").strip()
    resolved_parent = parent.resolve()
    is_owned_dir = parent.name == ".deskpet" or (
        bool(env_dir) and resolved_parent == Path(env_dir).resolve()
    )
    if not is_owned_dir:
        return

    _remove_file_with_retry(state_file, resolved_parent, removed, skipped)
    _remove_file_with_retry(
        default_bridge_token_file(state_file), resolved_parent, removed, skipped
    )

    entries = list(parent.iterdir())
    if any(not _is_ephemeral_state_entry(entry) for entry in entries):
        return
    for ephemeral_entry in entries:
        _remove_file_with_retry(ephemeral_entry, resolved_parent, removed, skipped)
    if not any(parent.iterdir()):
        try:
            parent.rmdir()
            removed.append(parent)
        except OSError as exc:
            skipped.append((parent, str(exc)))


def uninstall_plugin(
    target_dir: Path,
    *,
    purge_state: bool,
    bridge_port: int,
    state_file: Path,
) -> UninstallReport:
    """Safely remove the deskpet Antigravity plugin and optionally purge state."""
    removed: list[Path] = []
    skipped: list[tuple[Path, str]] = []

    if not target_dir.exists() and not is_symlink_or_junction(target_dir):
        if purge_state:
            _purge_state_dir(state_file, removed, skipped)
        return UninstallReport(target=target_dir, removed=removed, skipped=skipped)

    refusal = _verify_ownership(target_dir)
    if refusal is not None:
        return UninstallReport(target=target_dir, refused_reason=refusal)

    bridge_stopped = post_bridge(
        bridge_port,
        "/shutdown",
        {},
        token_file=default_bridge_token_file(state_file),
    )
    resolved_root = target_dir.resolve()

    # Remove hooks.json first so Antigravity stops firing hooks even if sidecars stay locked.
    # Keep plugin.json until all other items are removed so retries still pass ownership checks.
    ordered_names = ("hooks.json", "scripts", "sidecars")
    for name in ordered_names:
        entry = target_dir / name
        if entry.is_dir() and not is_symlink_or_junction(entry):
            _remove_tree_with_retry(entry, resolved_root, removed, skipped)
        else:
            _remove_file_with_retry(entry, resolved_root, removed, skipped)

    if target_dir.is_dir():
        for leftover in sorted(target_dir.iterdir()):
            if leftover.name == "plugin.json" or leftover.name in ordered_names:
                continue
            if leftover.is_dir() and not is_symlink_or_junction(leftover):
                _remove_tree_with_retry(leftover, resolved_root, removed, skipped)
            else:
                _remove_file_with_retry(leftover, resolved_root, removed, skipped)

        if not skipped:
            _remove_file_with_retry(target_dir / "plugin.json", resolved_root, removed, skipped)

        if not any(target_dir.iterdir()):
            try:
                target_dir.rmdir()
                removed.append(target_dir)
            except OSError as exc:
                skipped.append((target_dir, str(exc)))

    if purge_state:
        _purge_state_dir(state_file, removed, skipped)

    return UninstallReport(
        target=target_dir,
        removed=removed,
        skipped=skipped,
        bridge_stopped=bridge_stopped,
    )
