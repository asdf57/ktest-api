# Checked values

Back to the [README](../README.md).

A method checks the form of each value that it sends to a node.
It does this check before it runs a command.

ktest-api checks these values:

- systemd unit names, also globs (`journal.entries(units=...)`, `boot_timeline(units=...)`), and one unit name with no
  glob (`systemd.unit(name)`);
- sysctl names (`node.sysctl(names)`): `net.ipv4.ip_forward`, or `net/ipv4/conf/eth0.100/rp_filter` with `/`.
  A part is letters, digits, `_` and `-` (with `/`, also `.`), and never `.` or `..`.
  The file is always under `/proc/sys`;
- journal priorities (`"err"`, `"0..3"`) and journalctl time strings (`"-10m"`,
  `"2026-12-15 10:00:00"`);
- journal field names (`journal.entries(fields=...)`): `A-Z`, `0-9` and `_`, not a digit first, at most 64
  characters. Thus a match cannot become an option of journalctl;
- dpkg package names (`dpkg.package`, `dpkg.files`) and globs (`dpkg.packages`);
- iptables tables (`Table`: filter, nat, mangle, raw, security);
- file modes (`node.replace_file(..., mode=...)`);
- interface names (the `Interface` questions, `netns.fdb()`, `probe.via()`) with the rules of Linux:
  1 to 15 bytes in UTF-8, not `.` or `..`, and no NUL, `/`, `:` or space.
  A name that starts with `-` is also refused;
- device addresses (the `Device` and `Mlx` questions);
- container and sandbox IDs (the `node.cri` methods): letters, digits, `_`, `.` and `-`, not `-` first;
- firmware setting names of mstconfig (`mlx.config(names)`).

A method of `k8s` checks the values that it puts in a URL or a selector:

- apiVersions, kinds, object names, namespaces and container names (`k8s.get`, `list`, `logs`,
  `patch`, `delete`);
- patch types, and the kinds of `scale` (`ScaleKind`) and `rollout_restart` (`RestartKind`);
- the Service name of `service_endpoints()`: a DNS label. It goes into a label selector.
- the node name of `pods(node=...)` and the object name of `events(object_name=...)`.
  They go into a field selector with escapes.
  Thus a name cannot add a term to the selector.

- each path of a node that a caller gives (`node.file()`, `has_file()`, `real_path()`, `certificate()`,
  `pull(remote)`, `replace_file()`, `restore_file()`, `dpkg.package_of()`, `boot_timeline(files=)`): it must be
  an absolute path. A relative path depends on the directory of the command, so it raises `InvalidValue`.
  The local path of `pull(local)` can be relative: it is a path of this machine.

A value of a wrong form raises `InvalidValue`.
A value of a wrong type raises `TypeError`: the message names the parameter and the type.
Then nothing goes out.

A value goes to the node as one argument of an exact command.
