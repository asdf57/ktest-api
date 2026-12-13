"""Shows every unit that started in the current boot of the node, in the order of its start, as
`systemd-analyze plot` does. For each unit: the start of its activation, the time it became active,
and the time between the two. The demo changes nothing.

    python3 demos/unit_timeline.py
"""

from lab import NODE, config

from ktest_api import connect

with connect(config()) as api:
    node = api.node(NODE)
    units = node.unit_timeline()
    print(f"{node.name}: {len(units)} units started in this boot (seconds since the boot)")
    print(f"  {'start':>8} {'active':>8} {'took':>7}  unit")
    for u in units:
        start = f"{u.activating:8.2f}" if u.activating is not None else f"{'-':>8}"
        active = f"{u.active:8.2f}" if u.active is not None else f"{'-':>8}"
        took = f"{u.active - u.activating:7.2f}" if u.active is not None and u.activating is not None else f"{'':>7}"
        print(f"  {start} {active} {took}  {u.name} ({u.active_state})")
