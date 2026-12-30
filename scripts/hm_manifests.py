"""Kubernetes objects of the monitor: the collector, and per VIM one gNB and one UE.

Everything lives in one namespace, so removing it removes the monitor. The gNB and the collector join the lab L2
through ipvlan interfaces on the node's NIC, as the core's own functions do.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMESPACE = "handover-monitor"
PART_OF = "app.kubernetes.io/part-of"
NETWORKS = "k8s.v1.cni.cncf.io/networks"
IMAGES = {
    # UERANSIM v3.2.7 with curl, the image the lab's UERANSIM descriptors use.
    "ueransim": "docker.io/seltonlucas/ueransim@sha256:fe4f819c634eaed6074b58e1a761a4260c1c37cc3480a8c7688413bc23329ff0",
    # python:3.12-slim
    "python": "docker.io/library/python@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b",
}
RLS_PORT = 4997
NGAP_PORT = 38412
COLLECTOR_PORT = 8080
SLICES = [{"sst": 1, "sd": 0x010203}, {"sst": 1, "sd": 0x112233}]
# UERANSIM's sample SUCI profile; protection scheme 0 (null scheme) leaves the SUPI readable and the key unused.
HOME_NETWORK_PUBLIC_KEY = "5a8d38864820197c3394b92613b20b91633cbd897119273bf8e4a6f4eec0a650"


def labels(name=None):
    result = {PART_OF: NAMESPACE}
    if name:
        result["app"] = name
    return result


def metadata(name):
    return {"name": name, "namespace": NAMESPACE, "labels": labels(name)}


def namespace_object():
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE, "labels": labels()}}


def nad(name, master):
    config = {"cniVersion": "0.3.1", "plugins": [{"type": "ipvlan", "capabilities": {"ips": True}, "master": master,
                                                   "mode": "l2", "ipam": {"type": "static"}}]}
    return {"apiVersion": "k8s.cni.cncf.io/v1", "kind": "NetworkAttachmentDefinition", "metadata": metadata(name),
            "spec": {"config": json.dumps(config)}}


def config_map(name, data):
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": metadata(name), "data": data}


def deployment(name, spec, networks=None):
    template = {"metadata": {"labels": labels(name), "annotations": {}}, "spec": dict(spec, terminationGracePeriodSeconds=5)}
    if networks:
        template["metadata"]["annotations"][NETWORKS] = json.dumps(networks)
    # Recreate: a rolling update would start a second pod that claims the same static addresses.
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": metadata(name),
            "spec": {"replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": {"app": name}}, "template": template}}


HEALTH_CHECK = "import urllib.request; urllib.request.urlopen('http://127.0.0.1:%d/healthz', timeout=2)"


def net_admin():
    return {"capabilities": {"add": ["NET_ADMIN"]}}


def document(objects):
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}, sort_keys=True)


def collector_source():
    return (ROOT / "collector" / "collector.py").read_text(encoding="utf-8")


def load_scripts():
    return {path.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / "ue").glob("*.sh"))}


def collector_objects(address, master, source):
    """The collector with its own LAN address: an ipvlan child cannot reach its parent's address, so the UPF of the
    same node could not reach a collector behind the node's own address."""
    container = {"name": "collector", "image": IMAGES["python"],
                 "command": ["python3", "/app/collector.py", "serve", "--port", str(COLLECTOR_PORT), "--out", "/data/records.jsonl"],
                 "ports": [{"name": "http", "containerPort": COLLECTOR_PORT, "protocol": "TCP"}],
                 # Probed inside the pod: the kubelet connects from the node's address, and the reply would leave
                 # through the LAN interface, an ipvlan child that cannot reach its parent's address.
                 "readinessProbe": {"exec": {"command": ["python3", "-c", HEALTH_CHECK % COLLECTOR_PORT]}, "periodSeconds": 2,
                                    "timeoutSeconds": 3},
                 "volumeMounts": [{"name": "app", "mountPath": "/app"}, {"name": "data", "mountPath": "/data"}]}
    spec = {"containers": [container],
            "volumes": [{"name": "app", "configMap": {"name": "hm-collector"}}, {"name": "data", "emptyDir": {}}]}
    return [nad("hm-lan", master), config_map("hm-collector", {"collector.py": source}),
            deployment("hm-collector", spec, [{"name": "hm-lan", "interface": "lan", "ips": [address]}])]


