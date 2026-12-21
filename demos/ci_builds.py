"""Show the newest builds of a Concourse job: the status, the start and the time that each build took. The
demo needs no platform. It changes nothing.

    CONCOURSE_URL=https://ci.example CONCOURSE_PASSWORD=... python demos/ci_builds.py

The demo reads the Concourse settings and the job from environment variables. It does not log the password.
"""

import logging
import os
import time

from ktest_api.concourse import Concourse

URL = os.environ.get("CONCOURSE_URL", "")
USER = os.environ.get("CONCOURSE_USER", "ktest")
PASSWORD = os.environ.get("CONCOURSE_PASSWORD", "")
TEAM = os.environ.get("CONCOURSE_TEAM", "main")
PIPELINE = os.environ.get("CONCOURSE_PIPELINE", "ktest")
JOB = os.environ.get("CONCOURSE_JOB", "unit")
LIMIT = 10  # the newest builds to show

log = logging.getLogger("ci_builds")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    if not URL or not PASSWORD:
        raise SystemExit("set CONCOURSE_URL and CONCOURSE_PASSWORD")
    ci = Concourse(URL, username=USER, password=PASSWORD, team=TEAM)
    builds = ci.builds(PIPELINE, JOB, limit=LIMIT)  # newest first
    if builds is None:
        raise SystemExit(f"{PIPELINE}/{JOB}: no such job")
    for build in builds:
        # A build that did not start or did not end has no start_time or end_time.
        started = time.strftime("%Y-%m-%d %H:%M", time.localtime(build.start_time)) if build.start_time else "-"
        took = f"{build.end_time - build.start_time} s" if build.start_time and build.end_time else "-"
        log.info("%s/%s build %s: %s, started %s, took %s", PIPELINE, JOB, build.name, build.status, started, took)
    if builds.truncated:
        log.info("the job has more than %d builds; raise LIMIT to see more", LIMIT)


if __name__ == "__main__":
    main()
