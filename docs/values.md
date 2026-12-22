# Checked values

Back to the [README](../README.md).

A method checks the form of each value that it sends to a node.
It does this check before it runs a command.

ktest-api checks these values:

- systemd unit names, also globs (`journal.entries(units=...)`, `boot_timeline(units=...)`), and one unit name with no
  glob (`systemd.unit(name)`, `systemd.restart(name)`);
- sysctl names (`node.sysctl(names)`): `net.ipv4.ip_forward`, or `net/ipv4/conf/eth0.100/rp_filter` with `/`.
  A part is letters, digits, `_` and `-` (with `/`, also `.`), and never `.` or `..`.
  The file is always under `/proc/sys`;
- sysctl values (`node.set_sysctl(name, value)`): a str with no NUL and no newline. An empty str is a value.
  A number such as `1` raises `TypeError`: give `"1"`, as `node.sysctl()` gives it;
- kernel module names (`node.load_module(name)`, `node.unload_module(name)`): 1 to 55 letters, digits, `_` and `-`
  (`br_netfilter`, `8021q`). modprobe accepts `-` for `_`;
- journal priorities (`"err"`, `"0..3"`) and journalctl time strings (`"-10m"`,
  `"2026-12-15 10:00:00"`);
- journal field names (`journal.entries(fields=...)`): `A-Z`, `0-9` and `_`, not a digit first, at most 64
  characters. Thus a match cannot become an option of journalctl;
- dpkg package names (`dpkg.package`, `dpkg.files`) and globs (`dpkg.packages`);
- iptables tables (`Table`: filter, nat, mangle, raw, security);
- file modes (`node.replace_file(..., mode=...)`);
- interface names (the `Interface` questions, `netns.interface()`, `address_of()`, `at()`, `tc()`, `fdb()`,
  `probe.via()`) with the rules of Linux:
  1 to 15 bytes in UTF-8, not `.` or `..`, and no NUL, `/`, `:` or space.
  A name that starts with `-` is also refused;
- device addresses (the `Device` and `Mlx` questions);
- the values of `Device.set_vf()`: the VF index is an int of 0 or more, the MAC address has six bytes
  (`02:00:00:00:00:01`), the VLAN is an int from 0 to 4095 (0 is no VLAN), and trust and spoofchk are bools.
  It needs at least one setting. The count of `Device.create_vfs(count)` is an int of 1 or more;
- the values of the `NetNS` actions: the VLAN ID of `add_vlan()` is 0 to 4094. The `cidr` of `add_address()` is an
  address with a prefix length (`10.0.0.5/24`, `fd00::5/64`). The destination of `add_route()` is `default` or an IPv4
  prefix with no host bits (`10.0.0.5` is `10.0.0.5/32`). Its `via` is an IPv4 address. It needs `via`, `dev` or both;
- the pid of `node.netns_of(pid)`: an int from 1 to 4194304. A bool is not an int here;
- the values of the link actions: the names of `move_link()`, `rename_link()` and `delete_link()` are interface
  names. The MTU of `set_mtu()` is an int from 68 to 65535;
- the values of the `Interface` actions: a feature name of `set_feature()` is `a-z`, `0-9` and `-`, not `-` first
  (`generic-receive-offload`). A size of `set_rings()` is an int of 1 or more, a count of `set_channels()` an int of
  0 or more. Each needs at least one value. A value over the maximum of `rings()` or `channels()` raises
  `InvalidValue`;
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
- `k8s.list()` with a namespace and `all_namespaces=True`: the call cannot do both, so it raises
  `InvalidValue`. The other list calls (`pods()`, `running_pods()`, `events()`, `workloads()`) take
  `namespace=None` for all namespaces.

- each path of a node that a caller gives (`node.file()`, `has_file()`, `real_path()`, `certificate()`,
  `pull(remote)`, `replace_file()`, `restore_file()`, `dpkg.package_of()`, `boot_timeline(files=)`): it must be
  an absolute path. A relative path depends on the directory of the command, so it raises `InvalidValue`.
  The local path of `pull(local)` can be relative: it is a path of this machine.

