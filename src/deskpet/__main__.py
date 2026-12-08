"""Module entrypoint for `python -m deskpet`."""

import sys

from deskpet.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
