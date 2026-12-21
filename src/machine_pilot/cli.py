"""The command line of machine-pilot-mcp."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments == ["_hub"]:
        from .hub import process

        return process.main()
    return 2
