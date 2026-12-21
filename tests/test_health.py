"""k8s.health(): the verbose answers of readyz and livez of Kubernetes 1.23 (the lab) and 1.37 (kind)."""

import unittest
from pathlib import Path

from _fake import SDKTestCase

from ktest_api import Health, HealthCheck

FIXTURES = Path(__file__).parent / "fixtures" / "k8s"

# The answer of readyz when etcd does not answer: the code is 500. The API server withholds the reason.
NOT_READY = "[+]ping ok\n[-]etcd failed: reason withheld\n[+]shutdown ok\nreadyz check failed\n"


def text(name: str) -> str:
    return (FIXTURES / name).read_text()


class HealthTest(unittest.TestCase):
    def test_kubernetes_1_23(self) -> None:
        health = Health.from_raw(True, text("readyz-1.23.txt"), True, text("livez-1.23.txt"))
        self.assertEqual((health.ready, health.live), (True, True))
        self.assertTrue(all(c.ok for c in health.checks))
        self.assertEqual(health.checks[2], HealthCheck("readyz", "etcd", True, ""))
        self.assertEqual(len([c for c in health.checks if c.endpoint == "livez"]), 22)
        self.assertIsNone(health.raw)

    def test_kubernetes_1_37(self) -> None:
        health = Health.from_raw(True, text("readyz-1.37.txt"), True, text("livez-1.37.txt"))
        self.assertIn("etcd-readiness", [c.name for c in health.checks if c.endpoint == "readyz"])

    def test_a_failed_check_is_an_answer(self) -> None:
        health = Health.from_raw(False, NOT_READY, True, "[+]ping ok\nlivez check passed\n")
        self.assertEqual((health.ready, health.live), (False, True))
        self.assertEqual(
            [c for c in health.checks if not c.ok], [HealthCheck("readyz", "etcd", False, "reason withheld")]
        )


class HealthRequestTest(SDKTestCase):
    def test_the_two_fixed_endpoints(self) -> None:
        self.answer("k8s_health", lambda endpoint: (endpoint == "livez", NOT_READY if endpoint == "readyz" else ""))
        health = self.t.k8s.health()
        self.assertEqual((health.ready, health.live), (False, True))
        sent = [c for c in self.calls if c[0] == "k8s_health"]
        self.assertEqual(sent, [("k8s_health", {"endpoint": "readyz"}), ("k8s_health", {"endpoint": "livez"})])


if __name__ == "__main__":
    unittest.main()
