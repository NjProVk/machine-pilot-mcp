"""Servers over a real `ssh` and a real `sshd`, which runs for this test on 127.0.0.1 with keys of its own."""

import asyncio
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import machine_pilot_device as device
import pytest
from bench import until
from helpers import eventually, python
from standin import free_port

from machine_pilot.hub import agent, ssh

SSHD = shutil.which("sshd") or "/usr/sbin/sshd"
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(sys.platform == "win32" or not Path(SSHD).exists(), reason="there is no sshd here"),
]


def keygen(path, *arguments):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", *arguments, "-f", str(path)], check=True)
    return Path(f"{path}.pub").read_text().split()[:2]


class Server:
    """A private sshd, and an ssh configuration that knows it under a few names."""

    def __init__(self, folder):
        self.folder = folder
        folder.mkdir(mode=0o700)
        self.home = folder / "home"
        self.home.mkdir()
        tcp, udp = free_port()
        self.port = tcp.getsockname()[1]
        tcp.close()
        udp.close()
        host_key, client = keygen(folder / "host"), keygen(folder / "client")
        keygen(folder / "stranger")
        (folder / "authorized").write_text(" ".join(client) + "\n")
        (folder / "known").write_text(f"[127.0.0.1]:{self.port} {' '.join(host_key)}\n")
        (folder / "sshd_config").write_text(
            f"Port {self.port}\nListenAddress 127.0.0.1\nHostKey {folder}/host\nPidFile {folder}/pid\n"
            f"AuthorizedKeysFile {folder}/authorized\nUsePAM no\nPasswordAuthentication no\nStrictModes no\n"
            f"SetEnv HOME={self.home} MACHINE_PILOT_HOME={self.home}/.machine-pilot\n"
        )
        user = f"HostName 127.0.0.1\n Port {self.port}\n UserKnownHostsFile {folder}/known\n IdentitiesOnly yes\n"
        (folder / "config").write_text(
            f"Host web1 jump\n {user} IdentityFile {folder}/client\n"
            f"Host behind\n {user} IdentityFile {folder}/client\n ProxyJump jump\n"
            f"Host nokey\n {user} IdentityFile {folder}/stranger\n"
            f"Host byagent\n HostName 127.0.0.1\n Port {self.port}\n UserKnownHostsFile {folder}/known\n"
            " IdentityFile none\n"
            f"Host stranger\n HostName 127.0.0.1\n Port {self.port}\n UserKnownHostsFile {folder}/nobody\n"
            f" IdentityFile {folder}/client\n"
        )
        # The hub has no option for another configuration file, and needs none outside of a test.
        self.ssh = folder / "ssh"
        self.ssh.write_text(f'#!/bin/sh\nexec {shutil.which("ssh")} -F {folder}/config "$@"\n')
        self.ssh.chmod(0o755)
        self.process = subprocess.Popen([SSHD, "-D", "-f", str(folder / "sshd_config"), "-E", str(folder / "log")])
        assert eventually((folder / "pid").exists), (folder / "log").read_text()

    def sessions(self):
        """The processes of sshd that carry a session now."""
        found = subprocess.run(["pgrep", "-P", str(self.process.pid)], capture_output=True, text=True, check=False)
        return [int(pid) for pid in found.stdout.split()]

    def close(self):
        device.JobStore(self.home / ".machine-pilot" / "device" / "jobs").stop_all()
        for pid in self.sessions():
            os.kill(pid, signal.SIGKILL)
        self.process.terminate()
        self.process.wait(10)


