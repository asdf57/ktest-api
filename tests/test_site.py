import os
import pathlib
import tempfile
import unittest
from typing import override

import yaml

from ktest_api.engine.ansible import parse_group_vars, parse_inventory
from ktest_api.engine.kube import KubeError, _load_kubeconfig
from ktest_api.engine.site import (
    Discovered,
    Site,
    SiteError,
    dump,
    inventory_nodes,
    list_inventory,
    parse,
    resolve,
    ssh_options,
)


class SiteFileTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        os.environ.pop("KUBECONFIG", None)

    def load(self, text: str) -> Site:
        """The site of a YAML mapping, as if it came from a file in self.dir."""
        return parse(yaml.safe_load(text), os.path.join(self.dir, "site.yaml"))

    def test_defaults_and_paths_relative_to_the_site_file(self) -> None:
        s = self.load(("kubeconfig: kube.yaml\nssh: {identity: ~/.ssh/id_ed25519}\n"))
        self.assertEqual(s.kubeconfig, os.path.join(self.dir, "kube.yaml"))
        self.assertFalse(s.ssh.identity.startswith("~"))
        self.assertFalse(s.ssh.strict_host_keys)

    def test_a_context_replaces_the_current_context(self) -> None:
        path = os.path.join(self.dir, "kubeconfig")
        pathlib.Path(path).write_text(
            "current-context: admin\n"
            "contexts: [{name: admin, context: {cluster: c, user: admin}},"
            " {name: readonly, context: {cluster: c, user: ro}}]\n"
            "clusters: [{name: c, cluster: {server: https://c:6443}}]\n"
            "users: [{name: admin, user: {token: a}}, {name: ro, user: {token: r}}]\n",
            encoding="utf-8",
        )
        self.assertEqual(_load_kubeconfig(path).token, "a")
        self.assertEqual(_load_kubeconfig(path, "readonly").token, "r")
        with self.assertRaisesRegex(KubeError, 'no context "other"'):
            _load_kubeconfig(path, "other")

    def test_a_mapping_without_a_file_is_relative_to_the_current_directory(self) -> None:
        s = parse({"kubeconfig": "k"})
        self.assertEqual((s.kubeconfig, s.path), (os.path.join(os.getcwd(), "k"), ""))

    def test_dump_gives_the_same_site(self) -> None:
        s = self.load(("kubeconfig: k\nssh: {user: u, identity: id}\nnodes: [{name: a, address: 1.2.3.4}]\n"))
        again = parse(dump(s))
        again.path = s.path
        self.assertEqual(again, s)

    def test_mistakes_are_rejected(self) -> None:
        for text, message in (
            ("ssh: {user: x}\n", "kubeconfig is required"),
            ("kubeconfig: k\nbogus: 1\n", "bogus"),
            ("kubeconfig: k\nssh: {strict_host_keys: maybe}\n", "true or false"),
            ("kubeconfig: k\nnodes: [{name: a, address: x}, {name: a}]\n", "listed twice"),
            ("kubeconfig: k\nssh: {become: doas}\n", "become"),
            ("kubeconfig: k\nguards: {max_disrupted: 2}\n", "guards"),
            ("kubeconfig: k\nreboot: ./x.sh\n", "reboot"),
        ):
            with self.subTest(text), self.assertRaisesRegex(SiteError, message):
                self.load((text))


class ResolveTest(unittest.TestCase):
    def load(self, text: str) -> Site:
        return parse(yaml.safe_load(text))

    def test_discovered_nodes_with_site_overrides(self) -> None:
        s = self.load(
            "kubeconfig: k\nssh: {user: keiichi}\nnodes:\n"
            "  - {name: zima, address: 10.0.0.9, user: root}\n  - {name: outside, address: 10.0.0.50}\n"
        )
        nodes, warnings = resolve(s, [Discovered("beelink", "10.0.0.8"), Discovered("zima", "10.0.0.99")])
        by_name = {n.name: n for n in nodes}
        self.assertEqual((by_name["beelink"].address, by_name["beelink"].user), ("10.0.0.8", "keiichi"))
        self.assertEqual((by_name["zima"].address, by_name["zima"].user), ("10.0.0.9", "root"))
        self.assertFalse(by_name["outside"].in_cluster)
        self.assertEqual(len(warnings), 1)

    def test_without_discovery_only_the_listed_nodes(self) -> None:
        s = self.load("kubeconfig: k\ndiscover: false\nnodes: [{name: a, address: 1.2.3.4}]\n")
        nodes, _ = resolve(s, [Discovered("a", "9.9.9.9"), Discovered("b", "9.9.9.8")])
        self.assertEqual([(n.name, n.address, n.in_cluster) for n in nodes], [("a", "1.2.3.4", True)])

    def test_an_entry_by_ip_address_gets_the_kubernetes_name(self) -> None:
        # The inventory lists the node by its IP address. The Kubernetes name comes from the API.
        for discover in ("true", "false"):
            s = self.load(f"kubeconfig: k\ndiscover: {discover}\nnodes: [{{name: 10.1.1.123, address: 10.1.1.123}}]\n")
            nodes, warnings = resolve(s, [Discovered("patcpp103-i01", "10.1.1.123")])
            self.assertEqual(
                [(n.name, n.address, n.inventory_name, n.in_cluster) for n in nodes],
                [("patcpp103-i01", "10.1.1.123", "10.1.1.123", True)],
                discover,
            )
            self.assertEqual(warnings, [])

    def test_an_entry_by_ip_address_with_no_address_matches_any_node_address(self) -> None:
        # No ansible_host, and the IP address is the ExternalIP, not the first InternalIP.
        s = self.load("kubeconfig: k\nnodes: [{name: 10.1.2.3}]\n")
        nodes, _ = resolve(s, [Discovered("pat-i01", "192.168.0.5", ["192.168.0.5", "10.1.2.3", "pat-i01"])])
        self.assertEqual(
            [(n.name, n.address, n.inventory_name) for n in nodes], [("pat-i01", "192.168.0.5", "10.1.2.3")]
        )

    def test_an_entry_with_no_address_uses_its_name_as_the_address(self) -> None:
        # As in Ansible: with no ansible_host, SSH connects to the host name.
        s = self.load("kubeconfig: k\ndiscover: false\nnodes: [{name: 10.1.2.3}]\n")
        nodes, _ = resolve(s, [])
        self.assertEqual([(n.name, n.address) for n in nodes], [("10.1.2.3", "10.1.2.3")])

    def test_a_discovered_node_without_an_address_is_an_error(self) -> None:
        s = self.load("kubeconfig: k\n")
        with self.assertRaisesRegex(SiteError, "ghost has no address"):
            resolve(s, [Discovered("ghost")])


