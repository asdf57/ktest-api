"""The hardware behind a network interface: one device on a bus, mostly a PCI function.

    eth = node.netns.interface("enp59s0f0")
    dev = eth.device()                  # None for veth, bridge, vxlan, lo
    if dev and dev.role == "pf":
        print(dev.vf_count(), [vf.mac for vf in dev.vfs() or []])
        created = dev.create_vfs(4)     # a Handle: created.undo() removes the VFs
    if dev and (mlx := dev.mlx()):      # None if the card is not Mellanox
        print(mlx.firmware().version)

Each method runs exact commands on the node, with no shell. The Mellanox methods need the mstflint package
on the node: Mlx.firmware() runs mstflint, and Mlx.config() runs mstconfig.
"""

import logging
import posixpath
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from . import _stderr, _values
from ._json import dig, field_dict, field_list, items
from ._stderr import NO_PATH, only, path_not_there
from ._util import Duration, raw_data
from .errors import CommandFailed, InvalidValue, JSONError, NotFound
from .limits import refuse_write
from .result import Handle

if TYPE_CHECKING:
    from .node import Node
    from .result import Result

log = logging.getLogger("ktest_api")

Role = Literal["pf", "vf", "device"]
# The time for one write of sriov_numvfs: the driver makes or removes each VF before the write returns.
NUMVFS_SECONDS = 300
MLX_DRIVERS = ("mlx5_core", "mlx4_core")

# The links and files that read_devices looks for under each sysfs device path.
DEVICE_PARTS = ("", "/subsystem", "/driver", "/physfn", "/sriov_totalvfs")


@dataclass(frozen=True)
class VfCount:
    """The VF counts of a PF, from sysfs."""

    enabled: int  # sriov_numvfs
    total: int  # sriov_totalvfs: the most VFs the PF can have
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)  # the text of each sysfs file


@dataclass(frozen=True)
class Vf:
    """One VF of a PF, with its settings from the vfinfo_list of ip -j -d link of the PF."""

    index: int  # the VF number on the PF (virtfn<index>)
    address: str  # the PCI address of the VF; "" if sysfs does not show it
    mac: str  # the MAC address of the VF, as ip shows it on the PF; "" if ip shows none
    vlan: int  # 0: no VLAN
    spoof_check: bool  # the PF drops the packets of the VF with another source MAC address
    trust: bool  # the VF is trusted: it can change its MAC address and use promiscuous mode
    link_state: str  # "auto", "enable", "disable"
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the VF object of ip -j -d link


@dataclass(frozen=True)
class DevlinkInfo:
    """The devlink information of a device (devlink -j dev info). A field that the driver does not show
    is empty."""

    driver: str
    serial_number: str
    fixed: dict[str, str]  # the versions of the hardware, for example {"board.id": "MT_0000000080"}
    running: dict[str, str]  # the versions that run now, for example {"fw.version": "16.35.2000"}
    stored: dict[str, str]  # the versions in the flash, for the next boot
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the JSON object of devlink


@dataclass(frozen=True)
class DevlinkParam:
    """One devlink parameter of a device (devlink -j dev param show)."""

    name: str  # for example "enable_roce"
    type: str  # "generic" or "driver-specific"
    values: dict[str, Any]  # the value of each configuration mode, for example {"driverinit": True}
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the JSON object of devlink


def _versions(info: dict[str, Any], kind: str) -> dict[str, str]:
    """Returns the versions of one kind ("fixed", "running", "stored") of devlink dev info as strings, or
    {} if devlink shows none. Raises nothing."""
    found = dig(info, "versions", kind, default={})
    return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}


def parse_devlink_info(info: dict[str, Any], raw: bool = False) -> DevlinkInfo:
    """Read the information of one device, from the "info" of devlink -j dev info.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The DevlinkInfo. A field that devlink does not show is empty.

    Raises:
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    return DevlinkInfo(
        driver=str(info.get("driver") or ""),
        serial_number=str(info.get("serial_number") or ""),
        fixed=_versions(info, "fixed"),
        running=_versions(info, "running"),
        stored=_versions(info, "stored"),
        raw=raw_data(raw, info),
    )


def parse_devlink_param(param: dict[str, Any], raw: bool = False) -> DevlinkParam:
    """Read one parameter of devlink -j dev param show.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The DevlinkParam. A field that devlink does not show is empty.

    Raises:
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    return DevlinkParam(
        name=str(param.get("name") or ""),
        type=str(param.get("type") or ""),
        values={str(v.get("cmode")): v.get("value") for v in items(param, "values")},
        raw=raw_data(raw, param),
    )


