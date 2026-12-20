"""Read the journal of a node with filters. journalctl applies the filters on the node, so only the
matching entries come over SSH. The demo changes nothing.

    python demos/journal.py
"""

import datetime
import logging
import os

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("journal")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")

        # since/until in seconds since the boot. They can also be a datetime, or a journalctl time
        # string such as "-10m" or "2026-12-08 10:00:00".
        first_minute = node.journal.entries(units=["kubelet.service"], since=0, until=60, max_entries=5)
        log.info("kubelet, first minute of the boot: %d entries", first_minute.matched)
        for e in first_minute.entries:
            log.info("  %7.2fs  %s", e.t, e.message[:90])

        errors = node.journal.entries(priority="0..3", since="-1h")
        log.info("errors in the last hour: %d", errors.matched)

        # limit: journalctl sends only the newest 20 entries. The other entries do not come over SSH.
        newest = node.journal.entries(units=["kubelet.service"], limit=20)
        log.info("the newest kubelet entries: %d", newest.matched)

        # grep is a regular expression. group counts the entries by the first capture group.
        links = node.journal.entries(
            identifiers=["kernel"], grep=r"(\S+): link (?:is|becomes) (up|down)", group=r"(\S+): link"
        )
        log.info("link changes in this boot, by interface: %s", links.groups)

        # A date range, in two forms: a datetime (exact, in any time zone) or a journalctl string.
        # boot=None reads all boots, so the range can include a reboot.
        end = datetime.datetime.now(datetime.UTC).replace(microsecond=0)  # whole seconds, as in the string
        start = end - datetime.timedelta(hours=1)
        by_datetime = node.journal.entries(since=start, until=end, boot=None, priority="0..4")
        by_string = node.journal.entries(
            since=f"{start:%Y-%m-%d %H:%M:%S} UTC", until=f"{end:%Y-%m-%d %H:%M:%S} UTC", boot=None, priority="0..4"
        )
        log.info("warnings in the last hour: %d (datetime), %d (string)", by_datetime.matched, by_string.matched)

        previous = node.journal.entries(boot=-1, units=["kubelet.service"], priority="0..3", max_entries=3)
        log.info("kubelet errors in the previous boot: %d", previous.matched)


if __name__ == "__main__":
    main()
