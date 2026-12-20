"""The hardware behind a network interface: one device on a bus, mostly a PCI function.

    eth = node.netns.interface("enp59s0f0")
    dev = eth.device()                  # None for veth, bridge, vxlan, lo
    if dev and dev.role == "pf":
        print(dev.vf_count(), [vf.mac for vf in dev.vfs()])
    if dev and (mlx := dev.mlx()):      # None if the card is not Mellanox
        print(mlx.firmware().version)

Each method runs one exact command on the node. The Mellanox methods need the mstflint and mlxconfig
tools (from mstflint or MFT) on the node.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from . import _values
from .errors import InvalidValue
from ._json import dig, items
from .errors import JSONError

if TYPE_CHECKING:
    from .node import Node

Role = Literal["pf", "vf", "device"]
MLX_DRIVERS = ("mlx5_core", "mlx4_core")

# Prints "key=value" lines for each sysfs device path in "$@", and an empty line after each device.
DEVICE_FIELDS = r"""for p in "$@"; do
  d=$(readlink -e -- "$p") || continue
  printf 'address=%s\n' "${d##*/}"
  t=$(readlink -e -- "$d/subsystem") && printf 'bus=%s\n' "${t##*/}"
  t=$(readlink -e -- "$d/driver") && printf 'driver=%s\n' "${t##*/}"
  t=$(readlink -e -- "$d/physfn") && printf 'physfn=%s\n' "${t##*/}"
  [ -e "$d/sriov_totalvfs" ] && echo sriov=1
  [ -r "$d/numa_node" ] && printf 'numa=%s\n' "$(cat -- "$d/numa_node")"
  echo
done"""
ALL_DEVICES = "set -- /sys/class/net/*/device\n" + DEVICE_FIELDS
# Prints "<index> <address>" for each VF of the PF at "$1".
VF_ADDRESSES = r"""for f in "$1"/virtfn*; do
  t=$(readlink -e -- "$f") || continue
  printf '%s %s\n' "${f##*virtfn}" "${t##*/}"
