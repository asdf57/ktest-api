# Clients for other systems

Back to the [README](../README.md).

A client is a plain class over the public API (`import ktest_api`).

- Its constructor takes its settings: a platform, a URL, a certificate.
- Its methods take the node or the object.
- ktest-api calls no code of a client.
- Give the values of a client to `wait.until()`, to `node.reboot(via=...)`, and to `t.check` in a
  ktest test.

```python
from ktest_api import osb, shields

o = osb.Osb("https://osb.example", cert="client.pem")
o.entry(node).lom                                         # a question: the OSB entry of the node
node.reboot(via=lambda: o.cold_boot(node))                # an action, with the boot ID check

s = shields.Shields(api.k8s)                              # api: a Platform; t.k8s in a ktest test
s.expect_all_protected(namespace="a").ok
api.wait.until(lambda: s.expect_all_protected(namespace="a"), timeout="1m")
```

## The rules for a client

**One module for each system.**
Put the module at the top of `ktest_api`, as `net` and `registry`.
Put the constants of the system (API version, kind, namespace) at the top of the module.

**Only the public API.**
Import from `ktest_api`, not from the private modules (`_kube`, `_json`).
A client outside ktest-api has the same API.

**Explicit settings.**
The constructor takes the settings.
A client reads no environment variables.

**Questions, actions and expectations.**

- A question returns data, or `None` for "not there".
- The name of an action is a verb.
- If an action cannot do its work, it raises an exception.
- A change returns a `Handle`.
- The name of an expectation is `expect_<expected result>`.
- An expectation returns an `Expectation` and records nothing.

**Fresh data.**
Each method reads the system again.
Thus a wait sees new data.

**Errors.**

- Raise a subclass of `ktest_api.Error`.
- Define it in `ktest_api.errors`: one class for the client, with `.code` for an HTTP status.
- The message tells what failed, where, and the cause.
- Keep the cause: `raise OsbError(...) from e`.
- Follow [the rules](errors.md).

**No core changes.**
Do not add the kinds or the labels of a product to the core `k8s` API.

**Tests.**
Test a client with the fake clients in `tests/_fake.py`, or with a local HTTP server
(`tests/test_clients.py`).

**Where.**

- Put a client for a public system in `ktest_api`.
- Put a client for a private system in a private package.
- Put a client for one family of tests next to those tests.

## Shields

Shields (`shields.ktest.io/v1`) is a product on the cluster.
The client does not install it.
In ktest, `make kind` installs it (`hack/shields.yaml`).

`shields.Shields(k8s)` has these calls:

- `installed()`: `True` if the Shield CRD exists.
- `shields(namespace, limit)`: each `Shield` (`name`, `namespace`, `protect`, `protected`), as `Items`.
- `pods(limit)`: the pods of the controller, as `Items`.
- `expect_controller_running()`: at least one controller pod runs.
- `expect_all_protected(namespace)`: there is at least one Shield, and each Shield is protected.

## Concourse build logs

`ktest_api.concourse` reads the builds of a job and the log of a build.

- It needs no platform.
- It logs in as a local Concourse user.
- It sends the token only to that Concourse.

```python
import itertools

from ktest_api.concourse import Concourse

ci = Concourse("https://ci.example", username="ktest", password=password, team="main")
ci.builds("deploy", "unit", limit=10)                 # the newest 10 builds as Items (.truncated), or None
ci.build_log("deploy", "unit", build=12)              # the log text of build 12, or None
ci.build_log("deploy", "unit", build=12, attempt=2)   # its second rerun: build 12.2
ci.build_log_tail("deploy", "unit", build=12, tail=200)        # the last 200 lines, or None
lines = ci.build_log_lines("deploy", "unit", build=12)         # a LogLines, or None
first = list(itertools.islice(lines, 100))                     # the first 100 lines
lines.close()                                                  # stop the download
```

`builds()` gives each `Build` of a job, newest first.

- A `Build` has `id`, `name` (`12`, or `12.1` for a rerun), `status`, `start_time`, `end_time`, `team`,
  `pipeline` and `job`.
- `status` is `pending`, `started`, `succeeded`, `failed`, `errored` or `aborted`.
- The times are Unix seconds. A build that did not start or did not end has `None`.
- With `limit`, Concourse sends at most `limit` builds.
  Without `limit`, Concourse uses its default page size.
- It returns `None` if the pipeline or the job does not exist.

