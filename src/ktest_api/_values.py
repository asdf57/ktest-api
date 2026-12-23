"""The checks of the values that a method sends to a node. A method calls the check of each value
before it runs a command. A bad value raises InvalidValue, and the node gets nothing."""

import ipaddress
import math
import re
from collections.abc import Mapping
from typing import Any, Literal, cast, get_args

from .errors import InvalidValue

Table = Literal["filter", "nat", "mangle", "raw", "security"]  # the tables of iptables
ScaleKind = Literal["Deployment", "StatefulSet", "ReplicaSet"]  # the kinds that k8s.scale() changes
RestartKind = Literal["Deployment", "StatefulSet", "DaemonSet"]  # the kinds that k8s.rollout_restart() restarts
DnsType = Literal["A", "AAAA", "SRV", "PTR"]  # the record types of NetNS.dns()
TABLES = tuple(str(t) for t in get_args(Table))
DNS_TYPES = tuple(str(t) for t in get_args(DnsType))

UNIT = re.compile(r"[A-Za-z0-9:_.\\@*?\[\]-]{1,255}")  # a systemd unit name, or a glob of names
PRIORITY = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug", *"01234567")
JOURNAL_TIME = re.compile(r"[\w :+.@-]{1,40}")  # "-10m", "2026-12-15 10:00:00", "today", "@1765000000"
# A journal field name as systemd checks it (journal_field_valid): A-Z, 0-9 and "_", not a digit first, at most 64
# characters. A leading "_" is a trusted field: a match can use it.
JOURNAL_FIELD = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
PACKAGE = re.compile(r"[a-z0-9][a-z0-9.+-]*(:[a-z0-9-]+)?")  # a dpkg name, also name:arch
DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")  # a namespace or a container name
API_VERSION = re.compile(r"([a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?/)?v[0-9]+((alpha|beta)[0-9]+)?")  # "v1", "apps/v1"
KIND = re.compile(r"[A-Z][A-Za-z0-9]{0,62}")  # "Pod", "Deployment"
PACKAGE_PATTERN = re.compile(r"[a-z0-9.+*?\[\]:-]{1,128}")  # a dpkg name with glob characters
# The bytes that a Linux interface name must not have (dev_valid_name): NUL, "/", ":" and each byte for which
# the isspace() of the kernel is true. That isspace() is also true for 0xA0.
IFNAME_BAD_BYTES = frozenset(b"\x00/: \t\n\v\f\r\xa0")
IFNAME_MAX_BYTES = 15  # IFNAMSIZ - 1
DEVICE_ADDRESS = re.compile(r"[A-Za-z0-9:._-]{1,64}")  # a sysfs device name: "0000:3b:00.0", "virtio0"
# A firmware setting of mstconfig: "SRIOV_EN", "NUM_OF_VFS", one item of an array "ESWITCH_HAIRPIN_DESCRIPTORS[1]" or a
# range of items "ESWITCH_HAIRPIN_DESCRIPTORS[0..2]".
MLX_SETTING = re.compile(r"[A-Z][A-Z0-9_]{0,127}(\[[0-9]{1,4}(\.\.[0-9]{1,4})?\])?")
FILE_MODE = re.compile(r"[0-7]{3,4}")  # an octal file mode for chmod: "644", "0644", "4755"
SYSCTL_DOTTED = re.compile(r"[A-Za-z0-9_-]{1,64}(\.[A-Za-z0-9_-]{1,64}){0,15}")  # "net.ipv4.ip_forward"
SYSCTL_SLASHED = re.compile(r"[A-Za-z0-9_.-]{1,64}(/[A-Za-z0-9_.-]{1,64}){0,15}")  # "net/ipv4/conf/eth0.100/mtu"
# A DNS name: labels of letters, digits, "-" and "_" ("_https._tcp" of SRV), with an optional root dot.
DNS_NAME = re.compile(
    r"(?=.{1,253}\.?$)([A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.)*[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.?"
)
# A DNS subdomain of Kubernetes (RFC 1123): the name of a Node. Labels of a-z, 0-9 and "-", with "." between them.
DNS_SUBDOMAIN = re.compile(r"(?=.{1,253}$)[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
MAC = re.compile(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}")  # a MAC address of six bytes
FEATURE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")  # an ethtool feature name: "tx-udp_tnl-segmentation"
MODULE = re.compile(r"[A-Za-z0-9_-]{1,55}")  # a kernel module name: MODULE_NAME_LEN of the kernel is 56 with the NUL
RUNTIME_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")  # a container or sandbox ID of crictl, or its prefix


def text(value: object, what: str) -> str:
    """Returns the value if it is a str. `what` names the value in the message. Raises TypeError if the
    value is not a str: the message tells its type."""
    if not isinstance(value, str):
        raise TypeError(f"{what} must be a str, not {type(value).__name__}")
    return value


def optional_text(value: object, what: str) -> str | None:
    """Returns the value if it is a str or None. `what` names the value in the message. Raises TypeError if
    the value is another type."""
    return None if value is None else text(value, what)


def integer(value: object, what: str) -> int:
    """Returns the value if it is an int. A bool is not a number here. `what` names the value in the message.
    Raises TypeError if not."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{what} must be an int, not {type(value).__name__}")
    return value


def boolean(value: object, what: str) -> bool:
    """Returns the value if it is a bool. An int is not a bool here: 1 is not True. `what` names the value in
    the message. Raises TypeError if not: the message tells its type."""
    if not isinstance(value, bool):
        raise TypeError(f"{what} must be a bool, not {type(value).__name__}")
    return value


def function[F](value: F, what: str) -> F:
    """Returns the value if it can be called (a function, a lambda or a method). `what` names the value in the
    message. Raises TypeError if not."""
    if not callable(value):
        raise TypeError(f"{what} must be a function, not {type(value).__name__}")
    return value


def count(value: object, what: str, minimum: int = 1) -> int:
    """Returns a count or a size of the caller: an int of at least `minimum`. A bool is not a number here.
    `what` names the value in the message. Raises TypeError if the value is not an int, and InvalidValue if it
    is less than `minimum`."""
    number = integer(value, what)
    if number < minimum:
        raise InvalidValue(f"{what} {number}: give {minimum} or more")
    return number


def optional_count(value: object, what: str, minimum: int = 1) -> int | None:
    """Returns None for None, else count(value, what, minimum). Raises TypeError and InvalidValue as count()."""
    return None if value is None else count(value, what, minimum)


def optional_filter(value: object, what: str) -> str | None:
    """Returns an optional filter of the caller: None (no filter) or a str that is not empty. "" is not "no
    filter": a call must never drop a filter without a sign. `what` names the value in the message. Raises
    TypeError if the value is not a str or None, and InvalidValue if it is ""."""
    found = optional_text(value, what)
    if found == "":
        raise InvalidValue(f'{what} is "": give a value, or None for no filter')
    return found


def mapping(value: object, what: str) -> Mapping[Any, Any]:
    """Returns the value if it is a Mapping (for example a dict). `what` names the value in the message. Raises
    TypeError if not: a str such as "a=b" is not a mapping."""
    if not isinstance(value, Mapping):
        raise TypeError(f"{what} must be a mapping, not {type(value).__name__}")
    return value


def label_map(value: object, what: str, removable: bool = False) -> dict[str, str | None]:
    """Returns a Mapping of str keys and str values as a new dict. removable=True: a value can also be None
    (remove the key). `what` names the value in the message. Raises TypeError if the value is not a Mapping,
    a key is not a str, or a value is not a str (or None with removable=True)."""
    found: dict[str, str | None] = {}
    for key, item in mapping(value, what).items():
        found[text(key, f"a key of {what}")] = (
            optional_text(item, f"a value of {what}") if removable else text(item, f"a value of {what}")
        )
    return found


def real_number(value: object, what: str) -> float:
    """Returns the value as a float if it is a finite int or float. A bool is not a number here. `what`
    names the value in the message. Raises TypeError if the value is not a number, and InvalidValue for NaN or
    infinity."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{what} must be a number, not {type(value).__name__}")
    if not math.isfinite(value):
        shown = "NaN" if math.isnan(value) else str(value)
        raise InvalidValue(f"{what} is {shown}: give a finite number")
    return float(value)


