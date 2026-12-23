"""Node data models and text parsers for node.py (/proc, df, openssl, os-release, lscpu)."""

from __future__ import annotations

import re
import shlex
import string
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from . import _values
from ._util import raw_data, utc_seconds
from .errors import JSONError


@dataclass(frozen=True)
class Process:
    """A process of a node: one line of ps."""

    pid: int
    ppid: int
    age: float  # the seconds since the process started
    comm: str
    state: str = ""  # as the STAT column of ps: R running, S sleeping, D uninterruptible, Z zombie, ...
    args: str = ""  # the command line
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Filesystem:
    """A mounted filesystem of a node: one line of df."""

    source: str  # the device, for example /dev/sda1
    kind: str  # the filesystem type, for example ext4
    size: int  # bytes
    used: int  # bytes
    available: int  # bytes
    inodes: int
    inodes_used: int
    mount: str  # the mount point
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Mount:
    """A mount of the mount namespace of the SSH session: one line of /proc/self/mountinfo (proc(5))."""

    mount_id: int
    parent_id: int
    major_minor: str  # the device of the filesystem, for example "8:1"
    root: str  # the path in the filesystem that is the root of this mount: "/" or, for a bind mount, a subpath
    mount_point: str
    options: str  # the options of the mount, for example "rw,relatime"
    fstype: str  # the filesystem type, for example "ext4"
    source: str  # the device or the name, for example "/dev/sda1" or "tmpfs"
    super_options: str  # the options of the filesystem (the superblock)
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class FileContent:
    """The content of a file of a node."""

    path: str  # the path that the caller gave
    text: str  # the content: at most max_bytes bytes, if the call gives max_bytes
    truncated: bool  # True if max_bytes cut the file: the file is longer


@dataclass(frozen=True)
class CniConfig:
    """One CNI configuration file of a node, from /etc/cni/net.d. A field that the file does not have is
    empty."""

    path: str  # for example "/etc/cni/net.d/10-flannel.conflist"
    name: str  # the network name ("name"); "" if the file has none
    cni_version: str  # "cniVersion"; "" if the file has none
    plugins: list[str]  # the type of each plugin, in the order of the file: ["flannel", "portmap"]
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the JSON object of the file


@dataclass(frozen=True)
class Certificate:
    """An X.509 certificate in a file of a node."""

    path: str
    subject: str
    issuer: str
    not_after: float  # the Unix time in seconds when the certificate ends
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Facts:
    """The basic facts of a node: the host, the OS, the kernel, the CPUs, the memory, the boot and the
    clock."""

    hostname: str  # uname -n
    os_name: str  # NAME of os-release, for example "Debian GNU/Linux"
    os_version: str  # VERSION_ID of os-release, for example "13"; "" if the file has none
    kernel: str  # uname -r, for example "6.1.0-45-amd64"
    architecture: str  # uname -m, for example "x86_64"
    cpus: int  # "CPU(s)" of lscpu
    cpu_model: str  # "Model name" of lscpu; "" if lscpu shows none
    memory_bytes: int  # MemTotal of /proc/meminfo
    uptime: float  # the seconds since the boot (/proc/uptime)
    boot_time: float  # the Unix time of the boot (btime of /proc/stat)
    ntp_synchronized: bool  # NTPSynchronized of timedatectl show: the kernel clock is in sync
    clock_offset: float | None  # seconds: the Offset of timedatectl timesync-status; None if it gives no offset
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the output of each command


@dataclass(frozen=True)
class KernelCmdline:
    """The parameters of the kernel command line (/proc/cmdline). A flag (a parameter with no "=") has
    the value None."""

    params: dict[str, str | None]  # the last value of each parameter
    params_all: dict[str, list[str | None]]  # each value of each parameter, in the order of the line
    raw: str | None = field(default=None, compare=False, repr=False)  # the line, without the newline

    def get(self, name: str) -> str | None:
        """The last value of a parameter.

        Returns:
            The value, or None if the parameter is a flag or is not on the line.

        Raises:
            Nothing."""
        return self.params.get(name)

    def has(self, name: str) -> bool:
        """Tells if a parameter is on the line, as a flag or with a value.

        Returns:
            True if the parameter is on the line, else False.

        Raises:
            Nothing."""
        return name in self.params


