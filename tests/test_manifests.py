import json
import re
import unittest
from pathlib import Path

from scripts import hm_core, hm_manifests
from tests.test_core import cluster, discover

ROOT = Path(__file__).resolve().parents[1]
KEY = "a" * 32
OPC = "b" * 32
IMSI = "imsi-208930000000101"


def vim_1():
    document = cluster("cp")
    core = discover(document)
    return core, hm_core.plan_gnb(core, hm_core.used_addresses(document["pods"]))


def by_kind(objects, kind, name=None):
    found = [item for item in objects if item["kind"] == kind and (name is None or item["metadata"]["name"] == name)]
    assert len(found) == 1, "expected one %s %s, found %d" % (kind, name, len(found))
    return found[0]


def pod_spec(deployment):
    return deployment["spec"]["template"]["spec"]


def networks(deployment):
    return json.loads(deployment["spec"]["template"]["metadata"]["annotations"]["k8s.v1.cni.cncf.io/networks"])


def all_objects():
    core, plan = vim_1()
    scripts = hm_manifests.load_scripts()
    ue = {"imsi": IMSI, "key": KEY, "opc": OPC, "gnb": "10.152.183.7", "collector": "http://10.7.230.214:8080",
          "interval_ms": 500, "scripts": scripts}
    return ([hm_manifests.namespace_object()]
            + hm_manifests.collector_objects("10.7.230.214/24", core["master"], "print('collector')\n")
            + hm_manifests.gnb_objects(core, plan, 16)
            + hm_manifests.ue_objects("cp", ue))


class ImageTests(unittest.TestCase):
    def test_every_container_runs_an_image_pinned_by_digest(self):
        for image in hm_manifests.IMAGES.values():
            self.assertRegex(image, r"^docker\.io/[a-z0-9-]+/[a-z0-9_-]+@sha256:[0-9a-f]{64}$")
        for item in all_objects():
            if item["kind"] == "Deployment":
                spec = pod_spec(item)
                for container in spec.get("initContainers", []) + spec["containers"]:
                    self.assertIn(container["image"], hm_manifests.IMAGES.values(), container["name"])


class PlacementTests(unittest.TestCase):
    def test_every_object_lives_in_the_monitor_namespace_and_carries_its_label(self):
        for item in all_objects():
            with self.subTest(kind=item["kind"], name=item["metadata"]["name"]):
                self.assertEqual(item["metadata"]["labels"]["app.kubernetes.io/part-of"], "handover-monitor")
                if item["kind"] != "Namespace":
                    self.assertEqual(item["metadata"]["namespace"], hm_manifests.NAMESPACE)

    def test_a_deployment_never_runs_two_pods_with_one_static_address(self):
        for item in all_objects():
            if item["kind"] == "Deployment":
                self.assertEqual((item["spec"]["replicas"], item["spec"]["strategy"]["type"]), (1, "Recreate"), item["metadata"]["name"])

    def test_the_document_is_a_kubernetes_list(self):
        objects = all_objects()
        document = json.loads(hm_manifests.document(objects))
        self.assertEqual((document["apiVersion"], document["kind"], document["items"]), ("v1", "List", objects))


class GnbTests(unittest.TestCase):
    def setUp(self):
        self.core, self.plan = vim_1()
        self.objects = hm_manifests.gnb_objects(self.core, self.plan, 16)
        self.deployment = by_kind(self.objects, "Deployment", "hm-gnb")

    def test_the_gnb_sits_on_the_n2_and_n3_subnets_of_its_core(self):
        for name in ("hm-n2", "hm-n3"):
            config = json.loads(by_kind(self.objects, "NetworkAttachmentDefinition", name)["spec"]["config"])
            plugin = config["plugins"][0]
            self.assertEqual((plugin["type"], plugin["mode"], plugin["master"]), ("ipvlan", "l2", "ens3"))
            self.assertEqual(plugin["ipam"], {"type": "static"}, "no routes: the default route stays on the pod network")
        self.assertEqual(networks(self.deployment), [{"name": "hm-n2", "interface": "n2", "ips": ["10.100.50.250/29"]},
                                                     {"name": "hm-n3", "interface": "n3", "ips": ["10.100.50.236/29"]}])

    def test_the_gnb_configuration_points_at_the_amf_with_its_own_addresses(self):
        config = json.loads(by_kind(self.objects, "ConfigMap", "hm-gnb")["data"]["gnb.yaml"])
        self.assertEqual((config["ngapIp"], config["gtpIp"], config["linkIp"]), ("10.100.50.250", "10.100.50.236", "0.0.0.0"))
        self.assertEqual(config["amfConfigs"], [{"address": "10.100.50.249", "port": 38412}])
        self.assertEqual((config["mcc"], config["mnc"], config["tac"], config["nci"], config["idLength"]), ("208", "93", 1, 16, 32))
        self.assertIn({"sst": 1, "sd": 0x010203}, config["slices"])

    def test_the_ue_reaches_the_gnb_through_a_udp_service(self):
        service = by_kind(self.objects, "Service", "hm-gnb")
        self.assertEqual(service["spec"]["ports"], [{"name": "rls", "port": 4997, "targetPort": 4997, "protocol": "UDP"}])
        self.assertEqual(service["spec"]["selector"], self.deployment["spec"]["selector"]["matchLabels"])
        container = pod_spec(self.deployment)["containers"][0]
        self.assertEqual(container["command"], ["/ueransim/nr-gnb", "-c", "/hm/config/gnb.yaml"])
        self.assertIn("NET_ADMIN", container["securityContext"]["capabilities"]["add"])