@dataclass(frozen=True)
class MlxFirmware:
    """The firmware of a Mellanox card, from mstflint query."""

    version: str  # "FW Version"
    psid: str  # "PSID": the board ID that a firmware image must match
    release_date: str  # "FW Release Date"
    raw: dict[str, str] | None = field(
        default=None, compare=False, repr=False
    )  # all the "key: value" lines of mstflint query


@dataclass(frozen=True)
class MlxParam:
    """One firmware setting of a Mellanox card, from mstconfig query."""

    default: str  # the default value of the firmware, for example "False(0)"
    current: str  # the value that the card uses now
    next_boot: str  # differs from current while a change waits for a reboot or a firmware reset
    raw: str | None = field(default=None, compare=False, repr=False)  # the row of mstconfig query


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
    # The link targets of find ({"<path>/driver": "../../mlx5_core", ...}) and the text of numa_node
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)

    def _path(self) -> str:
        """Returns the sysfs path of the device. Raises InvalidValue if the bus or the address has a wrong
        form."""
        return f"/sys/bus/{_values.device_address(self.bus)}/devices/{_values.device_address(self.address)}"

    def interfaces(self) -> list[str]:
        """The names of the interfaces of the device (one for most devices, more for a multi-port function).

        Returns:
            The interface names. The list is empty if the device has no interface: the stderr of ls has
            "No such file" or "Not a directory" (a text match) and the device exists.

        Raises:
            NotFound: the device does not exist any more: its sysfs path is not there.
            InvalidValue: the bus or the address has a wrong form. Nothing runs.
            CommandFailed: ls fails for another cause, for example no access, or `stat` fails.
            JSONError: a line of ls is not an interface name.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        argv = ["ls", "-1", "--", f"{self._path()}/net"]
        res = self.node.run(argv, check=False)
        if res.ok:
            try:
                return [_values.ifname(name) for name in res.lines()]
            except InvalidValue as e:
                raise JSONError(f"{self.node.name}: {shlex.join(argv)}: {e}") from e
        if path_not_there(res.rc, res.stderr):
            raise_if_gone(self.node, self._path(), f"the device {self.address}")
            return []
        raise CommandFailed(self.node.name, shlex.join(argv), res)

    def pf(self, raw: bool = False) -> "Device | None":
        """The PF of a VF.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The PF, or None if the device is not a VF (nothing runs), or if the VF exists and has no
            physfn link.

        Raises:
            NotFound: the VF does not exist any more: its sysfs path is not there.
            InvalidValue: the bus or the address has a wrong form. Nothing runs.
            CommandFailed: find or grep fails when it reads /sys, or `stat` fails.
            JSONError: the numa_node of the PF is not a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        if self.role != "vf":
            return None
        found = device_at(self.node, f"{self._path()}/physfn", raw)
        if found is None:
            raise_if_gone(self.node, self._path(), f"the device {self.address}")
        return found

    def vf_count(self, raw: bool = False) -> VfCount | None:
        """The enabled and the most VFs of a PF.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The VfCount, or None if the device is not a PF (nothing runs).

        Raises:
            NotFound: the device does not exist any more: cat fails and the sysfs path is not there.
            InvalidValue: the bus or the address has a wrong form. Nothing runs.
            CommandFailed: cat fails for another cause, or `stat` fails.
            JSONError: a sysfs file does not hold a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        if self.role != "pf":
            return None
        argv = ["cat", "--", f"{self._path()}/sriov_numvfs", f"{self._path()}/sriov_totalvfs"]
        lines = run_on_device(self.node, argv, self._path(), f"the device {self.address}").lines()
        try:
            data = {"sriov_numvfs": lines[0], "sriov_totalvfs": lines[1]}
            return VfCount(enabled=int(lines[0]), total=int(lines[1]), raw=raw_data(raw, data))
        except (IndexError, ValueError) as e:
            raise JSONError(f"{self.node.name}: {self.address}: sriov_numvfs and sriov_totalvfs: {lines}") from e

    def vfs(self, raw: bool = False) -> list[Vf] | None:
        """The VFs of a PF, with their settings from ip -j -d link.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The VFs, or None if the device is not a PF (nothing runs), as vf_count(). The list is empty if no
            VF is enabled, or if the PF has no interface.

        Raises:
            NotFound: the device does not exist any more: its sysfs path is not there.
            InvalidValue: the bus or the address, or the name of the interface, has a wrong form.
            CommandFailed: ls, find or ip fails, for example when the interface is deleted during the call,
                or `stat` fails.
            JSONError: the output of ip is not JSON or has a wrong form, for example a VF with no
                index.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        if self.role != "pf":
            return None
        names = self.interfaces()
        return self._vfs_of(names[0], raw) if names else []

    def _vfs_of(self, ifname: str, raw: bool = False) -> list[Vf]:
        """The VFs of the PF, with the settings that ip -j -d link shows on its interface `ifname`. Returns the
        VFs. Raises InvalidValue for a wrong interface name, CommandFailed if find or ip fails, JSONError for a
        wrong output, and Unreachable or WaitTimeout from SSH."""
        argv = ["find", "-H", self._path(), "-mindepth", "1", "-maxdepth", "1", "-name", "virtfn*"]
        lines = self.node.run([*argv, "-printf", "%f\t%l\n"]).lines()
        links = self.node.run(["ip", "-j", "-d", "link", "show", "dev", _values.ifname(ifname)]).json_list()
        try:
            addresses = {
                int(name.removeprefix("virtfn")): posixpath.basename(target)
                for name, _, target in (line.partition("\t") for line in lines)
            }
            return [_vf(vf, addresses, raw) for link in links for vf in items(link, "vfinfo_list")]
        except (KeyError, TypeError, ValueError) as e:
            raise JSONError(f"{self.node.name}: ip -j -d link: unexpected output: {e!r}") from e

    def create_vfs(self, count: int) -> Handle:
        """Create `count` VFs on the PF. It needs root: the exact command `tee -- <sysfs path>/sriov_numvfs`
        under sudo writes the count. It returns when the write returns. It does not wait for the interfaces of
        the VFs. The kernel refuses a change from one count above 0 to another. Thus the PF must have no VF, or
        `count` VFs: remove_vfs() removes them. The method does not remove them itself.
        1. Limits.read_only refuses the call first.
        2. The count must be an int of 1 or more.
        3. vf_count() reads the counts as the SSH user. If the PF has `count` VFs, nothing changes.
        4. The write.

        Returns:
            A Handle. Its undo() writes 0: it removes the VFs. If the PF had `count` VFs, undo() does nothing.
            undo() raises NotFound, CommandFailed, Unreachable or WaitTimeout as the write.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            TypeError: count is not an int. Nothing runs.
            InvalidValue: count is less than 1 (nothing runs), the device is not a PF (its role is not "pf":
                nothing runs), count is more than sriov_totalvfs, or the PF has VFs and not `count` VFs. Nothing
                changes.
            NotFound: the device does not exist any more: its sysfs path is not there.
            CommandFailed: cat fails, or tee fails, for example "Cannot allocate memory".
            JSONError: a sysfs file does not hold a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.node.name, "create_vfs()")
        _values.count(count, "count")
        counts = self._pf_counts("create_vfs()")
        if count > counts.total:
            raise InvalidValue(
                f"{self.node.name}: {self.address}: count {count}: the PF has at most {counts.total} VFs"
            )
        if counts.enabled == count:
            return Handle()
        if counts.enabled != 0:
            raise InvalidValue(
                f"{self.node.name}: {self.address} has {counts.enabled} VFs: the kernel changes the count only from 0. "
                "Call remove_vfs() first"
            )
        self._write_numvfs(count)
        return Handle(lambda: self._write_numvfs(0))

    def remove_vfs(self) -> Handle:
        """Remove all VFs of the PF. It needs root: the exact command `tee -- <sysfs path>/sriov_numvfs` under
        sudo writes 0. The kernel removes the interfaces of the VFs, also in the namespace of a pod or a
        container.
        1. Limits.read_only refuses the call first.
        2. vf_count() reads the count as the SSH user. If the PF has no VF, nothing changes.
        3. The write.

        Returns:
            A Handle. Its undo() writes the old count: it makes new VFs. The new VFs do not get the settings
            or the network namespaces of the old VFs. If the PF had no VF, undo() does nothing. undo() raises
            NotFound, CommandFailed, Unreachable or WaitTimeout as the write.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the device is not a PF (its role is not "pf"). Nothing runs.
            NotFound: the device does not exist any more: its sysfs path is not there.
            CommandFailed: cat or tee fails.
            JSONError: a sysfs file does not hold a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.node.name, "remove_vfs()")
        counts = self._pf_counts("remove_vfs()")
        if counts.enabled == 0:
            return Handle()
        self._write_numvfs(0)
        return Handle(lambda: self._write_numvfs(counts.enabled))

    def set_vf(
        self,
        index: int,
        mac: str | None = None,
        vlan: int | None = None,
        trust: bool | None = None,
        spoofchk: bool | None = None,
    ) -> Handle:
        """Change the settings of one VF on its PF. It needs root: it runs the exact command
        `ip link set dev <PF interface> vf <index> [mac <mac>] [vlan <vlan>] [trust on|off] [spoofchk on|off]`
        under sudo, with the given settings only. Give at least one setting.
        - mac: the MAC address of the VF, for example "02:00:00:00:00:01".
        - vlan: the VLAN ID that the PF puts on the packets of the VF, 0 to 4095. 0 is no VLAN.
        - trust: the VF can change its MAC address and use promiscuous mode.
        - spoofchk: the PF drops the packets of the VF with another source MAC address.
        1. Limits.read_only refuses the call first.
        2. The checks of the values.
        3. The PF interface (interfaces()) and the old settings of the VF (vfs()), as the SSH user.
        4. The change of the given settings that have another value now. A setting that has the given value
           already is not in the command. Thus a VLAN that does not change keeps its QoS.

        Returns:
            A Handle. Its undo() sets the old values of the changed settings with the same command. A VLAN
            goes back with QoS 0. If each given setting has the given value already, nothing runs and undo()
            does nothing. undo() raises NotFound, CommandFailed, Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            TypeError: index or vlan is not an int, mac is not a str, or trust or spoofchk is not a bool.
                Nothing runs.
            InvalidValue: no setting, index is less than 0, the MAC address has a wrong form, vlan is not 0 to
                4095, or the device is not a PF (its role is not "pf"). Nothing runs.
            NotFound: the PF has no VF with the index, or no interface (nothing changes), or the device or its
                interface does not exist any more.
            CommandFailed: ls, find or ip fails, for example "Operation not supported" from the driver.
            JSONError: the output of ip has a wrong form, or ip shows no MAC address of the VF and mac is
                given (the undo cannot set it back). Nothing changes.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.node.name, "set_vf()")
        _values.count(index, "index", minimum=0)
        wanted: dict[str, str] = {}
        if mac is not None:
            wanted["mac"] = _values.mac_address(_values.text(mac, "mac"))
        if vlan is not None:
            wanted["vlan"] = str(_values.number_in(vlan, "vlan", 0, 4095))
        if trust is not None:
            wanted["trust"] = _on_off(_values.boolean(trust, "trust"))
        if spoofchk is not None:
            wanted["spoofchk"] = _on_off(_values.boolean(spoofchk, "spoofchk"))
        if not wanted:
            raise InvalidValue("set_vf(): give at least one setting: mac, vlan, trust or spoofchk")
        self._need_pf("set_vf()")
        names = self.interfaces()
        if not names:
            raise NotFound(f"{self.node.name}: the PF {self.address} has no interface: no VF {index}")
        old = next((vf for vf in self._vfs_of(names[0]) if vf.index == index), None)
        if old is None:
            raise NotFound(f"{self.node.name}: the PF {self.address} ({names[0]}) has no VF {index}")
        if mac is not None and not old.mac:
            raise JSONError(f"{self.node.name}: ip -j -d link {names[0]}: no MAC address of VF {index}")
        before = {
            "mac": old.mac,
            "vlan": str(old.vlan),
            "trust": _on_off(old.trust),
            "spoofchk": _on_off(old.spoof_check),
        }
        changed = {key: value for key, value in wanted.items() if before[key].lower() != value}
        if not changed:
            return Handle()
        restore = {key: before[key] for key in changed}
        self._set_vf(names[0], index, changed)
        return Handle(lambda: self._set_vf(names[0], index, restore))

    def _need_pf(self, call: str) -> None:
        """Raise InvalidValue if the device is not a PF. Runs nothing. Returns None."""
        if self.role != "pf":
            raise InvalidValue(f"{self.node.name}: {call}: {self.address} is not a PF: its role is {self.role!r}")

    def _pf_counts(self, call: str) -> VfCount:
        """The VF counts of the PF. Returns the VfCount. Raises InvalidValue if the device is not a PF
        (nothing runs), and each error of vf_count()."""
        self._need_pf(call)
        counts = self.vf_count()
        assert counts is not None  # a PF has counts
        return counts

    def _write_numvfs(self, count: int) -> None:
        """Write the VF count with the exact command `tee -- <sysfs path>/sriov_numvfs` under sudo. Returns
        nothing. Raises NotFound if the command fails and the device is gone, CommandFailed if it fails for
        another cause, and Unreachable or WaitTimeout. The driver can take some seconds for each VF."""
        log.info("%s: write %d to sriov_numvfs of %s", self.node.name, count, self.address)
        argv = ["tee", "--", f"{self._path()}/sriov_numvfs"]
        res = self.node.run(argv, sudo=True, stdin=f"{count}\n", timeout=NUMVFS_SECONDS, check=False)
        if not res.ok:
            if res.rc != 127:
                raise_if_gone(self.node, self._path(), f"the device {self.address}")
            raise CommandFailed(self.node.name, shlex.join(argv), res)

    def _set_vf(self, ifname: str, index: int, settings: dict[str, str]) -> None:
        """Run `ip link set dev <ifname> vf <index> <key> <value> ...` under sudo. Returns nothing. Raises
        NotFound if ip cannot find the interface, CommandFailed if ip fails for another cause, and
        Unreachable or WaitTimeout."""
        log.info("%s: set VF %d of %s: %s", self.node.name, index, ifname, settings)
        argv = ["ip", "link", "set", "dev", ifname, "vf", str(index)]
        argv += [part for key, value in settings.items() for part in (key, value)]
        res = self.node.run(argv, sudo=True, timeout=30, check=False)
        if _stderr.says(res.rc, res.stderr, _stderr.CANNOT_FIND_DEVICE):
            raise NotFound(f"{self.node.name}: the interface {ifname} does not exist any more")
        if not res.ok:
            raise CommandFailed(self.node.name, shlex.join(argv), res)

    def _devlink_handle(self) -> str | None:
        """The devlink handle of the device (pci/<address>), if its driver has a devlink instance for it.

        Returns:
            The handle, or None if the device is not on the PCI bus (nothing runs), or if `devlink dev show`
            does not list the device: the driver has no devlink instance for it.

        Raises:
            NotFound: the device does not exist any more: devlink fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: devlink fails or is not installed, or `stat` fails.
            JSONError: the output of devlink has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        if self.bus != "pci":
            return None
        handle = f"pci/{_values.device_address(self.address)}"
        res = run_on_device(self.node, ["devlink", "-j", "dev", "show"], self._path(), f"the device {self.address}")
        listed = res.json().get("dev")
        if not isinstance(listed, dict):
            raise JSONError(f"{self.node.name}: devlink dev show: the output has no object dev: {res.stdout[:200]!r}")
        if handle not in listed:
            raise_if_gone(self.node, self._path(), f"the device {self.address}")
            return None
        return handle

    def devlink_info(self, raw: bool = False) -> DevlinkInfo | None:
        """The devlink information of the device (devlink -j dev info): the driver, the serial number, and the
        running and stored firmware versions.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The DevlinkInfo, or None if the device is not on the PCI bus (nothing runs), if its driver has no
            devlink instance for it, or if the driver cannot give the info: devlink fails and its stderr has
            "not supported" (a text match, case ignored), for example mlx4_core or a kernel before 6.2.
            If devlink shows no info for the device, the fields are empty.

        Raises:
            NotFound: the device does not exist any more: devlink fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: devlink fails for another cause or is not installed, or `stat` fails.
            JSONError: the output of devlink has a wrong form: devlink dev show has no object "dev", or
                devlink dev info has no object for the device.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        handle = self._devlink_handle()
        if handle is None:
            return None
        argv = ["devlink", "-j", "dev", "info", handle]
        res = self.node.run(argv, check=False)
        if _stderr.says(res.rc, res.stderr, _stderr.NOT_SUPPORTED):
            return None
        if not res.ok:
            if res.rc != 127:
                raise_if_gone(self.node, self._path(), f"the device {self.address}")
            raise CommandFailed(self.node.name, shlex.join(argv), res)
        info = dig(res.json(), "info", handle)
        if not isinstance(info, dict):
            raise JSONError(f"{self.node.name}: devlink dev info: the output has no object info.{handle}")
        return parse_devlink_info(info, raw)

    def devlink_params(self, raw: bool = False) -> list[DevlinkParam]:
        """The devlink parameters of the device. It runs devlink -j dev param show with no device, because an
        older kernel refuses a selected device. Thus it reads the parameters of all devices, and keeps the
        ones of this device.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The parameters. The list is empty if the driver has none, if the driver has no devlink
            instance for the device, or if the device is not on the PCI bus (nothing runs). The list is
            also empty if the output of devlink has no "param" object, or no item for the device.

        Raises:
            NotFound: the device does not exist any more: devlink fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: devlink fails or is not installed, or `stat` fails.
            JSONError: the output of devlink has a wrong form: "param" is not an object, the item of the
                device is not a list, or a parameter is not an object.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        handle = self._devlink_handle()
        if handle is None:
            return []
        # All the devices: a kernel older than iproute2 refuses `param show <handle>` ("Dump selectors are
        # not supported by kernel for this command"). The dump has the same form, by handle.
        argv = ["devlink", "-j", "dev", "param", "show"]
        res = run_on_device(self.node, argv, self._path(), f"the device {self.address}")
        what = f"{self.node.name}: {shlex.join(argv)}"
        params = field_dict(res.json(), what, "param")
        if handle not in params:
            raise_if_gone(self.node, self._path(), f"the device {self.address}")
            return []
        return [parse_devlink_param(p, raw) for p in field_list(params, what, handle)]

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
    because they read the card through its PCI configuration space. The node needs the mstflint package:
    it has the programs mstflint and mstconfig."""

    node: "Node" = field(compare=False, repr=False)
    address: str  # the PCI address of the card

    def firmware(self, raw: bool = False) -> MlxFirmware:
        """The firmware of the card (mstflint -d <address> query, under sudo). mstflint is in the mstflint
        package.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The MlxFirmware. release_date is "" if mstflint does not show it.

        Raises:
            NotFound: the card does not exist any more: mstflint fails and the sysfs path is not there.
            InvalidValue: the address has a wrong form. Nothing runs.
            CommandFailed: mstflint fails or is not installed, or `stat` fails.
            JSONError: the output of mstflint has no "FW Version" or no "PSID".
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        address = _values.device_address(self.address)
        argv = ["mstflint", "-d", address, "query"]
        fields = colon_pairs(
            run_on_device(self.node, argv, pci_path(address), f"the card {address}", sudo=True, timeout=60).stdout
        )
        if not fields.get("FW Version") or not fields.get("PSID"):
            raise JSONError(f"{self.node.name}: mstflint -d {address} query: no FW Version or PSID: {fields}")
        return MlxFirmware(
            version=fields.get("FW Version", ""),
            psid=fields.get("PSID", ""),
            release_date=fields.get("FW Release Date", ""),
            raw=raw_data(raw, fields),
        )

    def config(self, names: Sequence[str] | None = None, raw: bool = False) -> dict[str, MlxParam]:
        """The firmware settings of the card (mstconfig -d <address> -e query [names], under sudo). mstconfig
        is in the mstflint package. Example: {"SRIOV_EN": MlxParam("False(0)", "True(1)", "True(1)")}. The
        query of all settings takes about 4 seconds for each card.
        - names reads only these settings.
        - A name can select one item of an array, for example "ESWITCH_HAIRPIN_DESCRIPTORS[1]".
        - A name can select a range of items, for example "ESWITCH_HAIRPIN_DESCRIPTORS[0..2]".
        mstconfig stops at the first name that the card does not have. It then writes "Failed to find
        Param / TLV with name 'X'", or "Failed to find Param / index out of range: X[1]" for an item of an
        array. Then the method runs mstconfig again without that name. For a range, mstconfig names one item
        of it ("X[0]" for "X[0..2]"). Then the method leaves out the whole range.
        raw=True: .raw of each MlxParam holds its row of mstconfig. Else .raw is None.

        Returns:
            The settings by name (each item of a range by its own name). A name that the card does not have
            is not in the result. It is empty if the output has no rows after "Configurations:", or if the
            card has none of the names.

        Raises:
            NotFound: the card does not exist any more: mstconfig fails and the sysfs path is not there.
            InvalidValue: the address or a name has a wrong form. Nothing runs.
            TypeError: names is not a list of str, or raw is not a bool. Nothing runs.
            CommandFailed: mstconfig fails or is not installed, or `stat` fails.
            JSONError: the output of mstconfig has no line "Configurations:".
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        _values.boolean(raw, "raw")
        address = _values.device_address(self.address)
        wanted = [_values.mlx_setting(n) for n in _values.texts(names, "names")] if names is not None else None
        while True:
            if wanted == []:
                return {}  # the card has none of the names; an empty list must not query all settings
            argv = ["mstconfig", "-d", address, "-e", "query", *(wanted or [])]
            res = self.node.run(argv, sudo=True, timeout=120, check=False)
            if res.ok:
                return parse_mstconfig(res.stdout, raw)
            unknown = _stderr.unknown_mlx_setting(res.rc, res.stdout + res.stderr)
            dropped = _unknown_names(wanted, unknown) if wanted and unknown else []
            if wanted is None or not dropped:
                if res.rc != 127:
                    raise_if_gone(self.node, pci_path(address), f"the card {address}")
                raise CommandFailed(self.node.name, shlex.join(argv), res)
            wanted = [w for w in wanted if w not in dropped]


def _unknown_names(wanted: list[str], name: str) -> list[str]:
    """The names of a query that mstconfig refuses with the error about `name`. This is the name itself.
    Else it is each range of wanted with the same base name (before "["): mstconfig names one item of a
    range.

    Returns:
        The names to leave out. The list is empty if no name of wanted fits. Raises nothing."""
    if name in wanted:
        return [name]
    base = name.partition("[")[0]
    return [w for w in wanted if ".." in w and w.partition("[")[0] == base]


def pci_path(address: str) -> str:
    """The sysfs path of a PCI device. The caller checks the address.

    Returns:
        The path, for example /sys/bus/pci/devices/0000:3b:00.0.

    Raises:
        Nothing."""
    return f"/sys/bus/pci/devices/{address}"


def raise_if_gone(node: "Node", path: str, what: str) -> None:
    """Raise NotFound if the sysfs path of a device does not exist. It runs `stat -L -- <path>` as the SSH
    user without Limits.allowed_file_paths: a sysfs device check is not a caller file read.

    Returns:
        None: the path exists.

    Raises:
        NotFound: the path does not exist.
        CommandFailed: stat fails for another cause.
        Unreachable: SSH does not reach the node.
        WaitTimeout: the command does not end in time."""
    cmd = ["stat", "-L", "--", path]
    res = node.run(cmd, check=False)
    if res.ok:
        return
    if path_not_there(res.rc, res.stderr):
        raise NotFound(f"{node.name}: {what} does not exist any more: {path} is not there")
    raise CommandFailed(node.name, shlex.join(cmd), res)


def run_on_device(
    node: "Node", argv: list[str], path: str, what: str, sudo: bool = False, timeout: Duration = 60
) -> "Result":
    """Run a command about a device. If it fails, find out if the device is gone.

    Returns:
        The Result of the command, with exit code 0.

    Raises:
        NotFound: the command fails and the sysfs path of the device does not exist.
        CommandFailed: the command fails and the device exists, or it is not installed (exit code 127), or
            `stat` fails.
        Unreachable: SSH does not reach the node.
        WaitTimeout: a command does not end in time.
        TypeError: sudo is not a bool. Nothing runs."""
    _values.boolean(sudo, "sudo")
    res = node.run(argv, sudo=sudo, timeout=timeout, check=False)
    if not res.ok:
        if res.rc != 127:
            raise_if_gone(node, path, what)
        raise CommandFailed(node.name, shlex.join(argv), res)
    return res


def device_at(node: "Node", path: str, raw: bool = False) -> Device | None:
    """Read the device at a sysfs path, for example /sys/class/net/eth0/device, as read_devices does.

    Returns:
        The Device, or None if the path does not exist.

    Raises:
        CommandFailed: find or grep fails.
        JSONError: the output of find has a wrong form, or the numa_node of the device is not a number.
        Unreachable: SSH does not reach the node.
        WaitTimeout: a command does not end in time."""
    found = read_devices(node, [path], raw)
    return found[0] if found else None


def read_devices(node: "Node", paths: list[str], raw: bool = False) -> list[Device]:
    """Read the devices at sysfs device paths, without duplicates. Two exact commands run as the SSH user:
    find prints each link and file of DEVICE_PARTS that exists, with its target, and grep prints each
    numa_node. A path that does not exist adds no device. A path under a regular file (for example
    /sys/class/net/bonding_masters/device: "Not a directory") also adds no device.

    Returns:
        The devices, in the order of the paths. The list is empty if no path exists.

    Raises:
        CommandFailed: find fails for a cause other than a path that does not exist ("No such file" or
            "Not a directory"), or grep fails (an exit code above 2).
        JSONError: the output of find has a wrong form, or the numa_node of a device is not a number.
        Unreachable: SSH does not reach the node.
        WaitTimeout: a command does not end in time."""
    _values.boolean(raw, "raw")
    if not paths:
        return []
    starts = [p + part for p in paths for part in DEVICE_PARTS]
    argv = ["find", *starts, "-maxdepth", "0", "-printf", "%p\t%l\n"]
    links = node.run(argv, check=False)
    # Exit code 1: a path does not exist. Each line of the stderr must tell it: an empty stderr tells nothing.
    clean = links.rc == 0 and not links.stderr.strip()
    if not (clean or (links.rc == 1 and only(links.rc, links.stderr, NO_PATH))):
        raise CommandFailed(node.name, f"find <{len(argv) - 4} sysfs paths> -maxdepth 0", links)
    lines = [line.partition("\t") for line in links.stdout.splitlines()]
    printed = {start for start, _, _ in lines}
    # Each line is "<a path>\t<its link>". Exit code 0: each path exists, so find prints at least one line.
    if not all(tab for _, tab, _ in lines) or (links.rc == 0 and not lines):
        raise JSONError(
            f"{node.name}: find <{len(starts)} sysfs paths>: an output of a wrong form: {links.stdout[:200]!r}"
        )
    found = [p for p in paths if p in printed]
    if not found:
        return []
    argv = ["grep", "-s", "-H", "-e", "", "--", *[f"{p}/numa_node" for p in found]]
    numa = node.run(argv, check=False)
    if numa.rc not in (
        0,
        1,
        2,
    ):  # 1: no line; 2: a file is not there or cannot be read (the -s option hides the message)
        raise CommandFailed(node.name, f"grep -s -H -e '' -- <{len(found)} numa_node files>", numa)
    return parse_devices(node, found, links.stdout, numa.stdout, raw)


def parse_devices(node: "Node", paths: list[str], links: str, numa: str, raw: bool = False) -> list[Device]:
    """Read the devices at sysfs device paths, without duplicates.
    - links is the output of find in read_devices: a path and its link target on each line.
    - numa is the output of grep -H: a path, ":" and the value on each line.
    raw=True: .raw holds the link targets of the path and the text of numa_node. Else .raw is None.

    Returns:
        The devices, in the order of the paths. A path that is not in links adds no device.

    Raises:
        JSONError: the numa_node of a device is not a number.
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    targets = dict(line.split("\t", 1) for line in links.splitlines() if "\t" in line)
    values = numa.splitlines()
    found: dict[str, Device] = {}
    for path in paths:
        if path not in targets:
            continue
        address = posixpath.basename(targets[path] or path)
        if not address or address in found:
            continue
        role: Role = "vf" if f"{path}/physfn" in targets else "pf" if f"{path}/sriov_totalvfs" in targets else "device"
        prefix = f"{path}/numa_node:"
        text = next((v.removeprefix(prefix) for v in values if v.startswith(prefix)), "-1")
        try:
            numa_node = int(text)
        except ValueError as e:
            raise JSONError(f"{node.name}: {address}: numa_node is not a number: {text!r}") from e
        found[address] = Device(
            node=node,
            address=address,
            bus=posixpath.basename(targets.get(f"{path}/subsystem", "")),
            driver=posixpath.basename(targets.get(f"{path}/driver", "")),
            role=role,
            numa_node=numa_node if numa_node >= 0 else None,
            raw=raw_data(raw, _device_raw(path, targets, text)),
        )
    return list(found.values())


