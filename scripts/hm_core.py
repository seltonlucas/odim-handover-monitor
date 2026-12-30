"""Find the free5GC core of a cluster and plan the addresses of the gNB that serves it.

Everything is read from Kubernetes objects: the Multus annotations of the core's pods carry its address plan, and
the network-status annotation proves the CNI assigned what the pod asked for.
"""
import ipaddress
import json

NETWORKS = "k8s.v1.cni.cncf.io/networks"
STATUS = "k8s.v1.cni.cncf.io/network-status"
WEBUI_PORT = 5000


class CoreError(Exception):
    pass


def name(item):
    return item["metadata"]["name"]


def ready(pod):
    status = pod.get("status", {})
    containers = status.get("containerStatuses") or []
    return status.get("phase") == "Running" and bool(containers) and all(entry.get("ready") for entry in containers)


def annotation_list(pod, key):
    raw = pod["metadata"].get("annotations", {}).get(key)
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []  # the short form "a,b" names networks without addresses
    return value if isinstance(value, list) else []


def interface(pod, label):
    """Address, prefix and gateway of a Multus interface, checked against what the CNI reported."""
    requested = [item for item in annotation_list(pod, NETWORKS) if item.get("interface") == label]
    if len(requested) != 1 or not requested[0].get("ips"):
        raise CoreError("%s: no static address requested for interface %s" % (name(pod), label))
    cidr = str(ipaddress.ip_interface(requested[0]["ips"][0]))
    address = cidr.split("/")[0]
    reported = [item for item in annotation_list(pod, STATUS) if item.get("interface") == label]
    if not reported or address not in (reported[0].get("ips") or []):
        raise CoreError("%s: interface %s does not carry %s" % (name(pod), label, address))
    gateway = (requested[0].get("gateway") or [None])[0]
    return {"address": address, "cidr": cidr, "gateway": gateway, "network": requested[0]["name"]}


def master(nads, namespace, network):
    for item in nads.get("items", []):
        if item["metadata"]["namespace"] == namespace and name(item) == network:
            config = json.loads(item["spec"]["config"])
            plugins = config.get("plugins") or [config]
            if plugins[0].get("master"):
                return plugins[0]["master"]
    raise CoreError("network %s/%s has no master interface" % (namespace, network))


def webui(services, namespace):
    found = [item for item in services.get("items", []) if item["metadata"]["namespace"] == namespace
             and any(port.get("port") == WEBUI_PORT for port in item.get("spec", {}).get("ports", []))]
    found.sort(key=lambda item: "webui" not in name(item))
    if not found:
        raise CoreError("no WebUI service (port %d) in %s" % (WEBUI_PORT, namespace))
    return {"service": name(found[0]), "port": WEBUI_PORT}


def find_core(pods, services, nads):
    """The one core of the cluster: its namespace, the pods the pipeline talks to and the addresses the gNB needs."""
    items = pods.get("items", [])
    amfs = [item for item in items if item["metadata"].get("labels", {}).get("nf") == "amf" and ready(item)]
    if len(amfs) != 1:
        raise CoreError("expected one ready AMF, found %d" % len(amfs))
    amf = amfs[0]
    namespace = amf["metadata"]["namespace"]

    def single(function):
        found = [item for item in items if item["metadata"]["namespace"] == namespace
                 and item["metadata"].get("labels", {}).get("nf") == function and ready(item)]
        if len(found) != 1:
            raise CoreError("expected one ready %s in %s, found %d" % (function, namespace, len(found)))
        return found[0]

    upf, smf, dbpython = single("upf"), single("smf"), single("dbpython")
    n2, n3, n6 = interface(amf, "n2"), interface(upf, "n3"), interface(upf, "n6")
    return {
        "namespace": namespace,
        "amf": {"pod": name(amf), "n2": n2["address"], "n2_cidr": n2["cidr"], "n2_gateway": n2["gateway"]},
        "upf": {"pod": name(upf), "n3": n3["address"], "n3_cidr": n3["cidr"], "n3_gateway": n3["gateway"], "n6": n6["address"]},
        "smf": {"pod": name(smf)},
        "dbpython": {"pod": name(dbpython)},
        "webui": webui(services, namespace),
        "master": master(nads, namespace, n2["network"]),
    }


def used_addresses(pods):
    """Every address the CNI reported for any pod of the cluster."""
    used = set()
    for item in pods.get("items", []):
        for entry in annotation_list(item, STATUS):
            used.update(entry.get("ips") or [])
    return used


def free_address(peer_cidr, gateway, used, offset, label):
    peer = ipaddress.ip_interface(peer_cidr)
    hosts = list(peer.network.hosts())
    start = hosts.index(peer.ip) + offset
    taken = set(used) | {str(peer.ip)} | ({gateway} if gateway else set())
    for host in hosts[start:] + hosts[:start]:
        if str(host) not in taken:
            return "%s/%d" % (host, peer.network.prefixlen)
    raise CoreError("no free %s address in %s" % (label, peer.network))


def plan_gnb(core, used):
    """N2 and N3 addresses of the gNB: the chart's choice (AMF + 1, UPF + 3) or the next free host of the subnet."""
    return {"n2": free_address(core["amf"]["n2_cidr"], core["amf"]["n2_gateway"], used, 1, "N2"),
            "n3": free_address(core["upf"]["n3_cidr"], core["upf"]["n3_gateway"], used, 3, "N3")}


def neighbor_in_use(text):
    """True when the probe saw an owner: a ping reply, or a neighbour entry confirmed by a fresh ARP answer. The probe
    flushes the entry first, so a STALE entry, or one the kernel is still checking (DELAY, PROBE), is not an answer."""
    lines = text.splitlines()
    return "ping answered" in lines or any(" lladdr " in line and line.split()[-1] in ("REACHABLE", "PERMANENT") for line in lines)
