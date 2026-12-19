"""The network interfaces and devices of a node: ethtool data for each interface, and the SR-IOV,
devlink and Mellanox data of each device. It reads only.

    python3 demos/nic.py
"""

from lab import NODE, config

from ktest_api import CommandFailed, connect

with connect(config()) as api:
    node = api.node(NODE)

    for eth in node.interfaces():
        try:
            info, link = eth.driver(), eth.link()
        except CommandFailed as e:  # for example: ethtool is not installed
            print(f"{eth.name}: {e}")
            continue
        features = eth.features()
        on = sorted(name for name, f in features.items() if f.on)
        print(
            f"{eth.name}: driver {info.driver}, speed {link.speed_mbps} Mb/s, link up {link.up}, {len(on)} features on"
        )
        print(f"  rings {eth.rings()}, channels {eth.channels()}")

    for dev in node.devices():
        print(f"{dev.address} ({dev.bus}): driver {dev.driver}, role {dev.role}, interfaces {dev.interfaces()}")
        if dev.role == "pf":
            print(f"  VFs {dev.vf_count()}: {[(vf.index, vf.mac, vf.vlan) for vf in dev.vfs()]}")
        if dev.role != "vf" and (mlx := dev.mlx()):
            print(f"  firmware {mlx.firmware().version}")
            pending = {k: p for k, p in mlx.config().items() if p.current != p.next_boot}
            print(f"  mlxconfig changes that wait for a reboot: {pending or 'none'}")

    print("OFED:", node.ofed_version() or "not installed")
