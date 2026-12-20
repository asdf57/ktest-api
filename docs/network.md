# Network interfaces and devices

Back to the [README](../README.md).

An `Interface` is a Linux network interface (a `net_device`): `node.netns.interface(name)` or
`api.pod_netns(pod).interface(name)`. Its methods run `ethtool` in the same network namespace. A
`Device` is the hardware behind an interface: one device on a bus, usually a PCI function. All the
methods are questions. They change nothing.

```python
eth = node.netns.interface("enp59s0f0")   # None if there is no such interface
eth.driver()                              # DriverInfo(driver="mlx5_core", version=..., firmware="16.35.2000 (...)", bus="0000:3b:00.0")
eth.link()                                # LinkInfo(speed_mbps=25000, duplex="full", autoneg=True, up=True)
eth.features().get("tcp-segmentation-offload")  # Feature(on=True, fixed=False)      (ethtool -k)
eth.rings(), eth.channels()               # {"rx": Limit(current=1024, max=8192), ...}  (ethtool -g, -l)
eth.coalesce(), eth.pause(), eth.stats()  # ethtool -c, -a, -S
eth.module()                              # the transceiver data (ethtool -m, under sudo)

dev = eth.device()                        # None for veth, bridge, vxlan, lo, and in a pod
dev.address, dev.bus, dev.driver          # "0000:3b:00.0", "pci", "mlx5_core"
dev.role                                  # "pf" (can have VFs), "vf", or "device"
dev.interfaces()                          # ["enp59s0f0"]
dev.vf_count()                            # VfCount(enabled=8, total=64)       (None if not a PF)
dev.vfs()                                 # [Vf(index=0, address="0000:3b:00.2", mac=..., vlan=100, spoof_check=True, trust=False, ...)]  ([] if not a PF)
vf.pf()                                   # the PF of a VF; None for another device
dev.devlink_info(), dev.devlink_params()  # devlink -j dev info / param show   (None / [] if not PCI)
node.devices()                            # the devices behind all the interfaces of the node

if (mlx := dev.mlx()):                    # None if not mlx4 or mlx5, not PCI, or a VF
    mlx.firmware()                        # MlxFirmware(version="16.35.2000", psid="MT_0000000080", ...)  (mstflint query, under sudo)
    mlx.config().get("NUM_OF_VFS")        # MlxParam(default="0", current="8", next_boot="16")  (mlxconfig -e query, under sudo)
    mlx.config(["SRIOV_EN", "NUM_OF_VFS"]) # only these settings: quicker than the full query
node.ofed_version()                       # "MLNX_OFED_LINUX-5.8-1.1.2.1", or None if OFED is not installed
```

- A question that the driver does not support returns `None`, for example `rings()` on a veth.
  `module()` also returns `None` if no module is plugged in.
- A missing tool raises `CommandFailed` with "command not found". The node must have `ethtool`.
  The other methods need `devlink`, `mstflint`, `mlxconfig` or `ofed_info`.
- A question that does not apply to the device returns `None` or `[]`. Examples: `vf_count()` and
  `vfs()` on a device that is not a PF, `devlink_info()` and `devlink_params()` off the PCI bus,
  `pf()` on a device that is not a VF.
- `mlx()` on a VF returns `None`, because the firmware belongs to the card. Use `vf.pf().mlx()`.
- A question on an interface that is gone raises `NotFound`. `interfaces()` returns `[]` only if
  the device has no `net/` directory. A different failure raises `CommandFailed`.
- A Mellanox PF with SR-IOV off in its firmware has no `sriov_totalvfs`. Thus its role is
  `"device"`.
- `mlx.config()` reads all settings. This takes about 4 seconds for each card.
- `mlx.config(names)` reads only the named settings.
  A name can select an item of an array (`NUM_PF_MSIX[1]`) or a range (`ESWITCH_HAIRPIN_DESCRIPTORS[0..2]`).
  A name that the card does not have is not in the result.
- The Mellanox parsers were tested on a ConnectX-5 (firmware 16.35, mstflint 4.36).

`python demos/nic.py` shows the interfaces, the devices and the Mellanox data of a node.
