import copy
import json
import unittest
from pathlib import Path

from scripts import hm_core

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def cluster(name):
    return json.loads((FIXTURES / ("cluster-%s.json" % name)).read_text(encoding="utf-8"))


def pod(document, nf):
    return next(item for item in document["pods"]["items"] if item["metadata"]["labels"].get("nf") == nf)


def discover(document):
    return hm_core.find_core(document["pods"], document["services"], document["nads"])


class FindCoreTests(unittest.TestCase):
    def test_the_core_of_vim_1_is_read_from_the_pod_annotations(self):
        document = cluster("cp")
        core = discover(document)
        self.assertEqual(core["namespace"], pod(document, "amf")["metadata"]["namespace"])
        self.assertEqual(core["amf"], {"pod": pod(document, "amf")["metadata"]["name"], "n2": "10.100.50.249",
                                       "n2_cidr": "10.100.50.249/29", "n2_gateway": "10.100.50.254"})
        self.assertEqual(core["upf"], {"pod": pod(document, "upf")["metadata"]["name"], "n3": "10.100.50.233",
                                       "n3_cidr": "10.100.50.233/29", "n3_gateway": "10.100.50.238", "n6": "10.7.230.212"})
        self.assertEqual(core["dbpython"], {"pod": pod(document, "dbpython")["metadata"]["name"]})
        self.assertEqual(core["smf"], {"pod": pod(document, "smf")["metadata"]["name"]})
        self.assertEqual(core["webui"], {"service": "webui-service", "port": 5000})
        self.assertEqual(core["master"], "ens3")

    def test_the_core_of_vim_2_has_its_own_address_plan(self):
        core = discover(cluster("ho"))
        self.assertEqual((core["amf"]["n2"], core["upf"]["n3"], core["upf"]["n6"]), ("10.100.51.249", "10.100.51.233", "10.7.230.220"))

    def test_a_cluster_without_a_ready_amf_has_no_core(self):
        document = cluster("cp")
        pod(document, "amf")["status"]["containerStatuses"][0]["ready"] = False
        with self.assertRaisesRegex(hm_core.CoreError, "one ready AMF, found 0"):
            discover(document)

    def test_two_ready_amfs_are_ambiguous(self):
        document = cluster("cp")
        twin = copy.deepcopy(pod(document, "amf"))
        twin["metadata"]["name"] += "-twin"
        document["pods"]["items"].append(twin)
        with self.assertRaisesRegex(hm_core.CoreError, "one ready AMF, found 2"):
            discover(document)

    def test_an_address_the_cni_did_not_assign_is_refused(self):
        document = cluster("cp")
        upf = pod(document, "upf")
        status = json.loads(upf["metadata"]["annotations"]["k8s.v1.cni.cncf.io/network-status"])
        for entry in status:
            if entry.get("interface") == "n6":
                entry["ips"] = ["10.7.230.99"]
        upf["metadata"]["annotations"]["k8s.v1.cni.cncf.io/network-status"] = json.dumps(status)
        with self.assertRaisesRegex(hm_core.CoreError, "n6"):
            discover(document)

    def test_a_core_without_the_webui_service_cannot_take_subscribers(self):
        document = cluster("cp")
        document["services"]["items"] = [item for item in document["services"]["items"] if item["metadata"]["name"] != "webui-service"]
        with self.assertRaisesRegex(hm_core.CoreError, "WebUI"):
            discover(document)


class AddressPlanTests(unittest.TestCase):
    def test_used_addresses_are_every_address_the_cni_assigned(self):
        used = hm_core.used_addresses(cluster("cp")["pods"])
        self.assertTrue({"10.100.50.249", "10.100.50.233", "10.100.50.241", "10.100.50.244", "10.7.230.212"} <= used)

    def test_the_gnb_takes_the_chart_addresses_next_to_the_amf_and_the_upf(self):
        for name, prefix in (("cp", "10.100.50."), ("ho", "10.100.51.")):
            document = cluster(name)
            plan = hm_core.plan_gnb(discover(document), hm_core.used_addresses(document["pods"]))
            self.assertEqual(plan, {"n2": prefix + "250/29", "n3": prefix + "236/29"}, name)

    def test_a_used_address_is_skipped(self):
        document = cluster("cp")
        used = hm_core.used_addresses(document["pods"]) | {"10.100.50.250", "10.100.50.236"}
        self.assertEqual(hm_core.plan_gnb(discover(document), used), {"n2": "10.100.50.251/29", "n3": "10.100.50.237/29"})

    def test_a_full_subnet_is_an_error_and_the_gateway_is_never_taken(self):
        document = cluster("cp")
        used = hm_core.used_addresses(document["pods"]) | {"10.100.50.%d" % host for host in range(250, 254)}
        with self.assertRaisesRegex(hm_core.CoreError, "N2"):
            hm_core.plan_gnb(discover(document), used)


class NeighbourTests(unittest.TestCase):
    def test_an_address_with_a_fresh_link_layer_answer_or_a_ping_reply_is_in_use(self):
        """The probe flushes the entry first, so only an answer to this probe counts: an entry left by an earlier
        run (STALE, then DELAY or PROBE while the kernel checks it) does not."""
        for text, expected in (("10.7.230.214 dev ens3 lladdr 52:54:00:aa:bb:cc REACHABLE\n", True),
                               ("10.7.230.214 dev ens3 lladdr 52:54:00:aa:bb:cc PERMANENT\n", True),
                               ("ping answered\n10.7.230.214 dev ens3 lladdr 52:54:00:aa:bb:cc DELAY\n", True),
                               ("10.7.230.214 dev ens3 lladdr 52:54:00:aa:bb:cc STALE\n", False),
                               ("10.7.230.214 dev ens3 lladdr 52:54:00:aa:bb:cc DELAY\n", False),
                               ("10.7.230.214 dev ens3 lladdr 52:54:00:aa:bb:cc PROBE\n", False),
                               ("10.7.230.214 dev ens3 FAILED\n", False),
                               ("10.7.230.214 dev ens3 INCOMPLETE\n", False),
                               ("", False)):
            with self.subTest(text=text):
                self.assertEqual(hm_core.neighbor_in_use(text), expected)


if __name__ == "__main__":
    unittest.main()
