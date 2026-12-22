# Network interfaces and devices

Back to the [README](../README.md).

An `Interface` is a Linux network interface (a `net_device`).
Get it with `node.netns.interface(name)`, `api.pod_netns(pod).interface(name)` or
`node.netns_of(pid).interface(name)` (the namespace of a process, for example a container).
Its fields come from `ip -j -d addr`.
Its methods run `ethtool` in the same network namespace.

A `Device` is the hardware behind an interface: one device on a bus, usually a PCI function.

Most methods are questions.
They change nothing.
The actions are in [Changes to the network](#changes-to-the-network).

## Interfaces

```python
eth = node.netns.interface("enp59s0f0")   # None if there is no such interface
eth.name, eth.kind, eth.mtu, eth.up       # "enp59s0f0", "" (a plain device), 1500, True
eth.addresses, eth.mac                    # ["10.1.1.243", "fe80::..."], "e8:ff:1e:d4:03:fa"
eth.vlan_id, eth.netns                    # the VLAN ID of a vlan interface (else None), the NetNS of the interface
eth.driver()                              # DriverInfo(driver="mlx5_core", version=..., firmware="16.35.2000 (...)", bus="0000:3b:00.0"); None for lo
eth.link()                                # LinkInfo(speed_mbps=25000, duplex="full", autoneg=True, up=True); None for pimreg
eth.features()["tcp-segmentation-offload"]  # Feature(on=True, fixed=False)  (ethtool -k); None if not supported
eth.rings(), eth.channels()               # {"rx": Size(current=1024, max=8192), ...}  (ethtool -g, -l); None if no number
eth.coalesce(), eth.pause()               # ethtool -c, -a
eth.stats()                               # InterfaceStats: the counters of the kernel and of the driver
eth.module()                              # the transceiver data (ethtool -m, under sudo)
```

`eth.stats()` gives an `InterfaceStats`.

- `kernel` has the counters of the kernel, from `ip -j -s -s link show dev <name>`.
  A name is `rx_` or `tx_` and the name of ip, for example `rx_dropped`, `rx_missed_errors` or `tx_carrier_changes`.
- `driver` has the counters of the driver, from `ethtool -S <name>`.
  It is `None` if the driver has no counters, for example for a vxlan or a bridge interface.
- Both commands run as the SSH user. They need no root.
- It raises `NotFound` if the interface does not exist any more.

## VXLAN

A vxlan interface has `.vxlan`, from the linkinfo of `ip -j -d`.
Another interface has `.vxlan` `None`.

```python
vx = node.netns.interface("flannel.1").vxlan
vx.id, vx.port, vx.local, vx.device       # 1, 8472, "10.1.1.243", "enp1s0"
vx.remote, vx.learning, vx.udp_csum       # "" (Flannel uses the FDB), False, True
node.netns.fdb("flannel.1")               # [FdbEntry(mac="fe:27:...", destination="10.1.1.28", state="permanent", ...)]
node.netns.neighbors()                    # [Neighbor(address="172.28.0.0", device="flannel.1", mac="fe:27:...", states=["PERMANENT"])]
```

- `fdb(device)` gives the forwarding database of a bridge or a vxlan interface (`bridge -j fdb show dev <device>`).
  It returns `None` if the device does not exist.
- `fdb()` and `tc()` run as the SSH user in the host namespace: they read and need no root.
  `bridge` and `tc` are in `/usr/sbin`: the `PATH` of each node command has it (see [commands.md](commands.md#the-path-and-the-language-of-a-command)).
- `neighbors()` gives the neighbor table: ARP and NDP (`ip -j neigh show`).

For Flannel, each remote node has one FDB entry and one neighbor entry on `flannel.1`.
The FDB entry gives the MAC of the remote VTEP and the address of the remote node.

## Sockets and routes

```python
node.netns.sockets()                      # [Socket(protocol="tcp", state="LISTEN", address="0.0.0.0", port=22, processes=[SocketProcess("sshd", 1917)])]
node.netns.routes()                       # [Route(destination="default", gateway="10.1.1.1", device="enp1s0", ...)]
node.netns.route_rules()                  # [RouteRule(priority=0, source="all", table="local", ...)]
```

- `sockets()` gives the listening TCP and UDP sockets (`ss -H -l -n -t -u -p`, under sudo).
  ss needs root to show the processes of other users.
  A socket of the kernel (for example the UDP port of vxlan) has no process.
- `routes()` gives the IPv4 routes of the main table (`ip -j route show table main`).
  A multipath (ECMP) route has no `gateway` and no `device`.
  Its `nexthops` holds a `NextHop(gateway, device, weight, flags)` for each next hop.
  A route with one next hop has `nexthops == []`.
  A blackhole route has `type == "blackhole"`.
- `route_rules()` gives the policy rules (`ip -j rule show`).
- In a pod, use `api.pod_netns(pod)` in place of `node.netns`.

## Devices

```python
dev = eth.device()                        # None for veth, bridge, vxlan, lo, and in a pod
dev.address, dev.bus, dev.driver          # "0000:3b:00.0", "pci", "mlx5_core"
dev.role                                  # "pf" (can have VFs), "vf", or "device"
dev.numa_node                             # the NUMA node of the device, or None
dev.interfaces()                          # ["enp59s0f0"]
dev.vf_count()                            # VfCount(enabled=8, total=64)       (None if not a PF)
dev.vfs()                                 # [Vf(index=0, address="0000:3b:00.2", mac=..., vlan=100, ...)]  (None if not a PF)
vf_dev.pf()                               # the PF of a Device with role "vf"; None for another device
dev.devlink_info()                        # DevlinkInfo (devlink -j dev info)
dev.devlink_params()                      # [DevlinkParam, ...] (devlink -j dev param show)
node.devices()                            # the devices behind all the interfaces of the node
```

## Changes to the network

Each action returns a `Handle`. Its `undo()` restores the old state.
Nothing calls `undo()` unless the caller calls it. See [Changes and undo](changes.md).
`Limits(read_only=True)` refuses each action first.

### The VFs of a PF

```python
handle = dev.create_vfs(4)                # writes 4 to sriov_numvfs; handle.undo() writes 0
handle = dev.remove_vfs()                 # writes 0; handle.undo() writes the old count
handle = dev.set_vf(0, vlan=100, trust=True)  # ip link set dev <pf> vf 0 vlan 100 trust on
```

- `create_vfs(count)` writes the count to `sriov_numvfs` with `tee` under sudo.
  - It returns when the write returns. It does not wait for the interfaces of the VFs.
  - A PF with `count` VFs does not change. The handle does nothing on `undo()`.
  - The kernel changes the count only from 0. Thus a PF with another count of VFs raises `InvalidValue`.
    The method does not remove the VFs itself: call `remove_vfs()` first.
  - A count above `sriov_totalvfs` raises `InvalidValue`.
- `remove_vfs()` writes 0. A PF with no VF does not change. The handle does nothing on `undo()`.
  - The kernel removes the interfaces of the VFs, also in the namespace of a pod or a container.
  - `undo()` makes the same count of new VFs. They have the default settings, and they are in the host namespace.
- `set_vf(index, mac=None, vlan=None, trust=None, spoofchk=None)` changes the given settings of one VF.
  - It runs `ip link set dev <pf interface> vf <index> ...` under sudo, with the given settings that have
    another value now. Thus a VLAN that does not change keeps its QoS.
  - If each given setting has the given value, nothing runs. The handle does nothing on `undo()`.
  - `undo()` sets the old values of the changed settings. A VLAN goes back with QoS 0.
  - A VF index that the PF does not have raises `NotFound`.
- A device that is not a PF raises `InvalidValue` for each of the three. Nothing runs.

### Interfaces, addresses and routes

```python
vlan = netns.add_vlan("eth0", 100, "eth0.100")      # ip link add link eth0 name eth0.100 type vlan id 100
up = netns.set_link("eth0.100", up=True)            # ip link set dev eth0.100 up
address = netns.add_address("eth0.100", "10.0.100.1/24")
route = netns.add_route("10.9.0.0/16", via="10.0.100.254")  # ip -4 route add 10.9.0.0/16 via 10.0.100.254
for handle in (route, address, up, vlan):
    handle.undo()
```

- The actions run `ip` under sudo, in the host namespace, in the namespace of a pod (`api.pod_netns(pod)`), or
  in the namespace of a process (`node.netns_of(pid)`).
- An object that is there already in the asked form does not change. The handle does nothing on `undo()`.
  The checks are in [Results, not found and errors](errors.md#the-actions-that-follow-the-rule).
- A different object in the way makes ip fail: `CommandFailed` with "File exists". An action does not replace
  it.
- An interface that does not exist raises `NotFound` (ip says "Cannot find device").
- `add_vlan()` makes an interface that is down. `set_link(name, up=True)` brings it up.
  A VLAN interface on a parent that is down cannot go up ("Network is down").
  When the parent goes up, the kernel brings up its VLAN interfaces.
- `set_link()` reads the old state with `interface()` first. It does not wait for the carrier.
- `add_vlan()` and `add_address()` read the interface with `interface()` first. `add_route()` reads the
  table with `routes()` first.
- `add_route()` adds an IPv4 route to the main table, as `routes()` reads it. Give `via`, `dev` or both.
- `undo()` of `add_address()` and `add_route()` deletes exactly that address or that route.

### Links: move, rename, MTU and delete

```python
box = node.netns_of(pid)                            # the namespace of a process, for example a container
node.netns.set_link("ktdemo0", up=False)            # a move with a new name needs a link that is down
moved = node.netns.move_link("ktdemo0", box, new_name="eth1")  # ip link set dev ktdemo0 netns <pid> name eth1
mtu = box.set_mtu("eth1", 1400)                     # ip link set dev eth1 mtu 1400
renamed = box.rename_link("eth1", "ext0")           # ip link set dev eth1 name ext0
for handle in (renamed, mtu, moved):
    handle.undo()
node.netns.delete_link("ktdemo0", ignore_not_found=True)  # ip link delete dev ktdemo0
```

- `move_link(name, to, new_name=None)` moves a link to another namespace of the same node.
  - The target is a process of the namespace: pid 1 for the host, the sandbox of a pod, or the pid of `netns_of()`.
  - The kernel sets the link down when it moves it. `undo()` moves it back with its old name. It stays down.
  - A move with `new_name` needs a link that is down: else `InvalidValue`. Call `set_link(name, up=False)` first.
  - A name that the target has raises `CommandFailed`.
- `rename_link(name, new_name)` needs a link that is down: else `InvalidValue`. `undo()` gives the old name.
- `set_mtu(ifname, mtu)` reads the old MTU with `interface()` first. `undo()` sets the old MTU.
  The driver checks the MTU against its own range: a refusal raises `CommandFailed` ("Invalid argument").
- `delete_link(name, ignore_not_found=False)` returns no handle: an undo cannot make each kind of link again.
  The kernel also deletes the links that depend on it: the peer of a veth, and the VLAN interfaces on it.
- A link in the asked state already does not change: `rename_link()` to its own name, or `set_mtu()` to the MTU
  that it has. Then nothing runs, and `undo()` does nothing.

### Offload features, rings and queues

```python
gro = eth.set_feature("generic-receive-offload", False)   # ethtool -K <interface> generic-receive-offload off
rings = eth.set_rings(rx=4096)                            # ethtool -G <interface> rx 4096
queues = eth.set_channels(combined=4)                     # ethtool -L <interface> combined 4
for handle in (queues, rings, gro):
    handle.undo()
```

- The actions run `ethtool` under sudo. Each reads the old value with its question first:
  `features()`, `rings()` or `channels()`.
- A feature, a ring or a queue that the question does not show raises `NotFound`. Nothing changes.
- A value that is the current value does not change: ethtool does not run, and the handle does nothing on
  `undo()`. This is also true for a fixed feature with that value.
- A fixed feature (`[fixed]`) with the other value raises `InvalidValue`: the driver cannot change it.
- A size or a count over the maximum of the question raises `InvalidValue`.
- The driver checks the rest. A refusal raises `CommandFailed`, for example "Invalid argument".
- A change of the rings or the queues can stop the traffic of the interface for a short time.

## Mellanox

```python
if (mlx := dev.mlx()):                    # None if not mlx4 or mlx5, not PCI, or a VF
    mlx.firmware()                        # MlxFirmware(version="16.35.2000", psid="MT_0000000080", ...)  (mstflint query, under sudo)
    mlx.config().get("NUM_OF_VFS")        # MlxParam(default="0", current="8", next_boot="16")  (mstconfig -e query, under sudo)
    mlx.config(["SRIOV_EN", "NUM_OF_VFS"]) # only these settings: quicker than the full query
node.mlnx_ofed_version()                  # "MLNX_OFED_LINUX-5.8-1.1.2.1"; CommandFailed if OFED is not installed
```

- `mlx()` on a VF returns `None`, because the firmware belongs to the card.
- Call `pf().mlx()` on the `Device` of the VF, not on a `Vf` of `vfs()`.
- A `Vf` of `vfs()` is the settings of one VF, as the PF shows them (`ip -j -d link`). It has no methods.
- `mlx.config()` reads all settings. This takes about 4 seconds for each card.
- `mlx.config(names)` reads only the named settings.
- A name can select an item of an array (`NUM_PF_MSIX[1]`) or a range
  (`ESWITCH_HAIRPIN_DESCRIPTORS[0..2]`).
- A name that the card does not have is not in the result.
- `mlnx_ofed_version()` runs `ofed_info -s`. If `ofed_info` is not installed, it raises `CommandFailed`.
- The Mellanox parsers were tested on a ConnectX-5 (firmware 16.35, mstflint 4.36).

## Not there and errors

A question that the driver does not support returns `None`.
Examples:

- `rings()` on a veth returns `None`.
- `module()` also returns `None` if no module is plugged in.

A question that does not apply to the device returns `None` or `[]`.
Examples:

- `vf_count()` and `vfs()` on a device that is not a PF give `None`. `vfs()` of a PF with no VF gives `[]`.
- `devlink_info()` and `devlink_params()` on a device that is not on the PCI bus. Then nothing runs.
- `devlink_info()` and `devlink_params()` on a device that has no devlink instance of its driver.
- `pf()` on a device that is not a VF.

A Mellanox PF with SR-IOV off in its firmware has no `sriov_totalvfs`.
Thus its role is `"device"`.

A question on an interface or a device that is gone raises `NotFound`.

`interfaces()` returns `[]` only if the device has no `net/` directory.
A different failure raises `CommandFailed`.

A missing tool raises `CommandFailed` with "command not found".

- The `Interface` methods need `ethtool`. `ethtool` is in `/usr/sbin`: on Debian, the `PATH` of a user that is
  not root does not have it.
- `fdb()` needs `bridge`, and `sockets()` needs `ss`.
- `vfs()` needs `ip`. `devlink_info()` and `devlink_params()` need `devlink`.
- `Mlx.firmware()` and `Mlx.config()` need the `mstflint` package: it has `mstflint` and `mstconfig`.

`python demos/nic.py` shows the interfaces, the devices and the Mellanox data of a node.
`python demos/vxlan.py` shows the VXLAN interfaces, the FDB and the neighbors of each node.
