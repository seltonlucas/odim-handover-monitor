"""Run commands on a cluster VM over SSH (the host aliases come from the workflow's SSH configuration)."""
import json
import os
import shlex
import subprocess
import time

KUBECTL = "sudo -n microk8s kubectl"
ATTEMPTS = 3
RETRY_WAIT_S = 5
# ssh exits 255 with one of these when a hop drops the connection before the command starts.
CONNECTION_LOST = ("during banner exchange", "kex_exchange_identification", "Connection closed by", "Connection reset by",
                   "Connection timed out", "Connection refused", "channel 0: open failed")


class RemoteError(Exception):
    pass


def ssh_command(alias, env):
    """The ssh call for this host: the cluster key when the workflow wrote one, else the password through sshpass."""
    if env.get("ODIM_SSH_IDENTITY"):
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-i", env["ODIM_SSH_IDENTITY"], alias]
    if env.get("SSHPASS"):
        return ["sshpass", "-e", "ssh", "-o", "ConnectTimeout=15", "-o", "NumberOfPasswordPrompts=1", alias]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", alias]


def short(command, limit=120):
    return command if len(command) <= limit else command[:limit] + "..."


class Cluster:
    def __init__(self, name, alias, run=subprocess.run, env=None, sleep=time.sleep):
        self.name = name
        self.alias = alias
        self.run = run
        self.env = os.environ if env is None else env
        self.sleep = sleep

    def sh(self, command, input=None, timeout=60, check=True):
        """Run one shell command on the VM. Data for the command goes on stdin, never on the command line. A connection
        a hop dropped before the command started is tried again: the command never ran."""
        for attempt in range(1, ATTEMPTS + 1):
            try:
                result = self.run(ssh_command(self.alias, self.env) + [command], input=input, capture_output=True, text=True,
                                  timeout=timeout)
            except subprocess.TimeoutExpired:
                raise RemoteError("%s: no answer within %d s: %s" % (self.name, timeout, short(command))) from None
            lost = result.returncode == 255 and any(text in (result.stderr or "") for text in CONNECTION_LOST)
            if not lost or attempt == ATTEMPTS:
                break
            self.sleep(RETRY_WAIT_S)
        if check and result.returncode != 0:
            raise RemoteError("%s: exit %d: %s: %s" % (self.name, result.returncode, short(command), (result.stderr or "").strip()[-300:]))
        return result

    def kubectl(self, *args, input=None, timeout=60, check=True):
        return self.sh(KUBECTL + " " + " ".join(shlex.quote(arg) for arg in args), input=input, timeout=timeout, check=check)

    def get_json(self, *args, timeout=60):
        return json.loads(self.kubectl("--request-timeout=30s", *args, "-o", "json", timeout=timeout).stdout)
