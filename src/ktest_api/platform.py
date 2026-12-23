"""A platform: the nodes and the cluster of a site, linked, from your own Python program.

    import ktest_api

    with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519", kubeconfig="~/.kube/lab") as p:
        p.node("worker-1").run("uname -r").stdout
        handle = p.k8s.apply({...})         # a Handle with the old state
        handle.undo()                       # only if you want the old state back

For only the cluster, use ktest_api.Kubernetes. For only the hosts, use ktest_api.Nodes.

A platform records nothing and undoes nothing by itself. With share_connections=SharedConnectionConfig(),
close() stops the local SSH master processes. It changes nothing on the site."""

import os
from collections.abc import Sequence
from types import TracebackType

from . import _values
from ._util import abs_path, setting
from .ansible import Ansible
from .errors import InvalidValue, NotFound
from .kubernetes import Kubernetes, Pod
from .limits import Limits
from .net import NetNS
from .node import Node, Nodes, SharedConnectionConfig
from .wait import Wait


class Platform:
    """A site: the Kubernetes cluster, the nodes of an Ansible inventory, the waits and Ansible. Each part
    stands alone. Platform builds them for the same site, and it has the calls that need two parts:

        with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519", kubeconfig="~/.kube/lab") as lab:
            lab.node("worker-1").run("uname -r")
            lab.k8s.cordon("worker-1")
            pod = lab.k8s.pods("kube-system")[0]
            lab.pod_netns(pod).interfaces()

    It is Kubernetes(kubeconfig, context=context, limits=limits), Nodes(inventory, ...,
    k8s_nodes=k8s.nodes(), limits=limits), Wait(k8s) and Ansible(inventory, limits=limits). See Nodes and Kubernetes for
    the keywords.
    A program can open one Platform for each site.

    limits (ktest_api.Limits) go to the Kubernetes client, to the nodes and to Ansible. A refused call raises
    Refused and does not send the refused request. On a node, only max_seconds applies to node.run().
    read_only refuses Ansible.play(). With Limits.kinds, the kinds must include Node: the Platform lists
    the nodes at its start. The node list is complete: Limits has no size cap.

    The inventory, the SSH key and the kubeconfig come from the keywords, else from $KTEST_INVENTORY,
    $KTEST_SSH_KEY and $KTEST_KUBECONFIG. The constructors read no other environment variable.

    __init__ lists the exceptions of the constructor."""

    def __init__(
        self,
        *,
        inventory: str | None = None,
        ssh_key: str | None = None,
        user: str | None = None,
        ssh_options: Sequence[str] = (),
        kubeconfig: str | None = None,
        context: str | None = None,
        project_dir: str | None = None,
        share_connections: SharedConnectionConfig | None = None,
        limits: Limits | None = None,
    ) -> None:
        """Build the parts for the site. It reads the kubeconfig, lists the nodes of the API, and runs
        ansible-inventory. It changes nothing on the site.

        Raises:
            InvalidValue: no inventory or no kubeconfig: the keyword is None and its environment variable
                (KTEST_INVENTORY, KTEST_KUBECONFIG) is not set.
            NotFound: the kubeconfig or the inventory does not exist.
            KubeError: the kubeconfig is not valid, or the API refuses the node list (a StatusError).
            JSONError: the answer of the API or the output of ansible-inventory has a wrong form.
            AnsibleError: ansible-inventory is not found or cannot read the inventory.
            Refused: Limits.kinds does not have the kind Node.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds), or ansible-inventory
                does not end in 300 s.
            TypeError: share_connections is not a SharedConnectionConfig or None.
            Error: share_connections cannot make its local directory, or the system has no /proc."""
        _values.optional_text(inventory, "inventory")
        _values.optional_text(ssh_key, "ssh_key")
        _values.optional_text(user, "user")
        opts = _values.texts(ssh_options, "ssh_options")
        _values.optional_filter(project_dir, "project_dir")
        if share_connections is not None and not isinstance(share_connections, SharedConnectionConfig):
            raise TypeError(
                f"share_connections must be a SharedConnectionConfig or None, not {type(share_connections).__name__}"
            )
        if limits is not None:
            _values.instance(limits, Limits, "limits")
        given = setting(inventory, "KTEST_INVENTORY")
        if given is None:
            raise InvalidValue("no inventory: pass inventory= or set KTEST_INVENTORY")
        _values.plain_text(given, "inventory")
        if not os.path.exists(abs_path(given)):
            raise NotFound(f"no inventory at {given}")
        self.k8s = Kubernetes(kubeconfig, context=context, limits=limits)
        self.nodes = Nodes(
            given,
            ssh_key=ssh_key,
            user=user,
            ssh_options=opts,
            project_dir=project_dir,
            k8s_nodes=self.k8s.nodes(),
            share_connections=share_connections,
            limits=limits,
        )
        self.wait = Wait(self.k8s)
        self.ansible = Ansible(given, project_dir=project_dir, limits=limits)

    def node(self, name: str) -> Node | None:
        """The node by its Kubernetes name, its inventory name or its address. It sends nothing.

        Returns:
            The Node, or None if no node has the name or the address.

        Raises:
            TypeError: the name is not a str."""
        return self.nodes.get(name)

    def pod_netns(self, pod: Pod) -> NetNS:
        """The network namespace of a pod, on its node. Its commands enter it with nsenter, under sudo. It
        makes an object for a pod that must be on a node: thus it raises NotFound, as an action does.

        Returns:
            The NetNS of the pod.

        Raises:
            NotFound: the pod is not on a node yet, or its node is not in the inventory.
            TypeError: the pod is not a Pod."""
        _values.instance(pod, Pod, "pod")
        if not pod.node:
            raise NotFound(f"pod {pod.label} is not scheduled on a node")
        node = self.nodes.get(pod.node)
        if node is None:
            raise NotFound(f"pod {pod.label}: its node {pod.node} is not in the inventory")
        return NetNS(node, pod)

    def close(self) -> None:
        """Stop the local SSH master processes of share_connections. It changes nothing on the site.

        Raises:
            Nothing."""
        self.nodes.close()

    def __enter__(self) -> "Platform":
        """Returns the platform itself, for `with`. Raises nothing."""
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        """Call close(). The exception of the `with` block, if there is one, continues. Raises nothing."""
        self.close()
