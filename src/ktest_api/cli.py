"""`ktest-api` on the command line.

    ktest-api recover DIR        run the undo entries that a session left in its state directory
    ktest-api serve --site FILE  an HTTP API with a Swagger page (needs ktest-api[server])
"""

import argparse
import os
import sys

from .engine.site import SiteError, load
from .session import recover


def main() -> None:
    parser = argparse.ArgumentParser(prog="ktest-api",
                                     description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("recover", help="run the undo entries that a session left")
    rec.add_argument("state", help="the state directory of the session")
    srv = commands.add_parser("serve", help="an HTTP API with a Swagger page at /docs")
    srv.add_argument("--site", required=True, help="the site file")
    srv.add_argument("--host", default="127.0.0.1", help="another address needs $KTEST_API_TOKEN")
    srv.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.command == "recover":
        left = recover(args.state)
        print("cleanup complete" if not left else f"{left} undo entries still left", file=sys.stderr)
        sys.exit(1 if left else 0)
    try:
        from .server import TOKEN_ENV, serve  # pylint: disable=import-outside-toplevel  # an optional extra
    except ImportError as e:
        sys.exit(f"ktest-api serve: {e.name} is not installed: install ktest-api[server]")
    try:
        serve(load(args.site), args.host, args.port, os.environ.get(TOKEN_ENV, ""))
    except SiteError as e:
        sys.exit(f"ktest-api: {e}")
