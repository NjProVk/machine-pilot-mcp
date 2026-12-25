"""The command line, as a person uses it: against the real hub and the real device program."""

import asyncio
import contextlib
import json
import re
import subprocess
import sys
import threading

import machine_pilot_device as device
import pytest
from bench import call, in_thread, paired, until
from helpers import eventually, python
from painted import Seat
from people import Running, Someone, thinking

from machine_pilot import cli
from machine_pilot.client import HubClient

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def settled(monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 0.0)


class Typed:
    """A command typed at a terminal, in a thread of its own."""

    def __init__(self, capsys, *arguments, person=None):
        self.capsys, self.out, self.err = capsys, "", ""
        self.running = Running(lambda: cli.main(list(arguments), person or Someone(present=False)))

    def shown(self, words):
        """The text so far, once these words are in it."""
        said = self.capsys.readouterr()
        self.out, self.err = self.out + said.out, self.err + said.err
        return self.out + self.err if words in self.out + self.err else None

    async def end(self):
        await in_thread(self.running.end, 40)
        self.shown("")
        assert self.running.error is None, self.running.error
        return self.running.value


@pytest.fixture
def typed(capsys, served):
    return lambda *arguments, **options: Typed(capsys, *arguments, **options)


# Adding machines ----------------------------------------------------------------------------------------
async def test_pairing_shows_what_to_run_there_and_asks_about_the_digits(typed, hub, programs, monkeypatch):
    monkeypatch.setattr("machine_pilot.cli.AT_ONCE", 30.0)
    person = Someone(lambda _: (device.time.sleep(0.5), "y")[-1])
    command = typed("pair", "--name", "maria-laptop", "--label", "work", person=person)
    await until(lambda: command.shown("uvx machine-pilot-device"))
    program = programs("laptop", "y", hub=hub)
    pairing = Running(program.device.pair_by_digits)
    assert await command.end() == 0
    pairing.end()
    digits = re.search(r"\d{3} \d{3}", program.person.text).group()
    assert digits in command.out and digits in person.questions[0] and "laptop" in person.questions[0]
    assert [(row.name, row.labels) for row in hub.machines.rows] == [("maria-laptop", ["work"])]
    assert "Added maria-laptop" in command.out and not hub.pairing.window_open
    assert "Waiting for the yes" not in command.out  # it had come already