@pytest.fixture
def server(tmp_path, hub, monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.machines.RETRY_FIRST", 0.2)
    monkeypatch.setattr(agent, "ask_system", lambda: "")
    monkeypatch.delenv(agent.VARIABLE, raising=False)
    made = Server(tmp_path / "sshd")
    hub.config.ssh = str(made.ssh)
    yield made
    made.close()


def text_of(result):
    return "".join(piece["text"] for piece in result["outputs"][0]["pieces"])


async def test_a_server_is_added_used_and_left_clean(hub, server):
    row = await hub.add_server("web1", by="test")
    assert row.info["system"] and "write" in row.allows and row.start == "sh" and not hub.network.is_open
    result = await hub.calls.run("echo $((6 * 7)); echo err >&2; exit 3", ["web1"], wait=30)
    assert text_of(result) == "42\nerr\n" and result["parts"][0]["exit_code"] == 3
    assert [path.name for path in server.home.iterdir()] == [".machine-pilot"]
    await hub.remove(row.id, by="test", clean=True)
    assert list(server.home.iterdir()) == []
    await until(lambda: not server.sessions())  # nothing stays behind there


async def test_files_go_to_a_server_and_from_it_to_another(hub, server):
    await hub.add_server("web1", by="test")
    await hub.add_server("behind", by="test")
    await hub.files.write(["web1"], "conf/app", content="port = 80\n")
    await hub.files.write(["web1"], "conf/app", edits=[("80", "8080")])
    read = await hub.files.read(["all"], "conf/app")  # the two are one computer
    assert [one["text"] for one in read["shown"]] == ["port = 8080\n"]
    (server.home / "conf" / "big").write_bytes(os.urandom(3 << 20))
    copied = await hub.calls.copy("web1", "conf", ["behind"], "copy", wait=60)
    assert copied["parts"][0]["exit_code"] == 0 and copied["files"] == 2
    assert (server.home / "copy" / "big").read_bytes() == (server.home / "conf" / "big").read_bytes()


async def test_a_jump_host_of_the_users_configuration_is_used(hub, server):
    await hub.add_server("behind", by="test")
    assert text_of(await hub.calls.run("echo hello", ["behind"], wait=30)) == "hello\n"
    assert len(server.sessions()) == 2


async def test_a_connection_that_is_killed_neither_loses_nor_repeats_a_command(hub, server, tmp_path):
    await hub.add_server("web1", by="test")
    count = tmp_path / "count"
    command = python(f"import time; open({str(count)!r}, 'a').write('x'); time.sleep(3); print('done')")
    asking = asyncio.create_task(hub.calls.run(command, ["web1"], wait=40))
    await until(count.exists)
    for pid in server.sessions():
        os.kill(pid, signal.SIGKILL)
    assert text_of(await asking) == "done\n" and count.read_text() == "x"


async def test_a_noisy_shell(hub, server):
    # bash reads ~/.bashrc when sshd starts it.
    (server.home / ".bashrc").write_text("echo Welcome; printf 'no end of line'\n")
    await hub.add_server("web1", by="test")
    assert text_of(await hub.calls.run("echo hello", ["web1"], wait=30)).endswith("hello\n")


async def test_ssh_keeps_all_its_checks(hub, server):
    with pytest.raises(ssh.Unreachable, match=r"does not know stranger.*by hand.*ssh stranger"):
        await hub.add_server("stranger", by="test")
    assert not (server.folder / "nobody").exists()  # and nothing was written down as known
    with pytest.raises(ssh.Unreachable, match=r"Permission denied.*No ssh agent was found.*IdentityAgent"):
        await hub.add_server("nokey", by="test")
    other = " ".join((server.folder / "stranger.pub").read_text().split()[:2])
    (server.folder / "known").write_text(f"[127.0.0.1]:{server.port} {other}\n")
    with pytest.raises(ssh.Unreachable, match=r"key of web1 has changed"):
        await hub.add_server("web1", by="test")


@pytest.mark.parametrize("way", ["environment", "terminal", "system"])
async def test_a_key_that_only_the_agent_has(hub, server, monkeypatch, way):
    path = f"/tmp/mp-agent-{os.getpid()}"
    running = subprocess.Popen(["ssh-agent", "-D", "-a", path], stdout=subprocess.DEVNULL)
    try:
        assert eventually(lambda: agent.alive(path))
        subprocess.run(
            ["ssh-add", "-q", str(server.folder / "client")], env={**os.environ, agent.VARIABLE: path}, check=True
        )
        with pytest.raises(ssh.Unreachable, match="Permission denied"):
            await hub.add_server("byagent", by="test")
        if way == "environment":
            monkeypatch.setenv(agent.VARIABLE, path)
        elif way == "terminal":
            hub.ssh.hear_of_agent(path)
        else:
            monkeypatch.setattr(agent, "ask_system", lambda: path)
        await hub.add_server("byagent", by="test")
        assert (
            text_of(await hub.calls.run("echo hello; echo agent: $SSH_AUTH_SOCK", ["byagent"], wait=30))
            == "hello\nagent:\n"
        )
    finally:
        running.terminate()
        running.wait(10)
        Path(path).unlink(missing_ok=True)
