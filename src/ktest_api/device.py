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

import shlex
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from . import _values
from ._json import dig, items
from ._util import Duration
from .errors import CommandFailed, JSONError, NotFound

if TYPE_CHECKING:
    from .node import Node
    from .result import Result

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


@dataclass
class DevlinkInfo:
    """The devlink information of a device (devlink -j dev info). A field that the driver does not show
    is empty."""

    driver: str
    serial_number: str
    fixed: dict[str, str]  # the versions of the hardware, for example {"board.id": "MT_0000000080"}
    running: dict[str, str]  # the versions that run now, for example {"fw.version": "16.35.2000"}
    stored: dict[str, str]  # the versions in the flash, for the next boot
    raw: dict[str, Any] = field(compare=False, repr=False)  # the JSON object of devlink


@dataclass
class DevlinkParam:
    """One devlink parameter of a device (devlink -j dev param show)."""

    name: str  # for example "enable_roce"
    type: str  # "generic" or "driver-specific"
    values: dict[str, Any]  # the value of each configuration mode, for example {"driverinit": True}
    raw: dict[str, Any] = field(compare=False, repr=False)  # the JSON object of devlink


def _versions(info: dict[str, Any], kind: str) -> dict[str, str]:
    """Returns the versions of one kind ("fixed", "running", "stored") of devlink dev info as strings, or
    {} if devlink shows none. Raises nothing."""
    found = dig(info, "versions", kind, default={})
    return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}


def parse_devlink_info(info: dict[str, Any]) -> DevlinkInfo:
    """Read the information of one device, from the "info" of devlink -j dev info.

    Returns:
        The DevlinkInfo. A field that devlink does not show is empty.

    Raises:
        Nothing."""
    return DevlinkInfo(
        driver=str(info.get("driver") or ""),
        serial_number=str(info.get("serial_number") or ""),
        fixed=_versions(info, "fixed"),
        running=_versions(info, "running"),
        stored=_versions(info, "stored"),
        raw=info,
    )


