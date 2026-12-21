# Installed packages on a node

Back to the [README](../README.md).

`node.dpkg` reads the dpkg database of the node with `dpkg-query`.
Its methods are questions.
They change nothing, and they need no sudo.
`node.dpkg.history()` reads the apt history (see [The apt history](#the-apt-history)).

```python
from ktest_api.deb import Repository, Version

node.dpkg.packages("kube*")                   # [InstalledPackage(name="kubelet", version="1.31.4-1.1", arch="amd64", held=True), ...]
pkg = node.dpkg.package("kubelet")            # one package (also "libc6:amd64"), or None if it is not installed
pkg.version, pkg.held                         # "1.31.4-1.1", True (apt-mark hold)
node.dpkg.package_of("/opt/cni/bin/portmap")  # "kubernetes-cni": the package that has the file, or None
node.dpkg.files("kubernetes-cni")             # the paths of the package, as dpkg lists them, or None

Version(pkg.version) >= "1.31"                # the order of dpkg: 1.0~rc1 < 1.0 < 1.0.1 < 1.10 < 1:0.1
newest = Repository("https://pkgs.k8s.io/core:/stable:/v1.31/deb/").versions("kubelet")[0]
pkg.version == newest                         # the installed version against the newest in the repository
```

## The apt history

`node.dpkg.history()` gives the apt runs of `/var/log/apt/history.log` and its rotated files (`.gz`).

```python
import datetime

events = node.dpkg.history()                                       # [AptEvent, ...], newest first
event = events[0]
event.start, event.end                                             # datetime(2026, 12, 20, 21, 49, 58), ...
event.commandline, event.requested_by, event.error                 # "apt-get install -y -q tcpdump", "ansible", ""
event.changes                                                      # [AptChange("install", "tcpdump", "amd64", "", "4.99.5-2", False)]
node.dpkg.history(package="jq")                                    # only the events that change jq
node.dpkg.history(since=datetime.datetime(2026, 12, 1))            # only the events from this local time on
```

- The times are the local time of the node, without a time zone, as apt writes them.
- `since` must be a datetime without a time zone, in the local time of the node.
  A datetime with a time zone raises `InvalidValue`.
- Each `AptChange` has the action: `install`, `upgrade`, `downgrade`, `reinstall`, `remove` or `purge`.
- `old_version` is `""` for an install. `new_version` is `""` for a remove and a purge.
- `automatic` is `True` if apt installed the package as a dependency.
- `end` is `None` if apt did not write the `End-Date` (apt stopped).
- A node without an apt history gives an empty list.
- The commands are `find /var/log/apt -maxdepth 1 -type f -name history.log*` and `zcat -f -- <the files>`.
  They run as the SSH user: apt makes the history files readable for all users.

## Notes on the installed packages

- A removed package that has only its config files (`rc`) is not installed.
- With a merged `/usr`, dpkg knows a file by its `/usr` path.
  Ask `package_of("/usr/bin/x")`, not `/bin/x`.
- "No match" and "not installed" give `None` or an empty list.
- Each other failure raises `CommandFailed` with the stderr of dpkg, for example on a node without
  dpkg.
- Not supported: RPM (rpm) nodes.

`python demos/packages.py` shows the Kubernetes packages on each node against the newest in the
repository.