def instance[T](value: object, cls: type[T], what: str) -> T:
    """Returns the value if it is an instance of cls. `what` names the value in the message. Raises TypeError
    if not: the message tells its type."""
    if not isinstance(value, cls):
        raise TypeError(f"{what} must be a {cls.__name__}, not {type(value).__name__}")
    return value


def texts(value: object, what: str) -> list[str]:
    """Returns the items of a list or a tuple of str, as a list. A str is not a list: each character would
    become one item. Raises TypeError if the value is not a list or a tuple, or an item is not a str."""
    if not isinstance(value, (list, tuple)):
        raise TypeError(f"{what} must be a list of str, not {type(value).__name__}")
    return [text(item, f"an item of {what}") for item in value]


def text_map(value: object, what: str) -> dict[str, str]:
    """Returns a dict of str keys and str values as a new dict. Raises TypeError if the value is not a dict,
    or a key or a value is not a str."""
    if not isinstance(value, dict):
        raise TypeError(f"{what} must be a dict of str, not {type(value).__name__}")
    return {text(k, f"a key of {what}"): text(v, f"a value of {what}") for k, v in value.items()}


def no_surrogate(value: str, what: str) -> None:
    """Checks a free-text value that becomes a command argument or a request. Returns nothing. Raises
    TypeError if the value is not a str. Raises InvalidValue if the value has a lone surrogate code point
    (U+D800 to U+DFFF): a surrogate cannot become UTF-8, so a command or a request with it fails with an
    encode error. `what` names the value in the message. This check refuses it first, like the NUL check."""
    try:
        text(value, what).encode()
    except UnicodeEncodeError as e:
        raise InvalidValue(f"{what} has a character that is not valid Unicode (a surrogate)") from e


