import ast
import io
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import hm_run
from tests.test_core import cluster

NS = "handover-monitor"
KEY = "c" * 32
OPC = "d" * 32
PASSWORD = "webui-pass-not-in-logs"
SECRETS = {"UE_KEY": KEY, "UE_OPC": OPC, "WEBUI_PASSWORD": PASSWORD}
ENV = {"HM_MODE": "run", "HM_VIM_A": "cp=10.7.230.104", "HM_VIM_B": "ho=10.7.230.106",
       "HM_COLLECTOR_ADDRESS": "10.7.230.214/24", "HM_CYCLES": "2", "HM_DWELL_S": "5", "HM_ATTACH_TIMEOUT_S": "30",
       "GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": "1"}
N6 = {"cp": "10.7.230.212", "ho": "10.7.230.220"}


class FakeClock:
    def __init__(self):
        self.now = 1800000000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeLab:
    """Two clusters with their cores, a collector on the first, and a UE that attaches `attach_delay` seconds after
    its start when its VIM is in `attaching`, then reports every half second through its UPF until it stops."""

    def __init__(self, clock, attaching=("cp", "ho"), attach_delay=2.0):
        self.clock = clock
        self.documents = {"cp": cluster("cp"), "ho": cluster("ho")}
        self.attaching = set(attaching)
        self.attach_delay = attach_delay
        self.calls = []
        self.applied = {"cp": [], "ho": []}
        self.namespace = {"cp": False, "ho": False}
        self.subscribers = {"cp": set(), "ho": set()}
        self.records = []
        self.active = None
        self.next_report = None
        self.neighbour = ""
        self.forwarding = {"cp": "1", "ho": "1"}
        self.offset_s = 0.25

    def advance(self):
        while self.active and self.active in self.attaching and self.next_report <= self.clock.now:
            self.records.append({"index": len(self.records) + 1, "t_ms": int((self.next_report + self.offset_s) * 1000),
                                 "imsi": "imsi-208930000000101", "ue_ip": "10.1.0.%d" % (len(self.records) % 3 + 1),
                                 "source": N6[self.active], "vim": self.active})
            self.next_report += 0.5

    def ue(self, vim, script):
        self.advance()
        if script == "start.sh":
            self.active, self.next_report = vim, self.clock.now + self.attach_delay
        elif self.active == vim:
            self.active = None

    def subscriber_program(self, vim, text):
        config = json.loads(ast.literal_eval(re.search(r"json\.loads\((.*)\)\)\)\s*$", text).group(1)))
        imsi = config["subscribers"][0]["imsi"]
        if config["password"] != PASSWORD:
            return {"action": config["action"], "ok": False, "results": [], "error": "RuntimeError: login refused (HTTP 403)"}
        if config["action"] == "add":
            if imsi in self.subscribers[vim]:
                return {"action": "add", "ok": False, "results": [{"imsi": imsi, "http": 409, "status": "exists"}]}
            self.subscribers[vim].add(imsi)
            return {"action": "add", "ok": True, "results": [{"imsi": imsi, "http": 201, "status": "created", "stored": True}]}
        self.subscribers[vim].discard(imsi)
        return {"action": "remove", "ok": True, "results": [{"imsi": imsi, "http": 204, "status": "removed"}]}


