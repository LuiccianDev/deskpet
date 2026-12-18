"""Command-line interface for launching, listing, validating, and converting pets."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from deskpet.hooks import (
    DEFAULT_PET_ID,
    default_state_file,
    dispatch_hook_stdin,
    resolve_bridge_port,
)
from deskpet.models import ManifestError
from deskpet.registry import default_pets_dir, discover_pets, validate_pack
from deskpet.uninstall import (
    _clear_readonly,
    _unlink_nested_symlinks,
    uninstall_plugin,
    verify_plugin_ownership,
)


def _read_utf8_stdin() -> str:
    if sys.stdin is None:
        return ""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


def _default_plugin_src_dir() -> Path:
    cwd_plugin = Path.cwd() / "plugin"
    if cwd_plugin.is_dir():
        return cwd_plugin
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


_WINDOWS_UNSAFE_CMD_CHARS = frozenset('"%!&|<>^;`')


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
                f"character {ch!r}. Choose a path without cmd.exe metacharacters."
            )


def _format_hook_command(python_exe: str, script_path: Path, hook_port: int) -> str:
    args = [python_exe, str(script_path), "--port", str(hook_port)]
    if _is_windows():
        _validate_windows_command_arg(python_exe, "Python executable path")
        _validate_windows_command_arg(str(script_path), "plugin script path")
        return subprocess.list2cmdline(args)
    return shlex.join(args)


def _rewrite_hook_commands(hooks_path: Path, command: str) -> None:
    raw = json.loads(hooks_path.read_text(encoding="utf-8"))
    for entries in raw.get("deskpet", {}).values():
        for entry in entries:
            if "command" in entry:
                entry["command"] = command
            for nested in entry.get("hooks", []):
                if "command" in nested:
                    nested["command"] = command
    hooks_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")


def _install_plugin(target_dir: Path, *, include_sidecar: bool, hook_port: int) -> int:
    src_dir = _default_plugin_src_dir()
    if not src_dir.is_dir():
        print(f"Error: Plugin template directory not found at {src_dir}", file=sys.stderr)
        return 1

    if target_dir.is_symlink():
        print(f"Error: Refusing to install into symlinked directory: {target_dir}", file=sys.stderr)
        return 1

    sidecar_dst = target_dir / "sidecars"
    if not include_sidecar and (sidecar_dst.is_symlink() or sidecar_dst.exists()):
        refusal = verify_plugin_ownership(target_dir)
        if refusal is not None:
            print(f"Error: {refusal}", file=sys.stderr)
            return 1

    python_exe = _console_python_executable()
    scripts_dst = target_dir / "scripts"
    try:
        hook_cmd = _format_hook_command(python_exe, scripts_dst / "run_hook.py", hook_port)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_dir / "plugin.json", target_dir / "plugin.json")

    if (src_dir / "assets").is_dir():
        shutil.copytree(src_dir / "assets", target_dir / "assets", dirs_exist_ok=True)

    scripts_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_dir / "scripts" / "run_hook.py", scripts_dst / "run_hook.py")

    hooks_dst = target_dir / "hooks.json"
    shutil.copy2(src_dir / "hooks.json", hooks_dst)
    _rewrite_hook_commands(hooks_dst, hook_cmd)

    if include_sidecar and (src_dir / "sidecars").is_dir():
        shutil.copytree(src_dir / "sidecars", sidecar_dst, dirs_exist_ok=True)
        sidecar_cfg = sidecar_dst / "deskpet" / "sidecar.json"
        if sidecar_cfg.is_file():
            cfg = json.loads(sidecar_cfg.read_text(encoding="utf-8"))
            cfg["command"] = python_exe
            cfg["args"] = [str(sidecar_dst / "deskpet" / "server.py")]
            cfg["env"] = {
                "DESKPET_PORT": str(hook_port),
                "DESKPET_PETS_DIR": str(default_pets_dir().resolve()),
            }
            sidecar_cfg.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    elif not include_sidecar and (sidecar_dst.is_symlink() or sidecar_dst.exists()):
        try:
            if sidecar_dst.is_symlink():
                sidecar_dst.unlink()
            elif sidecar_dst.is_dir():
                resolved_root = target_dir.resolve()
                if not sidecar_dst.resolve().is_relative_to(resolved_root):
                    print(
                        f"Error: Refusing to remove sidecar outside {target_dir}: {sidecar_dst}",
                        file=sys.stderr,
                    )
                    return 1
                _unlink_nested_symlinks(sidecar_dst)
                shutil.rmtree(sidecar_dst, onexc=_clear_readonly)
            else:
                sidecar_dst.unlink()
        except OSError as exc:
            print(f"Error: Failed to remove sidecar at {sidecar_dst}: {exc}", file=sys.stderr)
            return 1

    print(f"Installed deskpet plugin at {target_dir}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deskpet",
        description="Lightweight PySide6 desktop pet companion.",
    )
    parser.add_argument(
        "--pets-dir",
        type=Path,
        default=None,
        help="Directory containing pet packs (default: ./pets).",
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
    conv.add_argument("--tolerance", type=int, default=28)
    conv.add_argument("--no-upscale", action="store_true")

    inst = sub.add_parser(
        "install-plugin",
        help="Install Antigravity hooks and optional sidecar plugin.",
    )
    inst.add_argument("--target", type=Path, default=None, help="Override plugin destination.")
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


def _load_packs_or_error(pets_dir: Path) -> dict | None:
    try:
        packs = discover_pets(pets_dir)
    except ManifestError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return None
    if not packs:
        print(f"Error: No pets found in {pets_dir}", file=sys.stderr)
        return None
    return packs


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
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

    pets_dir = args.pets_dir or default_pets_dir()

    if args.command == "convert":
        try:
            from deskpet.spritesheet import convert_sheet
        except ImportError:
            print(
                "Error: Pillow and NumPy are required for `deskpet convert` "
                "(install `deskpet[tools]`).",
                file=sys.stderr,
            )
            return 1
        written = convert_sheet(
            args.input,
            args.out_dir,
            bg_mode=args.bg,
            tolerance=args.tolerance,
            no_upscale=args.no_upscale,
        )
        for path in written:
            print(f"Generated: {path}")
        return 0

    packs = _load_packs_or_error(pets_dir)
    if packs is None:
        return 1

    if args.command == "list":
        for pet_id, pack in packs.items():
            print(f"{pet_id}\t{pack.manifest.display_name}\t{pack.manifest.description}")
        return 0

    if args.command == "validate":
        all_errors: list[str] = []
        for pet_id, pack in packs.items():
            errors = validate_pack(pack, check_dimensions=True)
            if errors:
                all_errors.extend(errors)
            else:
                print(f"OK: {pet_id} ({pack.manifest.display_name})")
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1 if all_errors else 0

    valid_packs = {
        pid: pack for pid, pack in packs.items() if not validate_pack(pack, check_dimensions=False)
    }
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
