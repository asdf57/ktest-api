# Checked values

Back to the [README](../README.md).

A method checks the form of each value that it sends to a node.
It does this check before it runs a command.

ktest-api checks these values:

- systemd unit names, also globs (`journal.entries(units=...)`, `boot_timeline(units=...)`);
- journal priorities (`"err"`, `"0..3"`) and journalctl time strings (`"-10m"`,
  `"2026-12-15 10:00:00"`);
- dpkg package names (`dpkg.package`, `dpkg.files`) and globs (`dpkg.packages`);
- iptables tables (`Table`: filter, nat, mangle, raw, security);
- file modes (`node.replace_file(..., mode=...)`);
- interface names (the `Interface` questions, `netns.fdb()`) and device addresses (the `Device` and `Mlx`
  questions);
- container and sandbox IDs (the `node.cri` methods): letters, digits, `_`, `.` and `-`, not `-` first;
- mlxconfig setting names (`mlx.config(names)`).

A method of `k8s` checks the values that it puts in a URL or a selector:

- apiVersions, kinds, object names, namespaces and container names (`k8s.get`, `list`, `logs`,
  `patch`, `delete`);
- patch types, and the kinds of `scale` (`ScaleKind`) and `rollout_restart` (`RestartKind`);
- the node name of `pods(node=...)` and the object name of `events(object_name=...)`.
  They go into a field selector with escapes.
  Thus a name cannot add a term to the selector.

A value of a wrong form raises `InvalidValue`.
Then nothing goes out.

A value goes to the node as one argument of an exact command.