class UeTests(unittest.TestCase):
    def setUp(self):
        self.objects = [item for item in all_objects() if item["metadata"]["name"].startswith("hm-ue")]
        self.deployment = by_kind(self.objects, "Deployment", "hm-ue")

    def test_the_keys_live_only_in_the_secret(self):
        secret = by_kind(self.objects, "Secret", "hm-ue")
        config = json.loads(secret["stringData"]["ue.yaml"])
        self.assertEqual((config["supi"], config["key"], config["op"], config["opType"]), (IMSI, KEY, OPC, "OPC"))
        for item in self.objects:
            if item is not secret:
                text = json.dumps(item)
                self.assertFalse(KEY in text or OPC in text, item["metadata"]["name"])

    def test_the_ue_searches_its_gnb_and_asks_for_one_ipv4_session_on_the_internet_dnn(self):
        config = json.loads(by_kind(self.objects, "Secret", "hm-ue")["stringData"]["ue.yaml"])
        self.assertEqual(config["gnbSearchList"], ["10.152.183.7"])
        self.assertEqual(config["sessions"], [{"type": "IPv4", "apn": "internet", "slice": {"sst": 1, "sd": 0x010203}}])
        self.assertEqual((config["mcc"], config["mnc"]), ("208", "93"))

    def test_the_agent_runs_as_the_container_and_knows_where_to_report(self):
        container = pod_spec(self.deployment)["containers"][0]
        self.assertEqual(container["command"], ["/bin/bash", "/hm/scripts/agent.sh"])
        env = {entry["name"]: entry["value"] for entry in container["env"]}
        self.assertEqual(env, {"IMSI": IMSI, "VIM": "cp", "COLLECTOR_URL": "http://10.7.230.214:8080",
                               "REPORT_INTERVAL_MS": "500", "UE_CONFIG": "/hm/config/ue.yaml"})
        self.assertIn("NET_ADMIN", container["securityContext"]["capabilities"]["add"])
        scripts = by_kind(self.objects, "ConfigMap", "hm-ue-scripts")
        self.assertEqual(sorted(scripts["data"]), ["agent.sh", "start.sh", "stop.sh"])
        for name, text in scripts["data"].items():
            self.assertEqual(text, (ROOT / "ue" / name).read_text(encoding="utf-8"), name)
        volumes = {volume["name"]: volume for volume in pod_spec(self.deployment)["volumes"]}
        self.assertEqual(volumes["scripts"]["configMap"], {"name": "hm-ue-scripts", "defaultMode": 0o755})
        self.assertEqual(volumes["config"]["secret"]["secretName"], "hm-ue")


class CollectorTests(unittest.TestCase):
    def test_the_collector_owns_a_lan_address_and_runs_the_shipped_source(self):
        objects = hm_manifests.collector_objects("10.7.230.214/24", "ens3", "SOURCE")
        deployment = by_kind(objects, "Deployment", "hm-collector")
        self.assertEqual(networks(deployment), [{"name": "hm-lan", "interface": "lan", "ips": ["10.7.230.214/24"]}])
        self.assertEqual(by_kind(objects, "ConfigMap", "hm-collector")["data"], {"collector.py": "SOURCE"})
        container = pod_spec(deployment)["containers"][0]
        self.assertEqual(container["command"], ["python3", "/app/collector.py", "serve", "--port", "8080", "--out", "/data/records.jsonl"])
        # The kubelet probes from the node's own address, which an ipvlan child cannot answer: the reply leaves
        # through the LAN interface. The probe therefore runs inside the pod, on the loopback address.
        probe = container["readinessProbe"]
        self.assertNotIn("httpGet", probe)
        self.assertNotIn("tcpSocket", probe)
        self.assertEqual(probe["exec"]["command"][:2], ["python3", "-c"])
        self.assertIn("http://127.0.0.1:8080/healthz", probe["exec"]["command"][2])
        self.assertNotIn("livenessProbe", container)
        volumes = {volume["name"]: volume for volume in pod_spec(deployment)["volumes"]}
        self.assertEqual(volumes["data"], {"name": "data", "emptyDir": {}})

    def test_the_shipped_source_is_the_collector_of_this_repository(self):
        self.assertEqual(hm_manifests.collector_source(), (ROOT / "collector" / "collector.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
