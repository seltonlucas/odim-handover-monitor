"""Validate the workflow inputs (read from the environment) and build the run context."""
import ipaddress
import re

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
EXPERIMENT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
IMSI = re.compile(r"^imsi-[0-9]{15}$")
PLMN = "20893"  # MCC 208, MNC 93: the PLMN of the free5GC cores P2 deploys
COLLECTOR_PORT = 8080
DEFAULTS = {"HM_MODE": "run", "HM_IMSI": "imsi-208930000000101", "HM_CYCLES": "2", "HM_DWELL_S": "30", "HM_REPORT_INTERVAL_MS": "500",
            "HM_ATTACH_TIMEOUT_S": "180", "HM_KEEP_RESOURCES": "false", "HM_CLUSTER_USER": "packer"}
RANGES = {"cycles": (1, 10), "dwell_s": (5, 600), "report_interval_ms": (100, 5000), "attach_timeout_s": (30, 900)}


class ContextError(Exception):
    pass


def build(env):
    """The run context, or ContextError naming every bad input."""
    value = lambda key: (env.get(key) or DEFAULTS.get(key, "")).strip()
    errors = []

    def fail(name, reason):
        errors.append("%s: %s" % (name, reason))

    mode = value("HM_MODE")
    if mode not in ("run", "check", "cleanup"):
        fail("mode", "run, check or cleanup")
    vims = []
    for letter in ("a", "b"):
        text = value("HM_VIM_%s" % letter.upper())
        name, _, ip = text.partition("=")
        try:
            ip = str(ipaddress.IPv4Address(ip))
            if not NAME.match(name):
                raise ValueError(name)
        except ValueError:
            fail("vim_%s" % letter, "name=address, such as cp=10.7.230.104")
            name, ip = "", ""
        vims.append({"name": name, "ip": ip, "alias": "vim-" + letter})
    if vims[0]["ip"] and vims[0]["ip"] == vims[1]["ip"]:
        fail("vim_b", "the second VIM needs its own address")
    if vims[0]["name"] and vims[0]["name"] == vims[1]["name"]:
        fail("vim_b", "the second VIM needs its own name")
    imsi = value("HM_IMSI")
    if not IMSI.match(imsi) or not imsi[5:].startswith(PLMN):
        fail("imsi", "imsi- and 15 digits that start with the PLMN " + PLMN)
    numbers = {}
    for name, (low, high) in RANGES.items():
        text = value("HM_" + name.upper())
        if not text.isdigit() or not low <= int(text) <= high:
            fail(name, "a whole number from %d to %d" % (low, high))
        else:
            numbers[name] = int(text)
    keep = value("HM_KEEP_RESOURCES").lower()
    if keep not in ("true", "false"):
        fail("keep_resources", "true or false")
    user = value("HM_CLUSTER_USER")
    if not USER.match(user):
        fail("cluster_user", "a Linux user name")
    run_id = env.get("GITHUB_RUN_ID", "local")
    experiment = value("HM_EXPERIMENT_ID") or "ho-" + run_id
    if not EXPERIMENT.match(experiment):
        fail("experiment_id", "letters, digits, dots, underscores and hyphens")
    collector = None
    if mode != "cleanup":
        collector = collector_address(value("HM_COLLECTOR_ADDRESS"), [vim["ip"] for vim in vims], fail)
    if errors:
        raise ContextError("; ".join(errors))
    return {"mode": mode, "vims": vims, "collector": collector, "imsi": imsi, "plmn": PLMN, **numbers,
            "keep_resources": keep == "true", "cluster_user": user,
            "run": {"id": run_id, "attempt": env.get("GITHUB_RUN_ATTEMPT", "1"), "experiment_id": experiment}}


def collector_address(text, vim_ips, fail):
    """A third address on the LAN of the VIMs, in CIDR form so the collector knows its prefix."""
    try:
        interface = ipaddress.IPv4Interface(text)
    except ValueError:
        fail("collector_address", "an IPv4 address with its prefix, such as 10.7.230.203/24")
        return None
    if "/" not in text or not 16 <= interface.network.prefixlen <= 30:
        fail("collector_address", "a prefix from /16 to /30")
        return None
    network = interface.network
    if interface.ip in (network.network_address, network.broadcast_address):
        fail("collector_address", "a host address of its subnet")
        return None
    if any(ipaddress.IPv4Address(ip) not in network for ip in vim_ips if ip):
        fail("collector_address", "an address on the LAN of both VIMs")
        return None
    if str(interface.ip) in vim_ips:
        fail("collector_address", "an address that no VIM uses")
        return None
    ip = str(interface.ip)
    return {"address": str(interface), "ip": ip, "port": COLLECTOR_PORT, "url": "http://%s:%d" % (ip, COLLECTOR_PORT)}


def exports(context):
    """The validated values the SSH configuration step reads from GITHUB_ENV."""
    return ["HM_VIM_A_IP=" + context["vims"][0]["ip"], "HM_VIM_B_IP=" + context["vims"][1]["ip"], "HM_CLUSTER_USER=" + context["cluster_user"]]
