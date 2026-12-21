"""Read the journal of a node with filters. journalctl applies the filters on the node, so only the
matching entries come over SSH. The demo changes nothing.

    python demos/journal.py
"""

import datetime
import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("journal")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")

        # since/until in seconds since the boot. They can also be a datetime, or a journalctl time
        # string such as "-10m" or "2026-12-08 10:00:00".
        # entries() gives None if the boot is not in the journal. The current boot (boot=0) is always there.
        first_minute = node.journal.entries(units=["kubelet.service"], since=0, until=60)
        if first_minute is None:
            raise SystemExit(f"{node.name}: the current boot is not in the journal")
        log.info("kubelet, first minute of the boot: %d entries", len(first_minute.entries))
        for e in first_minute.entries[:5]:
            log.info("  %7.2fs  %s", e.t, e.message[:90])

        errors = node.journal.entries(priority="0..3", since="-1h")
        if errors is None:
            raise SystemExit(f"{node.name}: the current boot is not in the journal")
        log.info("errors in the last hour: %d", len(errors.entries))

        # tail: journalctl sends only the newest 20 entries. The other entries do not come over SSH.
        newest = node.journal.entries(units=["kubelet.service"], tail=20)
        if newest is None:
            raise SystemExit(f"{node.name}: the current boot is not in the journal")
        log.info("the newest kubelet entries: %d", len(newest.entries))

        # grep is a regular expression. group counts the entries by the first capture group.
        links = node.journal.entries(
            identifiers=["kernel"], match=r"(\S+): link (?:is|becomes) (up|down)", group=r"(\S+): link"
        )
        if links is None:
            raise SystemExit(f"{node.name}: the current boot is not in the journal")
        log.info("link changes in this boot, by interface: %s", links.groups)

        # A date range, in two forms: a datetime (exact, in any time zone) or a journalctl string.
        # boot=None reads all boots, so the range can include a reboot.
        end = datetime.datetime.now(datetime.UTC).replace(microsecond=0)  # whole seconds, as in the string
        start = end - datetime.timedelta(hours=1)
        by_datetime = node.journal.entries(since=start, until=end, boot=None, priority="0..4")
        by_string = node.journal.entries(
            since=f"{start:%Y-%m-%d %H:%M:%S} UTC", until=f"{end:%Y-%m-%d %H:%M:%S} UTC", boot=None, priority="0..4"
        )
        if by_datetime is None or by_string is None:
            raise SystemExit("boot=None reads all boots: it never gives None")
        log.info(
            "warnings in the last hour: %d (datetime), %d (string)", len(by_datetime.entries), len(by_string.entries)
        )

        previous = node.journal.entries(boot=-1, units=["kubelet.service"], priority="0..3", tail=3)
        if previous is None:
            log.info("the journal has no previous boot")
        else:
            log.info("kubelet errors in the previous boot: %d", len(previous.entries))


if __name__ == "__main__":
    main()
