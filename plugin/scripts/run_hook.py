"""Antigravity lifecycle hook runner bridging UTF-8 stdin JSON to deskpet."""

from __future__ import annotations

import argparse
import sys


def _read_utf8_stdin() -> str:
    if sys.stdin is None:
        return ""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


def main(argv: list[str] | None = None) -> int:
    try:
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
