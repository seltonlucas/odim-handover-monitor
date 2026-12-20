import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
CONTEXT = '"$RUNNER_TEMP/hm-context.json"'
STATE = '"$RUNNER_TEMP/hm-state.json"'


def load(name):
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    if True in document:  # YAML 1.1 reads the key "on" as a boolean
        document["on"] = document.pop(True)
    return document


def steps():
    return load("handover.yaml")["jobs"]["handover"]["steps"]


def step(name):
    found = [item for item in steps() if item.get("name") == name]
    assert len(found) == 1, "expected one step named %r, found %d" % (name, len(found))
    return found[0]


VALUE = re.compile(r"^\$\{\{ (?:vars\.[A-Z0-9_]+ \|\| )?secrets\.([A-Z0-9_]+) \}\}$")
PRESENCE = re.compile(r"^\$\{\{ (?:vars\.([A-Z0-9_]+) != '' \|\| )?secrets\.([A-Z0-9_]+) != '' \}\}$")


def secrets_of(item):
    """The secrets whose values reach a step. A presence test hands the step a boolean, never the value."""
    names = set()
    for value in (item.get("env") or {}).values():
        text = str(value)
        if "secrets." not in text or PRESENCE.match(text):
            continue
        match = VALUE.match(text)
        assert match, "a secret used in an unexpected form: " + text
        names.add(match.group(1))
    return names


def runs_in(item, mode, keep=False):
    """Whether a step runs for a mode, reading its condition with the job's status functions true."""
    condition = str(item.get("if", "success()")).replace("${{", "").replace("}}", "")
    condition = re.sub(r"env\.[A-Z_]+ == ''", "True", condition)
    for old, new in (("always()", "True"), ("!cancelled()", "True"), ("success()", "True"), ("inputs.mode", repr(mode)),
                     ("!inputs.keep_resources", repr(not keep)), ("&&", " and "), ("||", " or ")):
        condition = condition.replace(old, new)
    assert "!" not in condition.replace("!=", ""), condition
    return eval(condition, {"__builtins__": {}})


MONITOR_STEPS = {"Validate the inputs": "validate", "Check the settings": "settings", "Check the clusters": "check",
                 "Add the subscriber": "provision",
                 "Deploy the monitor": "deploy", "Run the handover": "handover", "Collect the evidence": "collect",
                 "Remove the test resources": "cleanup"}