Concourse sends a log as one stream from its start.
It cannot send only a part.

- `build_log()` keeps all the text in memory.
- `build_log_lines()` gives a `LogLines`.
  It gives each line when the line arrives.
  Use it for a large log.
- `LogLines.close()` stops the download.
  The end of the loop also stops it.
- `build_log_lines(..., max_bytes=n)` stops after the line that goes over `n` bytes.
  Each line counts its UTF-8 bytes and 1 for the line end.
  The last line is complete, so the lines can have some bytes more than `n`.
- `LogLines.truncated` is `True` if the log has more than `n` bytes.
  A log of exactly `n` bytes gives `False`, as for each other `max_bytes`.
  It is valid after the loop.
- The read does not wait for more text after the line that goes over the limit.
- `build_log_tail()` reads all the stream, but it keeps only the last lines in memory.

The text is the log of all the steps in their order, as Concourse gives it, with its color codes.

A build that still runs has no end.
The call waits until the build ends, or until one read takes longer than `timeout`.

## Files from container images

`ktest_api.registry` gets one file from an image in a registry.

- It does not need Docker, a Docker socket or a platform.
- It needs only Python and httpx.
- Thus it also works in a small container (for example Alpine).

```python
from ktest_api.registry import Image

img = Image("ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3")   # platform: linux/amd64
img.digest                            # the manifest digest; NotFound if the registry has no image
img.file("/flannel")                  # the bytes, or None if the image does not have the file
img.extract("/flannel", "./flannel")  # writes the file with its mode
```

- The pull is anonymous.
- If the registry asks for a token, ktest-api gets a pull token.
- The token goes only to the registry, not to a CDN after a redirect.
- `Image(name, platform="linux/arm64")` selects a different platform from an index.
- ktest-api reads the layers from the top layer down. It stops at the first layer that has the file.
- It obeys whiteouts, and it follows links in the image.
- ktest-api checks the sha256 digest of each manifest and layer that it reads.
- Not supported: credentials (private images), zstd layers, and plain HTTP (except for localhost).

`python demos/image_file.py` gets the Flannel CNI plugin, runs it and shows its version.

## Files from Debian packages

`ktest_api.deb` gets files from a .deb package.

- It does not need apt, dpkg or a platform.
- It needs only Python, httpx and python-debian.

```python
from ktest_api.deb import Package, Repository

repo = Repository("https://pkgs.k8s.io/core:/stable:/v1.31/deb/")        # flat, as "deb URL /"
repo = Repository("https://deb.debian.org/debian/", "trixie", "main")    # with a suite and a component
repo.versions("kubernetes-cni")       # ["1.5.1-1.1", "1.5.0-2.1"]: the newest first
pkg = repo.package("kubernetes-cni", version="1.5.1-1.1", arch="amd64")  # None if it is not there
pkg = Package("./kubernetes-cni_1.5.1-1.1_amd64.deb")   # or a file, or a URL

pkg.control.get("Version")            # the fields of the control file
pkg.files()                           # the paths of the files
pkg.file("/opt/cni/bin/portmap")      # the bytes, or None if the package does not have the file
pkg.extract("/opt/cni/bin/portmap", "./portmap")   # writes the file with its mode
```

How ktest-api finds the index:

- It reads the Release file of the repository: `InRelease`, else `Release`.
- A flat repository has its Release file and its index at the URL.
- A repository with a suite has its Release file in `dists/<suite>/`.
- It selects the first form of the Packages index that the Release file lists, in this order:
  `Packages.xz`, `Packages.gz`, `Packages`.
- It checks the sha256 of the index against the Release file.
- It checks the sha256 of the package against the index.
- Without a version, `package()` selects the newest version in the order of dpkg.

The errors:

- No Release file, or no index for the component and the architecture: `NotFound`.
- A Release file without a SHA256 list: `DebError`.
- A wrong sha256, or 404 for an index that the Release file lists: `DebError`.
- A refusal of the server (for example 403): `DebError` with `.code`.

Not supported:

- the GPG signature of the repository;
- credentials;
- zstd packages on Python older than 3.14. Ubuntu 21.10 and later compresses its own packages with
  zstd. pkgs.k8s.io and Debian use xz.

`kubernetes-cni` 1.2 and later has no flannel plugin.
Get the flannel plugin from its image (`ktest_api.registry`).

`python demos/deb_file.py` gets the portmap plugin of kubernetes-cni, runs it and shows its
version.
