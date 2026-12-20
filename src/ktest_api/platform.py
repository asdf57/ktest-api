"""A platform: the nodes and the cluster of a site, linked, from your own Python program.

    import ktest_api

    with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as p:
        p.node("worker-1").run("uname -r").stdout
        pod = p.k8s.apply({...})            # a Handle with the old state
        pod.undo()                          # only if you want the old state back

For only the cluster, use ktest_api.Kubernetes. For only the hosts, use ktest_api.Nodes.

A platform records nothing and undoes nothing by itself. With share_connections=True, close() stops
the local SSH master processes. It changes nothing on the site."""

from collections.abc import Sequence
from types import TracebackType

from .ansible import Ansible
from .kubernetes import Kubernetes
from .node import Node, Nodes
from .wait import Wait


class Platform:
    """The nodes of an Ansible inventory and the Kubernetes cluster that they are in, linked:

        with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as lab:
            lab.node("worker-1").run("uname -r")
            lab.node("worker-1").cordon()
            lab.k8s.pods("kube-system")

    It is Kubernetes(kubeconfig, context=context) and Nodes(inventory, ..., kubernetes=k8s), with
    wait (Wait) and ansible (Ansible) for the same cluster and inventory. See Nodes and Kubernetes for
    the keywords. A program can open one Platform for each site.

    Raises Error if the kubeconfig or the inventory is missing or not valid, or if the cluster does
    not answer."""

    def __init__(
        self,
        *,
        inventory: str,
        ssh_key: str | None = None,
        user: str | None = None,
        ssh_options: Sequence[str] = (),
        kubeconfig: str | None = None,
        context: str | None = None,
        project_dir: str | None = None,
        share_connections: bool = False,
    ) -> None:
        self.k8s = Kubernetes(kubeconfig, context=context)
        self.nodes = Nodes(
            inventory,
            ssh_key=ssh_key,
            user=user,
            ssh_options=ssh_options,
            project_dir=project_dir,
            kubernetes=self.k8s,
            share_connections=share_connections,
        )
        self.wait = Wait(self.k8s)
        self.ansible = Ansible(inventory, project_dir=project_dir)

    def node(self, name: str) -> Node:
        """The node by its Kubernetes name, its inventory name or its address.

        Returns:
            The Node.

        Raises:
            KeyError: no node has the name or the address."""
        return self.nodes.get(name)

    def close(self) -> None:
        """Stop the local SSH master processes of share_connections. It changes nothing on the site.

        Raises:
            Nothing."""
        self.nodes.close()

    def __enter__(self) -> "Platform":
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        self.close()
