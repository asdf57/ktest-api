"""Change an offload feature, the ring sizes and the queue counts of one interface, and undo each change with
its Handle. It also shows that a fixed feature raises InvalidValue for the other value, and changes nothing
for its own value.

    python demos/nic_settings.py

The actions run ethtool under sudo. A change of the rings or the queues can stop the traffic of the interface
for a short time: give an interface that carries no traffic (KTEST_IFNAME). The demo undoes each change in a
`finally`.
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")
IFNAME = os.environ.get("KTEST_IFNAME", "enp4s0f1np1")  # an interface that carries no traffic
FEATURE = "generic-receive-offload"

log = logging.getLogger("nic_settings")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        eth = node.netns.interface(IFNAME)
        if eth is None:
            raise SystemExit(f"{NODE}: no interface {IFNAME}")
        features = eth.features() or {}
        rings = eth.rings() or {}
        channels = eth.channels() or {}
        log.info("%s: %s: %s", node.name, IFNAME, settings(eth))
        handles = []
        try:
            if FEATURE in features:
                handles.append(eth.set_feature(FEATURE, not features[FEATURE].on))
            if "rx" in rings:
                handles.append(eth.set_rings(rx=max(rings["rx"].current // 2, 64)))
            if "combined" in channels:
                handles.append(eth.set_channels(combined=max(channels["combined"].current // 2, 1)))
            log.info("%s: %s after the changes: %s", node.name, IFNAME, settings(eth))
            fixed = next((name for name, f in features.items() if f.fixed), None)
            if fixed is not None:
                try:
                    eth.set_feature(fixed, not features[fixed].on)
                except ktest_api.InvalidValue as e:
                    log.info("a fixed feature: InvalidValue: %s", e)
                eth.set_feature(fixed, features[fixed].on).undo()  # its value already: nothing changes
        finally:
            for handle in reversed(handles):
                handle.undo()  # nothing undoes a change unless the caller calls undo()
        log.info("%s: %s after undo(): %s", node.name, IFNAME, settings(eth))


def settings(eth: ktest_api.Interface) -> str:
    """The feature, the rx ring and the combined queues of the interface, as text."""
    feature = (eth.features() or {}).get(FEATURE)
    rx = (eth.rings() or {}).get("rx")
    combined = (eth.channels() or {}).get("combined")
    on = feature.on if feature else None
    return f"{FEATURE}={on} rx={rx.current if rx else None} combined={combined.current if combined else None}"


if __name__ == "__main__":
    main()
