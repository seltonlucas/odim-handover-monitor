import subprocess
import unittest

from scripts import hm_cluster


class Recorder:
    def __init__(self, returncode=0, stdout="", stderr="", raise_timeout=False):
        self.calls = []
        self.result = subprocess.CompletedProcess([], returncode, stdout, stderr)
        self.raise_timeout = raise_timeout

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.raise_timeout:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return self.result


class Sequence(Recorder):
    """Answers each call with the next result."""

    def __init__(self, results):
        super().__init__()
        self.results = list(results)

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.results.pop(0)


class SshCommandTests(unittest.TestCase):
    def test_a_key_is_preferred_then_a_password_then_the_agent(self):
        self.assertEqual(hm_cluster.ssh_command("vim-a", {"ODIM_SSH_IDENTITY": "/k", "SSHPASS": "x"}),
                         ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-i", "/k", "vim-a"])
        self.assertEqual(hm_cluster.ssh_command("vim-a", {"SSHPASS": "x"}),
                         ["sshpass", "-e", "ssh", "-o", "ConnectTimeout=15", "-o", "NumberOfPasswordPrompts=1", "vim-a"])
        self.assertEqual(hm_cluster.ssh_command("vim-a", {}), ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "vim-a"])


class ClusterTests(unittest.TestCase):
    def test_kubectl_quotes_every_argument_and_passes_stdin(self):
        run = Recorder(stdout="ok")
        cluster = hm_cluster.Cluster("cp", "vim-a", run=run, env={})
        result = cluster.kubectl("-n", "handover-monitor", "exec", "deployment/hm-ue", "--", "bash", "-c", "echo $HOME; id", input="data")
        argv, kwargs = run.calls[0]
        self.assertEqual(argv[-1], "sudo -n microk8s kubectl -n handover-monitor exec deployment/hm-ue -- bash -c 'echo $HOME; id'")
        self.assertEqual((kwargs["input"], kwargs["text"], result.stdout), ("data", True, "ok"))

    def test_a_failed_command_names_the_cluster_and_keeps_the_end_of_stderr(self):
        cluster = hm_cluster.Cluster("ho", "vim-b", run=Recorder(returncode=1, stderr="x" * 500 + "Error from server (NotFound)"), env={})
        with self.assertRaisesRegex(hm_cluster.RemoteError, r"^ho: exit 1: .*NotFound"):
            cluster.kubectl("get", "pods")
        self.assertEqual(cluster.kubectl("get", "pods", check=False).returncode, 1)

    def test_a_silent_host_is_an_error_not_a_hang(self):
        cluster = hm_cluster.Cluster("cp", "vim-a", run=Recorder(raise_timeout=True), env={})
        with self.assertRaisesRegex(hm_cluster.RemoteError, "no answer within 7 s"):
            cluster.sh("true", timeout=7)

    def test_a_connection_lost_before_the_command_started_is_tried_again(self):
        """The runner reaches the VMs through two jump hosts, and a hop sometimes drops a new connection before the SSH
        banner. The command never ran then, so trying again is safe."""
        lost = subprocess.CompletedProcess([], 255, "", "Connection timed out during banner exchange\r\nConnection to UNKNOWN port 65535 timed out")
        run = Sequence([lost, lost, subprocess.CompletedProcess([], 0, "ok", "")])
        waits = []
        cluster = hm_cluster.Cluster("cp", "vim-a", run=run, env={}, sleep=waits.append)
        self.assertEqual(cluster.sh("true").stdout, "ok")
        self.assertEqual((len(run.calls), waits), (3, [5, 5]))

    def test_the_retries_end_and_the_last_error_is_reported(self):
        lost = subprocess.CompletedProcess([], 255, "", "kex_exchange_identification: Connection closed by remote host")
        run = Sequence([lost] * 5)
        cluster = hm_cluster.Cluster("cp", "vim-a", run=run, env={}, sleep=lambda seconds: None)
        with self.assertRaisesRegex(hm_cluster.RemoteError, "^cp: exit 255: .*kex_exchange_identification"):
            cluster.sh("true")
        self.assertEqual(len(run.calls), 3)

    def test_a_command_that_ran_is_never_repeated(self):
        for result in (subprocess.CompletedProcess([], 255, "", "error: exit status 255 from the command itself"),
                       subprocess.CompletedProcess([], 1, "", "Connection timed out during banner exchange")):
            with self.subTest(stderr=result.stderr):
                run = Sequence([result, subprocess.CompletedProcess([], 0, "ok", "")])
                cluster = hm_cluster.Cluster("cp", "vim-a", run=run, env={}, sleep=lambda seconds: None)
                self.assertEqual(cluster.sh("apply", check=False).returncode, result.returncode)
                self.assertEqual(len(run.calls), 1)

    def test_get_json_bounds_the_request_and_parses_the_answer(self):
        run = Recorder(stdout='{"items": []}')
        cluster = hm_cluster.Cluster("cp", "vim-a", run=run, env={})
        self.assertEqual(cluster.get_json("get", "pods", "-A"), {"items": []})
        self.assertIn("--request-timeout=30s get pods -A -o json", run.calls[0][0][-1])


if __name__ == "__main__":
    unittest.main()
