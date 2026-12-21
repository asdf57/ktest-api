# Commands on a node

Back to the [README](../README.md).

## node.run()

`node.run(cmd)` runs `cmd` as the SSH user.

`node.run(cmd, sudo=True)` runs it under sudo.

A str command runs in `sh`.

A list command is an exact command with no shell.
Example: `node.run(["iptables-save", "-t", "nat"], sudo=True)` sends
`env "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" sudo -n -- iptables-save -t nat`.
See [The PATH of a command](#the-path-of-a-command).

`cwd=` sets the working directory of a str command.
A list command with `cwd=` raises `InvalidValue`.

## The PATH of a command

ktest-api builds each remote node command at one place.
It puts this text before each command:

```
env "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin"
```

Why:

- A user that is not root often has no sbin directory on its `PATH`.
- Then `ethtool`, `bridge` and `devlink` are "command not found".
- Example: the user `ansible` on Debian has `PATH=/usr/local/bin:/usr/bin:/bin:/usr/games`.

How it works:

- The login shell of the SSH user expands `$PATH`.
- `env` runs the command with the sbin directories at the end of the `PATH`.
- A program that the old `PATH` finds stays the same program.

The effect on the argv:

| Call | The command that ssh sends |
|------|----------------------------|
| `node.run(["ethtool", "-i", "eth0"])` | `env "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" ethtool -i eth0` |
| `node.run(["bridge", "fdb"], sudo=True)` | `env "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" sudo -n -- bridge fdb` |
| `node.run("ps -e \| wc -l")` | `env "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" sh -c 'ps -e \| wc -l'` |

A sudoers rule and the PATH:

- `env` comes before `sudo`, not after it.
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

## Read-only nodes

With `Limits(read_only=True)`, these write actions raise `Refused`:

- `node.reboot()`
- `node.replace_file()`, `node.restore_file()`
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
| `node.has_file()` | `sudo=False` | as the SSH user, a path in a directory that the user cannot read gives `False`: use `sudo=True` there |
| `node.real_path()` | `sudo=False` | as `has_file()` |
| `node.certificate()` | `sudo=True` | the kubelet and kubeadm certificates are in directories that only root can read |
| `node.journal.entries()`, `boots()`, `kernel_problems()` | `sudo=True` | a user outside the groups `systemd-journal` and `adm` sees only its own entries |

### Questions with a fixed sudo

These questions have no sudo parameter.
Each needs root for its data, and its docstring tells this.

- `node.systemd.boot_timeline()`: it can read the time of a file in a directory of root.
- all the `node.cri` questions: crictl needs the socket of the runtime.
- `netns.iptables()`: iptables-save needs root.
- `netns.sockets()`: `ss -p` shows the processes only for root.
- `Interface.module()`: `ethtool -m` reads the module EEPROM.
- `Mlx.firmware()`, `Mlx.config()`: the tools of the card need root.
- each call in the network namespace of a pod: nsenter needs root.

These questions read as the SSH user: `netns.tc()`, `netns.fdb()`, `node.systemd.unit_timeline()`, `node.processes()`.

### Actions

- `node.reboot()` (the default `via`)
- `node.pull()`
- `node.replace_file()`, `node.restore_file()`
- all the `node.cri` actions
- `Probe.run()` (ip, ping, tcpdump)