def parse_devlink_param(param: dict[str, Any]) -> DevlinkParam:
    """Read one parameter of devlink -j dev param show.

    Returns:
        The DevlinkParam. A field that devlink does not show is empty.

    Raises:
        Nothing."""
    return DevlinkParam(
        name=str(param.get("name") or ""),
        type=str(param.get("type") or ""),
        values={str(v.get("cmode")): v.get("value") for v in items(param, "values")},
        raw=param,
    )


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
        """Returns the sysfs path of the device. Raises InvalidValue if the bus or the address has a wrong
        form."""
        return f"/sys/bus/{_values.device_address(self.bus)}/devices/{_values.device_address(self.address)}"

    def interfaces(self) -> list[str]:
        """The names of the interfaces of the device (one for most devices, more for a multi-port function).

        Returns:
            The interface names. The list is empty if the device has no interface: the stderr of ls has
            "No such file" (a text match) and the device exists.

        Raises:
            NotFound: the device does not exist any more: its sysfs path is not there.
            InvalidValue: the bus or the address has a wrong form. Nothing runs.
            CommandFailed: ls fails for another reason, for example no access, or `test -e` fails.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        argv = ["ls", "-1", "--", f"{self._path()}/net"]
        res = self.node.run(argv, check=False)
        if res.ok:
            return res.lines()
        if "No such file" in res.stderr:
            raise_if_gone(self.node, self._path(), f"the device {self.address}")
            return []
        raise CommandFailed(self.node.name, shlex.join(argv), res)

    def pf(self) -> "Device | None":
        """The PF of a VF.

        Returns:
            The PF, or None if the device is not a VF (nothing runs), or if the VF exists and has no
            physfn link.

        Raises:
            NotFound: the VF does not exist any more: its sysfs path is not there.
            InvalidValue: the bus or the address has a wrong form. Nothing runs.
            CommandFailed: the shell command that reads /sys fails, or `test -e` fails.
            JSONError: the numa_node of the PF is not a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        if self.role != "vf":
            return None
        found = device_at(self.node, f"{self._path()}/physfn")
        if found is None:
            raise_if_gone(self.node, self._path(), f"the device {self.address}")
        return found

    def vf_count(self) -> VfCount | None:
        """The enabled and the most VFs of a PF.

        Returns:
            The VfCount, or None if the device is not a PF (nothing runs).

        Raises:
            NotFound: the device does not exist any more: cat fails and the sysfs path is not there.
            InvalidValue: the bus or the address has a wrong form. Nothing runs.
            CommandFailed: the sysfs files cannot be read for another reason, or `test -e` fails.
            JSONError: a sysfs file does not hold a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        if self.role != "pf":
            return None
        argv = ["cat", "--", f"{self._path()}/sriov_numvfs", f"{self._path()}/sriov_totalvfs"]
        lines = run_on_device(self.node, argv, self._path(), f"the device {self.address}").lines()
        try:
            return VfCount(enabled=int(lines[0]), total=int(lines[1]))
        except (IndexError, ValueError) as e:
            raise JSONError(f"{self.node.name}: {self.address}: sriov_numvfs and sriov_totalvfs: {lines}") from e

    def vfs(self) -> list[Vf]:
        """The VFs of a PF, with their settings from ip -j -d link.

        Returns:
            The VFs. The list is empty if the device is not a PF (nothing runs), if no VF is enabled, or
            if the PF has no interface (also when the device is gone).

        Raises:
            InvalidValue: the bus or the address, or the name of the interface, has a wrong form.
            CommandFailed: ls, sh or ip fails, for example when the interface is deleted during the call.
            JSONError: the output of ip is not JSON or has an unexpected form, for example a VF with no
                index.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        if self.role != "pf":
            return []
        names = self.interfaces()
        if not names:
            return []
        lines = self.node.run(["sh", "-c", VF_ADDRESSES, "sh", self._path()]).lines()
        links = self.node.run(["ip", "-j", "-d", "link", "show", "dev", _values.ifname(names[0])]).json_list()
        try:
            addresses = {int(index): address for index, _, address in (line.partition(" ") for line in lines)}
            return [_vf(vf, addresses) for link in links for vf in items(link, "vfinfo_list")]
        except (KeyError, TypeError, ValueError) as e:
            raise JSONError(f"{self.node.name}: ip -j -d link: unexpected output: {e!r}") from e

    def _devlink_handle(self) -> str | None:
        """The devlink handle of the device (pci/<address>), if its driver has a devlink instance for it.

        Returns:
            The handle, or None if the device is not on the PCI bus (nothing runs), or if `devlink dev show`
            does not list the device: the driver has no devlink instance for it.

        Raises:
            NotFound: the device does not exist any more: devlink fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: devlink fails or is not installed, or `test -e` fails.
            JSONError: the output of devlink has an unexpected form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        if self.bus != "pci":
            return None
        handle = f"pci/{_values.device_address(self.address)}"
        res = run_on_device(self.node, ["devlink", "-j", "dev", "show"], self._path(), f"the device {self.address}")
        listed = res.json().get("dev", {})
        if not isinstance(listed, dict):
            raise JSONError(f"{self.node.name}: devlink dev show: unexpected output")
        return handle if handle in listed else None

    def devlink_info(self) -> DevlinkInfo | None:
        """The devlink information of the device (devlink -j dev info): the driver, the serial number, and the
        running and stored firmware versions.

        Returns:
            The DevlinkInfo, or None if the device is not on the PCI bus (nothing runs), or if its driver
            has no devlink instance for it. If devlink shows no info for the device, the fields are empty.

        Raises:
            NotFound: the device does not exist any more: devlink fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: devlink fails or is not installed, or `test -e` fails.
            JSONError: the output of devlink has an unexpected form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        handle = self._devlink_handle()
        if handle is None:
            return None
        res = run_on_device(
            self.node, ["devlink", "-j", "dev", "info", handle], self._path(), f"the device {self.address}"
        )
        info = dig(res.json(), "info", handle, default={})
        if not isinstance(info, dict):
            raise JSONError(f"{self.node.name}: devlink dev info: unexpected output for {handle}")
        return parse_devlink_info(info)

    def devlink_params(self) -> list[DevlinkParam]:
        """The devlink parameters of the device (devlink -j dev param show).

        Returns:
            The parameters. The list is empty if the driver has none, if the driver has no devlink
            instance for the device, or if the device is not on the PCI bus (nothing runs).

        Raises:
            NotFound: the device does not exist any more: devlink fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: devlink fails or is not installed, or `test -e` fails.
            JSONError: the output of devlink has an unexpected form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        handle = self._devlink_handle()
        if handle is None:
            return []
        res = run_on_device(
            self.node, ["devlink", "-j", "dev", "param", "show", handle], self._path(), f"the device {self.address}"
        )
        found = items(res.json(), "param", handle)
        return [parse_devlink_param(p) for p in found]

    def mlx(self) -> "Mlx | None":
        """The Mellanox questions of the device.

        Returns:
            The Mlx, or None if the driver is not a Mellanox driver, if the device is not on the PCI bus,
            or if the device is a VF (the firmware belongs to the card: use device.pf().mlx()). Nothing
            runs.

        Raises:
            InvalidValue: the address has a wrong form."""
        if self.driver not in MLX_DRIVERS or self.role == "vf" or self.bus != "pci":
            return None
        return Mlx(self.node, _values.device_address(self.address))


@dataclass(frozen=True)
class Mlx:
    """The Mellanox questions of a PF or a device. Get it from device.mlx(). The commands run under sudo,
    because they read the card through its PCI configuration space."""

    node: "Node" = field(compare=False, repr=False)
    address: str  # the PCI address of the card

    def firmware(self) -> MlxFirmware:
        """The firmware of the card (mstflint -d <address> query, under sudo).

        Returns:
            The MlxFirmware. A field that mstflint does not show is "".

        Raises:
            NotFound: the card does not exist any more: mstflint fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: mstflint fails or is not installed, or `test -e` fails.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        address = _values.device_address(self.address)
        argv = ["mstflint", "-d", address, "query"]
        fields = colon_pairs(
            run_on_device(self.node, argv, pci_path(address), f"the card {address}", sudo=True, timeout=60).stdout
        )
        return MlxFirmware(
            version=fields.get("FW Version", ""),
            psid=fields.get("PSID", ""),
            release_date=fields.get("FW Release Date", ""),
            raw=fields,
        )

    def config(self) -> dict[str, MlxParam]:
        """The firmware settings of the card (mlxconfig -d <address> -e query, under sudo), for example
        {"SRIOV_EN": MlxParam("False(0)", "True(1)", "True(1)")}.

        Returns:
            The settings by name. It is empty if the output has no rows after "Configurations:".

        Raises:
            NotFound: the card does not exist any more: mlxconfig fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: mlxconfig fails or is not installed, or `test -e` fails.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        address = _values.device_address(self.address)
        argv = ["mlxconfig", "-d", address, "-e", "query"]
        out = run_on_device(self.node, argv, pci_path(address), f"the card {address}", sudo=True, timeout=120).stdout
        return parse_mlxconfig(out)


def pci_path(address: str) -> str:
    """The sysfs path of a PCI device. The caller checks the address.

    Returns:
        The path, for example /sys/bus/pci/devices/0000:3b:00.0.

    Raises:
        Nothing."""
    return f"/sys/bus/pci/devices/{address}"


def raise_if_gone(node: "Node", path: str, what: str) -> None:
    """Raise NotFound if the sysfs path of a device does not exist. It runs `test -e <path>` as the SSH
    user.

    Returns:
        None: the path exists.

    Raises:
        NotFound: the path does not exist (test gives 1).
        CommandFailed: test fails (exit code 2 or more).
        Unreachable: SSH does not reach the node.
        WaitTimeout: the command does not end in time."""
    res = node.run(["test", "-e", path], check=False)
    if res.rc == 1:
        raise NotFound(f"{node.name}: {what} does not exist any more: {path} is not there")
    if not res.ok:
        raise CommandFailed(node.name, shlex.join(["test", "-e", path]), res)


def run_on_device(
    node: "Node", argv: list[str], path: str, what: str, sudo: bool = False, timeout: Duration = 60
) -> "Result":
    """Run a command about a device. If it fails, find out if the device is gone.

    Returns:
        The Result of the command, with exit code 0.

    Raises:
        NotFound: the command fails and the sysfs path of the device does not exist.
        CommandFailed: the command fails and the device exists, or `test -e` fails.
        Unreachable: SSH does not reach the node.
        WaitTimeout: a command does not end in time."""
    res = node.run(argv, sudo=sudo, timeout=timeout, check=False)
    if not res.ok:
        raise_if_gone(node, path, what)
        raise CommandFailed(node.name, shlex.join(argv), res)
    return res


def device_at(node: "Node", path: str) -> Device | None:
    """Read the device at a sysfs path, for example /sys/class/net/eth0/device. A shell script runs as the
    SSH user.

    Returns:
        The Device, or None if the path does not exist.

    Raises:
        CommandFailed: the shell script fails.
        JSONError: the numa_node of the device is not a number.
        Unreachable: SSH does not reach the node.
        WaitTimeout: the command does not end in time."""
    found = parse_devices(node, node.run(["sh", "-c", DEVICE_FIELDS, "sh", path]).stdout)
    return found[0] if found else None


def parse_devices(node: "Node", text: str) -> list[Device]:
    """Read the devices in the output of DEVICE_FIELDS, without duplicates.

    Returns:
        The devices. A block with no address is left out.

    Raises:
        JSONError: the numa_node of a device is not a number."""
    found: dict[str, Device] = {}
    for block in text.split("\n\n"):
        fields = dict(line.partition("=")[::2] for line in block.splitlines() if "=" in line)
        address = fields.get("address")
        if not address or address in found:
            continue
        role: Role = "vf" if "physfn" in fields else "pf" if "sriov" in fields else "device"
        try:
            numa = int(fields.get("numa", "-1"))
        except ValueError as e:
            raise JSONError(f"{node.name}: {address}: numa_node is not a number: {fields.get('numa')!r}") from e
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
    """Read the rows after "Configurations:" in mlxconfig -e query: an optional "*" (changed from the
    default), the name, and the default, current and next-boot values.

    Returns:
        The settings by name. A row with another count of columns is left out.

    Raises:
        Nothing."""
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
    """Read the "key: value" lines of a text, split at the first colon.

    Returns:
        The values by key, with no spaces at the ends. A line with no colon or no key is left out.

    Raises:
        Nothing."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip():
            found[key.strip()] = value.strip()
    return found


def _vf(vf: dict[str, Any], addresses: dict[int, str]) -> "Vf":
    """Returns the Vf of one item of the vfinfo_list of ip -j -d link. Raises JSONError if the item has
    no index, and ValueError or TypeError if the VLAN is not a number (Device.vfs turns them into
    JSONError)."""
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
