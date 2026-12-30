"""The handover monitor: one subcommand per workflow step, sharing a state file between the steps.

validate   check the inputs and write the context
settings   name every repository setting the mode needs that is missing, without printing a value
check      find each VIM's core, plan the gNB addresses, prove the collector address is free
provision  add the UE's subscriber to both cores through their WebUI
deploy     start the collector on the first VIM, and a gNB and an idle UE on each VIM
handover   start the UE on one VIM, move it to the other and back, and print every report as it arrives
collect    keep the records, the logs and the timeline, and write the job summary
cleanup    remove the monitor namespace and the subscribers this run created
"""
import argparse
import ipaddress
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

from scripts import hm_cluster, hm_context, hm_core, hm_manifests, hm_subscriber, hm_timeline

STEPS = ("validate", "settings", "check", "provision", "deploy", "handover", "collect", "cleanup")
NS = hm_manifests.NAMESPACE
SECRET_NAMES = ("UE_KEY", "UE_OPC", "WEBUI_PASSWORD")
SSH_SETTINGS = ("PROXY_HOST", "PROXY_PORT", "PROXY_USERNAME", "SSH_PROXY_KEY", "ODIM_KNOWN_HOSTS")
LIBVIRT_HOP = ("QEMU_HOST", "QEMU_USERNAME", "QEMU_SSH_KEY")
HEX32 = re.compile(r"[0-9a-fA-F]{32}")
WEBUI_USER = "admin"
POLL_S = 0.5


class MonitorError(Exception):
    pass


def clock_text(t_ms):
    return time.strftime("%H:%M:%S", time.gmtime(t_ms / 1000)) + ".%03d" % (t_ms % 1000)