def parse_cmdline(line: str, raw: bool = False) -> KernelCmdline:
    """Read a kernel command line as the kernel does (next_arg in lib/cmdline.c). A space in double
    quotes does not end a parameter. The kernel removes the quotes around a value (a="b c") and around a
    whole parameter ("a=b c").
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The KernelCmdline. A parameter that is on the line more than once has its last value in params.

    Raises:
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    text = line.rstrip("\n")
    params_all: dict[str, list[str | None]] = {}
    rest = text.lstrip()
    while rest:
        name, value, rest = _next_param(rest)
        params_all.setdefault(name, []).append(value)
    return KernelCmdline({k: v[-1] for k, v in params_all.items()}, params_all, raw_data(raw, text))


# The files and the lines that Node.facts() reads with one grep -H. Each line of grep starts with its
# file. "^[0-9]" is the one line of /proc/uptime: no line of the other files starts with a digit.
# os-release(5): /etc/os-release, or /usr/lib/os-release if the first does not exist.
OS_RELEASE_FILES = ("/etc/os-release", "/usr/lib/os-release")
FACT_FILES = (*OS_RELEASE_FILES, "/proc/meminfo", "/proc/stat", "/proc/uptime")
FACT_LINES = ("-e", "^NAME=", "-e", "^VERSION_ID=", "-e", "^MemTotal:", "-e", "^btime ", "-e", "^[0-9]")
# The seconds that Node.facts() waits for timedatectl timesync-status, and its exact command. The node stops
# the command (timeout exits 124). Without it, D-Bus can wait 25 s for a start of systemd-timesyncd.
TIMESYNC_SECONDS = 5
TIMESYNC_STATUS = ["timeout", "-k", "1", str(TIMESYNC_SECONDS), "timedatectl", "timesync-status"]
# The offset of the clock in the output of timedatectl timesync-status: "Offset: -14.453ms".
_OFFSET = re.compile(r"^\s*Offset:\s*([+-]?[0-9.]+)(ns|us|µs|ms|s|min)\s*$", re.MULTILINE)
_OFFSET_UNITS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0, "min": 60.0}


def _grep_lines(text: str) -> dict[tuple[str, str], str]:
    """Returns the lines of grep -H by their file and their first word ("NAME", "MemTotal", "btime"; "" for
    the line of /proc/uptime). The value is the text after the word and its separator ("=", ":" or " ").
    Raises nothing."""
    found: dict[tuple[str, str], str] = {}
    for line in text.splitlines():
        path, _, rest = line.partition(":")
        key = rest[: len(rest) - len(rest.lstrip(string.ascii_letters + "_"))]
        found[(path, key)] = (rest[len(key) + 1 :] if key else rest).strip()
    return found


def _unquote(value: str) -> str:
    """Returns the value of an os-release line without its shell quotes ("" for an empty value). Raises
    ValueError if a quote is not closed."""
    words = shlex.split(value)
    return words[0] if words else ""


def _lscpu(value: Any) -> dict[str, str]:
    """Returns the fields of lscpu -J by their name without ":", also the fields in "children" (newer
    versions of lscpu put some fields there). Raises nothing."""
    found: dict[str, str] = {}
    for entry in value if isinstance(value, list) else []:
        if isinstance(entry, dict):
            found[str(entry.get("field") or "").rstrip(":")] = str(entry.get("data") or "")
            found.update(_lscpu(entry.get("children")))
    return found


def _clock_offset(node: str, status: str | None) -> float | None:
    """Returns the Offset of timedatectl timesync-status in seconds, or None if status is None or has no
    offset. Raises JSONError if the offset is not a number, for example "1.2.3ms"."""
    found = _OFFSET.search(status or "")
    if found is None:
        return None
    try:
        return float(found.group(1)) * _OFFSET_UNITS[found.group(2)]
    except ValueError as e:
        raise JSONError(f"{node}: timedatectl timesync-status: the offset is not a number: {found.group(0)!r}") from e


def _facts(
    node: str,
    uname: str,
    files: str,
    os_release: str,
    lscpu: dict[str, Any],
    clock: str,
    timesync: str | None,
    raw: bool = False,
) -> "Facts":
    """Returns the Facts of the outputs of Node.facts() (.raw: the outputs with raw=True). os_release is the
    os-release file that the lines of the OS come from. Raises JSONError if uname has fewer than three
    words, if a line that it needs is missing, or if a number (also the clock offset) has a wrong form."""
    words = uname.split()
    lines = _grep_lines(files)
    cpu = _lscpu(lscpu.get("lscpu"))
    show = dict(line.split("=", 1) for line in clock.splitlines() if "=" in line)
    try:
        hostname, kernel, architecture = words
        os_name = _unquote(lines[(os_release, "NAME")])
        os_version = _unquote(lines.get((os_release, "VERSION_ID"), ""))
        memory = int(lines[("/proc/meminfo", "MemTotal")].split()[0]) * 1024
        boot = float(lines[("/proc/stat", "btime")])
        uptime = float(lines[("/proc/uptime", "")].split()[0])
        cpus = int(cpu["CPU(s)"])
        synchronized = {"yes": True, "no": False}[show["NTPSynchronized"]]
    except (KeyError, IndexError, ValueError) as e:
        raise JSONError(f"{node}: the facts: a missing or wrong value: {e!r}") from e
    data = {"uname": uname, "files": files, "lscpu": lscpu, "timedatectl": show, "timesync": timesync}
    return Facts(
        hostname=hostname,
        os_name=os_name,
        os_version=os_version,
        kernel=kernel,
        architecture=architecture,
        cpus=cpus,
        cpu_model=cpu.get("Model name", ""),
        memory_bytes=memory,
        uptime=uptime,
        boot_time=boot,
        ntp_synchronized=synchronized,
        clock_offset=_clock_offset(node, timesync),
        raw=raw_data(raw, data),
    )


def _next_param(text: str) -> tuple[str, str | None, str]:
    """Returns the name and the value of the first parameter of text, and the text after it (without the
    leading spaces). The value is None for a flag. Raises nothing."""
    quoted = text.startswith('"')
    if quoted:
        text = text[1:]
    in_quote, equals, end = quoted, -1, 0
    while end < len(text) and (in_quote or not text[end].isspace()):
        if equals < 0 and text[end] == "=":
            equals = end
        if text[end] == '"':
            in_quote = not in_quote
        end += 1
    word, rest = text[:end], text[end:].lstrip()
    value_quoted = equals >= 0 and word[equals + 1 : equals + 2] == '"'
    if word.endswith('"') and (quoted or value_quoted) and len(word) > equals + 2:
        word = word[:-1]
    if equals < 0:
        return word, None, rest
    value = word[equals + 1 :]
    return word[:equals], value[1:] if value_quoted else value, rest


# The fields of df. The source and the mount point can have spaces: they are the last two fields, and the
# column of the header "Filesystem" tells where the source starts.
DF_FIELDS = "fstype,size,used,avail,itotal,iused,target,source"
# df runs with a UTF-8 LC_CTYPE: then it pads a name with non-ASCII characters to its display width.
# The directory of the CNI configuration files, and the extensions that libcni reads there (ConfFiles).
CNI_DIR = "/etc/cni/net.d"
CNI_EXTENSIONS = (".conf", ".conflist", ".json")
DF_COMMAND = ["env", "LC_CTYPE=C.UTF-8", "df", "-B1", f"--output={DF_FIELDS}"]
ZOMBIE_ARGS = re.compile(r"\[(.*)\] <defunct>")  # the args column of ps for a zombie


MOUNTINFO_FIELDS = ("mount_id", "parent_id", "major_minor", "root", "mount_point", "options")
MOUNTINFO_ESCAPE = re.compile(r"\\([0-7]{3})")  # the kernel writes a space, a tab, a newline and "\" as \ooo


def _unescape(value: str) -> str:
    """Returns the value with each octal escape of mountinfo (\\040, \\011, \\012, \\134) decoded. Raises nothing."""
    return MOUNTINFO_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), value)


def _mountinfo(text: str, raw: bool = False) -> "list[Mount]":
    """Read the lines of /proc/self/mountinfo. A line is: mount ID, parent ID, major:minor, root, mount point,
    options, optional fields, "-", the filesystem type, the source and the options of the filesystem. The paths
    and the source have octal escapes: they are decoded.
    raw=True: .raw holds the fields as the kernel wrote them, and the optional fields ("optional", separated
    by spaces). Else .raw is None.

    Returns:
        One Mount for each line, in the order of the file.

    Raises:
        JSONError: the text has no line (each system has the mount "/"), or a line has a wrong form: fewer
            fields, no "-", an ID that is not a number, or a device that is not "<major>:<minor>"."""
    found: list[Mount] = []
    for line in text.splitlines():
        head, sep, tail = line.partition(" - ")
        fields, rest = head.split(" "), tail.split(" ")
        if not sep or len(fields) < len(MOUNTINFO_FIELDS) or len(rest) != 3:
            raise JSONError(f"mountinfo: a line of a wrong form: {line!r}")
        major, colon, minor = fields[2].partition(":")
        if not (colon and all(part.isascii() and part.isdigit() for part in (fields[0], fields[1], major, minor))):
            raise JSONError(f"mountinfo: a line of a wrong form: {line!r}")
        data = dict(zip(MOUNTINFO_FIELDS, fields, strict=False))
        data |= {"optional": " ".join(fields[len(MOUNTINFO_FIELDS) :]), "fstype": rest[0], "source": rest[1]}
        data["super_options"] = rest[2]
        found.append(
            Mount(
                mount_id=int(fields[0]),
                parent_id=int(fields[1]),
                major_minor=fields[2],
                root=_unescape(fields[3]),
                mount_point=_unescape(fields[4]),
                options=fields[5],
                fstype=_unescape(rest[0]),
                source=_unescape(rest[1]),
                super_options=_unescape(rest[2]),
                raw=raw_data(raw, data),
            )
        )
    if not found:
        raise JSONError("mountinfo: no line: each system has the mount /")
    return found


def parse_df(text: str, raw: bool = False) -> "list[Filesystem]":
    """Read the filesystems in the output of `df -B1 --output=<DF_FIELDS>`. The first line is the header.
    The mount point and the source are the last two fields, and both can have spaces. If neither has a
    space, a space separates them. Else the source starts at the display column of "Filesystem" in the
    header: df pads each column to its display width. A "-" number is 0.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        One Filesystem for each line. Output with only the header gives [].

    Raises:
        JSONError: the first line is not the header (it has no "Filesystem"), or a line has fewer fields, a
            number of a wrong form, or a mount point and a source that the column of the header does not
            separate.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    lines = text.splitlines()
    column = lines[0].find("Filesystem") if lines else -1
    if column < 0:
        raise JSONError(f"df: the output has no header line: {text[:100]!r}")
    found = []
    for line in lines[1:]:
        try:
            kind, size, used, avail, inodes, iused, rest = line.split(None, 6)
            num = [0 if v == "-" else int(v) for v in (size, used, avail, inodes, iused)]
        except ValueError as e:
            raise JSONError(f"df: a line of a wrong form: {line!r}") from e
        mount, source = _df_names(line, rest, column)
        data: dict[str, str] = dict(zip(DF_FIELDS.split(","), (kind, size, used, avail, inodes, iused, mount, source)))
        found.append(Filesystem(source, kind, *num, mount, raw=raw_data(raw, data)))
    return found


