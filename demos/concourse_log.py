"""Show the log of a Concourse build. The demo needs no platform.

    CONCOURSE_URL=https://ci.example CONCOURSE_PASSWORD=... python demos/concourse_log.py

The demo reads the Concourse settings and the build from environment variables. It does not log the
password. ATTEMPT 0 is the build itself. ATTEMPT N is its Nth rerun (BUILD.N in the Concourse UI).
"""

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

log = logging.getLogger("concourse_log")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    if not URL or not PASSWORD:
        raise SystemExit("set CONCOURSE_URL and CONCOURSE_PASSWORD")
    ci = Concourse(URL, username=USER, password=PASSWORD, team=TEAM)
    text = ci.build_log(PIPELINE, JOB, build=BUILD, attempt=ATTEMPT)
    if text is None:
        raise SystemExit(f"{PIPELINE}/{JOB}: no build {BUILD} attempt {ATTEMPT}")
    log.info("%s/%s build %d attempt %d:\n%s", PIPELINE, JOB, BUILD, ATTEMPT, text.rstrip())


if __name__ == "__main__":
    main()