async def test_after_a_no_it_waits_for_the_right_machine(typed, hub, programs, monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.pairing.REFUSAL_PAUSE", 0.0)
    person = Someone("n", "y")
    command = typed("pair", person=person)
    await until(lambda: hub.pairing.window_open)
    stranger = programs("stranger", thinking, hub=hub)
    refused = Running(stranger.device.pair_by_digits)
    await in_thread(refused.end)
    assert stranger.device.pairing is None and "no" in str(refused.error)
    laptop = programs("laptop", "y", hub=hub)
    pairing = Running(laptop.device.pair_by_digits)
    assert await command.end() == 0
    pairing.end()
    assert [row.name for row in hub.machines.rows] == ["laptop"]


async def test_the_question_goes_when_the_machine_says_no_itself(typed, hub, programs):
    command = typed("pair", person=Someone(thinking))
    await until(lambda: hub.pairing.window_open)
    program = programs("laptop", lambda _: (device.time.sleep(0.8), "n")[-1], hub=hub)
    await in_thread(Running(program.device.pair_by_digits).end)
    await until(lambda: command.shown("the answer on laptop was no"))
    await hub.close_window()
    assert await command.end() == 1 and "No machine was added" in command.out


async def test_a_window_that_strangers_closed_says_so(typed, hub, monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.pairing.MAX_ATTEMPTS", 0)
    command = typed("pair", person=Someone())
    await until(lambda: hub.pairing.window_open)

    def stranger():
        with call(hub) as link, contextlib.suppress(device.RpcError):
            link.ask("pair/request", 10, protocols=[1], machine={}, commit="0" * 64)

    await in_thread(stranger)
    assert await command.end() == 1 and "too many requests" in command.out and "pair --line" in command.out


async def test_pairing_by_digits_needs_somebody_to_ask(typed, hub):
    command = typed("pair")
    assert await command.end() == 1
    assert "pair --line" in command.err and not hub.pairing.window_open


async def test_a_line_for_a_script_is_the_line_alone(typed, hub, programs):
    command = typed("pair", "--line")
    assert await command.end() == 0
    assert command.out.startswith("mp1:") and len(command.out.splitlines()) == 1 and "10 minutes" in command.err
    await in_thread(programs("server").pair, command.out)
    assert [row.name for row in hub.machines.rows] == ["server"]


async def test_a_line_gives_the_name_and_the_labels_that_were_asked_for(typed, hub, programs):
    command = typed("pair", "--line", "--name", "attic", "--label", "home", "--label", "test")
    assert await command.end() == 0
    await in_thread(programs("some-host").pair, command.out)
    assert [(row.name, row.labels) for row in hub.machines.rows] == [("attic", ["home", "test"])]
    command = typed("pair", "--line", "--name", "attic")  # said before a line goes to anybody
    assert await command.end() == 1 and "attic" in command.err and not command.out


async def test_a_code_adds_the_machine_after_a_yes(typed, hub, programs, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    program = programs("phone", hub=hub)
    showing = Running(program.device.pair_by_code)
    code = await until(lambda: next((line.strip() for line in program.person.lines if "MP-" in line[:8]), None))
    # Without a terminal nobody can say yes. The machine goes on waiting for somebody who can.
    command = typed("pair", "--code", code, "--name", "maria-phone")
    assert await command.end() == 1 and "approve" in command.err and not hub.machines.rows
    person = Someone("y")
    command = typed("approve", person=person)
    assert await command.end() == 0
    showing.end()
    assert [row.name for row in hub.machines.rows] == ["maria-phone"] and "phone" in person.questions[0]
    command = typed("approve", person=Someone())
    assert await command.end() == 0 and "No machine is waiting" in command.out


@pytest.mark.parametrize("back", [True, False])
async def test_a_machine_that_goes_away_just_as_the_command_ends(typed, hub, programs, monkeypatch, back):
    # Its exit code is known, and not all that it wrote has come.
    monkeypatch.setattr(cli, "REST_WAIT", 20.0 if back else 0.5)
    program, _ = await paired(hub, programs, "web1")
    answer, gone = program.device.machine.answer, threading.Event()

    def known():
        return [part["state"] for made in hub.calls.recent(1, "") for part in made["parts"]] == ["ended"]

    def leaving(method, params, over):
        result = answer(method, params, over)
        while method == "job/read" and params["limit"] and result["state"] != "ended":  # the output and the end in one
            device.time.sleep(0.02)
            result = answer(method, params, over)
        if method == "job/read" and params["limit"] and result["state"] == "ended" and not gone.is_set():
            assert eventually(known)  # the hub hears of the end by a question of its own
            gone.set()
            program.device._link.hang_up() if back else program.device.stop()  # before this answer has left
        return result

    program.device.machine.answer = leaving
    command = typed("run", "web1", python("print('hello')"))
    assert await command.end() == 0 and gone.is_set()
    if back:
        assert command.out == "hello\n"
    else:
        assert not command.out and "its output is on the machine, which is not connected" in command.err


async def test_a_server_is_added_and_removed(typed, hub, servers, tmp_path):
    command = typed("add", "maria@web1", "--label", "prod")
    assert await command.end() == 0 and command.out.startswith("Added web1 (") and "run web1" in command.out
    assert hub.machines.rows[0].labels == ["prod"]
    command = typed("run", "web1", "echo", "hello")
    assert await command.end() == 0 and command.out == "hello\n"
    command = typed("add", "nowhere")
    assert await command.end() == 1 and "Could not resolve hostname" in command.err
    command = typed("remove", "web1", "--clean")
    assert await command.end() == 0 and not (tmp_path / "servers" / "web1").exists() and not hub.machines.rows
    assert await typed("add", "web1").end() == 0
    command = typed("remove", "web1")
    assert await command.end() == 0 and "Commands that run there go on" in command.out
    assert "~/.machine-pilot" in command.out and (tmp_path / "servers" / "web1").exists()


async def test_a_server_that_a_model_asked_for_is_answered_here(typed, hub, servers):
    hub.ask_for_server("maria@web1", by="an agent", name="front", labels=["prod", "db"])
    person = Someone("y")
    command = typed("approve", person=person)
    assert await command.end() == 0 and "maria@web1" in command.out + person.questions[0]
    assert "an agent" in command.out and "as front with the labels prod, db" in command.out
    assert [(row.name, row.labels) for row in hub.machines.rows] == [("front", ["prod", "db"])]


async def test_the_list_tells_servers_apart(typed, hub, servers):
    row = await hub.add_server("web1", by="test")
    hub.machines.links[row.id].close("the test")
    await until(lambda: not hub.machines.links)
    command = typed("list")
    assert await command.end() == 0 and re.search(r"^web1 +by ssh ", command.out, re.MULTILINE)
    servers.add("web1", error="ssh: connect to host web1 port 22: No route to host")
    assert await typed("run", "web1", "hostname").end() == 1
    command = typed("list")
    assert await command.end() == 0 and re.search(r"^web1 +not reachable ", command.out, re.MULTILINE)
    assert "web1: ssh did not get there: ssh: connect to host web1 port 22: No route to host" in command.out


async def test_a_terminal_tells_the_hub_where_its_agent_is(typed, hub, monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/somewhere/agent.1")
    assert await typed("list").end() == 0
    assert hub.ssh.agent_told == "/tmp/somewhere/agent.1"


# Machines -----------------------------------------------------------------------------------------------
async def test_the_list_and_its_changes(typed, hub, programs):
    program, machine = await paired(hub, programs, "web1")
    await paired(hub, programs, "db1")
    assert await typed("label", "web1", "db1", "--add", "prod", "--add", "web").end() == 0
    assert await typed("label", "db1", "--remove", "web").end() == 0
    assert await typed("rename", "web1", "front").end() == 0
    program.close()
    await until(lambda: not hub.machines.online(machine.id))
    command = typed("list")
    assert await command.end() == 0
    lines = command.out.splitlines()
    assert re.match(r"front +last seen \d+ s ago +.* prod, web$", lines[1]) and re.match(
        r"db1 +connected .* prod$", lines[2]
    )
    command = typed("list", "--json")
    await command.end()
    assert [row["name"] for row in json.loads(command.out)] == ["front", "db1"] and "secret" not in command.out
    # Switched off: it stays in the list, and everything but work goes on with it.
    command = typed("off", "db1", "front")
    assert await command.end() == 0 and command.out.splitlines()[0] == "db1 is switched off: nothing is done there."
    command = typed("list")
    assert await command.end() == 0 and [
        re.search(r"switched off", line) is not None for line in command.out.splitlines()[1:]
    ] == [True, True]
    command = typed("run", "db1", "hostname")
    assert await command.end() == 1 and "db1 is switched off by the user" in command.err
    assert await typed("label", "db1", "--add", "spare").end() == 0 and await typed("on", "all").end() == 0
    assert [row.off for row in hub.machines.rows] == [False, False]
    assert await typed("remove", "front").end() == 0
    assert [row.name for row in hub.machines.rows] == ["db1"]
    command = typed("remove", "front")
    assert await command.end() == 1 and "no machine fits front" in command.err and "Traceback" not in command.err


async def test_the_right_to_a_screen(typed, hub, programs, monkeypatch):
    seats = {}
    monkeypatch.setattr(device, "Screen", lambda folder, _: seats.setdefault("laptop", Seat(folder)).screen)
    await paired(hub, programs, "laptop")
    command = typed("screen", "laptop")
    assert await command.end() == 0 and command.out == "laptop: nobody sees its screen.\n"
    # To allow it is for a person. A program could pretend to be one, but none does so by mistake.
    for right in ("look", "control"):
        command = typed("screen", "laptop", right)
        assert await command.end() == 1 and "a person allows it here" in command.err
    assert hub.machines.rows[0].screen == "off"
    command = typed("screen", "laptop", "look", person=Someone())
    assert await command.end() == 0 and command.out == "laptop: agents may look at its screen.\n"
    await hub.screens.look(["laptop"], client="an agent")
    command = typed("screen", "laptop")
    assert await command.end() == 0 and re.search(r"look at its screen\. an agent does so since \d\d:\d\d", command.out)
    command = typed("list")
    assert await command.end() == 0 and re.search(r"^laptop +connected .* look, in use$", command.out, re.MULTILINE)
    command = typed("screen", "laptop", "off")  # which a script may do as well
    assert await command.end() == 0 and hub.machines.rows[0].screen == "off"
    command = typed("screen", "laptop", "control", person=Someone())
    assert await command.end() == 0 and "use its mouse and keyboard" in command.out
    seats["laptop"].desktop.missing = "it lacks a tool"
    command = typed("screen", "laptop")
    assert await command.end() == 0 and "Not all of it now: its system has no way" in command.out
    assert command.out.endswith("it lacks a tool.\n")
    steps = [{"tool": "pause", "args": {"ms": 1}}, {"tool": "type_text", "args": {"text": "topsecret"}}]
    seats["laptop"].desktop.missing = ""
    await hub.screens.act(["laptop"], steps, client="an agent")
    command = typed("log")
    await command.end()
    lines = [re.sub(r"^\S+ \S+  ", "", line) for line in command.out.splitlines()]
    assert "look    laptop            the screen  (an agent)" in lines
    assert "control laptop            wait 1 ms; type 9 characters  (an agent)" in lines
    assert "screen  laptop            control  (terminal)" in lines and "topsecret" not in command.out
    command = typed("screen", "nobody", "off")
    assert await command.end() == 1 and "no machine fits nobody" in command.err


async def test_without_machines_the_list_says_how_to_begin(typed):
    command = typed("list")
    assert await command.end() == 0 and "machine-pilot-mcp pair" in command.out


# Commands -----------------------------------------------------------------------------------------------
async def test_a_command_on_one_machine_is_as_if_it_ran_here(typed, hub, programs):
    await paired(hub, programs, "web1")
    script = python("import sys, time; print('one', flush=True); time.sleep(1.5); print('two'); sys.exit(7)")
    command = typed("run", "web1", script)
    await until(lambda: command.shown("one"))
    assert "two" not in command.out  # it comes while the command runs
    assert await command.end() == 7 and command.out == "one\ntwo\n" and command.err == ""


async def test_words_of_a_command_need_no_quotes(typed, hub, programs):
    await paired(hub, programs, "web1")
    command = typed("run", "web1", "echo", "-n-", "--list")
    assert await command.end() == 0 and command.out.split() == ["-n-", "--list"]


async def test_a_command_on_several_machines_shows_who_said_what(typed, hub, programs):
    await paired(hub, programs, "web1")
    await paired(hub, programs, "web2")
    command = typed("run", "web1,web2", "echo", "hello")
    assert await command.end() == 0 and re.fullmatch(r"web1, web2 · exit 0 · [\d.]+ s\nhello\n", command.out)
    command = typed("run", "all", python("import sys; sys.exit(3)"))
    assert await command.end() == 1 and "exit 3" in command.out


async def test_leaving_a_command_ends_it(hub, served, programs, folder):
    # What Ctrl+C does: asyncio.run() cancels the command that waits.
    program, _ = await paired(hub, programs, "web1")
    client = HubClient("terminal", folder=folder)
    args = cli.parser().parse_args(["run", "web1", python("import time; time.sleep(60)")])
    waiting = asyncio.create_task(cli.run(client, args))
    await until(lambda: any(job["state"] == "running" for job in program.device.machine.jobs.list()))
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert [job["reason"] for job in program.device.machine.jobs.list()] == ["stopped"]
    await client.close()


# The hub ------------------------------------------------------------------------------------------------
async def test_files_in_the_journal(typed, hub, web):
    await hub.files.write(["web1"], "conf", content="x", client="an agent")
    await hub.files.read(["all"], "conf", client="an agent")
    await hub.calls.copy("web1", "conf", ["web2"], "conf", client="an agent")
    command = typed("log")
    assert await command.end() == 0
    lines = [re.sub(r"^\S+ \S+  ", "", line) for line in command.out.splitlines()[-4:]]
    assert lines[0] == "write   web1              conf, 1 B, created  (an agent)"
    assert lines[1] == "read    web1, web2        conf  (an agent)"
    assert lines[2] == "copy    web2              j1  web1:conf to conf  (an agent)"
    assert re.fullmatch(r"end     web2              j1  1 file, 1 B, exit 0 after [\d.]+ s  \(an agent\)", lines[3])


async def test_the_folder_that_is_opened_must_be_there(typed, tmp_path):
    with pytest.raises(SystemExit):
        cli.main(["--local-files", str(tmp_path / "nowhere")])


async def test_the_journal(typed, hub, programs):
    await paired(hub, programs, "web1")
    await typed("run", "web1", "echo", "hi").end()
    await until(lambda: hub.journal.tail(1)[0]["action"] == "end")
    command = typed("log", "-n", "2")
    assert await command.end() == 0
    first, second = command.out.splitlines()
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  run +web1 +j1 .*echo hi", first) and "exit 0" in second
    command = typed("log", "--json")
    await command.end()
    assert json.loads(command.out.splitlines()[0])["action"] == "add"


async def test_settings(typed, hub):
    command = typed("config")
    assert await command.end() == 0 and re.search(rf"^port += {hub.config.port}$", command.out, re.MULTILINE)
    assert await typed("config", "name", "STUDIO").end() == 0
    assert hub.config.name == "STUDIO"
    command = typed("config", "name")
    assert await command.end() == 0 and command.out == "STUDIO\n"
    for wrong in (("port", "x"), ("colour",), ("colour", "red")):
        command = typed("config", *wrong)
        assert await command.end() == 1 and wrong[0] in command.err


async def test_the_state_of_things(typed, hub, programs, monkeypatch):
    await paired(hub, programs, "web1")
    command = typed("status")
    assert await command.end() == 0
    assert command.out.startswith("1 machine\nweb1 · ") and str(hub.config.port) in command.out
    assert "Bluetooth" not in command.out and "[output" not in command.out  # the marks are for a model
    # Without a command, a person at a terminal reads this and not the silence of a server.
    monkeypatch.setattr(cli, "typed_by_a_person", lambda: True)
    command = typed()
    assert await command.end() == 0 and "1 machine" in command.out and "pair" in command.out


async def test_a_look_does_not_start_a_hub(capsys, folder, monkeypatch):
    monkeypatch.setattr(cli, "typed_by_a_person", lambda: True)
    for arguments in ([], ["stop"], ["status"]):
        command = Typed(capsys, *arguments)
        assert await command.end() == 0
        assert "not running" in command.out or "machine-pilot-mcp pair" in command.out
    assert not (folder / "hub.json").exists() and not (folder / "hub.log").exists()


async def test_a_wrong_command_is_explained(capsys):
    for arguments in (["no-such"], ["run", "web1"], ["--only"]):
        with pytest.raises(SystemExit) as ended:
            cli.main(arguments)
        assert ended.value.code == 2 and "Traceback" not in capsys.readouterr().err


def test_the_program_as_it_is_installed(folder):
    done = subprocess.run(
        [sys.executable, "-m", "machine_pilot", "--version"], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0 and done.stdout.startswith("machine-pilot-mcp 0.")