done"""


@dataclass(frozen=True)
class VfCount:
    enabled: int  # sriov_numvfs
    total: int  # sriov_totalvfs: the most VFs the PF can have


@dataclass(frozen=True)
class Vf:
    index: int
    address: str  # the PCI address of the VF; "" if sysfs does not show it
    mac: str
    vlan: int  # 0: no VLAN
    spoof_check: bool
    trust: bool
    link_state: str  # "auto", "enable", "disable"
    raw: dict[str, Any] = field(compare=False, repr=False)  # the VF object of ip -j -d link


@dataclass(frozen=True)
class MlxFirmware:
    version: str  # "FW Version"
    psid: str  # "PSID": the board ID that a firmware image must match
    release_date: str  # "FW Release Date"
    raw: dict[str, str] = field(compare=False, repr=False)  # all the "key: value" lines of mstflint query


@dataclass(frozen=True)
class MlxParam:
    default: str
    current: str
    next_boot: str  # differs from current while a change waits for a reboot or a firmware reset


@dataclass(frozen=True)
class Device:
    """One device on a bus. role is "vf" for an SR-IOV virtual function, "pf" for a function that can
    have VFs (it has sriov_totalvfs), and "device" for any other device."""

    node: "Node" = field(compare=False, repr=False)
    address: str  # "0000:3b:00.0" on the PCI bus, "virtio0" on the virtio bus
    bus: str  # "pci", "virtio", "usb", ...
    driver: str  # "mlx5_core", "ixgbe", "virtio_net"; "" if no driver is bound
    role: Role
    numa_node: int | None  # None if the device has no NUMA node

    def _path(self) -> str:
        return f"/sys/bus/{_values.device_address(self.bus)}/devices/{_values.device_address(self.address)}"

    def _pci(self, what: str) -> str:
        if self.bus != "pci":
            raise InvalidValue(f"{self.node.name}: {self.address} is not a PCI device, so it has no {what}")
        return _values.device_address(self.address)

    def _pf_only(self, what: str) -> None:
        if self.role != "pf":
            raise InvalidValue(f"{self.node.name}: {self.address} is a {self.role}, not a PF, so it has no {what}")

    def interfaces(self) -> list[str]:
        """The names of the interfaces of the device (one for most devices, more for a multi-port function).

        Returns:
            The interface names. The list is empty if the device has no interface.

        Raises:
            Error: SSH does not reach the node, or the command does not end in time."""
        res = self.node.run(["ls", "-1", "--", f"{self._path()}/net"], check=False)
        return res.lines() if res.ok else []

    def pf(self) -> "Device | None":
        """The PF of a VF.

        Returns:
            The PF, or None if the device is not a VF.

        Raises:
            CommandFailed: the shell command that reads /sys fails.
            Error: SSH does not reach the node, or the command does not end in time."""
        if self.role != "vf":
            return None
        return device_at(self.node, f"{self._path()}/physfn")

    def vf_count(self) -> VfCount:
        """The enabled and the most VFs of a PF.

        Returns:
            The VfCount.

        Raises:
            InvalidValue: the device is not a PF.
            CommandFailed: the sysfs files cannot be read.
            Error: SSH does not reach the node, or the command does not end in time."""
        self._pf_only("VFs")
        lines = self.node.run(["cat", "--", f"{self._path()}/sriov_numvfs", f"{self._path()}/sriov_totalvfs"]).lines()
        return VfCount(enabled=int(lines[0]), total=int(lines[1]))

    def vfs(self) -> list[Vf]:
        """The VFs of a PF, with their settings from ip -j -d link.

        Returns:
            The VFs. The list is empty if no VF is enabled, or if the PF has no interface.

        Raises:
            InvalidValue: the device is not a PF.
            CommandFailed: a command fails.
            JSONError: the output of ip has an unexpected form.
            Error: SSH does not reach the node, or the command does not end in time."""
        self._pf_only("VFs")
        names = self.interfaces()
        if not names:
            return []
        addresses: dict[int, str] = {}
        for line in self.node.run(["sh", "-c", VF_ADDRESSES, "sh", self._path()]).lines():
            index, _, address = line.partition(" ")
            addresses[int(index)] = address
        links = self.node.run(["ip", "-j", "-d", "link", "show", "dev", _values.ifname(names[0])]).json_list()
        try:
            return [_vf(vf, addresses) for link in links for vf in items(link, "vfinfo_list")]
        except (KeyError, TypeError, ValueError) as e:
            raise JSONError(f"{self.node.name}: ip -j -d link: unexpected output: {e!r}") from e

    def devlink_info(self) -> dict[str, Any]:
        """The devlink information of the device (devlink -j dev info): the driver, the serial number, and the
        running and stored firmware versions.

        Returns:
            The information, as devlink gives it.

        Raises:
            InvalidValue: the device is not on the PCI bus.
            CommandFailed: devlink fails or is not installed.
            JSONError: the output of devlink has an unexpected form.
            Error: SSH does not reach the node, or the command does not end in time."""
        handle = f"pci/{self._pci('devlink handle')}"
        info = dig(self.node.run(["devlink", "-j", "dev", "info", handle]).json(), "info", handle, default={})
        if not isinstance(info, dict):
            raise JSONError(f"{self.node.name}: devlink dev info: unexpected output for {handle}")
        return info

    def devlink_params(self) -> list[dict[str, Any]]:
        """The devlink parameters of the device (devlink -j dev param show).

        Returns:
            The parameters, as devlink gives them.

        Raises:
            InvalidValue: the device is not on the PCI bus.
            CommandFailed: devlink fails or is not installed.
            JSONError: the output of devlink has an unexpected form.
            Error: SSH does not reach the node, or the command does not end in time."""
        handle = f"pci/{self._pci('devlink handle')}"
        return items(self.node.run(["devlink", "-j", "dev", "param", "show", handle]).json(), "param", handle)

    def mlx(self) -> "Mlx | None":
        """The Mellanox questions of the device.

        Returns:
            The Mlx, or None if the driver is not a Mellanox driver, or if the device is a VF (the firmware
            belongs to the card: use device.pf().mlx()).

        Raises:
            InvalidValue: the device is not on the PCI bus."""
        if self.driver not in MLX_DRIVERS or self.role == "vf":
            return None
        return Mlx(self.node, self._pci("firmware"))


@dataclass(frozen=True)
class Mlx:
    """The Mellanox questions of a PF or a device. Get it from device.mlx(). The commands run under sudo,
    because they read the card through its PCI configuration space."""

    node: "Node" = field(compare=False, repr=False)
    address: str  # the PCI address of the card

    def firmware(self) -> MlxFirmware:
        """The firmware of the card (sudo mstflint -d <address> query).

        Returns:
            The MlxFirmware.

        Raises:
            InvalidValue: the address has a wrong form.
            CommandFailed: mstflint fails or is not installed.
            Error: SSH does not reach the node, or the command does not end in time."""
        address = _values.device_address(self.address)
        fields = colon_pairs(self.node.run(["mstflint", "-d", address, "query"], sudo=True, timeout=60).stdout)
        return MlxFirmware(
            version=fields.get("FW Version", ""),
            psid=fields.get("PSID", ""),
            release_date=fields.get("FW Release Date", ""),
            raw=fields,
        )

    def config(self) -> dict[str, MlxParam]:
        """The firmware settings of the card (sudo mlxconfig -d <address> -e query), for example
        {"SRIOV_EN": MlxParam("False(0)", "True(1)", "True(1)")}.

        Returns:
            The settings by name.

        Raises:
            InvalidValue: the address has a wrong form.
            CommandFailed: mlxconfig fails or is not installed.
            Error: SSH does not reach the node, or the command does not end in time."""
        address = _values.device_address(self.address)
        out = self.node.run(["mlxconfig", "-d", address, "-e", "query"], sudo=True, timeout=120).stdout
        return parse_mlxconfig(out)


def device_at(node: "Node", path: str) -> Device | None:
    """The device at a sysfs path, for example /sys/class/net/eth0/device. Returns None if the path does
    not exist."""
    found = parse_devices(node, node.run(["sh", "-c", DEVICE_FIELDS, "sh", path]).stdout)
    return found[0] if found else None


def parse_devices(node: "Node", text: str) -> list[Device]:
    """The devices in the output of DEVICE_FIELDS, without duplicates."""
    found: dict[str, Device] = {}
    for block in text.split("\n\n"):
        fields = dict(line.partition("=")[::2] for line in block.splitlines() if "=" in line)
        address = fields.get("address")
        if not address or address in found:
            continue
        role: Role = "vf" if "physfn" in fields else "pf" if "sriov" in fields else "device"
        numa = int(fields.get("numa", "-1"))
        found[address] = Device(
            node=node,
            address=address,
            bus=fields.get("bus", ""),
            driver=fields.get("driver", ""),
            role=role,
            numa_node=numa if numa >= 0 else None,
        )
    return list(found.values())


def parse_mlxconfig(text: str) -> dict[str, MlxParam]:
    """The rows after "Configurations:" in mlxconfig -e query: an optional "*" (changed from the
    default), the name, and the default, current and next-boot values."""
    found: dict[str, MlxParam] = {}
    rows = False
    for line in text.splitlines():
        if line.startswith("Configurations:"):
            rows = True
            continue
        parts = line.replace("*", " ", 1).split() if line.startswith("*") else line.split()
        if rows and len(parts) == 4:
            found[parts[0]] = MlxParam(default=parts[1], current=parts[2], next_boot=parts[3])
    return found


def colon_pairs(text: str) -> dict[str, str]:
    """The "key: value" lines of a text, split at the first colon."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip():
            found[key.strip()] = value.strip()
    return found


def _vf(vf: dict[str, Any], addresses: dict[int, str]) -> "Vf":
    """One VF of the vfinfo_list of ip -j -d link."""
    index = vf.get("vf")
    if not isinstance(index, int):
        raise JSONError(f"ip -j -d link: a VF with no index: {vf}")
    vlans = items(vf, "vlan_list")
    return Vf(
        index=index,
        address=addresses.get(index, ""),
        mac=str(vf.get("address") or ""),
        vlan=int(vlans[0].get("vlan") or 0) if vlans else int(vf.get("vlan") or 0),
        spoof_check=vf.get("spoofchk") is True,
        trust=vf.get("trust") is True,
        link_state=str(vf.get("link_state") or ""),
        raw=vf,
    )
