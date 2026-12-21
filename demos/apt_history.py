"""Show the apt history of each node: the apt runs of the last 30 days, newest first, and the last change of
one package. The demo changes nothing.

    python demos/apt_history.py
"""

import datetime
import logging

import ktest_api


log = logging.getLogger("apt_history")

DAYS = 30  # the events of the last DAYS days
PACKAGE = "systemd-timesyncd"  # the package whose last change the demo shows


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for node in api.nodes:
            # The log has the local time of the node. This machine and the node have the same time zone here.
            since = datetime.datetime.now() - datetime.timedelta(days=DAYS)
            events = node.dpkg.history(since=since)  # []: no apt history, or no event since then
            log.info("%s: %d apt runs in %d days", node.name, len(events), DAYS)
            for event in events:
                changes = ", ".join(f"{c.action} {c.package} {c.new_version or c.old_version}" for c in event.changes)
                log.info("  %s by %s: %s", event.start, event.requested_by or "?", changes[:120])
                if event.error:
                    log.info("    error: %s", event.error)
            last = node.dpkg.history(package=PACKAGE)
            log.info("  the last change of %s: %s", PACKAGE, last[0].start if last else "none in the log")


if __name__ == "__main__":
    main()