A value of a wrong form raises `InvalidValue`.
A value of a wrong type raises `TypeError`: the message names the parameter and the type.
Then nothing goes out.

## One node name

Each call that takes a node name checks it in the same way: the name is a DNS subdomain (RFC 1123).
Examples: `k8s.node()`, `cordon()`, `uncordon()`, `usage()`, `kubelet_config()`, `pods(node=...)`,
`wait.node_ready()`, `wait.new_boot()`, `wait.pods_settled()` and `wait.pods_ready(node=...)`.
Thus `"w1,metadata.name=x"`, `"W1"` and `"w1:10250"` raise `InvalidValue`.

## Values that are not text

The same rules apply to each parameter of each public method:

- A bool parameter (`raw`, `check`, `sudo`, `ignore_not_found`, `previous`, `all_namespaces`,
  `warnings_only`, ...) must be a bool. `1`, `"no"` and `None` raise `TypeError`.
- A count or a size (`limit`, `tail`, `max_bytes`, `replicas`, `min_count`, `build`, `attempt`) must be an
  int. A bool, a float and a str raise `TypeError`. A value below the minimum raises `InvalidValue`.
- An index (`boot` of `node.journal.entries()` and `kernel_problems()`) must be an int or `None`. A bool
  and a str raise `TypeError`.
- A time (`since`) must be a `datetime.datetime`. A str such as `"2026"` raises `TypeError`.
  `node.journal.entries(since=...)` also takes a journalctl time string or seconds since the boot.
- A number of a judge must be in its range. `ProbeResult.expect_loss(below)` takes more than 0 and at most
  100 (percent). `expect_latency(max_below_ms)` takes more than 0. `expect_mtu(mtu)` takes an int from 68 to
  65535. A value of a wrong type raises `TypeError`. A value out of the range raises `InvalidValue`.
- The argv of `NetNS.run()` must be a list of str. A str raises `TypeError`: a str would run in a shell on
  the host. `Node.run()` takes a str (a shell command) or a list of str (exact arguments).
- A mapping (`labels`, `annotations`, the `patch` of `k8s.patch()`, `vars` of `Ansible.play()`) must be a
  mapping. A str such as `"a=b"` raises `TypeError`. The keys and the values of labels and annotations
  must be str (`None` removes a key in `set_labels()` and `set_annotations()`). The `env` of
  `Ansible.play()` must be a dict of str to str.
- The manifest of `k8s.apply()` must be a str, a mapping or a list of mappings.
- A function (`fn` and `status` of `wait.until()`, `via` of `node.reboot()`) must be callable.
- A duration (`timeout`, `interval`, `grace`, `wait`) is a str such as `"1m"` or a number of seconds.
  See [Durations](#durations).
- The constructors check their values in the same way: `Kubernetes`, `Concourse`, `Image`, `Osb`, `Ansible`,
  `Package`, `Repository`.

## An empty filter

`None` is "no filter".
`""` is not "no filter": an optional filter of `""` raises `InvalidValue`.
A call never drops a filter without a sign.
Examples: `pods(node="")`, `pods(name="")`, `list(label_selector="")`, `events(object_name="")`,
`node.cri.sandboxes(namespace="")` and `Ansible.play(limit="")` (else the play runs on each host).

## Durations

A `timeout` is the time that ktest-api waits.
Each duration parameter has one form: a str such as `"1m"`, `"90s"` or `"250ms"`, or a number of seconds.
`ktest_api.seconds()` checks it before anything runs.

`grace` is not a time that ktest-api waits.
It is the time that the container runtime gives a container to stop: `node.cri.stop(grace=...)` and
`node.cri.remove(grace=...)`.
It is sent as whole seconds (`crictl stop --timeout <seconds>`): `"1.5s"` raises `InvalidValue`.

A value goes to the node as one argument of an exact command.
