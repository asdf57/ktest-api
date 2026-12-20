"""Show the log of a Concourse build. The demo needs no platform.

    CONCOURSE_URL=https://ci.example CONCOURSE_PASSWORD=... python demos/concourse_log.py

The demo reads the Concourse settings and the build from environment variables. It does not log the
password. ATTEMPT 0 is the build itself. ATTEMPT N is its Nth rerun (BUILD.N in the Concourse UI).
"""

import itertools
import logging
import os

from ktest_api.concourse import Concourse

URL = os.environ.get("CONCOURSE_URL", "")
USER = os.environ.get("CONCOURSE_USER", "ktest")
PASSWORD = os.environ.get("CONCOURSE_PASSWORD", "")
TEAM = os.environ.get("CONCOURSE_TEAM", "main")
PIPELINE = os.environ.get("CONCOURSE_PIPELINE", "ktest")
JOB = os.environ.get("CONCOURSE_JOB", "unit")
BUILD = int(os.environ.get("CONCOURSE_BUILD", "1"))
ATTEMPT = int(os.environ.get("CONCOURSE_ATTEMPT", "0"))
LINES = 50  # how many lines to show from the end and from the start

log = logging.getLogger("concourse_log")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    if not URL or not PASSWORD:
        raise SystemExit("set CONCOURSE_URL and CONCOURSE_PASSWORD")
    ci = Concourse(URL, username=USER, password=PASSWORD, team=TEAM)
    # The last lines: a large log is not kept in memory. build_log() gives all the text.
    tail = ci.build_log_tail(PIPELINE, JOB, build=BUILD, attempt=ATTEMPT, lines=LINES)
    if tail is None:
        raise SystemExit(f"{PIPELINE}/{JOB}: no build {BUILD} attempt {ATTEMPT}")
    log.info("%s/%s build %d attempt %d, the last %d lines:\n%s", PIPELINE, JOB, BUILD, ATTEMPT, LINES, "\n".join(tail))

    # The first lines: the download stops after them.
    lines = ci.build_log_lines(PIPELINE, JOB, build=BUILD, attempt=ATTEMPT)
    if lines is not None:
        log.info("the first %d lines:\n%s", LINES, "\n".join(itertools.islice(lines, LINES)))
        lines.close()


if __name__ == "__main__":
    main()