def _device_raw(path: str, targets: dict[str, str], numa: str) -> dict[str, Any]:
    """Returns the .raw of a Device: the link target of each part of the path that find printed, and the
    text of numa_node. Raises nothing."""
    links = {k: v for k, v in targets.items() if k == path or k.startswith(f"{path}/")}
    return {"links": links, "numa_node": numa}


def parse_mstconfig(text: str, raw: bool = False) -> dict[str, MlxParam]:
    """Read the rows after "Configurations:" in mstconfig -e query: an optional "*" (changed from the
    default), the name, and the default, current and next-boot values.
    raw=True: .raw of each MlxParam holds its row. Else .raw is None.

    Returns:
        The settings by name. A row with another count of columns (a note) is left out.

    Raises:
        JSONError: the text has no line "Configurations:".
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    if not any(line.startswith("Configurations:") for line in text.splitlines()):
        raise JSONError(f"mstconfig query: the output has no line Configurations: {text[:200]!r}")
    found: dict[str, MlxParam] = {}
    rows = False
    for line in text.splitlines():
        if line.startswith("Configurations:"):
            rows = True
            continue
        parts = line.replace("*", " ", 1).split() if line.startswith("*") else line.split()
        if rows and len(parts) == 4:
            found[parts[0]] = MlxParam(parts[1], parts[2], parts[3], raw=raw_data(raw, line))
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


def _on_off(value: bool) -> str:
    """Returns "on" for True and "off" for False: the form of ip. Raises nothing."""
    return "on" if value else "off"


def _vf(vf: dict[str, Any], addresses: dict[int, str], raw: bool = False) -> "Vf":
    """Returns the Vf of one item of the vfinfo_list of ip -j -d link (.raw: the item with raw=True).
    Raises JSONError if the item has no index, and ValueError or TypeError if the VLAN is not a number
    (Device.vfs turns them into JSONError)."""
    index = vf.get("vf")
    if isinstance(index, bool) or not isinstance(index, int):
        raise JSONError(f"ip -j -d link: a VF with no index: {vf}")
    vlans = items(vf, "vlan_list")
    raw_vlan = vlans[0].get("vlan") if vlans else vf.get("vlan")
    if raw_vlan is None:
        vlan = 0
    elif isinstance(raw_vlan, bool) or not isinstance(raw_vlan, int):
        raise JSONError(f"ip -j -d link: VF {index}: vlan is not a whole number: {raw_vlan!r}")
    else:
        vlan = raw_vlan
    return Vf(
        index=index,
        address=addresses.get(index, ""),
        mac=str(vf.get("address") or ""),
        vlan=vlan,
        spoof_check=vf.get("spoofchk") is True,
        trust=vf.get("trust") is True,
        link_state=str(vf.get("link_state") or ""),
        raw=raw_data(raw, vf),
    )
