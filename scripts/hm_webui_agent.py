"""Add or remove subscribers through the free5GC WebUI.

The pipeline sends this file to the core's DBPython pod on stdin, followed by one call of main(), so the keys and the
WebUI password never reach a command line or a file. It prints one JSON line and never a key, the password or the
token. The pod runs Python 3.8 with the standard library only.

The WebUI writes every collection the core reads in the format of its own release (free5GC v4.0.0 keeps the keys in
the 3GPP Rel-17 form), which is why subscribers go through it and not straight into MongoDB.
"""
import copy
import json
import re
import sys
import urllib.error
import urllib.request

IMSI = re.compile(r"^imsi-[0-9]{15}$")
HEX32 = re.compile(r"^[0-9a-fA-F]{32}$")


def patch(sample, imsi, plmn, key, opc):
    """The WebUI sample subscriber turned into this UE: its identity, its keys in the OPc form and a GPSI of its own."""
    if not IMSI.match(imsi) or not imsi[5:].startswith(plmn):
        raise ValueError("bad imsi")
    if not HEX32.match(key) or not HEX32.match(opc):
        raise ValueError("bad key")
    document = copy.deepcopy(sample)
    document["ueId"] = imsi
    document["plmnID"] = plmn
    auth = document["AuthenticationSubscription"]
    auth["permanentKey"] = {"permanentKeyValue": key, "encryptionKey": 0, "encryptionAlgorithm": 0}
    auth["opc"] = {"opcValue": opc, "encryptionKey": 0, "encryptionAlgorithm": 0}
    auth["milenage"] = {"op": {"opValue": "", "encryptionKey": 0, "encryptionAlgorithm": 0}}
    # The WebUI refuses a GPSI that another subscriber holds; the sample's is shared by every copy.
    document["AccessAndMobilitySubscriptionData"]["gpsis"] = ["msisdn-" + imsi[-10:]]
    return document


class WebUI:
    def __init__(self, base, timeout=20):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.token = None

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Token", self.token)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def login(self, username, password):
        status, body = self.call("POST", "/api/login", {"username": username, "password": password})
        if status != 200:
            raise RuntimeError("login refused (HTTP %d)" % status)
        self.token = json.loads(body.decode("utf-8"))["access_token"]


def add(webui, sample, plmn, subscriber):
    imsi = subscriber["imsi"]
    path = "/api/subscriber/%s/%s" % (imsi, plmn)
    status, _ = webui.call("POST", path, patch(sample, imsi, plmn, subscriber["key"], subscriber["opc"]))
    entry = {"imsi": imsi, "http": status, "status": {200: "created", 201: "created", 409: "exists"}.get(status, "error")}
    if entry["status"] == "created":
        status, body = webui.call("GET", path)
        stored = json.loads(body.decode("utf-8")) if status == 200 else {}
        key = ((stored.get("AuthenticationSubscription") or {}).get("permanentKey") or {}).get("permanentKeyValue")
        entry["stored"] = key == subscriber["key"]
    return entry


def remove(webui, plmn, subscriber):
    status, _ = webui.call("DELETE", "/api/subscriber/%s/%s" % (subscriber["imsi"], plmn))
    return {"imsi": subscriber["imsi"], "http": status, "status": "removed" if status in (200, 204) else "error"}


def main(config, out=None):
    """Run config["action"] ("add" or "remove") for every subscriber and print one JSON line; 0 when all succeeded."""
    out = out or sys.stdout
    result = {"action": config["action"], "results": []}
    try:
        webui = WebUI(config["base"])
        sample = None
        if config["action"] == "add":
            status, body = webui.call("GET", "/api/sample")
            if status != 200:
                raise RuntimeError("sample refused (HTTP %d)" % status)
            sample = json.loads(body.decode("utf-8"))
        elif config["action"] != "remove":
            raise ValueError("unknown action")
        webui.login(config["username"], config["password"])
        for subscriber in config["subscribers"]:
            if sample is not None:
                result["results"].append(add(webui, sample, config["plmn"], subscriber))
            else:
                result["results"].append(remove(webui, config["plmn"], subscriber))
        result["ok"] = all(entry["status"] in ("created", "removed") and entry.get("stored", True) for entry in result["results"])
    except Exception as error:  # the caller reads one JSON line, never a traceback
        result["ok"] = False
        result["error"] = "%s: %s" % (type(error).__name__, error)
    out.write(json.dumps(result, sort_keys=True) + "\n")
    return 0 if result["ok"] else 1
