"""The command line of the program."""

from __future__ import annotations

import argparse
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    """Run the program.

    Args:
        argv: The arguments, without the program name. ``None`` reads the real ones.

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(prog="program", description="Replace this text.")
    parser.parse_args(argv)
    return 0
