"""The one place where ktest-api reads the text of a failed node command to find an answer: "not there"
(None, [] or False) or "not supported" (None). Each other failure raises CommandFailed.

Each text that tells an answer is a named constant. One rule applies to each of them:
- The match ignores the case: "Operation Not Supported" and "not supported" give the same answer.
- Only a failed command can tell an answer: the exit code is not 0.
- The exit code 127 (command not found) never tells an answer: the program is missing, so the command
  failed. Thus a missing tool always raises CommandFailed.

A module of ktest-api does not test the stderr of a command itself. It calls a function of this module."""

import re


def _phrases(*texts: str) -> re.Pattern[str]:
    """Returns a pattern that finds each of the texts, with the case ignored. Raises nothing."""
    return re.compile("|".join(re.escape(t) for t in texts), re.IGNORECASE)


# A path that does not exist (ENOENT), or a path under a regular file (ENOTDIR), for example /etc/hostname/x
# or /sys/class/net/bonding_masters/device.
NO_PATH = _phrases("No such file", "Not a directory")
# The driver or the kernel does not support the question (EOPNOTSUPP): ethtool, devlink.
NOT_SUPPORTED = _phrases("not supported")
# ethtool -S: the driver has no counters.
NO_DRIVER_STATS = _phrases("not supported", "no stats available")
# ethtool: the interface has no link data (ENODATA), for example pimreg. ethtool writes it on stdout or stderr.
NO_LINK_DATA = _phrases("No data available")
# ethtool -m: the interface has no transceiver module, or the driver cannot read it.
NO_MODULE = _phrases("not supported", "Input/output error", "No such device or address")
# ethtool: the interface does not exist (ENODEV). "No such device or address" (ENXIO) is another error.
NO_SUCH_DEVICE = re.compile(r"No such device(?! or address)", re.IGNORECASE)
# ip link, ip -s link: 'Device "eth9" does not exist.'
NO_IP_DEVICE = _phrases("does not exist")
# tc and ip: 'Cannot find device "eth9"'.
CANNOT_FIND_DEVICE = _phrases("Cannot find device")
# nsenter: the process of a network namespace does not exist: "nsenter: cannot open /proc/N/ns/net: No such file or
# directory". The start of a line: the command in the namespace does not write it.
NO_NETNS_PROCESS = re.compile(r"^nsenter: cannot open /proc/\d+/ns/net: No such file", re.IGNORECASE | re.MULTILINE)
# timedatectl timesync-status: systemd-timesyncd does not run ("org.freedesktop.timesync1" is not there).
NO_TIMESYNCD = _phrases("timesync1")
# journalctl -g: a journalctl that has no pattern support (no PCRE2).
NO_JOURNAL_PATTERN = _phrases("pattern")
# The notes of journalctl for "nothing matches" or "no such boot". systemd 255 and later says "No journal boot
# entry found for the specified boot (N)." for a missing boot.
JOURNAL_NOTES = _phrases(
    "-- No entries --",
    "No such boot",
    "No journal boot entry found",
    "no persistent journal",
    "boot offset has no effect",
)
# The notes of JOURNAL_NOTES that tell that the boot is not in the journal. systemd 255 and later: "No journal boot
# entry found for the specified boot (N)."; older: "Data from the specified boot (N) is not available: No such boot ID
# in journal". "-- No entries --" tells only that nothing matches.
NO_JOURNAL_BOOT = _phrases("No such boot", "No journal boot entry found")
# crictl: the runtime has no container or sandbox with the ID (the gRPC code NotFound). Each crictl version from
# v1.11 writes it.
CRI_NOT_FOUND = _phrases("code = NotFound")
# systemctl: the unit does not exist: 'Failed to restart nosuch.service: Unit nosuch.service not found.'
NO_UNIT = re.compile(r"Unit \S+ not found", re.IGNORECASE)
# A line of df for one mount that it cannot read, for example "df: /run/user/1000/doc: Operation not permitted".
DF_MOUNT_ERROR = re.compile(r"^df: .+: [^:]+$")
# modprobe: the node has no module of the name: "modprobe: FATAL: Module x not found in directory /lib/modules/..."
# (load), "modprobe: FATAL: Module x not found." (unload).
NO_KERNEL_MODULE = re.compile(r"Module \S+ not found", re.IGNORECASE)
# The mstconfig errors for a name that the card does not have: a setting, or an item of an array.
UNKNOWN_MLX_SETTING = re.compile(
    r"Failed to find Param / (?:TLV with name '([^']*)'|index out of range: (\S+))", re.IGNORECASE
)


def says(rc: int, text: str, pattern: re.Pattern[str]) -> bool:
    """Tell if a failed command tells the answer of `pattern` in its text (its stderr, or its output).

    Returns:
        True if the exit code is not 0 and not 127, and the text has a match. Else False.

    Raises:
        Nothing."""
    return rc not in (0, 127) and pattern.search(text) is not None


def path_not_there(rc: int, stderr: str) -> bool:
    """Tell if a failed command says that a path does not exist: says(rc, stderr, NO_PATH). Each function that
    reads a path of a node uses this test.

    Returns:
        True if the path does not exist, else False.

    Raises:
        Nothing."""
    return says(rc, stderr, NO_PATH)


def only(rc: int, stderr: str, pattern: re.Pattern[str]) -> bool:
    """Tell if each line of the stderr of a failed command has a match of `pattern`. An empty stderr tells
    nothing: a command that fails with no message failed.

    Returns:
        True if the exit code is not 0 and not 127, the stderr has at least one line, and each line that is
        not empty has a match. Else False.

    Raises:
        Nothing."""
    lines = [line for line in stderr.splitlines() if line.strip()]
    return rc not in (0, 127) and bool(lines) and all(pattern.search(line) for line in lines)


def line_says(line: str, pattern: re.Pattern[str]) -> bool:
    """Tell if one line of a stderr has a match of `pattern`. The caller checks the exit code.

    Returns:
        True if the line has a match, else False.

    Raises:
        Nothing."""
    return pattern.search(line) is not None


def about(stderr: str, path: str, pattern: re.Pattern[str]) -> bool:
    """Tell if the stderr has "<path>: " and a match of `pattern` right after it, as grep writes an error for
    one file. The caller checks the exit code.

    Returns:
        True if it has, else False.

    Raises:
        Nothing."""
    return re.search(re.escape(f"{path}: ") + f"(?:{pattern.pattern})", stderr, pattern.flags) is not None


def has_line(stderr: str, line: str) -> bool:
    """Tell if the stderr has exactly this line: for a marker line that ktest-api writes itself.

    Returns:
        True if it has, else False.

    Raises:
        Nothing."""
    return line in stderr.splitlines()


def cri_not_found(rc: int, stderr: str) -> bool:
    """Tell if crictl failed with the gRPC code NotFound: says(rc, stderr, CRI_NOT_FOUND). Each crictl version
    from v1.11 uses it for a missing ID.

    Returns:
        True if it did, else False.

    Raises:
        Nothing."""
    return says(rc, stderr, CRI_NOT_FOUND)


def unknown_mlx_setting(rc: int, text: str) -> str | None:
    """The firmware setting that mstconfig does not find, from its output.

    Returns:
        The name ("X", or "X[1]" for an item of an array), or None if the command did not fail for that
        cause (also for the exit code 127).

    Raises:
        Nothing."""
    found = UNKNOWN_MLX_SETTING.search(text) if rc not in (0, 127) else None
    if found is None:
        return None
    return str(found.group(1) or found.group(2))