def gnb_config(core, plan, nci, mcc="208", mnc="93", tac=1):
    return {"mcc": mcc, "mnc": mnc, "nci": nci, "idLength": 32, "tac": tac, "linkIp": "0.0.0.0",
            "ngapIp": plan["n2"].split("/")[0], "gtpIp": plan["n3"].split("/")[0],
            "amfConfigs": [{"address": core["amf"]["n2"], "port": NGAP_PORT}], "slices": SLICES, "ignoreStreamIds": True}


def gnb_objects(core, plan, nci):
    """One gNB on the N2 and N3 subnets of this core. JSON is YAML, so the configuration is written as JSON."""
    container = {"name": "gnb", "image": IMAGES["ueransim"], "workingDir": "/ueransim",
                 "command": ["/ueransim/nr-gnb", "-c", "/hm/config/gnb.yaml"], "securityContext": net_admin(),
                 "ports": [{"name": "rls", "containerPort": RLS_PORT, "protocol": "UDP"}],
                 "volumeMounts": [{"name": "config", "mountPath": "/hm/config"}]}
    spec = {"containers": [container], "volumes": [{"name": "config", "configMap": {"name": "hm-gnb"}}]}
    service = {"apiVersion": "v1", "kind": "Service", "metadata": metadata("hm-gnb"),
               "spec": {"type": "ClusterIP", "selector": {"app": "hm-gnb"},
                        "ports": [{"name": "rls", "port": RLS_PORT, "targetPort": RLS_PORT, "protocol": "UDP"}]}}
    networks = [{"name": "hm-n2", "interface": "n2", "ips": [plan["n2"]]}, {"name": "hm-n3", "interface": "n3", "ips": [plan["n3"]]}]
    return [nad("hm-n2", core["master"]), nad("hm-n3", core["master"]),
            config_map("hm-gnb", {"gnb.yaml": json.dumps(gnb_config(core, plan, nci), indent=2)}),
            service, deployment("hm-gnb", spec, networks)]


def ue_config(imsi, key, opc, gnb, mcc="208", mnc="93"):
    return {"supi": imsi, "mcc": mcc, "mnc": mnc, "protectionScheme": 0, "homeNetworkPublicKey": HOME_NETWORK_PUBLIC_KEY,
            "homeNetworkPublicKeyId": 1, "routingIndicator": "0000", "key": key, "op": opc, "opType": "OPC", "amf": "8000",
            "imei": "356938035643803", "imeiSv": "4370816125816151", "gnbSearchList": [gnb],
            "uacAic": {"mps": False, "mcs": False},
            "uacAcc": {"normalClass": 0, "class11": False, "class12": False, "class13": False, "class14": False, "class15": False},
            "sessions": [{"type": "IPv4", "apn": "internet", "slice": SLICES[0]}],
            "configured-nssai": [SLICES[0]], "default-nssai": [{"sst": 1, "sd": 1}],
            "integrity": {"IA1": True, "IA2": True, "IA3": True}, "ciphering": {"EA1": True, "EA2": True, "EA3": True},
            "integrityMaxRate": {"uplink": "full", "downlink": "full"}}


def ue_objects(vim, ue):
    """The UE pod idles under the reporting agent; the pipeline starts and stops nr-ue in it."""
    secret = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "metadata": metadata("hm-ue"),
              "stringData": {"ue.yaml": json.dumps(ue_config(ue["imsi"], ue["key"], ue["opc"], ue["gnb"]), indent=2)}}
    env = [{"name": "IMSI", "value": ue["imsi"]}, {"name": "VIM", "value": vim}, {"name": "COLLECTOR_URL", "value": ue["collector"]},
           {"name": "REPORT_INTERVAL_MS", "value": str(ue["interval_ms"])}, {"name": "UE_CONFIG", "value": "/hm/config/ue.yaml"}]
    container = {"name": "ue", "image": IMAGES["ueransim"], "workingDir": "/ueransim", "command": ["/bin/bash", "/hm/scripts/agent.sh"],
                 "env": env, "securityContext": net_admin(),
                 "volumeMounts": [{"name": "scripts", "mountPath": "/hm/scripts"}, {"name": "config", "mountPath": "/hm/config", "readOnly": True}]}
    spec = {"containers": [container],
            "volumes": [{"name": "scripts", "configMap": {"name": "hm-ue-scripts", "defaultMode": 0o755}},
                        {"name": "config", "secret": {"secretName": "hm-ue", "defaultMode": 0o400}}]}
    return [secret, config_map("hm-ue-scripts", dict(ue["scripts"])), deployment("hm-ue", spec)]
