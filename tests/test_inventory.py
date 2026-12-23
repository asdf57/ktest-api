import os
import pathlib
import tempfile
import unittest
from unittest import mock

from ktest_api._inventory import Discovered, NodeSpec, inventory_nodes, list_inventory, node, ssh_options
from ktest_api._kube import Client
from ktest_api.ansible import parse_group_vars, parse_inventory
from ktest_api.errors import KubeError


class KubeconfigTest(unittest.TestCase):
    def test_a_context_replaces_the_current_context(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "kubeconfig")
            pathlib.Path(path).write_text(
                "current-context: admin\n"
                "contexts: [{name: admin, context: {cluster: a, user: u}},"
                " {name: other, context: {cluster: b, user: u}}]\n"
                "clusters: [{name: a, cluster: {server: https://a:6443}},"
                " {name: b, cluster: {server: https://b:6443}}]\n"
                "users: [{name: u, user: {token: t}}]\n",
                encoding="utf-8",
            )
            self.assertEqual(Client(path).host, "https://a:6443")
            self.assertEqual(Client(path, "other").host, "https://b:6443")
            with self.assertRaisesRegex(KubeError, "kubeconfig .*missing"):
                Client(path, "missing")

    def test_a_missing_file(self) -> None:
        with self.assertRaisesRegex(KubeError, "kubeconfig /nonexistent"):
            Client("/nonexistent")


class NodeTest(unittest.TestCase):
    def test_a_host_not_in_the_cluster_keeps_its_inventory_name(self) -> None:
        n = node(NodeSpec("w1", "10.0.0.1", user="root", port=2222), "", [Discovered("other", "10.0.0.9")])
        self.assertEqual((n.name, n.address, n.user, n.port, n.in_cluster), ("w1", "10.0.0.1", "root", 2222, False))

    def test_without_a_cluster_the_names_come_from_the_inventory(self) -> None:
        n = node(NodeSpec("w1", "10.0.0.1"), "", None)
        self.assertEqual((n.name, n.in_cluster), ("w1", False))

    def test_a_host_by_ip_address_gets_the_kubernetes_name(self) -> None:
        n = node(NodeSpec("10.1.1.123", "10.1.1.123"), "", [Discovered("patcpp103-i01", "10.1.1.123")])
        self.assertEqual(
            (n.name, n.address, n.inventory_name, n.in_cluster), ("patcpp103-i01", "10.1.1.123", "10.1.1.123", True)
        )

    def test_a_host_by_ip_address_matches_any_node_address(self) -> None:
        # No ansible_host, and the IP address is the ExternalIP, not the InternalIP. SSH goes to the host
        # name, as in Ansible.
        n = node(NodeSpec("10.1.2.3"), "", [Discovered("pat-i01", "192.168.0.5", ["192.168.0.5", "10.1.2.3"])])
        self.assertEqual((n.name, n.address, n.inventory_name), ("pat-i01", "10.1.2.3", "10.1.2.3"))

    def test_the_user_replaces_ansible_user(self) -> None:
        self.assertEqual(node(NodeSpec("w1", user="root"), "admin", None).user, "admin")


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
        self.assertEqual(inv["cp1"].groups, ["cp", "k8s"])
        self.assertEqual(inv["w1"].groups, ["k8s", "workers"])
        self.assertEqual(inv["cp1"].hostvars["api_port"], 6443)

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

    def test_a_null_group_has_no_vars(self) -> None:
        self.assertEqual(parse_group_vars({"empty": None, "g": {"vars": {"a": 1}}}), {"empty": {}, "g": {"a": 1}})

    def test_list_inventory_works_when_home_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d) / "ro-home"
            home.mkdir(mode=0o555)
            inv = pathlib.Path(d) / "hosts.yaml"
            inv.write_text("all:\n  hosts:\n    w1:\n      ansible_host: 10.0.0.11\n")
            env = {k: v for k, v in os.environ.items() if k != "ANSIBLE_LOCAL_TEMP"}
            env["HOME"] = str(home)
            try:
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assertEqual([n.name for n in inventory_nodes(str(inv), "")], ["w1"])
            finally:
                home.chmod(0o755)


if __name__ == "__main__":
    unittest.main()
