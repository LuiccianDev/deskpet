"""Antigravity lifecycle hook runner bridging UTF-8 stdin JSON to deskpet."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    try:
        from deskpet.hooks import (
            dispatch_hook_stdin,
            read_bounded_utf8_stdin,
            resolve_bridge_port,
        )

        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--port", type=int, default=None)
        args, _ = parser.parse_known_args(argv)
        port = resolve_bridge_port(args.port)
        dispatch_hook_stdin(read_bounded_utf8_stdin(), port=port)
    except Exception:  # noqa: S110 - hook runner must always exit 0
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