def _df_names(line: str, rest: str, column: int) -> tuple[str, str]:
    """Split the end of a df line (rest) into the mount point and the source. column is the display column
    of "Filesystem" in the header.

    Returns:
        The mount point and the source.

    Raises:
        JSONError: a name has a space, and the column does not start the source after a space."""
    names = rest.split()
    if len(names) == 2:
        return names[0], names[1]
    width = 0
    for i, char in enumerate(line):
        if width == column and i > 0 and line[i - 1] == " " and len(line) - i < len(rest):
            return line[len(line) - len(rest) : i].rstrip(), line[i:]
        if width >= column:
            break
        width += display_width(char)
    raise JSONError(f"df: the mount point and the source are not in their columns: {line!r}")


def display_width(char: str) -> int:
    """The columns of a character on a terminal: 0 for a combining character, 2 for a wide East Asian
    character, else 1.

    Returns:
        0, 1 or 2.

    Raises:
        Nothing."""
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def parse_x509(path: str, text: str, raw: bool = False) -> Certificate:
    """Read the certificate in the output of `openssl x509 -noout -subject -issuer -enddate`.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The Certificate.

    Raises:
        JSONError: the output has no subject, issuer or notAfter, or the end date has a wrong form.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    subject, issuer, not_after = fields.get("subject"), fields.get("issuer"), fields.get("notAfter")
    if subject is None or issuer is None or not_after is None:
        raise JSONError(f"{path}: openssl x509 gives no subject, issuer or notAfter")
    end = utc_seconds(" ".join(not_after.split()), "%b %d %H:%M:%S %Y GMT")
    return Certificate(path, subject.strip(), issuer.strip(), end, raw=raw_data(raw, fields))