def plain_text(value: str, what: str) -> str:
    """Returns the value if it is a str that a command, a file name or a request can carry: no NUL character
    and no lone surrogate. Raises TypeError if the value is not a str. Raises InvalidValue if it has a NUL
    or a lone surrogate."""
    if "\x00" in text(value, what):
        raise InvalidValue(f"{what} has a NUL character")
    no_surrogate(value, what)
    return value


def absolute_path(value: object, what: str) -> str:
    """Returns the value if it is an absolute path of a node: a str that starts with "/", with no NUL and no
    lone surrogate. A relative path has no fixed meaning on a node (it depends on the directory of the
    command), so it is refused. `what` names the value in the message.

    Returns:
        The path.

    Raises:
        TypeError: the value is not a str.
        InvalidValue: the path does not start with "/", or it has a NUL or a lone surrogate."""
    path = plain_text(text(value, what), what)
    if not path.startswith("/"):
        raise InvalidValue(f"{what} {path!r} is not an absolute path: give a path that starts with /")
    return path


def unit_name(name: str) -> str:
    """Returns the name if it is a systemd unit name or a glob of names. Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not UNIT.fullmatch(text(name, "the unit name")) or name.startswith("-"):
        raise InvalidValue(f"{name!r} is not a systemd unit name")
    return name


def exact_unit_name(name: str) -> str:
    """Returns the name if it is one systemd unit name: unit_name() with no glob characters. Raises
    InvalidValue if not, and TypeError if it is not a str."""
    if any(c in text(name, "the unit name") for c in "*?[]"):
        raise InvalidValue(f"{name!r} is a glob: give one systemd unit name")
    return unit_name(name)


def priority(value: str) -> str:
    """Returns the value if it is a journal priority ("err", "3") or a range ("0..3"). Raises InvalidValue if
    not, and TypeError if the value is not a str."""
    if not all(part in PRIORITY for part in text(value, "the priority").split("..", 1)):
        raise InvalidValue(
            f"{value!r} is not a journal priority: give one of {', '.join(PRIORITY[:8])}, 0 to 7, or a..b"
        )
    return value


def journal_time(value: str) -> str:
    """Returns the value if it has the form of a journalctl time. Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not JOURNAL_TIME.fullmatch(text(value, "the journal time")):
        raise InvalidValue(f"{value!r} is not a journalctl time, for example -10m or 2026-12-15 10:00:00")
    return value


def journal_field(name: str) -> str:
    """Returns the name if it is a journal field name ("_PID", "SYSLOG_IDENTIFIER"). Thus a match cannot start
    with "-" and become an option of journalctl. Raises InvalidValue if not, and TypeError if it is not a
    str."""
    if not JOURNAL_FIELD.fullmatch(text(name, "the journal field")):
        raise InvalidValue(f"{name!r} is not a journal field name: give A-Z, 0-9 and _, for example _PID")
    return name


