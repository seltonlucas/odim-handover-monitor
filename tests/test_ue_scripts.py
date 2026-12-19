import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UE = ROOT / "ue"

# Stand-ins for UERANSIM, ip and curl. The fake nr-ue "creates" uesimtun0 (a marker file) and dies on SIGTERM unless
# IGNORE_TERM is set; the fake nr-cli switches it off on "deregister switch-off" unless CLI_SILENT is set.
FAKE_NR_UE = """#!/bin/bash
echo $$ > "$STATE/nr-ue.pid"
echo "fake nr-ue $*"
printf '10.1.0.7' > "$STATE/uesimtun0"
trap 'rm -f "$STATE/uesimtun0"; exit 0' TERM
if [ -n "${IGNORE_TERM:-}" ]; then trap '' TERM; fi
while true; do sleep 0.1; done
"""
FAKE_NR_CLI = """#!/bin/bash
echo "$*" >> "$STATE/nr-cli.log"
if [ "$3" = "deregister switch-off" ] && [ -z "${CLI_SILENT:-}" ]; then
  kill -TERM "$(cat "$STATE/nr-ue.pid")" 2>/dev/null
  echo "De-registration procedure started"
fi
"""
FAKE_IP = """#!/bin/bash
[ -f "$STATE/uesimtun0" ] || exit 1
if [ -f "$STATE/nr-ue.pid" ]; then
  pid=$(cat "$STATE/nr-ue.pid")
  { [ -r "/proc/$pid/status" ] && ! grep -q '^State:.*Z' "/proc/$pid/status"; } || exit 1
fi
case "$*" in
  *addr*) echo "5: uesimtun0    inet $(cat "$STATE/uesimtun0")/32 scope global uesimtun0\\       valid_lft forever preferred_lft forever" ;;
  *link*) echo "5: uesimtun0: <POINTOPOINT,UP,LOWER_UP> mtu 1400" ;;
esac
"""
FAKE_CURL = """#!/bin/bash
echo "$*" >> "$STATE/curl.log"
exit "$(cat "$STATE/curl.exit" 2>/dev/null || echo 0)"
"""


def alive(pid):
    try:
        status = Path("/proc/%d/status" % pid).read_text()
    except OSError:
        return False
    return "\nState:\tZ" not in status


class UeScriptTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("bash"):
            self.skipTest("needs bash")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        base = Path(self.directory.name)
        self.state = base / "state"
        self.state.mkdir()
        tools = base / "bin"
        tools.mkdir()
        for name, text in (("nr-ue", FAKE_NR_UE), ("nr-cli", FAKE_NR_CLI), ("ip", FAKE_IP), ("curl", FAKE_CURL)):
            (tools / name).write_text(text)
            (tools / name).chmod(0o755)
        (base / "tun").write_text("")
        self.log = base / "pod.log"
        self.env = dict(os.environ, PATH="%s:%s" % (tools, os.environ["PATH"]), STATE=str(self.state), UERANSIM_DIR=str(tools),
                        HM_LOG=str(self.log), PIDFILE=str(base / "nr-ue.pid"), TUN_DEVICE=str(base / "tun"),
                        UE_CONFIG="/hm/config/ue.yaml", IMSI="imsi-208930000000101", VIM="cp",
                        COLLECTOR_URL="http://10.7.230.214:8080", REPORT_INTERVAL_MS="100")
        self.addCleanup(self.kill_fake_ue)

    def kill_fake_ue(self):
        pidfile = self.state / "nr-ue.pid"
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), 9)
            except (OSError, ValueError):
                pass

    def run_script(self, name, timeout=20, **extra):
        return subprocess.run(["bash", str(UE / name)], env=dict(self.env, **extra), capture_output=True, text=True, timeout=timeout)

    def curl_calls(self):
        path = self.state / "curl.log"
        return path.read_text().splitlines() if path.exists() else []

    def test_the_agent_stays_quiet_without_a_session(self):
        result = self.run_script("agent.sh", HM_AGENT_ROUNDS="3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.curl_calls(), [])
        self.assertEqual(result.stdout.count("no session"), 1, "a state is printed when it changes, not every round")

    def test_the_agent_reports_through_the_session_with_a_rising_sequence(self):
        (self.state / "uesimtun0").write_text("10.1.0.7")
        result = self.run_script("agent.sh", HM_AGENT_ROUNDS="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.curl_calls()
        self.assertEqual(len(calls), 2)
        for seq, call in enumerate(calls, 1):
            self.assertIn("--interface uesimtun0", call)
            self.assertIn("http://10.7.230.214:8080/report?imsi=imsi-208930000000101&ue_ip=10.1.0.7&vim=cp&seq=%d&ue_time=" % seq, call)
        self.assertEqual(result.stdout.count("reporting 10.1.0.7"), 1)

    def test_a_refused_report_is_shown(self):
        (self.state / "uesimtun0").write_text("10.1.0.7")
        (self.state / "curl.exit").write_text("7")
        result = self.run_script("agent.sh", HM_AGENT_ROUNDS="1")
        self.assertIn("report failed 10.1.0.7", result.stdout)

    def test_start_returns_at_once_and_leaves_one_nr_ue_running(self):
        began = time.monotonic()
        result = self.run_script("start.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - began, 5)
        for _ in range(50):
            if (self.state / "nr-ue.pid").exists():
                break
            time.sleep(0.1)
        pid = int((self.state / "nr-ue.pid").read_text())
        self.assertTrue(alive(pid))
        self.assertIn("already runs", self.run_script("start.sh").stdout)
        self.assertEqual(int((self.state / "nr-ue.pid").read_text()), pid, "a second start must not start a second UE")
        log = self.log.read_text()
        self.assertRegex(log, r"HM start [0-9]{13}")
        self.assertIn("fake nr-ue -c /hm/config/ue.yaml", log)

    def test_stop_deregisters_then_waits_until_the_ue_and_its_interface_are_gone(self):
        self.run_script("start.sh")
        time.sleep(0.5)
        pid = int((self.state / "nr-ue.pid").read_text())
        result = self.run_script("stop.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.state / "nr-cli.log").read_text().splitlines(), ["imsi-208930000000101 -e deregister switch-off"])
        self.assertFalse(alive(pid))
        self.assertFalse(Path(self.env["PIDFILE"]).exists())
        self.assertNotEqual(subprocess.run(["ip", "link", "show", "uesimtun0"], env=self.env).returncode, 0)
        self.assertRegex(self.log.read_text(), r"HM stop [0-9]{13}[\s\S]*HM stopped [0-9]{13}")

    def test_stop_kills_a_ue_that_ignores_the_deregistration(self):
        self.run_script("start.sh", IGNORE_TERM="1")
        time.sleep(0.5)
        pid = int((self.state / "nr-ue.pid").read_text())
        result = self.run_script("stop.sh", CLI_SILENT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(alive(pid))

    def test_stop_without_a_running_ue_does_nothing(self):
        result = self.run_script("stop.sh")
        self.assertEqual(result.returncode, 0)
        self.assertIn("does not run", result.stdout)
        self.assertFalse((self.state / "nr-cli.log").exists())


if __name__ == "__main__":
    unittest.main()
