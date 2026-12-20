# Installed packages on a node

Back to the [README](../README.md).

`node.dpkg` reads the dpkg database of the node with `dpkg-query`.
Its methods are questions.
They change nothing, and they need no sudo.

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

- A removed package that has only its config files (`rc`) is not installed.
- With a merged `/usr`, dpkg knows a file by its `/usr` path.
  Ask `package_of("/usr/bin/x")`, not `/bin/x`.
- "No match" and "not installed" give `None` or an empty list.
- Each other failure raises `CommandFailed` with the stderr of dpkg, for example on a node without
  dpkg.
- Not supported: RPM (rpm) nodes.

`python demos/packages.py` shows the Kubernetes packages on each node against the newest in the
repository.