def file_mode(mode: str) -> str:
    """Returns the mode if it is an octal file mode ("0644", "755"). Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not FILE_MODE.fullmatch(text(mode, "the file mode")):
        raise InvalidValue(f"{mode!r} is not an octal file mode, for example 0644")
    return mode


def package_name(name: str) -> str:
    """Returns the name if it is a dpkg package name (also name:arch). Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not PACKAGE.fullmatch(text(name, "the package name")):
        raise InvalidValue(f"{name!r} is not a dpkg package name")
    return name


def package_pattern(pattern: str) -> str:
    """Returns the pattern if it is a dpkg name with glob characters (*, ?, [...]). Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not PACKAGE_PATTERN.fullmatch(text(pattern, "the package pattern")) or pattern.startswith("-"):
        raise InvalidValue(f"{pattern!r} is not a dpkg package name or glob")
    return pattern


def table(name: str) -> Table:
    """Returns the name if it is an iptables table. Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if text(name, "the table") in TABLES:
        return cast(Table, name)
    raise InvalidValue(f"{name!r} is not an iptables table: give one of {', '.join(TABLES)}")


def namespace(name: str) -> str:
    """Returns the name if it is a Kubernetes namespace name (a DNS label). Raises InvalidValue if not, and
    TypeError if the name is not a str."""
    if not DNS_LABEL.fullmatch(text(name, "the namespace")):
        raise InvalidValue(f"{name!r} is not a Kubernetes namespace name")
    return name


def service_name(name: str) -> str:
    """Returns the name if it is a Service name (a DNS label). It is also a label value, so it cannot add a term
    to a label selector. Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not DNS_LABEL.fullmatch(text(name, "the Service name")):
        raise InvalidValue(f"{name!r} is not a Kubernetes Service name")
    return name


def container(name: str) -> str:
    """Returns the name if it is a container name (a DNS label). Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not DNS_LABEL.fullmatch(text(name, "the container name")):
        raise InvalidValue(f"{name!r} is not a container name")
    return name


def object_name(name: str) -> str:
    """Returns the name if it can be the name of a Kubernetes object: 1 to 253 characters, no NUL, "/" or "%",
    and not "." or "..". The API checks the rules of each kind. Raises InvalidValue if not, and TypeError if
    the name is not a str."""
    plain_text(name, "a Kubernetes object name")
    if not 1 <= len(name) <= 253 or "/" in name or "%" in name or name in (".", ".."):
        raise InvalidValue(f"{name!r} is not a Kubernetes object name")
    return name


def node_name(name: str) -> str:
    """Returns the name if it is the name of a Kubernetes Node: a DNS subdomain (RFC 1123). Thus a name has
    no ":", and a proxy request cannot go to another port of the node. Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not DNS_SUBDOMAIN.fullmatch(text(name, "the node name")):
        raise InvalidValue(f"{name!r} is not a node name (a DNS subdomain)")
    return name


def selector_value(name: str) -> str:
    """Returns an object name as a value of a field selector: object_name() checks it, and a backslash,
    "," and "=" get a backslash before them (as fields.EscapeValue of Kubernetes). Thus a name cannot add
    a term to the selector. Raises InvalidValue if the name is not an object name, and TypeError if it is not
    a str."""
    escaped = object_name(name).replace("\\", "\\\\")
    return escaped.replace(",", "\\,").replace("=", "\\=")


def api_version(value: str) -> str:
    """Returns the value if it has the form of an apiVersion ("v1", "apps/v1"). Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not API_VERSION.fullmatch(text(value, "the apiVersion")):
        raise InvalidValue(f"{value!r} is not an apiVersion, for example v1 or apps/v1")
    return value


