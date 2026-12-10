"""`ktest-api` on the command line.

    ktest-api recover DIR                    run the undo entries that a session left
    ktest-api serve --inventory hosts.yaml   an HTTP API with a Swagger page (needs ktest-api[server])
"""

import argparse
import os
import sys

from .engine.site import SiteError
from .session import Config, make_site, recover


def main() -> None:
    parser = argparse.ArgumentParser(prog="ktest-api",
                                     description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("recover", help="run the undo entries that a session left")
    rec.add_argument("state", help="the state directory of the session")
    srv = commands.add_parser("serve",
                              help="an HTTP API with a Swagger page at /docs",
                              description="The flags are the keywords of connect().")
    srv.add_argument("--kubeconfig", help="default: $KUBECONFIG, then ~/.kube/config")
    srv.add_argument("--inventory", help="an Ansible inventory: its hosts are the nodes")
    srv.add_argument("--group", help="only the hosts of this inventory group")
    srv.add_argument("--ssh-user")
    srv.add_argument("--ssh-key", help="the private key for each node")
    srv.add_argument("--known-hosts")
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
    cfg: Config = {}
    for key in ("kubeconfig", "inventory", "group", "ssh_user", "ssh_key", "known_hosts"):
        value = getattr(args, key)
        if value:
            cfg[key] = value
    try:
        serve(make_site(cfg), args.host, args.port, os.environ.get(TOKEN_ENV, ""))
    except SiteError as e:
        sys.exit(f"ktest-api: {e}")
