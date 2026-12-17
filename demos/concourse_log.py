"""Print the log of a Concourse build. No session.

    CONCOURSE_PASSWORD=... python demos/concourse_log.py URL PIPELINE JOB BUILD [--attempt N]

The demo asks for the password if CONCOURSE_PASSWORD is not set. attempt 0 is the build itself;
attempt N is its Nth rerun (BUILD.N in the Concourse UI).
"""

import argparse
import getpass
import os

from ktest_api.concourse import Concourse


def main() -> None:
    parser = argparse.ArgumentParser(description="Print the log of a Concourse build.")
    parser.add_argument("url")
    parser.add_argument("pipeline")
    parser.add_argument("job")
    parser.add_argument("build", type=int)
    parser.add_argument("--attempt", type=int, default=0, help="the rerun (default: 0, the build itself)")
    parser.add_argument("--team", default="main")
    parser.add_argument("--username", default="ktest")
    args = parser.parse_args()
    password = os.environ.get("CONCOURSE_PASSWORD") or getpass.getpass(f"password of {args.username}: ")
    ci = Concourse(args.url, username=args.username, password=password, team=args.team)
    log = ci.build_log(args.pipeline, args.job, build=args.build, attempt=args.attempt)
    if log is None:
        raise SystemExit(f"{args.pipeline}/{args.job}: no build {args.build} attempt {args.attempt}")
    print(log, end="")


if __name__ == "__main__":
    main()