def kind(name: str) -> str:
    """Returns the name if it has the form of a Kubernetes kind ("Pod"). Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if not KIND.fullmatch(text(name, "the kind")):
        raise InvalidValue(f"{name!r} is not a Kubernetes kind, for example Pod")
    return name


def one_of(value: str, allowed: tuple[str, ...], what: str) -> str:
    """Returns the value if it is in allowed. Raises InvalidValue if not,
    and TypeError if it is not a str."""
    if text(value, f"the {what}") not in allowed:
        raise InvalidValue(f"{value!r} is not a {what}: give one of {', '.join(allowed)}")
    return value


def collection_ref(api: str, kind_: str, ns: str | None) -> None:
    """Check the parts of a reference to the objects of a kind. A namespace of None is not checked: the kind
    is cluster-scoped, or the call reads all namespaces. Returns nothing. Raises InvalidValue for a part of a
    wrong form, and TypeError for a part that is not a str."""
    api_version(api)
    kind(kind_)
    if ns is not None:
        namespace(ns)


def object_ref(api: str, kind_: str, name: str, ns: str | None) -> None:
    """Check the parts of a reference to one Kubernetes object. The name is required: None raises TypeError.
    A namespace of None is not checked (a cluster-scoped kind). Returns nothing. Raises InvalidValue for a
    part of a wrong form, and TypeError for a part that is not a str."""
    collection_ref(api, kind_, ns)
    object_name(name)


def mlx_setting(name: str) -> str:
    """Returns the name if it is a firmware setting of mstconfig, for example "SRIOV_EN" or "NUM_PF_MSIX[1]". Raises
    InvalidValue if not, and TypeError if it is not a str."""
    if not MLX_SETTING.fullmatch(text(name, "the firmware setting")):
        raise InvalidValue(f"{name!r} is not a firmware setting of mstconfig")
    return name


def ifname(name: str) -> str:
    """Check a Linux interface name with the rules of the kernel (dev_valid_name): 1 to 15 bytes in UTF-8,
    not "." or "..", and no NUL, "/", ":" or space byte. A name that starts with "-" is also refused: a
    program can read it as an option.

    Returns:
        The name.

    Raises:
        InvalidValue: the name is not a Linux interface name, or it starts with "-".
        TypeError: the name is not a str."""
    try:
        data = text(name, "the interface name").encode()
    except UnicodeEncodeError as e:  # a lone surrogate
        raise InvalidValue(f"{name!r} is not an interface name") from e
    bad = not 1 <= len(data) <= IFNAME_MAX_BYTES or not IFNAME_BAD_BYTES.isdisjoint(data)
    if bad or name in (".", "..") or name.startswith("-"):
        raise InvalidValue(f"{name!r} is not an interface name")
    return name


def device_address(address: str) -> str:
    """Returns the address if it is a sysfs device name ("0000:3b:00.0"). Raises InvalidValue if not,
    and TypeError if it is not a str."""
    bad = not DEVICE_ADDRESS.fullmatch(text(address, "the device address"))
    if bad or address.startswith("-") or address in (".", ".."):
        raise InvalidValue(f"{address!r} is not a device address")
    return address


def image_ref(value: str) -> str:
    """Returns the value if it can be an image reference for crictl: a non-empty str with no NUL and no lone
    surrogate that does not start with "-" (crictl takes it as an option). The runtime checks the rest of the
    form. Raises TypeError if the value is not a str. Raises InvalidValue if not."""
    if not plain_text(value, "the image") or value.startswith("-"):
        raise InvalidValue(f"{value!r} is not an image reference")
    return value


def runtime_id(value: str) -> str:
    """Returns the value if it is a container or sandbox ID of crictl, or a prefix of one. Raises InvalidValue
    if not, and TypeError if it is not a str."""
    if not RUNTIME_ID.fullmatch(text(value, "the container or sandbox ID")):
        raise InvalidValue(f"{value!r} is not a container or sandbox ID")
    return value


def sysctl_path(name: str) -> str:
    """Returns the file under /proc/sys of a sysctl name, as sysctl(8) reads the name:
    - "net.ipv4.ip_forward": each "." is a "/".
    - "net/ipv4/conf/eth0.100/rp_filter": the name has a "/", so a "." stays a "." (an interface name with a dot).
    Raises InvalidValue if the name has another form, or a part of a slashed name is "." or "..". Raises
    TypeError if the name is not a str."""
    if SYSCTL_DOTTED.fullmatch(text(name, "the sysctl name")):
        return "/proc/sys/" + name.replace(".", "/")
    if SYSCTL_SLASHED.fullmatch(name) and "/" in name and not any(p in (".", "..") for p in name.split("/")):
        return "/proc/sys/" + name
    raise InvalidValue(f"{name!r} is not a sysctl name, for example net.ipv4.ip_forward")


def sysctl_value(value: str) -> str:
    """Returns the value if it is a value of one sysctl that a write can carry: a str with no NUL, no newline
    and no lone surrogate. An empty str is a value. Raises TypeError if the value is not a str, and
    InvalidValue if it has a NUL, a newline or a lone surrogate."""
    plain_text(value, "the sysctl value")
    if "\n" in value or "\r" in value:
        raise InvalidValue(f"the sysctl value {value!r} has a newline: give one line")
    return value


def dns_name(name: str) -> str:
    """Returns the name if it is a DNS name, for example "kubernetes.default.svc.cluster.local". Raises
    InvalidValue if not, and TypeError if it is not a str."""
    if not DNS_NAME.fullmatch(text(name, "the DNS name")):
        raise InvalidValue(f"{name!r} is not a DNS name")
    return name


def dns_type(value: str) -> DnsType:
    """Returns the value if it is a record type of NetNS.dns(). Raises InvalidValue if not,
    and TypeError if it is not a str."""
    return cast(DnsType, one_of(value, DNS_TYPES, "DNS record type"))


def number_in(value: object, what: str, low: int, high: int) -> int:
    """Returns the value if it is an int from low to high. A bool is not a number here. `what` names the value
    in the message. Raises TypeError if the value is not an int, and InvalidValue if it is out of the range."""
    number = integer(value, what)
    if not low <= number <= high:
        raise InvalidValue(f"{what} {number}: give {low} to {high}")
    return number


def mac_address(value: str) -> str:
    """Returns the value in lower case if it is a MAC address of six bytes, for example "02:00:00:00:00:01".
    Raises InvalidValue if not, and TypeError if it is not a str."""
    if not MAC.fullmatch(text(value, "the MAC address")):
        raise InvalidValue(f"{value!r} is not a MAC address, for example 02:00:00:00:00:01")
    return value.lower()


def ip_interface(value: str) -> str:
    """Returns the value if it is an IPv4 or an IPv6 address with a prefix length, for example "10.0.0.5/24",
    in its normal form. Raises InvalidValue if not (also for an address with no prefix length), and TypeError
    if it is not a str."""
    if "/" not in text(value, "the address"):
        raise InvalidValue(f"{value!r} has no prefix length: give an address such as 10.0.0.5/24")
    try:
        return str(ipaddress.ip_interface(value))
    except ValueError as e:
        raise InvalidValue(f"{value!r} is not an address with a prefix length, for example 10.0.0.5/24") from e


def ipv4_destination(value: str) -> str:
    """Returns the value if it is the destination of an IPv4 route: "default", or an IPv4 prefix with no host
    bits, in its normal form ("10.0.0.0/24"; "10.0.0.5" is "10.0.0.5/32"). Raises InvalidValue if not, and
    TypeError if it is not a str."""
    if text(value, "the destination") == "default":
        return value
    try:
        return str(ipaddress.IPv4Network(value))
    except ValueError as e:
        raise InvalidValue(f"{value!r} is not default or an IPv4 prefix, for example 10.0.0.0/24") from e


def ipv4_address(value: str) -> str:
    """Returns the value if it is an IPv4 address, in its normal form. Raises InvalidValue if not, and
    TypeError if it is not a str."""
    try:
        return str(ipaddress.IPv4Address(text(value, "the IPv4 address")))
    except ValueError as e:
        raise InvalidValue(f"{value!r} is not an IPv4 address") from e


def feature_name(name: str) -> str:
    """Returns the name if it is the name of an offload feature of ethtool, for example
    "generic-receive-offload". Raises InvalidValue if not, and TypeError if it is not a str."""
    if not FEATURE.fullmatch(text(name, "the feature name")):
        raise InvalidValue(f"{name!r} is not a feature name of ethtool, for example generic-receive-offload")
    return name


def module_name(name: str) -> str:
    """Returns the name if it is the name of a kernel module: 1 to 55 letters, digits, "_" and "-", for example
    "br_netfilter" or "8021q". Raises InvalidValue if not, and TypeError if it is not a str."""
    if not MODULE.fullmatch(text(name, "the module name")):
        raise InvalidValue(f"{name!r} is not a kernel module name: give letters, digits, _ and -, for example 8021q")
    return name


def ip_address(value: str) -> str:
    """Returns the value if it is an IPv4 or an IPv6 address, in its normal form. Raises InvalidValue if not,
    and TypeError if it is not a str."""
    try:
        return str(ipaddress.ip_address(text(value, "the IP address")))
    except ValueError as e:
        raise InvalidValue(f"{value!r} is not an IP address") from e
