"""The state of the kernel of a node, from /proc: connection tracking, the loaded modules and the sysctls.

The methods are on the node: node.conntrack(), node.kernel_modules(), node.sysctl(). They read as the SSH user.
Each user can read the conntrack files and /proc/modules. Some sysctl files are readable only by root."""

from __future__ import annotations

from dataclasses import dataclass, field

from . import _values
from ._stderr import NO_PATH, about, line_says
from .errors import JSONError

CONNTRACK_COUNT = "/proc/sys/net/netfilter/nf_conntrack_count"
CONNTRACK_MAX = "/proc/sys/net/netfilter/nf_conntrack_max"
# The counters of connection tracking: a header line, then one line for each CPU, in hex.
CONNTRACK_STAT = "/proc/net/stat/nf_conntrack"
CONNTRACK_FILES = (CONNTRACK_COUNT, CONNTRACK_MAX, CONNTRACK_STAT)


@dataclass(frozen=True)
class Conntrack:
    """The connection tracking table of the host network namespace of a node.

    The counters are the sums over the CPUs since the boot. A counter is None if the kernel does not count it
    (an older or a newer kernel has other columns), or if the kernel has no /proc/net/stat/nf_conntrack."""

    count: int  # the entries in the table now
    max: int  # the most entries: nf_conntrack_max
    found: int | None  # searches of the table that found an entry
    invalid: int | None  # packets that connection tracking could not track
    insert_failed: int | None  # entries that the kernel could not insert, for example two at the same time
    drop: int | None  # packets that the kernel dropped because the table was full
    early_drop: int | None  # entries that the kernel removed to make space in a full table
    search_restart: int | None  # searches that the kernel started again, for example after a resize
    raw: dict[str, list[str]] | None = field(default=None, compare=False, repr=False)  # the lines of each file


@dataclass(frozen=True)
class KernelModule:
    """A loaded kernel module: a line of /proc/modules."""

    name: str
    size: int  # bytes of memory
    used_by: list[str]  # the modules that use this module
    state: str  # "Live", "Loading" or "Unloading"
    raw: str | None = field(default=None, compare=False, repr=False)  # the line of /proc/modules


def parse_conntrack(files: dict[str, list[str] | None], raw: bool = False) -> Conntrack | None:
    """Read the files of connection tracking. files has the lines of each path of CONNTRACK_FILES, or None
    for a file that does not exist.
    raw=True: .raw holds the lines of each file. Else .raw is None.

    Returns:
        The Conntrack, or None if nf_conntrack_count does not exist (the module nf_conntrack is not loaded).
        Each counter is None if the stat file does not exist.

    Raises:
        JSONError: a value is not a number, nf_conntrack_max is missing, or a line of the stat file has
            a count of columns other than the count of its header.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    count, top = files.get(CONNTRACK_COUNT), files.get(CONNTRACK_MAX)
    if count is None:
        return None
    if top is None:
        raise JSONError(f"{CONNTRACK_COUNT} exists, but {CONNTRACK_MAX} does not")
    sums = _stat_sums(files.get(CONNTRACK_STAT) or [])
    return Conntrack(
        count=_number(count, CONNTRACK_COUNT),
        max=_number(top, CONNTRACK_MAX),
        found=sums.get("found"),
        invalid=sums.get("invalid"),
        insert_failed=sums.get("insert_failed"),
        drop=sums.get("drop"),
        early_drop=sums.get("early_drop"),
        search_restart=sums.get("search_restart"),
        raw={k: v for k, v in files.items() if v is not None} if raw else None,
    )


def _number(lines: list[str], path: str) -> int:
    """Returns the number in the one line of a sysctl file. Raises JSONError if it is not a number."""
    try:
        return int(lines[0])
    except (IndexError, ValueError) as e:
        raise JSONError(f"{path}: not a number: {lines[:1]!r}") from e


def _stat_sums(lines: list[str]) -> dict[str, int]:
    """Returns the sum over the CPUs of each column of /proc/net/stat/nf_conntrack, by the name in the header.
    No lines give {}. Raises JSONError if a line has another count of columns, or a value is not hex."""
    if not lines:
        return {}
    names = lines[0].split()
    sums = dict.fromkeys(names, 0)
    for line in lines[1:]:
        values = line.split()
        if len(values) != len(names):
            raise JSONError(f"{CONNTRACK_STAT}: {len(values)} columns, the header has {len(names)}: {line!r}")
        try:
            for name, value in zip(names, values, strict=True):
                sums[name] += int(value, 16)
        except ValueError as e:
            raise JSONError(f"{CONNTRACK_STAT}: not a hex number: {line!r}") from e
    return sums


def parse_modules(text: str, raw: bool = False) -> list[KernelModule]:
    """Read /proc/modules: "name size use_count used_by state address", for example
    "inet_diag 24576 2 tcp_diag,udp_diag, Live 0x0000000000000000". used_by "-" is no module. A flag in
    used_by, for example "[permanent]", is not a module.
    raw=True: .raw holds the line. Else .raw is None.

    Returns:
        The modules, in the order of the file. The list is empty if the text has no lines.

    Raises:
        JSONError: a line has fewer than 5 fields, or its size is not a number.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    found = []
    for line in text.splitlines():
        if not line.strip():
            continue
        words = line.split()
        if len(words) < 5 or not (words[1].isascii() and words[1].isdigit()):
            raise JSONError(f"/proc/modules: a line of a wrong form: {line!r}")
        used_by = [m for m in words[3].split(",") if m and m != "-" and not m.startswith("[")]
        found.append(KernelModule(words[0], int(words[1]), used_by, words[4], line if raw else None))
    return found


def grep_files(out: str, stderr: str, paths: list[str]) -> tuple[dict[str, list[str] | None], list[str]]:
    """Read the output of `grep -H ^ -- <paths>`: each line is "<path>:<text>". A path has no ":".

    Returns:
        The lines of each path ([] for an empty file, None for a file that does not exist: the stderr has
        "<path>: No such file" or "<path>: Not a directory"), and the lines of the stderr with another
        cause.

    Raises:
        Nothing."""
    files: dict[str, list[str] | None] = {p: [] for p in paths}
    for line in out.splitlines():
        path, sep, text = line.partition(":")
        lines = files.get(path)
        if sep and lines is not None:
            lines.append(text)
    for path in paths:
        if about(stderr, path, NO_PATH):
            files[path] = None
    other = [line for line in stderr.splitlines() if line.strip() and not line_says(line, NO_PATH)]
    return files, other