class Monitor:
    def __init__(self, context, clusters, state, evidence, env, out, clock, sleep):
        self.context = context
        self.clusters = clusters
        self.state = state
        self.evidence = evidence
        self.env = env
        self.out = out
        self.clock = clock
        self.sleep = sleep
        self.names = [vim["name"] for vim in context["vims"]]
        self.state.setdefault("vims", {})

    def say(self, text):
        print(text, file=self.out, flush=True)

    def write(self, name, data):
        text = data if isinstance(data, str) else json.dumps(data, indent=1, sort_keys=True) + "\n"
        (self.evidence / name).write_text(text, encoding="utf-8")

    def kubectl(self, name, *args, **options):
        return self.clusters[name].kubectl("-n", NS, *args, **options)

    def secrets(self, *names):
        values = {name: self.env.get(name, "") for name in names}
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise MonitorError("missing secrets: " + ", ".join(missing))
        return values

    def core(self, name):
        return self.state["vims"][name]["core"]

    def discover(self, name):
        cluster = self.clusters[name]
        pods = cluster.get_json("get", "pods", "-A")
        core = hm_core.find_core(pods, cluster.get_json("get", "services", "-A"), cluster.get_json("get", "network-attachment-definitions", "-A"))
        return core, pods

    def check(self):
        self.state["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))
        collector = self.context["collector"]
        for name in self.names:
            core, pods = self.discover(name)
            if self.clusters[name].kubectl("get", "namespace", NS, check=False).returncode == 0:
                raise MonitorError("%s: namespace %s is left from an earlier run: run the workflow with mode cleanup first" % (name, NS))
            if ipaddress.IPv4Address(core["upf"]["n6"]) not in ipaddress.IPv4Interface(collector["address"]).network:
                raise MonitorError("%s: the UPF N6 address %s is outside the collector subnet %s" % (name, core["upf"]["n6"], collector["address"]))
            # The reports leave the core through the UPF: without IPv4 forwarding in its pod, no report can arrive.
            forwarding = self.clusters[name].kubectl("-n", core["namespace"], "exec", core["upf"]["pod"], "--",
                                      "cat", "/proc/sys/net/ipv4/ip_forward", check=False).stdout.strip()
            if forwarding != "1":
                raise MonitorError("%s: the UPF does not forward IPv4 (net.ipv4.ip_forward is %r in pod %s), so no UE traffic "
                                   "leaves the core: enable forwarding in the core first" % (name, forwarding, core["upf"]["pod"]))
            used = hm_core.used_addresses(pods)
            if collector["ip"] in used:
                raise MonitorError("%s: a pod already holds the collector address %s" % (name, collector["ip"]))
            plan = hm_core.plan_gnb(core, used)
            self.state["vims"][name] = {"core": core, "plan": plan}
            self.write("core-%s.json" % name, {"core": core, "gnb": plan})
            self.say("%s: core %s, AMF %s, UPF N3 %s N6 %s, gNB N2 %s N3 %s" % (name, core["namespace"], core["amf"]["n2"], core["upf"]["n3"],
                                                                              core["upf"]["n6"], plan["n2"], plan["n3"]))
        ip = collector["ip"]
        # Flushed first: the entry an earlier run left behind would otherwise look like an owner.
        answer = self.clusters[self.names[1]].sh(
            "sudo -n ip neigh flush to %s > /dev/null 2>&1; if ping -c 2 -W 1 %s > /dev/null 2>&1; then echo 'ping answered'; fi; "
            "ip neigh show %s" % (ip, ip, ip), check=False)
        if hm_core.neighbor_in_use(answer.stdout):
            raise MonitorError("the collector address %s answers on the LAN: choose a free address" % ip)
        self.say("collector address %s is free" % ip)
        if self.context["mode"] == "check":
            self.report_check()

    def report_check(self):
        rows = ["| VIM | Core namespace | AMF N2 | UPF N3 | UPF N6 | gNB N2 | gNB N3 |", "|---|---|---|---|---|---|---|"]
        for name in self.names:
            core, plan = self.core(name), self.state["vims"][name]["plan"]
            rows.append("| %s | %s | %s | %s | %s | %s | %s |" % (name, core["namespace"], core["amf"]["n2"], core["upf"]["n3"],
                                                                core["upf"]["n6"], plan["n2"], plan["n3"]))
        text = ("## Check passed\n\nBoth clusters answered through the SSH hops and nothing was changed.\n\n" + "\n".join(rows) +
                "\n\nCollector address %s: free.\n" % self.context["collector"]["address"])
        self.write("summary.md", text)
        if self.env.get("GITHUB_STEP_SUMMARY"):
            with open(self.env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                summary.write(text)

    def subscribers(self, name, action, secrets):
        core = self.core(name)
        config = {"base": "http://%s:%d" % (core["webui"]["service"], core["webui"]["port"]), "username": WEBUI_USER,
                  "password": secrets["WEBUI_PASSWORD"], "plmn": self.context["plmn"], "action": action,
                  "subscribers": [{"imsi": self.context["imsi"], "key": secrets.get("UE_KEY", ""), "opc": secrets.get("UE_OPC", "")}]}
        result = self.clusters[name].kubectl("-n", core["namespace"], "exec", "-i", core["dbpython"]["pod"], "--", "python3", "-",
                                             input=hm_subscriber.program(config), timeout=120, check=False)
        answer = hm_subscriber.parse(result.stdout)
        self.write("subscriber-%s-%s.json" % (name, action), answer)
        return answer

    def provision(self):
        secrets = self.secrets(*SECRET_NAMES)
        created = self.state.setdefault("subscribers", [])
        for name in self.names:
            answer = self.subscribers(name, "add", secrets)
            entry = (answer.get("results") or [{}])[0]
            if entry.get("status") == "created" and entry.get("stored"):
                if name not in created:
                    created.append(name)
                self.say("%s: subscriber %s created" % (name, self.context["imsi"]))
            elif entry.get("status") == "exists":
                raise MonitorError("%s: %s already exists: remove it (mode cleanup) or choose another imsi" % (name, self.context["imsi"]))
            else:
                raise MonitorError("%s: the subscriber was not created: %s" % (name, answer.get("error") or entry))

    def apply(self, name, objects):
        self.clusters[name].kubectl("apply", "-f", "-", input=hm_manifests.document(objects), timeout=120)

    def wait_log(self, name, target, text, timeout):
        deadline = self.clock() + timeout
        while True:
            log = self.kubectl(name, "logs", target, "--tail=200", check=False).stdout
            if text in log:
                return
            if self.clock() > deadline:
                tail = " | ".join(log.strip().splitlines()[-5:])
                raise MonitorError("%s: %s did not log %r within %d s: %s" % (name, target, text, timeout, tail))
            self.sleep(3)

    def deploy(self):
        secrets = self.secrets("UE_KEY", "UE_OPC")
        collector = self.context["collector"]
        host, probe = self.names
        self.apply(host, [hm_manifests.namespace_object()]
                   + hm_manifests.collector_objects(collector["address"], self.core(host)["master"], hm_manifests.collector_source()))
        self.kubectl(host, "rollout", "status", "deployment/hm-collector", "--timeout=180s", timeout=200)
        # An ipvlan child cannot reach its parent's addresses, so the collector is tested from the other VIM's host.
        for attempt in range(10):
            if self.clusters[probe].sh("curl -fsS --max-time 3 %s/healthz" % collector["url"], check=False).returncode == 0:
                break
            if attempt == 9:
                raise MonitorError("the collector at %s does not answer from %s" % (collector["url"], probe))
            self.sleep(3)
        self.say("collector answers at %s" % collector["url"])
        scripts = hm_manifests.load_scripts()
        for number, name in enumerate(self.names, 1):
            entry = self.state["vims"][name]
            self.apply(name, [hm_manifests.namespace_object()] + hm_manifests.gnb_objects(entry["core"], entry["plan"], 16 * number))
            gnb = self.kubectl(name, "get", "service", "hm-gnb", "-o", "jsonpath={.spec.clusterIP}").stdout.strip()
            ipaddress.IPv4Address(gnb)
            ue = {"imsi": self.context["imsi"], "key": secrets["UE_KEY"], "opc": secrets["UE_OPC"], "gnb": gnb,
                  "collector": collector["url"], "interval_ms": self.context["report_interval_ms"], "scripts": scripts}
            self.apply(name, hm_manifests.ue_objects(name, ue))
        for name in self.names:
            for target in ("deployment/hm-gnb", "deployment/hm-ue"):
                self.kubectl(name, "rollout", "status", target, "--timeout=240s", timeout=260)
            self.wait_log(name, "deployment/hm-gnb", "NG Setup procedure is successful", 120)
            self.wait_log(name, "deployment/hm-ue", "HM agent imsi=", 60)
            self.say("%s: gNB connected to the AMF, UE ready" % name)

    def sources(self):
        return {self.core(name)["upf"]["n6"]: name for name in self.names}

    def poll(self):
        """New collector records since the last poll; also samples the collector clock against the runner clock."""
        before = self.clock()
        text = self.kubectl(self.names[0], "exec", "deployment/hm-collector", "--", "python3", "/app/collector.py", "fetch",
                            "--after", str(self.state["last_index"]), timeout=30).stdout
        after = self.clock()
        document = json.loads(text)
        offsets = self.state["offsets"]
        offsets.append(document["now_ms"] - int((before + after) / 2 * 1000))
        del offsets[:-20]
        sources = self.sources()
        with open(self.evidence / "records-live.jsonl", "a", encoding="utf-8") as live:
            for record in document["records"]:
                self.state["last_index"] = record["index"]
                live.write(json.dumps(record, sort_keys=True) + "\n")
                self.say("%s %s %s via %s (%s) seq %s" % (clock_text(record["t_ms"]), record["imsi"], record["ue_ip"],
                                                        sources.get(record["source"], "unknown"), record["source"], record.get("seq", "-")))
        return document["records"]

    def act(self, kind, name):
        self.say(">>> %s the UE on %s" % (kind, name))
        before = self.clock()
        self.kubectl(name, "exec", "deployment/hm-ue", "--", "bash", "/hm/scripts/%s.sh" % kind, timeout=60)
        runner_ms = int((before + self.clock()) / 2 * 1000)
        self.poll()
        offset = int(statistics.median(self.state["offsets"]))
        self.state["actions"].append({"kind": kind, "vim": name, "runner_ms": runner_ms, "at_ms": runner_ms + offset})

    def wait_attach(self, name):
        deadline = self.clock() + self.context["attach_timeout_s"]
        n6 = self.core(name)["upf"]["n6"]
        while True:
            if any(record["imsi"] == self.context["imsi"] and record["source"] == n6 for record in self.poll()):
                self.say("UE reports through %s" % name)
                return
            if self.clock() > deadline:
                raise MonitorError("no report through %s within %d s of the start" % (name, self.context["attach_timeout_s"]))
            self.sleep(POLL_S)

    def dwell(self):
        end = self.clock() + self.context["dwell_s"]
        while self.clock() < end:
            self.poll()
            self.sleep(1)

    def handover(self):
        for key, value in (("actions", []), ("offsets", []), ("last_index", 0)):
            self.state.setdefault(key, value)
        order = [self.names[step % 2] for step in range(self.context["cycles"] + 1)]
        active = None
        try:
            self.act("start", order[0])
            active = order[0]
            self.wait_attach(order[0])
            for current, following in zip(order, order[1:]):
                self.dwell()
                self.act("stop", current)
                active = None
                self.act("start", following)
                active = following
                self.wait_attach(following)
            self.dwell()
            self.act("stop", order[-1])
            active = None
        finally:
            if active:
                try:
                    self.act("stop", active)
                except Exception as error:  # the original failure matters more
                    self.say("could not stop the UE on %s: %s" % (active, error))

    def keep(self, errors, filename, name, *args):
        try:
            result = self.clusters[name].kubectl(*args, timeout=90, check=False)
        except hm_cluster.RemoteError as error:
            errors.append("%s: %s" % (filename, error))
            return
        self.write(filename, result.stdout)
        if result.returncode != 0:
            errors.append("%s: exit %d: %s" % (filename, result.returncode, (result.stderr or "").strip()[-200:]))

    def collect(self):
        errors = []
        records = self.state.get("records")
        try:
            text = self.kubectl(self.names[0], "exec", "deployment/hm-collector", "--", "python3", "/app/collector.py", "fetch",
                                "--after", "0", timeout=60).stdout
            records = json.loads(text)["records"]
        except (hm_cluster.RemoteError, ValueError, KeyError) as error:
            errors.append("records: %s" % error)
            records = [json.loads(line) for line in (self.evidence / "records-live.jsonl").read_text(encoding="utf-8").splitlines()] \
                if (self.evidence / "records-live.jsonl").exists() else []
        self.write("records.jsonl", "".join(json.dumps(record, sort_keys=True) + "\n" for record in records))
        for name in self.names:
            self.keep(errors, "ue-%s.log" % name, name, "-n", NS, "logs", "deployment/hm-ue", "--timestamps")
            self.keep(errors, "gnb-%s.log" % name, name, "-n", NS, "logs", "deployment/hm-gnb", "--timestamps")
            self.keep(errors, "pods-%s.txt" % name, name, "get", "pods", "-A", "-o", "wide")
            self.keep(errors, "events-%s.txt" % name, name, "-n", NS, "get", "events", "--sort-by=.lastTimestamp")
            if name in self.state["vims"]:
                core = self.core(name)
                for function in ("amf", "smf", "upf"):
                    self.keep(errors, "%s-%s.log" % (function, name), name, "-n", core["namespace"], "logs", core[function]["pod"],
                              "--timestamps", "--since-time=" + self.state.get("started_at", "1970-01-01T00:00:00Z"))
        self.keep(errors, "collector.log", self.names[0], "-n", NS, "logs", "deployment/hm-collector", "--timestamps")
        if errors:
            self.write("collect-errors.txt", "\n".join(errors) + "\n")
        if not self.state.get("actions") or len(self.state["vims"]) < 2:
            self.say("no handover ran: records and logs kept")
            return 1
        timeline = hm_timeline.analyse(records, self.state["actions"], self.sources(), self.context["imsi"])
        self.write("timeline.json", timeline)
        text = hm_timeline.summary(timeline)
        self.write("summary.md", text)
        if self.env.get("GITHUB_STEP_SUMMARY"):
            with open(self.env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                summary.write(text)
        self.say(text)
        return 0 if timeline["checks"]["passed"] else 1

    def cleanup(self):
        report, failed = {}, False
        for name in self.names:
            entry = report[name] = {}
            try:
                self.clusters[name].kubectl("delete", "namespace", NS, "--ignore-not-found", "--wait=true", "--timeout=180s", timeout=200)
                entry["namespace"] = "removed"
            except hm_cluster.RemoteError as error:
                entry["namespace"], failed = "error: %s" % error, True
            if self.context["mode"] == "cleanup" or name in self.state.get("subscribers", []):
                try:
                    if name not in self.state["vims"]:
                        self.state["vims"][name] = {"core": self.discover(name)[0]}
                    answer = self.subscribers(name, "remove", self.secrets("WEBUI_PASSWORD"))
                    entry["subscriber"] = answer["results"][0]["status"] if answer.get("ok") else "error: %s" % answer.get("error")
                except (MonitorError, hm_core.CoreError, hm_cluster.RemoteError, hm_subscriber.SubscriberError) as error:
                    entry["subscriber"] = "error: %s" % error
                failed = failed or entry["subscriber"] != "removed"
            self.say("%s: %s" % (name, ", ".join("%s %s" % item for item in sorted(entry.items()))))
        self.write("cleanup.json", report)
        return 1 if failed else 0


def validate(args, env, out):
    try:
        context = hm_context.build(env)
    except hm_context.ContextError as error:
        print("::error::%s" % error, file=out, flush=True)
        return 1
    Path(args.context).write_text(json.dumps(context, indent=1, sort_keys=True), encoding="utf-8")
    if env.get("GITHUB_ENV"):
        with open(env["GITHUB_ENV"], "a", encoding="utf-8") as github_env:
            github_env.write("".join(line + "\n" for line in hm_context.exports(context)))
    vims = ", ".join("%s at %s" % (vim["name"], vim["ip"]) for vim in context["vims"])
    print("mode %s: %s, UE %s" % (context["mode"], vims, context["imsi"]), file=out, flush=True)
    return 0


def settings(context, env, out):
    """Name every repository setting the mode needs that is missing. The workflow hands this step one boolean per
    setting (HM_SET_<NAME>) and the values of the UE keys only, whose shape it checks; no value is printed."""
    present = lambda name: env.get("HM_SET_" + name) == "true"
    problems = [name for name in SSH_SETTINGS if not present(name)]
    if not (present("CLUSTER_SSH_KEY") or present("CLUSTER_PASSWORD")):
        problems.append("CLUSTER_SSH_KEY or CLUSTER_PASSWORD")
    hop = [name for name in LIBVIRT_HOP if present(name)]
    if hop and len(hop) < len(LIBVIRT_HOP):
        problems.extend(name + " (the libvirt hop needs all three QEMU settings)" for name in LIBVIRT_HOP if name not in hop)
    if not present("WEBUI_PASSWORD"):
        problems.append("WEBUI_PASSWORD")
    if context["mode"] != "cleanup":
        problems.extend(name + " (32 hexadecimal digits)" for name in ("UE_KEY", "UE_OPC") if not HEX32.fullmatch(env.get(name, "")))
    if problems:
        print("::error::missing or malformed settings: " + "; ".join(problems), file=out, flush=True)
        return 1
    route = "through the libvirt host" if hop else "through the jump host only"
    login = "key" if present("CLUSTER_SSH_KEY") else "password"
    print("settings: all present; cluster VMs reached %s, cluster login by %s" % (route, login), file=out, flush=True)
    return 0


def main(argv=None, env=None, clusters=None, out=None, clock=time.time, sleep=time.sleep):
    env = os.environ if env is None else env
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description="Handover monitor steps")
    parser.add_argument("step", choices=STEPS)
    parser.add_argument("--context", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--evidence", required=True)
    args = parser.parse_args(argv)
    if args.step == "validate":
        return validate(args, env, out)
    context = json.loads(Path(args.context).read_text(encoding="utf-8"))
    if args.step == "settings":
        return settings(context, env, out)
    state_path = Path(args.state)
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    evidence = Path(args.evidence)
    evidence.mkdir(parents=True, exist_ok=True)
    if clusters is None:
        clusters = {vim["name"]: hm_cluster.Cluster(vim["name"], vim["alias"], env=env) for vim in context["vims"]}
    monitor = Monitor(context, clusters, state, evidence, env, out, clock, sleep)
    try:
        return getattr(monitor, args.step)() or 0
    except (MonitorError, hm_core.CoreError, hm_cluster.RemoteError, hm_subscriber.SubscriberError) as error:
        print("::error::%s" % error, file=out, flush=True)
        return 1
    finally:
        state_path.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
