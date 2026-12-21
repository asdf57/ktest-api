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

ktest-api adds sudo only when the caller asks for it, or in these methods:

- `node.reboot()` (the default `via`)
- `node.pull()`
- `node.replace_file()`, `node.restore_file()`, `node.has_file()`
- `node.real_path()`, `node.certificate()` (with `sudo=False`, they run as the SSH user)
- `node.file()`, only with `sudo=True`
- `node.journal.entries()`, `boots()`, `kernel_problems()` (with `sudo=False`, they run as the SSH user)
- `node.systemd.boot_timeline()`
- all the `node.cri` methods
- `netns.iptables()`, `netns.tc()`, `netns.sockets()` (ss)
- `netns.fdb()` (bridge: it is in `/usr/sbin`, often not on the `PATH` of the SSH user)
- each call in the network namespace of a pod (nsenter)
- `Interface.module()`
- `Probe.run()` (ip, ping, tcpdump)
- `Mlx.firmware()`, `Mlx.config()`
