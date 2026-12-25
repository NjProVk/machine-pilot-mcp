"""What `doctor` finds, and what it advises. It asks the system and changes nothing."""

import asyncio
import json
import os
import socket
import sys

import pytest
from bench import in_thread, paired, until

from machine_pilot import doctor
from machine_pilot.client import HubClient
from machine_pilot.hub import agent

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def system(monkeypatch):
    """What the programs of the system say, by a word of the question."""
    answers = {}

    def said(command, **environment):
        line = " ".join(command)
        return next((answer for word, answer in answers.items() if word in line), (127, "there is no such program"))

    monkeypatch.setattr(doctor, "_said", said)
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 0.0)
    monkeypatch.setattr(agent, "ask_system", lambda: "")
    monkeypatch.setattr(agent, "keys", lambda *_: 2)
    return answers


async def findings(folder):
    client = HubClient("doctor", folder=folder)
    try:
        return await doctor.examine(client)
    finally:
        await client.close()


def about(found, words):
    return next(one for one in found if words in one.text)


async def test_nothing_is_wrong_where_nothing_is_yet(served, folder, servers):
    found = await findings(folder)
    assert not [one for one in found if one.state == doctor.PROBLEM]
    assert "machine-pilot-mcp" in found[0].text and "Python" in found[0].text
    assert "is closed, as no machine needs it, and it is free" in about(found, "Port").text
    assert "add user@host" in about(found, "no machines yet").advice
    assert not [one for one in found if "screen" in one.text]
    assert str(found[0]).startswith("[ok] ")


def test_a_port_that_machines_have_just_left_is_free():
    # The system keeps the ends of its connections for a minute. The hub opens the port all the same.
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as caller:
            server.accept()[0].close()
            caller.recv(1)
    assert not doctor._taken(port)


async def test_a_port_that_another_program_has(served, hub, folder, servers):
    with socket.socket() as other:
        other.bind(("0.0.0.0", 0))
        other.listen(1)
        hub.config.port = other.getsockname()[1]
        one = about(await findings(folder), "Port")
    assert one.state == doctor.PROBLEM and "config port NUMBER" in one.advice


async def test_machines_that_are_here_and_those_that_are_not(served, hub, programs, folder, servers):
    await paired(hub, programs, "web1")
    program, row = await paired(hub, programs, "laptop")
    await in_thread(program.close)
    await until(lambda: not hub.machines.online(row.id))
    found = await findings(folder)
    assert about(found, "Connected").text == "Connected: web1"
    gone = about(found, "laptop")
    assert gone.state == doctor.PROBLEM and "machine-pilot-device" in gone.advice
    assert "127.0.0.1" in about(found, "is open for machines").text  # and so nothing is asked of the firewall
    assert about(found, "Only this computer").state == doctor.NOTE


async def test_what_is_switched_off_is_not_tried(served, hub, folder, servers):
    servers.add("gone", error="ssh: connect to host gone port 22: Connection refused")
    row = await hub.add_server("web1", by="test")
    row.name, row.ssh = "gone", "gone"
    hub.machines.switch([row], off=True, by="test")
    before = len(servers.calls)
    told = about(await findings(folder), "Switched off")
    assert told.text == "Switched off, so not tried: gone" and told.advice.endswith("on gone")
    assert not [call for call in servers.calls[before:] if call["host"] == "gone"]


async def test_servers_are_tried(served, hub, folder, servers):
    servers.add("web2", error="ssh: connect to host web2 port 22: Connection refused")
    for name in ("web1", "web3"):
        servers.add(name)
        await hub.add_server(name, by="test")
    servers.add("web3", error="ssh: connect to host web3 port 22: Connection refused")
    for link in list(hub.machines.links.values()):
        link.close("the test")
    await until(lambda: not hub.machines.links)
    found = await findings(folder)
    assert about(found, "web1").state == doctor.OK and "answers over ssh" in about(found, "web1").text
    assert about(found, "web3").state == doctor.PROBLEM and "Connection refused" in about(found, "web3").text
    assert "OpenSSH_9.6" in about(found, "ssh: ").text


