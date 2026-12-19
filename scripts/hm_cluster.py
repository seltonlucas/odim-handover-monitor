"""Run commands on a cluster VM over SSH (the host aliases come from the workflow's SSH configuration)."""
import json
import os
import shlex
import subprocess

KUBECTL = "sudo -n microk8s kubectl"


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
    def __init__(self, name, alias, run=subprocess.run, env=None):
        self.name = name
        self.alias = alias
        self.run = run
        self.env = os.environ if env is None else env

    def sh(self, command, input=None, timeout=60, check=True):
        """Run one shell command on the VM. Data for the command goes on stdin, never on the command line."""
        try:
            result = self.run(ssh_command(self.alias, self.env) + [command], input=input, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RemoteError("%s: no answer within %d s: %s" % (self.name, timeout, short(command))) from None
        if check and result.returncode != 0:
            raise RemoteError("%s: exit %d: %s: %s" % (self.name, result.returncode, short(command), (result.stderr or "").strip()[-300:]))
        return result

    def kubectl(self, *args, input=None, timeout=60, check=True):
        return self.sh(KUBECTL + " " + " ".join(shlex.quote(arg) for arg in args), input=input, timeout=timeout, check=check)

    def get_json(self, *args, timeout=60):
        return json.loads(self.kubectl("--request-timeout=30s", *args, "-o", "json", timeout=timeout).stdout)
