# Commands on a node

Back to the [README](../README.md).

## node.run()

`node.run(cmd)` runs `cmd` as the SSH user.

`node.run(cmd, sudo=True)` runs it under sudo.

A str command runs in `sh`.

A list command is an exact command with no shell.
Example: `node.run(["iptables-save", "-t", "nat"], sudo=True)` sends
`env -u LC_ALL LC_MESSAGES=C "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" sudo -n -- iptables-save -t nat`.
See [The PATH and the language of a command](#the-path-and-the-language-of-a-command).

`cwd=` sets the working directory of a str command.
A list command with `cwd=` raises `InvalidValue`.

## The result

`node.run()`, `netns.run()` and `cri.exec()` return a `Result`.

- `rc`: the exit code. It is `-1` if a signal stopped the ssh client.
- `stdout` and `stderr`: the output as text.
- `duration`: the seconds that the command took.
- `ok`: `True` if `rc` is 0.
- `json()`: stdout as a JSON object (a dict).
- `json_list()`: stdout as a JSON list of objects. Empty output gives `[]`.
- `lines()`: the lines of stdout that are not empty, without the spaces at the start and the end.

`json()` and `json_list()` raise `JSONError` if stdout does not have that form.

With `check=True` (the default), an exit code other than 0 raises `CommandFailed`.
With `check=False`, the call returns the `Result`, and the caller examines `rc`.

## The PATH and the language of a command

ktest-api builds each remote node command at one place.
It puts this text before each command:

```
env -u LC_ALL LC_MESSAGES=C "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin"
```

Why:

- A user that is not root often has no sbin directory on its `PATH`.
- Then `ethtool`, `bridge` and `devlink` are "command not found".
- Example: the user `ansible` on Debian has `PATH=/usr/local/bin:/usr/bin:/bin:/usr/games`.

The language of the messages:

- `LC_MESSAGES=C` gives the messages of the programs in English.
- ktest-api decides "not there" from a message, for example "No such file".
- `-u LC_ALL` removes `LC_ALL`: ssh can send it (`SendEnv`), and it wins over `LC_MESSAGES`.
- `LC_CTYPE` stays: the programs read the text of the node as before.

How it works:

- The login shell of the SSH user expands `$PATH`.
- `env` runs the command with the sbin directories at the end of the `PATH`.
- A program that the old `PATH` finds stays the same program.

The effect on the argv:

| Call | The command that ssh sends |
|------|----------------------------|
| `node.run(["ethtool", "-i", "eth0"])` | `env -u LC_ALL LC_MESSAGES=C "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" ethtool -i eth0` |
| `node.run(["bridge", "fdb"], sudo=True)` | `env -u LC_ALL LC_MESSAGES=C "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" sudo -n -- bridge fdb` |
| `node.run("ps -e \| wc -l")` | `env -u LC_ALL LC_MESSAGES=C "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" sh -c 'ps -e \| wc -l'` |

With `Limits(max_seconds=...)`, `timeout -k 2 <seconds>` comes after `env` and before `sudo`:

| Call | The command that ssh sends |
|------|----------------------------|
| `node.run(["bridge", "fdb"], sudo=True)`, `max_seconds=30` | `env -u LC_ALL LC_MESSAGES=C "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" timeout -k 2 30.000 sudo -n -- bridge fdb` |

See [Time](limits.md#time).

A sudoers rule and the PATH:

- `env` and `timeout` come before `sudo`, not after it.
- Thus the argv of sudo stays exact: `sudo -n -- <program> <arguments>`.
- A sudoers rule for that exact command still matches.
- sudo finds the program on this `PATH`, or on its `secure_path` if sudoers sets one.
- A sudoers rule names the full path of the program, for example `/usr/sbin/bridge`.

## netns.run()

`netns.run(argv)` runs an exact command in a network namespace.

For a shell, give `["sh", "-c", script]`.

For a pod, ktest-api finds the ready sandbox and its pid on each call.
Then it runs `nsenter --net=/proc/<pid>/ns/net -- <argv>` under sudo.
This also works for static pods.

For `node.netns_of(pid)`, it runs the same command with the pid of the caller.
If the process does not exist, the call raises `NotFound`.

## Read-only nodes

With `Limits(read_only=True)`, these write actions raise `Refused`:

- `node.reboot()`
- `node.replace_file()`, `node.restore_file()`
- `node.set_sysctl()` (`tee -- /proc/sys/<name>`)
- `node.load_module()` and `unload_module()` (`modprobe -- <name>`, `modprobe -r -- <name>`)
- `node.systemd.restart()` (`systemctl restart -- <unit>`)
- `Device.create_vfs()`, `remove_vfs()` (`tee -- <sysfs path>/sriov_numvfs`) and `set_vf()` (`ip link set dev <pf> vf <n> ...`)
- `netns.add_vlan()`, `add_address()`, `set_link()` and `add_route()` (`ip link add`, `ip addr add`, `ip link set`, `ip -4 route add`)
- `netns.move_link()`, `rename_link()`, `delete_link()` and `set_mtu()` (`ip link set ... netns`, `ip link set ... name`, `ip link delete`, `ip link set ... mtu`)
- `Interface.set_feature()`, `set_rings()` and `set_channels()` (`ethtool -K`, `-G`, `-L`)
- `node.cri.stop()`, `remove()`, `stop_sandbox()`, `remove_sandbox()`, `exec()`, `pull()`

They raise before they run a command.
See [Read-only](limits.md#read-only).

`node.run()` and `netns.run()` are not covered.
They run any command.
`read_only` cannot make them safe.

## Which user

ktest-api runs each node command over SSH, as the SSH user.
The SSH user is the first of these that is set:

1. the `user=` keyword of `Nodes` or `Platform`;
2. `ansible_user` of the host in the inventory;
3. the `User` of `~/.ssh/config` for the address;
4. the local login name (the default of ssh).

ktest-api logs in as root only if `user=` or the inventory gives `root`.

## When root is used

A command runs as root only in two cases:

- The caller gives `sudo=True` (`node.run(cmd, sudo=True)`, `netns.run(argv, sudo=True)`).
- A method needs root for its own work. Its docstring says "under sudo".

ktest-api adds no sudo if `user=` or `ansible_user` is `root`.
In each other case, it adds sudo in exactly this form:

- a list command: `sudo -n -- <the exact arguments>`;
- a str command: `sudo -n sh -c '<the command>'`.

`sudo -n` never asks for a password.
If sudo needs a password, the command fails at once with `CommandFailed`.
Thus the SSH user needs a sudoers rule without a password for each command that must run as root.

A list command is an exact argv.
Thus a sudoers rule can allow exactly that command.

The methods of ktest-api send only list commands, with one exception:

- `Probe.run()` starts tcpdump on each interface of the target namespace at the same time.
- It sends one fixed shell script (`net.TCPDUMP_EACH`) with `sh -c`.
- The values go to the script as arguments, not as parts of the text.
- One SSH session for each interface can go over the `MaxSessions` limit of sshd.

## The methods that use sudo

### The rule

A question has the default `sudo=False`.
It has the default `sudo=True` only when a normal SSH user cannot read the data.
Its docstring tells this.

ktest-api adds sudo only when the caller asks for it, or in the methods below.

### Questions with a sudo parameter

| Question | Default | Why |
|----------|---------|-----|
| `node.file()` | `sudo=False` | a normal user can read most files |
| `node.has_file()` | `sudo=False` | a normal user can see most paths |
| `node.real_path()` | `sudo=False` | a normal user can resolve most paths |
| `node.systemd.boot_timeline()` | `sudo=False` | only the `stat` of `files=` uses it: a file in a directory of root needs `sudo=True` |
| `node.certificate()` | `sudo=False` | a certificate is public data; a file in a directory of root needs `sudo=True` |
| `node.cni_configs()` | `sudo=True` | containerd and kind make `/etc/cni/net.d` with the mode 0700: a normal user cannot list it |
| `node.journal.entries()`, `boots()`, `kernel_problems()` | `sudo=True` | a user outside the groups `systemd-journal` and `adm` sees only its own entries |

"Not there" and "no access" are different answers:

- `node.file()`, `node.has_file()` and `node.real_path()` give `None` or `False` only when the stderr has "No such file".
- "Permission denied" raises `CommandFailed`: the SSH user cannot search a directory of the path.
  Use `sudo=True` there.
- A `sudo` that needs a password also raises `CommandFailed`.
- `LC_MESSAGES=C` makes the messages English, so the text match works.

### Questions with a fixed sudo

These questions have no sudo parameter.
Each needs root for its data, and its docstring tells this.

- all the `node.cri` questions: crictl needs the socket of the runtime.
- `netns.iptables()`: iptables-save needs root.
- `netns.nftables()`: nft needs root to read the ruleset.
- `netns.sockets()`: `ss -p` shows the processes only for root.
- `Interface.module()`: `ethtool -m` reads the module EEPROM.
- `Mlx.firmware()`, `Mlx.config()`: the tools of the card need root.
- each call in the network namespace of a pod: nsenter needs root.

### Questions that read as the SSH user

These questions use no sudo in the host namespace:

- `netns.tc()` and `netns.fdb()`;
- `Interface.stats()`;
- `node.systemd.unit()` and `node.systemd.unit_timeline()`;
- `node.processes()` and `node.mounts()`;
- `node.conntrack()`, `node.kernel_modules()` and `node.sysctl()`.

`netns.dns()` runs dig as the SSH user in the host namespace.
In a pod, it runs under sudo (nsenter).

### Actions

- `node.reboot()` (the default `via`: `systemd-run --on-active=2 systemctl reboot`)
- `node.pull()`
- `node.replace_file()`, `node.restore_file()`
- `node.load_module()`, `node.unload_module()` (modprobe)
- `Device.create_vfs()`, `Device.remove_vfs()` (`tee -- <sysfs path>/sriov_numvfs`) and `Device.set_vf()`
  (`ip link set dev <pf> vf <n> ...`)
- `netns.add_vlan()`, `add_address()`, `set_link()` and `add_route()` (ip)
- `netns.move_link()`, `rename_link()`, `delete_link()` and `set_mtu()` (ip)
- `Interface.set_feature()`, `set_rings()` and `set_channels()` (ethtool)
- all the `node.cri` actions
- `Probe.run()` (ip, ping, tcpdump)
