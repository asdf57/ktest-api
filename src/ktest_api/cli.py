"""`ktest-api` on the command line. `ktest-api recover DIR` runs the undo entries that a session
left in its state directory."""

import argparse
import sys

from .session import recover


def main() -> None:
    parser = argparse.ArgumentParser(prog="ktest-api", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("recover", help="run the undo entries that a session left")
    rec.add_argument("state", help="the state directory of the session")
    args = parser.parse_args()
    if args.command == "recover":
        left = recover(args.state)
        print("cleanup complete" if not left else f"{left} undo entries still left", file=sys.stderr)
        sys.exit(1 if left else 0)