class AnsibleTest(unittest.TestCase):
    def test_ini_and_yaml_inventories_give_the_same_nodes(self) -> None:
        ini = (
            "[workers]\nw1 ansible_host=10.0.0.11 ansible_port=2222 ansible_user=root\nw2 ansible_host=10.0.0.12\n"
            "[control]\ncp1 ansible_host=10.0.0.10\n"
        )
        yml = (
            "all:\n  children:\n    workers:\n      hosts:\n"
            "        w1: {ansible_host: 10.0.0.11, ansible_port: 2222, ansible_user: root}\n"
            "        w2: {ansible_host: 10.0.0.12}\n"
            "    control:\n      hosts:\n        cp1: {ansible_host: 10.0.0.10}\n"
        )
        with tempfile.TemporaryDirectory() as d:
            found = []
            for name, text in (("hosts.ini", ini), ("hosts.yaml", yml)):
                path = os.path.join(d, name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                found.append([(n.name, n.address, n.port, n.user) for n in inventory_nodes(path, "workers")])
        self.assertEqual(found[0], [("w1", "10.0.0.11", 2222, "root"), ("w2", "10.0.0.12", 0, "")])
        self.assertEqual(found[0], found[1])

    def test_a_host_with_a_local_connection_is_not_a_node(self) -> None:
        yml = "all:\n  hosts:\n    localhost: {ansible_connection: local}\n    w1: {ansible_host: 10.0.0.11}\n"
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "hosts.yaml")
            with open(path, "w", encoding="utf-8") as f:
                f.write(yml)
            self.assertEqual([n.name for n in inventory_nodes(path, "")], ["w1"])

    def test_ssh_options_from_ansible_args(self) -> None:
        self.assertEqual(
            ssh_options('-o HostKeyAlias=server-1 -oUser=x -C -o "ProxyCommand=none"'),
            ["HostKeyAlias=server-1", "User=x", "ProxyCommand=none"],
        )

    def test_inventory_groups_and_hostvars(self) -> None:
        listing = {
            "_meta": {"hostvars": {"cp1": {"api_port": 6443, "site_name": "lab"}, "w1": {"site_name": "lab"}}},
            "all": {"children": ["k8s", "ungrouped"]},
            "k8s": {"children": ["cp", "workers"]},
            "cp": {"hosts": ["cp1"]},
            "workers": {"hosts": ["w1"]},
        }
        inv = parse_inventory(listing)
        self.assertEqual(inv["hosts"]["cp1"]["groups"], ["cp", "k8s"])
        self.assertEqual(inv["hosts"]["w1"]["groups"], ["k8s", "workers"])
        self.assertEqual(inv["hosts"]["cp1"]["hostvars"]["api_port"], 6443)

    def test_group_vars_from_ansible_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / "group_vars").mkdir()
            (root / "host_vars").mkdir()
            (root / "hosts.yaml").write_text("all:\n  children:\n    workers:\n      hosts:\n        w1:\n")
            (root / "group_vars" / "all.yml").write_text("site_wide: true\n")
            (root / "group_vars" / "workers.yml").write_text("port: 8080\ntpl: '{{ port }}-x'\n")
            (root / "host_vars" / "w1.yml").write_text("port: 9090\n")
            got = parse_group_vars(list_inventory(str(root / "hosts.yaml"), export=True))
        self.assertEqual(got["workers"], {"port": 8080, "tpl": "{{ port }}-x"})  # not merged, not rendered
        self.assertEqual(got["all"], {"site_wide": True})


if __name__ == "__main__":
    unittest.main()