class HandoverWorkflowTests(unittest.TestCase):
    def test_it_is_started_by_hand_with_the_documented_inputs(self):
        workflow = load("handover.yaml")
        self.assertEqual(workflow["name"], "Monitor handover")
        self.assertEqual(list(workflow["on"]), ["workflow_dispatch"])
        inputs = workflow["on"]["workflow_dispatch"]["inputs"]
        shape = {name: (spec["type"], spec.get("required", False), spec.get("default")) for name, spec in inputs.items()}
        self.assertEqual(shape, {
            "mode": ("choice", True, "run"), "vim_a": ("string", True, None), "vim_b": ("string", True, None),
            "collector_address": ("string", False, "10.7.230.203/24"), "imsi": ("string", False, "imsi-208930000000101"),
            "cycles": ("number", False, 2), "dwell_s": ("number", False, 30), "keep_resources": ("boolean", False, False),
            "cluster_user": ("string", False, "packer"), "experiment_id": ("string", False, None)})
        self.assertEqual(inputs["mode"]["options"], ["run", "check", "cleanup"])

    def test_the_job_is_read_only_bounded_and_never_runs_twice_at_once(self):
        workflow = load("handover.yaml")
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(workflow["defaults"], {"run": {"shell": "bash"}})
        self.assertEqual(workflow["concurrency"], {"group": "handover-monitor", "cancel-in-progress": False})
        job = workflow["jobs"]["handover"]
        self.assertEqual((job["runs-on"], job["timeout-minutes"]), ("ubuntu-latest", 60))
        self.assertNotIn("env", job, "secrets go to the steps that need them, never to the whole job")

    def test_each_monitor_step_runs_its_subcommand_with_the_shared_files(self):
        for name, subcommand in MONITOR_STEPS.items():
            script = " ".join(step(name)["run"].split())
            self.assertIn("python3 -m scripts.hm_run %s --context %s --state %s --evidence evidence" % (subcommand, CONTEXT, STATE), script, name)

    def test_run_scripts_read_values_from_the_environment_never_from_expressions(self):
        for item in steps():
            self.assertNotIn("${{", item.get("run", ""), item["name"])

    def test_each_secret_reaches_only_the_steps_that_use_it(self):
        expected = {"Add the subscriber": {"UE_KEY", "UE_OPC", "WEBUI_PASSWORD", "CLUSTER_PASSWORD"},
                    "Deploy the monitor": {"UE_KEY", "UE_OPC", "CLUSTER_PASSWORD"},
                    "Remove the test resources": {"WEBUI_PASSWORD", "CLUSTER_PASSWORD"},
                    "Check the settings": {"UE_KEY", "UE_OPC"},
                    "Check the clusters": {"CLUSTER_PASSWORD"}, "Run the handover": {"CLUSTER_PASSWORD"},
                    "Collect the evidence": {"CLUSTER_PASSWORD"},
                    "Configure SSH": {"PROXY_USERNAME", "SSH_PROXY_KEY", "PROXY_HOST", "PROXY_PORT", "QEMU_USERNAME", "QEMU_HOST",
                                      "QEMU_SSH_KEY", "CLUSTER_SSH_KEY", "ODIM_KNOWN_HOSTS"}}
        for item in steps():
            self.assertEqual(secrets_of(item), expected.get(item["name"], set()), item["name"])

    def test_the_settings_step_tests_every_other_setting_for_presence_only(self):
        tested = {}
        for key, value in step("Check the settings")["env"].items():
            match = PRESENCE.match(str(value))
            if match:
                self.assertEqual(key, "HM_SET_" + match.group(2))
                self.assertIn(match.group(1), (None, match.group(2)))
                tested[match.group(2)] = value
        used = set().union(*(secrets_of(item) for item in steps() if item["name"] != "Check the settings"))
        self.assertEqual(set(tested), used - {"UE_KEY", "UE_OPC"}, "a secret the run uses is not checked")
        self.assertEqual(tested["ODIM_KNOWN_HOSTS"], "${{ vars.ODIM_KNOWN_HOSTS != '' || secrets.ODIM_KNOWN_HOSTS != '' }}")
        self.assertNotIn("if", step("Check the settings"), "every mode needs its settings")

    def test_the_jump_hosts_are_pinned_before_any_key_is_written(self):
        configure = step("Configure SSH")
        self.assertEqual(configure["env"]["KNOWN_HOSTS"], "${{ vars.ODIM_KNOWN_HOSTS || secrets.ODIM_KNOWN_HOSTS }}")
        script = configure["run"]
        self.assertLess(script.index('if [ -z "$KNOWN_HOSTS" ]'), script.index('save "$SSH_KEY"'))
        self.assertEqual(script.count("StrictHostKeyChecking yes"), 2, "the proxy and the libvirt host")
        self.assertIn("StrictHostKeyChecking accept-new", script)
        self.assertIn("UserKnownHostsFile ~/.ssh/known_hosts_cluster", script)
        for forbidden in ("StrictHostKeyChecking no", "UserKnownHostsFile /dev/null", "curl -k", "--insecure"):
            self.assertNotIn(forbidden, script)

    def configure_ssh(self, home, pasted):
        """Runs the SSH step with every multi-line setting as pasted; returns the folder it wrote."""
        env = {"PATH": os.environ["PATH"], "HOME": home, "GITHUB_ENV": os.path.join(home, "github.env"),
               "KNOWN_HOSTS": pasted, "SSH_KEY": pasted, "QEMU_KEY": pasted, "CLUSTER_SSH_KEY": pasted,
               "SSH_USER": "ci", "SSH_HOST": "jump.example.invalid", "SSH_PORT": "65222", "QEMU_HOST": "192.0.2.20",
               "QEMU_USER": "libvirt", "HM_VIM_A_IP": "192.0.2.104", "HM_VIM_B_IP": "192.0.2.106", "HM_CLUSTER_USER": "packer"}
        subprocess.run(["bash", "-e", "-c", step("Configure SSH")["run"]], env=env, check=True)
        return Path(home) / ".ssh"

    def test_the_ssh_files_drop_the_carriage_returns_of_a_pasted_value(self):
        """The settings page can keep CRLF line ends, and ssh cannot load a key written with them."""
        lines = ["first line", "second line", "third line"]
        with tempfile.TemporaryDirectory() as home:
            folder = self.configure_ssh(home, "\r\n".join(lines) + "\r\n")
            for name in ("known_hosts", "proxy.key", "qemu.key", "cluster.key"):
                data = (folder / name).read_bytes()
                self.assertNotIn(b"\r", data, name)
                self.assertEqual([line for line in data.decode().split("\n") if line], lines, name)
                self.assertEqual((folder / name).stat().st_mode & 0o777, 0o600, name)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_ssh_loads_a_key_pasted_with_crlf_line_ends(self):
        with tempfile.TemporaryDirectory() as home:
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", os.path.join(home, "pasted")],
                           check=True)
            key = Path(home, "pasted").read_text(encoding="utf-8")
            folder = self.configure_ssh(home, key.replace("\n", "\r\n"))
            for name in ("proxy.key", "qemu.key", "cluster.key"):
                loaded = subprocess.run(["ssh-keygen", "-y", "-f", str(folder / name)], capture_output=True, text=True)
                self.assertEqual(loaded.returncode, 0, name + ": " + loaded.stderr.strip())

    def test_check_mode_runs_only_steps_that_change_nothing(self):
        self.assertEqual([item["name"] for item in steps() if runs_in(item, "check")],
                         ["Check out the repository", "Validate the inputs", "Check the settings", "Configure SSH", "Install sshpass",
                          "Check the clusters", "Upload the evidence"])

    def test_cleanup_mode_runs_only_the_removal(self):
        self.assertEqual([item["name"] for item in steps() if runs_in(item, "cleanup")],
                         ["Check out the repository", "Validate the inputs", "Check the settings", "Configure SSH", "Install sshpass",
                          "Remove the test resources", "Upload the evidence"])

    def test_a_run_runs_every_step_and_keeps_the_resources_on_request(self):
        everything = [item["name"] for item in steps()]
        self.assertEqual([item["name"] for item in steps() if runs_in(item, "run")], everything)
        kept = [item["name"] for item in steps() if runs_in(item, "run", keep=True)]
        self.assertEqual(kept, [name for name in everything if name != "Remove the test resources"])

    def test_the_evidence_is_collected_and_the_resources_removed_after_a_failure_too(self):
        self.assertEqual(step("Collect the evidence")["if"], "${{ !cancelled() && inputs.mode == 'run' }}")
        self.assertEqual(step("Remove the test resources")["if"],
                         "${{ always() && (inputs.mode == 'cleanup' || (inputs.mode == 'run' && !inputs.keep_resources)) }}")
        upload = step("Upload the evidence")
        self.assertEqual((upload["if"], upload["uses"]), ("always()", "actions/upload-artifact@v4"))
        self.assertEqual(upload["with"], {"name": "handover-${{ github.run_id }}-${{ github.run_attempt }}", "path": "evidence/",
                                          "retention-days": 90, "if-no-files-found": "warn"})

    def test_the_step_order_follows_the_experiment(self):
        self.assertEqual([item["name"] for item in steps()],
                         ["Check out the repository", "Validate the inputs", "Check the settings", "Configure SSH", "Install sshpass",
                          "Check the clusters",
                          "Add the subscriber", "Deploy the monitor", "Run the handover", "Collect the evidence",
                          "Remove the test resources", "Upload the evidence"])