class FakeCluster:
    def __init__(self, name, lab):
        self.name = name
        self.lab = lab

    def done(self, stdout="", returncode=0, stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    def sh(self, command, input=None, timeout=60, check=True):
        self.lab.clock.now += 0.2
        self.lab.advance()
        self.lab.calls.append((self.name, command, input))
        if "ping" in command:
            return self.done(self.lab.neighbour)
        if command.startswith("curl"):
            return self.done('{"ok": true}') if self.lab.namespace["cp"] and self.name == "ho" else self.done("", 7)
        return self.done()

    def get_json(self, *args, timeout=60):
        return json.loads(self.kubectl(*args, "-o", "json", timeout=timeout).stdout)

    def kubectl(self, *args, input=None, timeout=60, check=True):
        self.lab.clock.now += 0.2
        self.lab.advance()
        self.lab.calls.append((self.name, " ".join(args), input))
        document = self.lab.documents[self.name]
        if args[:3] == ("get", "pods", "-A") and "json" in args:
            return self.done(json.dumps(document["pods"]))
        if args[:3] == ("get", "services", "-A"):
            return self.done(json.dumps(document["services"]))
        if args[:3] == ("get", "network-attachment-definitions", "-A"):
            return self.done(json.dumps(document["nads"]))
        if args[:3] == ("get", "namespace", NS):
            return self.done("") if self.lab.namespace[self.name] else self.done("", 1, "NotFound")
        if args[:3] == ("apply", "-f", "-"):
            items = json.loads(input)["items"]
            self.lab.applied[self.name] += items
            if any(item["kind"] == "Namespace" for item in items):
                self.lab.namespace[self.name] = True
            return self.done("applied")
        if args[:3] == ("delete", "namespace", NS):
            self.lab.namespace[self.name] = False
            self.lab.active = None if self.lab.active == self.name else self.lab.active
            return self.done("deleted")
        if "exec" in args and "/proc/sys/net/ipv4/ip_forward" in args:
            upf = next(item for item in document["pods"]["items"] if item["metadata"]["labels"].get("nf") == "upf")
            assert args[args.index("exec") + 1] == upf["metadata"]["name"], args
            assert args[args.index("-n") + 1] == upf["metadata"]["namespace"], args
            return self.done(self.lab.forwarding[self.name] + "\n")
        if "python3" in args and "-" in args and "exec" in args:
            return self.done("noise\n" + json.dumps(self.lab.subscriber_program(self.name, input)) + "\n")
        if "jsonpath={.spec.clusterIP}" in args:
            return self.done("10.152.183.%d" % (7 if self.name == "cp" else 8))
        if "logs" in args and "deployment/hm-gnb" in args:
            return self.done("[ngap] [info] NG Setup procedure is successful\n")
        if "logs" in args and "deployment/hm-ue" in args:
            return self.done("HM agent imsi=imsi-208930000000101 vim=%s\n" % self.name)
        if "exec" in args and "deployment/hm-ue" in args:
            self.lab.ue(self.name, args[-1].split("/")[-1])
            return self.done("ok")
        if "exec" in args and "deployment/hm-collector" in args:
            assert self.name == "cp", "the collector runs on the first VIM"
            after = int(args[args.index("--after") + 1])
            return self.done(json.dumps({"records": self.lab.records[after:], "now_ms": int((self.lab.clock.now + self.lab.offset_s) * 1000),
                                         "total": len(self.lab.records), "rejected": 0}))
        return self.done("")


class Harness:
    def __init__(self, lab=None, env=None):
        self.clock = FakeClock()
        self.lab = lab or FakeLab(self.clock)
        self.lab.clock = self.clock
        self.directory = tempfile.TemporaryDirectory()
        base = Path(self.directory.name)
        self.context, self.state, self.evidence = base / "context.json", base / "state.json", base / "evidence"
        self.summary = base / "summary.md"
        self.github_env = base / "github.env"
        self.env = dict(ENV, GITHUB_STEP_SUMMARY=str(self.summary), GITHUB_ENV=str(self.github_env), **(env or {}))
        self.out = io.StringIO()
        self.clusters = {name: FakeCluster(name, self.lab) for name in ("cp", "ho")}

    def run(self, step, **extra):
        env = dict(self.env, **extra)
        return hm_run.main([step, "--context", str(self.context), "--state", str(self.state), "--evidence", str(self.evidence)],
                           env=env, clusters=self.clusters, out=self.out, clock=self.clock.time, sleep=self.clock.sleep)

    def state_document(self):
        return json.loads(self.state.read_text())

    def calls(self, vim=None, containing=""):
        return [call for call in self.lab.calls if (vim is None or call[0] == vim) and containing in call[1]]

    def close(self):
        self.directory.cleanup()


class FullRunTests(unittest.TestCase):
    def setUp(self):
        self.harness = Harness()
        self.addCleanup(self.harness.close)
        for step in ("validate", "check", "provision", "deploy", "handover", "collect", "cleanup"):
            extra = SECRETS if step in ("provision", "deploy", "cleanup") else {}
            code = self.harness.run(step, **extra)
            self.assertEqual(code, 0, "%s failed:\n%s" % (step, self.harness.out.getvalue()[-1500:]))

    def test_validate_exports_only_the_ssh_values(self):
        self.assertEqual(self.harness.github_env.read_text().splitlines(),
                         ["HM_VIM_A_IP=10.7.230.104", "HM_VIM_B_IP=10.7.230.106", "HM_CLUSTER_USER=packer"])

    def test_check_records_each_core_and_the_gnb_plan(self):
        core = json.loads((self.harness.evidence / "core-ho.json").read_text())
        self.assertEqual((core["core"]["amf"]["n2"], core["gnb"]), ("10.100.51.249", {"n2": "10.100.51.250/29", "n3": "10.100.51.236/29"}))
        self.assertTrue(self.harness.calls("ho", "ping"), "the collector address is probed on the LAN before use")

    def test_the_subscriber_secrets_travel_on_stdin_only(self):
        for name, command, data in self.harness.lab.calls:
            for secret in (KEY, OPC, PASSWORD):
                self.assertFalse(secret in command, "a secret reached a command line")
        self.assertEqual(self.harness.lab.subscribers, {"cp": set(), "ho": set()}, "cleanup removes what provision created")
        self.assertFalse(any(secret in self.harness.out.getvalue() for secret in (KEY, OPC, PASSWORD)))
        for path in self.harness.evidence.iterdir():
            self.assertFalse(any(secret in path.read_text() for secret in (KEY, OPC, PASSWORD)), path.name)

    def test_deploy_puts_the_collector_on_the_first_vim_and_a_gnb_and_ue_on_both(self):
        kinds = {name: sorted({item["metadata"]["name"] for item in items}) for name, items in self.harness.lab.applied.items()}
        self.assertEqual(kinds["cp"], ["handover-monitor", "hm-collector", "hm-gnb", "hm-lan", "hm-n2", "hm-n3", "hm-ue", "hm-ue-scripts"])
        self.assertEqual(kinds["ho"], ["handover-monitor", "hm-gnb", "hm-n2", "hm-n3", "hm-ue", "hm-ue-scripts"])
        secret = next(item for item in self.harness.lab.applied["ho"] if item["kind"] == "Secret")
        self.assertEqual(json.loads(secret["stringData"]["ue.yaml"])["gnbSearchList"], ["10.152.183.8"])
        self.assertTrue(self.harness.calls("ho", "curl"), "the collector is reached from the other VIM's host")
        self.assertFalse(self.harness.calls("cp", "curl"), "an ipvlan child cannot answer its own parent")

    def test_the_ue_moves_back_and_forth_and_each_step_is_timed(self):
        actions = self.harness.state_document()["actions"]
        self.assertEqual([(action["kind"], action["vim"]) for action in actions],
                         [("start", "cp"), ("stop", "cp"), ("start", "ho"), ("stop", "ho"), ("start", "cp"), ("stop", "cp")])
        timeline = json.loads((self.harness.evidence / "timeline.json").read_text())
        self.assertTrue(timeline["checks"]["passed"], timeline["checks"])
        self.assertEqual([(entry["from"], entry["to"]) for entry in timeline["handovers"]], [("cp", "ho"), ("ho", "cp")])
        for entry in timeline["handovers"]:
            self.assertGreater(entry["gap_ms"], 2000, "the new core answers after the attach delay")
            self.assertLess(entry["gap_ms"], 4000)
        for entry in timeline["attachments"]:
            self.assertTrue(1500 <= entry["attach_ms"] <= 3000, entry)

    def test_the_monitor_prints_each_report_as_it_arrives(self):
        text = self.harness.out.getvalue()
        self.assertIn(">>> start the UE on ho", text)
        self.assertRegex(text, r"[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3} imsi-208930000000101 10\.1\.0\.[0-9] via ho \(10\.7\.230\.220\)")

    def test_collect_keeps_the_records_the_logs_and_the_summary(self):
        names = {path.name for path in self.harness.evidence.iterdir()}
        for name in ("records.jsonl", "timeline.json", "summary.md", "ue-cp.log", "ue-ho.log", "gnb-cp.log", "amf-ho.log",
                     "smf-cp.log", "upf-ho.log", "pods-cp.txt", "events-ho.txt", "collector.log", "cleanup.json"):
            self.assertIn(name, names)
        records = (self.harness.evidence / "records.jsonl").read_text().splitlines()
        self.assertEqual(len(records), len(self.harness.lab.records))
        self.assertIn("| Verdict | passed |", self.harness.summary.read_text())
        since = [call for call in self.harness.calls("cp", "logs") if " --since-time=" in call[1]]
        self.assertTrue(since, "the core logs are cut at the start of the run")

    def test_cleanup_removes_the_namespace_on_both_vims(self):
        self.assertEqual(self.harness.lab.namespace, {"cp": False, "ho": False})
        report = json.loads((self.harness.evidence / "cleanup.json").read_text())
        self.assertEqual(report, {"cp": {"namespace": "removed", "subscriber": "removed"}, "ho": {"namespace": "removed", "subscriber": "removed"}})


class FailureTests(unittest.TestCase):
    def harness(self, **lab):
        harness = Harness()
        self.addCleanup(harness.close)
        for key, value in lab.items():
            setattr(harness.lab, key, value)
        self.assertEqual(harness.run("validate"), 0)
        return harness

    def test_a_ue_that_never_attaches_fails_the_handover_and_is_stopped(self):
        harness = self.harness(attaching={"cp"})
        for step in ("check", "provision", "deploy"):
            self.assertEqual(harness.run(step, **SECRETS), 0)
        self.assertEqual(harness.run("handover"), 1)
        self.assertIn("no report through ho", harness.out.getvalue())
        actions = harness.state_document()["actions"]
        self.assertEqual(actions[-1]["kind"], "stop")
        self.assertEqual(actions[-1]["vim"], "ho")
        self.assertEqual(harness.run("collect"), 1, "the verdict fails")
        self.assertEqual(harness.run("cleanup", **SECRETS), 0)

    def test_leftovers_of_an_earlier_run_stop_the_check(self):
        harness = self.harness()
        harness.lab.namespace["ho"] = True
        self.assertEqual(harness.run("check"), 1)
        self.assertIn("mode cleanup", harness.out.getvalue())

    def test_a_collector_address_that_answers_on_the_lan_stops_the_check(self):
        harness = self.harness(neighbour="10.7.230.214 dev ens3 lladdr 52:54:00:12:34:56 REACHABLE\n")
        self.assertEqual(harness.run("check"), 1)
        self.assertIn("10.7.230.214", harness.out.getvalue())

    def test_the_address_probe_asks_afresh_instead_of_trusting_the_neighbour_cache(self):
        harness = self.harness(neighbour="10.7.230.214 dev ens3 lladdr 52:54:00:12:34:56 STALE\n")
        self.assertEqual(harness.run("check"), 0, harness.out.getvalue())
        probe = harness.calls("ho", "ping")[0][1]
        self.assertLess(probe.index("ip neigh flush to 10.7.230.214"), probe.index("ping "))

    def test_a_upf_that_does_not_forward_stops_the_check_before_any_change(self):
        harness = self.harness(forwarding={"cp": "1", "ho": "0"})
        self.assertEqual(harness.run("check"), 1)
        out = harness.out.getvalue()
        self.assertIn("ho: the UPF does not forward IPv4", out)
        self.assertNotIn("cp: the UPF", out)
        self.assertEqual(harness.lab.applied, {"cp": [], "ho": []})

    def test_an_existing_subscriber_stops_the_provisioning_and_keeps_what_was_created(self):
        harness = self.harness()
        harness.lab.subscribers["ho"].add("imsi-208930000000101")
        self.assertEqual(harness.run("check"), 0)
        self.assertEqual(harness.run("provision", **SECRETS), 1)
        self.assertIn("already exists", harness.out.getvalue())
        self.assertEqual(harness.state_document()["subscribers"], ["cp"])
        self.assertEqual(harness.run("cleanup", **SECRETS), 0)
        self.assertEqual(harness.lab.subscribers, {"cp": set(), "ho": {"imsi-208930000000101"}}, "only what this run created goes")

    def test_missing_secrets_stop_the_provisioning_before_any_change(self):
        harness = self.harness()
        self.assertEqual(harness.run("check"), 0)
        self.assertEqual(harness.run("provision"), 1)
        self.assertIn("UE_KEY", harness.out.getvalue())
        self.assertFalse(harness.calls(containing="python3"))

    def test_cleanup_mode_finds_the_cores_and_removes_everything(self):
        harness = Harness(env={"HM_MODE": "cleanup"})
        self.addCleanup(harness.close)
        harness.lab.namespace.update(cp=True, ho=True)
        harness.lab.subscribers = {"cp": {"imsi-208930000000101"}, "ho": {"imsi-208930000000101"}}
        self.assertEqual(harness.run("validate"), 0)
        self.assertEqual(harness.run("cleanup", **SECRETS), 0, harness.out.getvalue())
        self.assertEqual(harness.lab.namespace, {"cp": False, "ho": False})
        self.assertEqual(harness.lab.subscribers, {"cp": set(), "ho": set()})

    def test_a_bad_input_fails_validation_and_names_it(self):
        harness = Harness(env={"HM_CYCLES": "99"})
        self.addCleanup(harness.close)
        self.assertEqual(harness.run("validate"), 1)
        self.assertIn("cycles", harness.out.getvalue())


class CheckModeTests(unittest.TestCase):
    def harness(self, mode):
        harness = Harness(env={"HM_MODE": mode})
        self.addCleanup(harness.close)
        self.assertEqual(harness.run("validate"), 0)
        self.assertEqual(harness.run("check"), 0, harness.out.getvalue())
        return harness

    def test_check_mode_reports_the_cores_the_plan_and_the_collector_and_changes_nothing(self):
        harness = self.harness("check")
        text = harness.summary.read_text()
        for value in ("| cp |", "| ho |", "10.100.50.249", "10.7.230.220", "10.100.51.250/29", "10.7.230.214/24", "free"):
            self.assertIn(value, text)
        self.assertEqual((harness.evidence / "summary.md").read_text(), text)
        self.assertEqual(harness.lab.applied, {"cp": [], "ho": []})
        self.assertEqual((harness.lab.namespace, harness.lab.subscribers), ({"cp": False, "ho": False}, {"cp": set(), "ho": set()}))

    def test_a_run_leaves_the_job_summary_to_the_collect_step(self):
        self.assertFalse(self.harness("run").summary.exists())


PRESENT = {"HM_SET_" + name: "true" for name in ("PROXY_HOST", "PROXY_PORT", "PROXY_USERNAME", "SSH_PROXY_KEY", "ODIM_KNOWN_HOSTS",
                                                 "CLUSTER_SSH_KEY", "WEBUI_PASSWORD")}


class SettingsTests(unittest.TestCase):
    def check(self, mode="run", **env):
        harness = Harness(env={"HM_MODE": mode})
        self.addCleanup(harness.close)
        self.assertEqual(harness.run("validate"), 0)
        code = harness.run("settings", **dict(dict(PRESENT, UE_KEY=KEY, UE_OPC=OPC), **env))
        return code, harness.out.getvalue(), harness

    def test_a_complete_set_passes_without_reaching_a_cluster(self):
        code, text, harness = self.check()
        self.assertEqual(code, 0, text)
        self.assertIn("settings: all present", text)
        self.assertEqual(harness.lab.calls, [])

    def test_each_missing_setting_is_named(self):
        code, text, _ = self.check(HM_SET_PROXY_HOST="false", HM_SET_CLUSTER_SSH_KEY="false", HM_SET_WEBUI_PASSWORD="")
        self.assertEqual(code, 1)
        for name in ("PROXY_HOST", "CLUSTER_SSH_KEY or CLUSTER_PASSWORD", "WEBUI_PASSWORD"):
            self.assertIn(name, text)
        self.assertNotIn("PROXY_PORT", text)

    def test_a_cluster_password_can_stand_in_for_the_cluster_key(self):
        code, text, _ = self.check(HM_SET_CLUSTER_SSH_KEY="false", HM_SET_CLUSTER_PASSWORD="true")
        self.assertEqual(code, 0, text)

    def test_the_ue_keys_need_32_hexadecimal_digits_and_are_never_printed(self):
        for key, opc in ((KEY[:-1] + "z", OPC), (KEY, OPC + "\n"), (KEY, " " + OPC[1:]), ("", OPC)):
            with self.subTest(key=key, opc=opc):
                code, text, _ = self.check(UE_KEY=key, UE_OPC=opc)
                self.assertEqual(code, 1)
                self.assertIn("32 hexadecimal digits", text)
                self.assertFalse(KEY[:20] in text or OPC[:20] in text, "a key reached the log")

    def test_the_libvirt_hop_needs_all_three_settings_or_none(self):
        code, text, _ = self.check(HM_SET_QEMU_HOST="true", HM_SET_QEMU_USERNAME="true")
        self.assertEqual(code, 1)
        self.assertIn("QEMU_SSH_KEY", text)
        code, text, _ = self.check(HM_SET_QEMU_HOST="true", HM_SET_QEMU_USERNAME="true", HM_SET_QEMU_SSH_KEY="true")
        self.assertEqual(code, 0, text)
        self.assertIn("through the libvirt host", text)

    def test_cleanup_needs_the_webui_password_but_not_the_ue_keys(self):
        code, text, _ = self.check(mode="cleanup", UE_KEY="", UE_OPC="")
        self.assertEqual(code, 0, text)
        code, text, _ = self.check(mode="cleanup", UE_KEY="", UE_OPC="", HM_SET_WEBUI_PASSWORD="false")
        self.assertEqual(code, 1)
        self.assertIn("WEBUI_PASSWORD", text)


if __name__ == "__main__":
    unittest.main()
