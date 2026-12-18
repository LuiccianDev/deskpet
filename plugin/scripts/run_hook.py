"""Antigravity lifecycle hook runner bridging UTF-8 stdin JSON to deskpet."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _ensure_src_on_path() -> None:
    repo_root = os.environ.get("DESKPET_REPO_DIR")
    if repo_root:
        src_dir = Path(repo_root) / "src"
        if src_dir.is_dir() and str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))


MAX_HOOK_STDIN_BYTES = 65536


def _read_utf8_stdin(max_bytes: int = MAX_HOOK_STDIN_BYTES) -> str:
    if sys.stdin is None or max_bytes <= 0:
        return ""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        raw = buf.read(max_bytes + 1)
        if not raw or len(raw) > max_bytes:
            return ""
        return raw.decode("utf-8", errors="replace")
    text = sys.stdin.read(max_bytes + 1)
    if not text or len(text.encode("utf-8", errors="replace")) > max_bytes:
        return ""
    return text


def main(argv: list[str] | None = None) -> int:
    try:
        _ensure_src_on_path()
        from deskpet.hooks import dispatch_hook_stdin, resolve_bridge_port

        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--port", type=int, default=None)
        args, _ = parser.parse_known_args(argv)
        port = resolve_bridge_port(args.port)
        dispatch_hook_stdin(_read_utf8_stdin(), port=port)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
