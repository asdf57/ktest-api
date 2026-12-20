# Checked values

Back to the [README](../README.md).

A method checks the form of each value that it sends to a node, before it runs a command:

- systemd unit names, also globs (`journal(units=...)`, `boot_timeline(units=...)`);
- journal priorities (`"err"`, `"0..3"`) and journalctl time strings (`"-10m"`, `"2026-12-15 10:00:00"`);
- dpkg package names (`dpkg.package`, `dpkg.files`) and globs (`dpkg.packages`);
- iptables tables (`Table`: filter, nat, mangle, raw, security);
- Kubernetes apiVersions, kinds, object names, namespaces and container names (`k8s.get`, `list`,
  `logs`, `patch`, `delete`), patch types, and the kinds of `scale` (`ScaleKind`) and
  `rollout_restart` (`RestartKind`);
- interface names (the `Interface` questions) and device addresses (the `Device` questions).

A value of a wrong form raises `InvalidValue`, and the node gets nothing. A value goes to the node
as one argument of an exact command. The `Interface` questions also run in a pod, so they send one
fixed shell command, with the checked name quoted.