@pytest.mark.parametrize(
    ("where", "words"),
    [
        ("environment", "of the hub's own environment, /run/agent, with 2 keys"),
        ("terminal", "that a terminal told of, /run/agent, with 2 keys"),
        ("system", "of your login session, /run/agent, with 2 keys"),
        ("none", "There is no ssh agent"),
        ("windows", "The ssh agent of Windows runs, with 2 keys"),
    ],
)
async def test_the_way_to_the_agent_is_told(served, hub, folder, servers, monkeypatch, where, words):
    found_there = agent.Agent("/run/agent" if where not in ("none", "windows") else "", where)
    monkeypatch.setattr(agent, "find", lambda told: found_there)
    await hub.add_server("web1", by="test")
    one = about(await findings(folder), "ssh agent")
    assert words in one.text and one.state == (doctor.NOTE if where == "none" else doctor.OK)
    if where == "none":
        assert "machine-pilot-mcp list" in one.advice and "IdentityAgent" in one.advice


async def test_an_agent_that_the_configuration_names_comes_first(served, hub, folder, servers, monkeypatch):
    monkeypatch.setattr(agent, "find", lambda told: agent.Agent("", "none"))
    servers.add("web1", identity="/home/maria/.1password/agent.sock")
    await hub.add_server("web1", by="test")
    found = await findings(folder)
    assert "For web1 the ssh agent is the one that ~/.ssh/config names" in about(found, "ssh agent").text
    assert not [one for one in found if "no ssh agent" in one.text]


async def test_the_agent_of_windows_that_does_not_run(served, hub, folder, servers, monkeypatch):
    monkeypatch.setattr(agent, "find", lambda told: agent.Agent("", "windows"))
    monkeypatch.setattr(agent, "keys", lambda *_: None)
    one = about(await findings(folder), "ssh agent")
    assert one.state == doctor.NOTE and "Start-Service ssh-agent" in one.advice


@pytest.mark.skipif(os.name == "nt", reason="rights of POSIX")
async def test_files_that_others_can_read(served, hub, folder, servers):
    folder.chmod(0o755)
    folder.parent.chmod(0o755)
    one = about(await findings(folder), "Other users")
    assert one.state == doctor.PROBLEM and "chmod" in one.advice


# The firewall -------------------------------------------------------------------------------------------
def firewall(answers, **found):
    usual = {"public": False, "on": [2], "shut": [], "rules": []}
    answers["powershell"] = (0, json.dumps({**usual, **found}))
    return next(doctor._firewall_of_windows(47900, r"C:\Python\python.exe"))


def test_what_the_firewall_of_windows_lets_in(system):
    allow, block = ({"name": "python.exe", "allow": yes, "protocol": 6} for yes in (True, False))
    assert firewall(system, rules=[allow]).state == doctor.OK
    assert firewall(system, rules=allow).state == doctor.OK  # PowerShell makes one of a list of one
    assert firewall(system, on=[]).state == doctor.OK
    nothing = firewall(system)
    assert nothing.state == doctor.PROBLEM and "-LocalPort 47900" in nothing.advice and "public" not in nothing.advice
    assert "make it private" in firewall(system, public=True).advice
    refused = firewall(system, rules=[allow, block])  # a refusal weighs more than a permission
    assert refused.state == doctor.PROBLEM and "Remove-NetFirewallRule" in refused.advice
    assert firewall(system, shut=[2], rules=[allow]).state == doctor.PROBLEM
    udp = {"name": "x", "allow": True, "protocol": 17}
    assert firewall(system, rules=[udp]).state == doctor.PROBLEM
    system["powershell"] = (1, "Access is denied")
    assert next(doctor._firewall_of_windows(47900, "x")).state == doctor.NOTE


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")
def test_the_firewall_of_windows_answers(monkeypatch):
    monkeypatch.undo()
    found = next(doctor._firewall_of_windows(47900, sys.executable))
    assert "could not be asked" not in found.text


@pytest.mark.skipif(sys.platform != "linux", reason="needs Linux")
def test_the_firewalls_of_linux(system, monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: name)
    assert list(doctor._firewall(47900, "")) == []
    system["is-active ufw"] = (0, "active")
    assert "sudo ufw allow 47900" in next(doctor._firewall(47900, "")).advice


# In a terminal ------------------------------------------------------------------------------------------
async def test_the_command(served, hub, folder, servers, capsys, monkeypatch):
    from machine_pilot import cli

    assert await asyncio.to_thread(cli.main, ["doctor"]) == 0
    assert "[ok] The hub runs" in capsys.readouterr().out
    servers.add("web1")
    await hub.add_server("web1", by="test")
    servers.add("web1", error="ssh: connect to host web1 port 22: Connection refused")
    hub.machines.links[hub.machines.rows[0].id].close("the test")
    await until(lambda: not hub.machines.links)
    assert await asyncio.to_thread(cli.main, ["doctor"]) == 1
    said = capsys.readouterr().out
    assert "[!!] web1: ssh did not get there: ssh: connect to host web1 port 22: Connection refused" in said
