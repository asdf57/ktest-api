"""Show the counters of the interfaces of each node that count a drop or an error: the counters of the
kernel and of the driver. The demo changes nothing.

    python demos/link_stats.py
"""

import logging

import ktest_api

log = logging.getLogger("link_stats")

# A counter whose name has one of these words counts a problem.
PROBLEMS = ("drop", "miss", "err", "discard", "over")


def problems(counters: dict[str, int]) -> dict[str, int]:
    """The counters of a problem that are not 0."""
    return {k: v for k, v in counters.items() if v and any(p in k for p in PROBLEMS)}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for node in api.nodes:
            for interface in node.netns.interfaces():
                if not interface.up:
                    continue
                # stats() runs ip -s -s link and ethtool -S as the SSH user.
                stats = interface.stats()
                kernel = stats.kernel
                log.info(
                    "%s %s: rx %d packets, tx %d packets, problems %s, driver %s",
                    node.name,
                    stats.name,
                    kernel.get("rx_packets", 0),
                    kernel.get("tx_packets", 0),
                    problems(kernel) or "none",
                    # driver is None if the driver has no counters, for example a vxlan interface.
                    "no counters" if stats.driver is None else problems(stats.driver) or "no problems",
                )


if __name__ == "__main__":
    main()