class AllWorkflowsTests(unittest.TestCase):
    PROPER_NOUNS = {"SSH", "UE", "Kubernetes", "PyYAML"}

    def test_names_are_plain_sentence_case(self):
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            for job in load(path.name)["jobs"].values():
                for item in job["steps"]:
                    self.assertRegex(item["name"], r"^[A-Z][a-z]+( [A-Za-z0-9]+)*$", path.name)
                    for word in item["name"].split()[1:]:
                        self.assertFalse(word[0].isupper() and not word.isupper() and word not in self.PROPER_NOUNS, item["name"])

    def test_every_workflow_runs_bash_and_no_step_overrides_it(self):
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            workflow = load(path.name)
            self.assertEqual(workflow.get("defaults"), {"run": {"shell": "bash"}}, path.name)
            for job in workflow["jobs"].values():
                for item in job["steps"]:
                    self.assertNotIn("shell", item, item["name"])

    def test_the_offline_tests_gate_every_change_and_the_linter_is_pinned(self):
        workflow = load("tests.yaml")
        self.assertEqual(workflow["on"], {"pull_request": {"branches": ["main"]}, "push": {"branches": ["main"]}, "workflow_dispatch": None})
        job = next(iter(workflow["jobs"].values()))
        lint = next(item for item in job["steps"] if item["name"] == "Lint the workflows")
        self.assertEqual(lint["env"]["ACTIONLINT_VERSION"], "1.7.12")
        self.assertRegex(lint["env"]["ACTIONLINT_SHA256"], r"^[0-9a-f]{64}$")
        self.assertIn("sha256sum --check", lint["run"])
        self.assertTrue(any(item.get("run") == "python3 -m unittest discover -s tests -v" for item in job["steps"]))


if __name__ == "__main__":
    unittest.main()
