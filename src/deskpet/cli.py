"""Command-line interface for launching, listing, validating, and converting pets."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sys
import time
from pathlib import Path

from deskpet.fs_safety import (
    DEFAULT_PRIVATE_DIR_MODE,
    atomic_write_bytes,
    atomic_write_text,
    ensure_private_dir,
    ensure_safe_parent_dir,
    is_symlink_or_junction,
    read_regular_file_bytes,
    read_regular_file_text,
    reject_symlink_ancestors,
    replace_file_with_retry,
)
from deskpet.hooks import (
    DEFAULT_PET_ID,
    default_state_file,
    dispatch_hook_stdin,
    read_bounded_utf8_stdin,
    resolve_bridge_port,
)
from deskpet.uninstall import (
    _clear_readonly,
    _unlink_nested_symlinks,
    uninstall_plugin,
    verify_plugin_ownership,
)

_MAX_PLUGIN_FILE_BYTES = 10 * 1024 * 1024


def _read_utf8_stdin() -> str:
    return read_bounded_utf8_stdin()


def _default_plugin_src_dir() -> Path:
    bundled_plugin = Path(__file__).resolve().parent / "_bundled" / "plugin"
    if bundled_plugin.is_dir():
        return bundled_plugin
    return Path(__file__).resolve().parents[2] / "plugin"


def _default_plugin_target_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins" / "deskpet"


def _is_windows() -> bool:
    return os.name == "nt"


def _console_python_executable() -> str:
    exe = sys.executable
    if _is_windows() and exe and os.path.basename(exe).lower() == "pythonw.exe":
        console_py = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(console_py):
            return console_py
    return exe


_WINDOWS_UNSAFE_CMD_CHARS = frozenset("\"%!&|<>^;`$()'")


def _validate_windows_command_arg(value: str, label: str) -> None:
    for ch in value:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise ValueError(
                f"Invalid {label} for Windows hook command: contains control character "
                f"{ch!r}. Choose a path without control characters."
            )
        if ch in _WINDOWS_UNSAFE_CMD_CHARS:
            raise ValueError(
                f"Invalid {label} for Windows hook command: contains unsafe shell "
                f"character {ch!r}. Choose a path without cmd.exe or PowerShell metacharacters."
            )


def _format_hook_command(python_exe: str, script_path: Path, hook_port: int) -> str:
    args = [python_exe, "-S", str(script_path), "--port", str(hook_port)]
    if _is_windows():
        import subprocess

        _validate_windows_command_arg(python_exe, "Python executable path")
        _validate_windows_command_arg(str(script_path), "plugin script path")
        return subprocess.list2cmdline(args)
    import shlex

    return shlex.join(args)


def _render_hook_config(raw_text: str, command: str) -> str:
    try:
        raw = json.loads(raw_text)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid hooks.json: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError("Invalid hooks.json: top-level JSON value must be an object.")

    keys = set(raw.keys())
    foreign_keys = sorted(keys - {"deskpet"})
    if foreign_keys:
        raise ValueError(
            f"Invalid hooks.json: disallowed top-level key(s): {', '.join(foreign_keys)}"
        )
    if "deskpet" not in raw:
        raise ValueError("Invalid hooks.json: missing required 'deskpet' top-level key.")

    deskpet_hooks = raw["deskpet"]
    if not isinstance(deskpet_hooks, dict) or not deskpet_hooks:
        raise ValueError("Invalid hooks.json: 'deskpet' must be a non-empty object.")

    rewritten_count = 0
    for event_name, entries in deskpet_hooks.items():
        if not isinstance(event_name, str) or not event_name.strip():
            raise ValueError("Invalid hooks.json: hook event names must be non-empty strings.")
        if not isinstance(entries, list) or not entries:
            raise ValueError(
                f"Invalid hooks.json: event '{event_name}' must map to a non-empty list."
            )
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(
                    f"Invalid hooks.json: event '{event_name}' entries must be objects."
                )
            has_cmd = "command" in entry
            has_nested = "hooks" in entry
            if has_cmd == has_nested:
                raise ValueError(
                    f"Invalid hooks.json: event '{event_name}' entry must define either "
                    "'command' or 'hooks'."
                )
            if has_cmd:
                if not isinstance(entry["command"], str) or not entry["command"].strip():
                    raise ValueError(
                        f"Invalid hooks.json: event '{event_name}' command must be "
                        "a non-empty string."
                    )
                if "type" in entry and entry["type"] != "command":
                    raise ValueError(
                        f"Invalid hooks.json: unsupported hook type {entry['type']!r} "
                        f"in event '{event_name}'."
                    )
                entry["command"] = command
                rewritten_count += 1
            else:
                nested_hooks = entry["hooks"]
                if not isinstance(nested_hooks, list) or not nested_hooks:
                    raise ValueError(
                        f"Invalid hooks.json: event '{event_name}' nested 'hooks' must be "
                        "a non-empty list."
                    )
                for nested in nested_hooks:
                    if not isinstance(nested, dict):
                        raise ValueError(
                            f"Invalid hooks.json: event '{event_name}' nested hook "
                            "must be an object."
                        )
                    if "hooks" in nested or "command" not in nested:
                        raise ValueError(
                            f"Invalid hooks.json: event '{event_name}' nested hook "
                            "must define 'command'."
                        )
                    if not isinstance(nested["command"], str) or not nested["command"].strip():
                        raise ValueError(
                            f"Invalid hooks.json: event '{event_name}' nested command must be "
                            "a non-empty string."
                        )
                    if "type" in nested and nested["type"] != "command":
                        raise ValueError(
                            f"Invalid hooks.json: unsupported nested hook type {nested['type']!r} "
                            f"in event '{event_name}'."
                        )
                    nested["command"] = command
                    rewritten_count += 1

    if rewritten_count == 0:
        raise ValueError("Invalid hooks.json: no command entries found under 'deskpet'.")

    return json.dumps(raw, indent=2) + "\n"


def _rewrite_hook_commands(hooks_path: Path, command: str) -> None:
    if is_symlink_or_junction(hooks_path):
        raise OSError(errno.ELOOP, "Refusing symlinked hooks.json", str(hooks_path))
    raw_text, _ = read_regular_file_text(hooks_path, max_bytes=_MAX_PLUGIN_FILE_BYTES)
    rendered = _render_hook_config(raw_text, command)
    atomic_write_text(hooks_path, rendered)


def _collect_source_tree(
    src_root: Path,
    rel_prefix: Path,
    *,
    skip_pycache: bool = False,
) -> list[tuple[Path, Path]]:
    """Collect regular non-symlink files under ``src_root``, rejecting any symlinks or junctions."""
    if is_symlink_or_junction(src_root):
        raise OSError(errno.ELOOP, "Refusing symlinked source directory", str(src_root))
    if not src_root.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, "Source path is not a directory", str(src_root))

    collected: list[tuple[Path, Path]] = []
    for dirpath, dirnames, filenames in os.walk(src_root, topdown=True, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            candidate_dir = current / dname
            if is_symlink_or_junction(candidate_dir):
                raise OSError(
                    errno.ELOOP, "Refusing symlinked source directory", str(candidate_dir)
                )
            if skip_pycache and dname == "__pycache__":
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            candidate_file = current / fname
            if is_symlink_or_junction(candidate_file):
                raise OSError(errno.ELOOP, "Refusing symlinked source file", str(candidate_file))
            rel_path = rel_prefix / candidate_file.relative_to(src_root)
            collected.append((rel_path, candidate_file))
    return collected


def _preflight_destination_paths(
    target_dir: Path,
    planned_rel_paths: list[Path],
    managed_subdirs: list[Path],
) -> None:
    """Reject pre-existing symlinked/junctioned destination dirs/files or type conflicts."""
    reject_symlink_ancestors(target_dir)
    if target_dir.exists() and not target_dir.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, "Target path is not a directory", str(target_dir))

    for subdir in managed_subdirs:
        dst_subdir = target_dir / subdir
        if is_symlink_or_junction(dst_subdir):
            raise OSError(errno.ELOOP, "Refusing symlinked destination directory", str(dst_subdir))
        if dst_subdir.exists() and not dst_subdir.is_dir():
            raise NotADirectoryError(
                errno.ENOTDIR, "Destination path is not a directory", str(dst_subdir)
            )

    checked_dirs: set[Path] = set()
    for rel_path in planned_rel_paths:
        current = target_dir
        for part in rel_path.parts[:-1]:
            current = current / part
            if current in checked_dirs:
                continue
            checked_dirs.add(current)
            if is_symlink_or_junction(current):
                raise OSError(errno.ELOOP, "Refusing symlinked destination directory", str(current))
            if current.exists() and not current.is_dir():
                raise NotADirectoryError(
                    errno.ENOTDIR, "Destination path is not a directory", str(current)
                )

        dst_file = target_dir / rel_path
        if is_symlink_or_junction(dst_file):
            raise OSError(errno.ELOOP, "Refusing symlinked destination file", str(dst_file))
        if dst_file.exists() and dst_file.is_dir():
            raise IsADirectoryError(
                errno.EISDIR, "Destination file path is a directory", str(dst_file)
            )


def _remove_sidecar_dir(target_dir: Path, sidecar_dst: Path) -> None:
    if sidecar_dst.is_symlink():
        sidecar_dst.unlink()
    elif hasattr(sidecar_dst, "is_junction") and sidecar_dst.is_junction():
        sidecar_dst.rmdir()
    elif sidecar_dst.is_dir():
        import shutil

        resolved_root = target_dir.resolve()
        if not sidecar_dst.resolve().is_relative_to(resolved_root):
            raise OSError(
                errno.ELOOP,
                f"Refusing to remove sidecar outside {target_dir}",
                str(sidecar_dst),
            )
        _unlink_nested_symlinks(sidecar_dst)
        shutil.rmtree(sidecar_dst, onexc=_clear_readonly)
    else:
        sidecar_dst.unlink()


def _install_plugin(
    target_dir: Path,
    *,
    include_sidecar: bool,
    hook_port: int,
    plugin_src: Path | None = None,
    pets_dir: Path | None = None,
) -> int:
    src_dir = plugin_src if plugin_src is not None else _default_plugin_src_dir()
    if is_symlink_or_junction(src_dir):
        print(
            f"Error: Refusing to install from symlinked template directory: {src_dir}",
            file=sys.stderr,
        )
        return 1
    if not src_dir.is_dir():
        print(f"Error: Plugin template directory not found at {src_dir}", file=sys.stderr)
        return 1

    try:
        reject_symlink_ancestors(target_dir)
    except OSError as exc:
        print(f"Error: Refusing to install into symlinked path: {exc}", file=sys.stderr)
        return 1

    target_dir = Path(os.path.abspath(target_dir))

    try:
        target_exists = target_dir.exists()
    except OSError as exc:
        print(f"Error: Failed to inspect target path {target_dir}: {exc}", file=sys.stderr)
        return 1

    if target_exists:
        if not target_dir.is_dir():
            print(f"Error: Target path is not a directory: {target_dir}", file=sys.stderr)
            return 1
        try:
            has_entries = any(target_dir.iterdir())
        except OSError as exc:
            print(f"Error: Failed to inspect target directory {target_dir}: {exc}", file=sys.stderr)
            return 1
        if has_entries:
            refusal = verify_plugin_ownership(target_dir)
            if refusal is not None:
                print(f"Error: {refusal}", file=sys.stderr)
                return 1

    sidecar_dst = target_dir / "sidecars"

    python_exe = _console_python_executable()
    scripts_dst = target_dir / "scripts"
    try:
        hook_cmd = _format_hook_command(python_exe, scripts_dst / "run_hook.py", hook_port)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    import shutil

    staged_entries: list[tuple[Path, str | bytes]] = []
    managed_subdirs: list[Path] = [Path("scripts")]

    try:
        if pets_dir is not None:
            resolved_pets_dir = pets_dir.resolve()
        else:
            from deskpet.registry import default_pets_dir

            resolved_pets_dir = default_pets_dir().resolve()
        plugin_json_src = src_dir / "plugin.json"
        if is_symlink_or_junction(plugin_json_src):
            raise OSError(errno.ELOOP, "Refusing symlinked source file", str(plugin_json_src))
        plugin_json_text, _ = read_regular_file_text(
            plugin_json_src, max_bytes=_MAX_PLUGIN_FILE_BYTES
        )
        staged_entries.append((Path("plugin.json"), plugin_json_text))

        scripts_src = src_dir / "scripts"
        if is_symlink_or_junction(scripts_src):
            raise OSError(errno.ELOOP, "Refusing symlinked source directory", str(scripts_src))
        run_hook_src = scripts_src / "run_hook.py"
        if is_symlink_or_junction(run_hook_src):
            raise OSError(errno.ELOOP, "Refusing symlinked source file", str(run_hook_src))
        run_hook_text, _ = read_regular_file_text(run_hook_src, max_bytes=_MAX_PLUGIN_FILE_BYTES)
        staged_entries.append((Path("scripts") / "run_hook.py", run_hook_text))

        hooks_src = src_dir / "hooks.json"
        if is_symlink_or_junction(hooks_src):
            raise OSError(errno.ELOOP, "Refusing symlinked source file", str(hooks_src))
        hooks_raw_text, _ = read_regular_file_text(hooks_src, max_bytes=_MAX_PLUGIN_FILE_BYTES)
        hooks_rendered = _render_hook_config(hooks_raw_text, hook_cmd)

        assets_src = src_dir / "assets"
        if is_symlink_or_junction(assets_src) or assets_src.exists():
            managed_subdirs.append(Path("assets"))
            for rel_path, src_file in _collect_source_tree(assets_src, Path("assets")):
                raw_bytes, _ = read_regular_file_bytes(src_file, max_bytes=_MAX_PLUGIN_FILE_BYTES)
                staged_entries.append((rel_path, raw_bytes))

        sidecars_src = src_dir / "sidecars"
        sidecar_cfg_rel = Path("sidecars") / "deskpet" / "sidecar.json"
        if include_sidecar and (is_symlink_or_junction(sidecars_src) or sidecars_src.exists()):
            managed_subdirs.append(Path("sidecars"))
            for rel_path, src_file in _collect_source_tree(
                sidecars_src, Path("sidecars"), skip_pycache=True
            ):
                if rel_path == sidecar_cfg_rel:
                    cfg_text, _ = read_regular_file_text(src_file, max_bytes=_MAX_PLUGIN_FILE_BYTES)
                    try:
                        cfg = json.loads(cfg_text)
                    except (ValueError, RecursionError) as exc:
                        raise ValueError(f"Invalid sidecar.json: {exc}") from exc
                    if not isinstance(cfg, dict):
                        raise ValueError(
                            "Invalid sidecar.json: top-level JSON value must be an object."
                        )
                    cfg["command"] = python_exe
                    cfg["args"] = [str(sidecar_dst / "deskpet" / "server.py")]
                    sidecar_env = {
                        "DESKPET_PORT": str(hook_port),
                        "DESKPET_PETS_DIR": str(resolved_pets_dir),
                    }
                    raw_data_dir = os.environ.get("DESKPET_DATA_DIR", "").strip()
                    if raw_data_dir:
                        sidecar_env["DESKPET_DATA_DIR"] = raw_data_dir
                    cfg["env"] = sidecar_env
                    staged_entries.append((rel_path, json.dumps(cfg, indent=2) + "\n"))
                else:
                    raw_bytes, _ = read_regular_file_bytes(
                        src_file, max_bytes=_MAX_PLUGIN_FILE_BYTES
                    )
                    staged_entries.append((rel_path, raw_bytes))

        # Commit hooks.json last so Antigravity never observes active hooks before scripts exist.
        staged_entries.append((Path("hooks.json"), hooks_rendered))

        _preflight_destination_paths(
            target_dir,
            [rel_path for rel_path, _ in staged_entries],
            managed_subdirs,
        )
    except (OSError, ValueError, RecursionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    stage_dir: Path | None = None
    try:
        import tempfile

        ensure_safe_parent_dir(target_dir.parent)
        stage_dir = Path(tempfile.mkdtemp(dir=target_dir.parent, prefix=".deskpet-stage-"))
        if os.name == "posix":
            os.chmod(stage_dir, DEFAULT_PRIVATE_DIR_MODE)

        for rel_path, payload in staged_entries:
            staged_path = stage_dir / rel_path
            ensure_private_dir(staged_path.parent, mode=DEFAULT_PRIVATE_DIR_MODE)
            if isinstance(payload, str):
                atomic_write_text(staged_path, payload)
            else:
                atomic_write_bytes(staged_path, payload)

        if not target_dir.exists() and not is_symlink_or_junction(target_dir):
            for attempt in range(3):
                if is_symlink_or_junction(target_dir):
                    raise OSError(
                        errno.ELOOP, "Refusing symlinked target directory", str(target_dir)
                    )
                try:
                    os.replace(stage_dir, target_dir)
                    stage_dir = None
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.01)
        else:
            ensure_private_dir(target_dir, mode=DEFAULT_PRIVATE_DIR_MODE)
            for rel_path, _ in staged_entries:
                dst_path = target_dir / rel_path
                ensure_private_dir(dst_path.parent, mode=DEFAULT_PRIVATE_DIR_MODE)
                replace_file_with_retry(stage_dir / rel_path, dst_path)

            if not include_sidecar and (
                is_symlink_or_junction(sidecar_dst) or sidecar_dst.exists()
            ):
                _remove_sidecar_dir(target_dir, sidecar_dst)
    except (OSError, shutil.Error) as exc:
        print(f"Error: Failed to install plugin at {target_dir}: {exc}", file=sys.stderr)
        return 1
    finally:
        if stage_dir is not None and (stage_dir.exists() or is_symlink_or_junction(stage_dir)):
            with contextlib.suppress(OSError):
                shutil.rmtree(stage_dir, onexc=_clear_readonly)

    print(f"Installed deskpet plugin at {target_dir}")
    return 0


def _parse_tolerance(value: str) -> int:
    import argparse

    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid tolerance value {value!r}: must be an integer between 0 and 255"
        ) from exc
    if not 0 <= parsed <= 255:
        raise argparse.ArgumentTypeError(
            f"invalid tolerance value {parsed}: must be between 0 and 255"
        )
    return parsed


def _build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="deskpet",
        description="Lightweight PySide6 desktop pet companion.",
    )
    parser.add_argument(
        "--pets-dir",
        type=Path,
        default=None,
        help="Directory containing pet packs (default: DESKPET_PETS_DIR or bundled pets).",
    )
    parser.add_argument(
        "--pet",
        default=None,
        help="Pet id to show on startup (default: ryu-chan or first available).",
    )
    parser.add_argument(
        "--no-auto",
        action="store_true",
        help="Disable autonomous walking and mood transitions.",
    )
    parser.add_argument(
        "--hook-port",
        type=int,
        default=None,
        help="Loopback HTTP bridge port (default: DESKPET_PORT or 47890).",
    )
    parser.add_argument(
        "--no-bridge",
        action="store_true",
        help="Disable the local HTTP hook receiver when launching the pet.",
    )

    sub = parser.add_subparsers(dest="command")
    sub.add_parser("list", help="List discovered pet packs.")
    sub.add_parser("validate", help="Validate pet manifests and spritesheet dimensions.")
    sub.add_parser("hook", help="Read an Antigravity hook JSON payload from stdin and exit 0.")

    conv = sub.add_parser("convert", help="Convert an 8x11 spritesheet into WebP assets.")
    conv.add_argument("input", type=Path, help="Input spritesheet path (.jpg, .png, .webp).")
    conv.add_argument("-o", "--out-dir", type=Path, default=Path("converted_webp"))
    conv.add_argument("--bg", choices=("auto", "black", "white", "none"), default="auto")
    conv.add_argument("--tolerance", type=_parse_tolerance, default=28)
    conv.add_argument("--no-upscale", action="store_true")
    conv.add_argument(
        "--webp-method",
        type=int,
        choices=range(7),
        default=0,
        help="WebP compression effort (0=fastest, 6=smallest; default: 0).",
    )

    inst = sub.add_parser(
        "install-plugin",
        help="Install Antigravity hooks and optional sidecar plugin.",
    )
    inst.add_argument("--target", type=Path, default=None, help="Override plugin destination.")
    inst.add_argument(
        "--plugin-src",
        type=Path,
        default=None,
        help="Override plugin template source directory.",
    )
    inst.add_argument(
        "--pets-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="Override pet packs directory written to sidecar.json.",
    )
    inst.add_argument(
        "--without-sidecar",
        action="store_true",
        help="Install only lifecycle hooks without the sidebar sidecar.",
    )

    uninst = sub.add_parser(
        "uninstall-plugin",
        help="Safely remove the Antigravity deskpet plugin.",
    )
    uninst.add_argument("--target", type=Path, default=None, help="Override plugin destination.")
    uninst.add_argument(
        "--purge-state",
        action="store_true",
        help="Also remove ~/.deskpet/state.json (and empty .deskpet directory).",
    )
    return parser


def _load_packs_or_error(
    pets_dir: Path, *, emit_warnings: bool = True
) -> tuple[dict, list[str]] | None:
    from deskpet.registry import discover_pets_with_errors

    packs, discovery_errors = discover_pets_with_errors(pets_dir)
    if emit_warnings:
        for err in discovery_errors:
            print(f"Warning: {err}", file=sys.stderr)
    if not packs and (emit_warnings or not discovery_errors):
        print(f"Error: No pets found in {pets_dir}", file=sys.stderr)
        return None
    return packs, discovery_errors


def _try_fast_hook_port(argv: list[str]) -> tuple[bool, int | None]:
    """Match simple `deskpet [--hook-port N] hook` invocations without importing argparse."""
    if not argv or argv[-1] != "hook":
        return False, None
    prefix = argv[:-1]
    if not prefix:
        return True, None
    if len(prefix) == 1 and prefix[0].startswith("--hook-port="):
        try:
            return True, int(prefix[0][12:])
        except ValueError:
            return False, None
    if len(prefix) == 2 and prefix[0] == "--hook-port":
        try:
            return True, int(prefix[1])
        except ValueError:
            return False, None
    return False, None


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    is_fast_hook, fast_port = _try_fast_hook_port(raw_argv)
    if is_fast_hook:
        hook_port = resolve_bridge_port(fast_port)
        with contextlib.suppress(Exception):
            dispatch_hook_stdin(_read_utf8_stdin(), port=hook_port)
        return 0

    parser = _build_parser()
    args = parser.parse_args(raw_argv)
    hook_port = resolve_bridge_port(args.hook_port)

    if args.command == "hook":
        with contextlib.suppress(Exception):
            dispatch_hook_stdin(_read_utf8_stdin(), port=hook_port)
        return 0

    if args.command == "install-plugin":
        target = args.target or _default_plugin_target_dir()
        return _install_plugin(
            target,
            include_sidecar=not args.without_sidecar,
            hook_port=hook_port,
            plugin_src=args.plugin_src,
            pets_dir=args.pets_dir,
        )

    if args.command == "uninstall-plugin":
        target = args.target or _default_plugin_target_dir()
        report = uninstall_plugin(
            target,
            purge_state=args.purge_state,
            bridge_port=hook_port,
            state_file=default_state_file(),
        )
        if report.refused_reason:
            print(f"Error: {report.refused_reason}", file=sys.stderr)
            return 1
        if not report.removed and not report.skipped:
            print(f"Deskpet plugin already removed at {target}")
        else:
            print(f"Removed {len(report.removed)} deskpet item(s) from {target}")
        if report.skipped:
            for locked_path, err in report.skipped:
                print(f"Locked ({err}): {locked_path}", file=sys.stderr)
            print(
                "Disable Deskpet in Antigravity Customizations or Reload Window, "
                "then rerun `deskpet uninstall-plugin`.",
                file=sys.stderr,
            )
            return 2
        print(
            "Next: run `uv tool uninstall deskpet` (or `pip uninstall deskpet`) "
            "to remove the Python package if installed globally."
        )
        return 0

    from deskpet.registry import default_pets_dir, validate_pack

    pets_dir = args.pets_dir or default_pets_dir()

    if args.command == "convert":
        try:
            from PIL import Image, UnidentifiedImageError

            from deskpet.spritesheet import convert_sheet
        except ImportError:
            print(
                "Error: Pillow and NumPy are required for `deskpet convert` "
                "(install `deskpet[tools]`).",
                file=sys.stderr,
            )
            return 1
        try:
            written = convert_sheet(
                args.input,
                args.out_dir,
                bg_mode=args.bg,
                tolerance=args.tolerance,
                no_upscale=args.no_upscale,
                webp_method=args.webp_method,
            )
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        for path in written:
            print(f"Generated: {path}")
        return 0

    loaded = _load_packs_or_error(pets_dir, emit_warnings=args.command != "validate")
    if loaded is None:
        return 1
    packs, discovery_errors = loaded

    if args.command == "list":
        for pet_id, pack in packs.items():
            print(f"{pet_id}\t{pack.manifest.display_name}\t{pack.manifest.description}")
        return 0

    if args.command == "validate":
        all_errors: list[str] = list(discovery_errors)
        for pet_id, pack in packs.items():
            errors = validate_pack(pack, check_dimensions=True)
            if errors:
                all_errors.extend(errors)
            else:
                print(f"OK: {pet_id} ({pack.manifest.display_name})")
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1 if all_errors else 0

    valid_packs: dict = {}
    for pid, pack in packs.items():
        pack_errors = validate_pack(pack, check_dimensions=True)
        if pack_errors:
            print(
                f"Warning: skipping invalid pet pack '{pid}': {pack_errors[0]}",
                file=sys.stderr,
            )
            continue
        valid_packs[pid] = pack
    if not valid_packs:
        print("Error: No valid pet packs available to launch.", file=sys.stderr)
        return 1

    selected = args.pet or (
        DEFAULT_PET_ID if DEFAULT_PET_ID in valid_packs else next(iter(valid_packs))
    )
    if selected not in valid_packs:
        print(
            f"Error: Unknown pet '{selected}'. Available: {', '.join(valid_packs)}",
            file=sys.stderr,
        )
        return 1

    from deskpet.ui import run_app

    return run_app(
        valid_packs,
        selected,
        auto_life=not args.no_auto,
        hook_port=hook_port,
        enable_bridge=not args.no_bridge,
    )


def gui_main(argv: list[str] | None = None) -> int:
    """Entrypoint for Windows GUI wrappers where stdout/stderr may be None."""
    with contextlib.ExitStack() as stack:
        orig_out, orig_err = sys.stdout, sys.stderr
        try:
            if sys.stdout is None:
                sys.stdout = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
            if sys.stderr is None:
                sys.stderr = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
            return main(argv)
        finally:
            sys.stdout, sys.stderr = orig_out, orig_err
