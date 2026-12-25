"""One hub for all programs of a user: found, started, shared, and started again when it is gone."""

import asyncio
import contextlib
import json
import os
import shutil
import signal
import site
import socket
import subprocess
import sys
import time
from pathlib import Path

import machine_pilot_device as device
import pytest
from bench import in_thread, until
from helpers import alive, eventually, python

import machine_pilot
from machine_pilot import client as control
from machine_pilot.client import HubClient, HubError
from machine_pilot.hub import process
from machine_pilot.hub.links import LinkLost

pytestmark = pytest.mark.anyio


@pytest.fixture
async def connect(folder):
    """Makes clients of the hub in this test's folder. The hub is a real process of its own."""
    made: list[HubClient] = []

    def make(name="a test", **options):
        made.append(HubClient(name, folder=folder, **options))
        return made[-1]

    yield make
    for one in made:
        await one.close()
    pid = device.read_json(folder / "hub.json").get("pid")
    if pid and alive(pid):
        kill(pid)


def kill(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
    else:
        os.kill(pid, signal.SIGKILL)
    assert eventually(lambda: not alive(pid))


async def pair(client, programs, folder, name="web1"):
    config = json.loads((folder / "config.json").read_text())
    line = (await client.call("pair/line"))["line"]
    program = programs(name)
    program.device.hub = f"127.0.0.1:{config['port']}"
    await in_thread(program.pair, line)
    program.serve()
    await online(client, name)
    return program


async def online(client, name):
    async def look():
        rows = (await client.call("machines"))["machines"]
        return any(row["name"] == name and row["online"] for row in rows)

    for _ in range(600):
        if await look():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{name} did not connect")


# One hub ------------------------------------------------------------------------------------------------
async def test_two_programs_see_the_same_machine_and_a_killed_hub_comes_back(connect, programs, folder):
    first, second = connect("one"), connect("two")
    await pair(first, programs, folder)
    await online(second, "web1")
    one, two = await first.call("status"), await second.call("status")
    assert one["pid"] == two["pid"] != os.getpid()
    assert sorted(client["name"] for client in two["clients"]) == ["one", "two"]
    kill(one["pid"])
    # Nobody is told: the next call of each finds or starts the next hub.
    after = await asyncio.gather(first.call("status"), second.call("status"))
    assert after[0]["pid"] == after[1]["pid"] != one["pid"]
    await online(first, "web1")
    await online(second, "web1")
    result = await second.call("run", command="echo together", on=["web1"], wait=20)
    assert result["parts"][0]["exit_code"] == 0


async def test_a_hub_killed_in_the_middle_of_a_command_neither_loses_nor_repeats_it(
    connect, programs, folder, tmp_path
):
    client = connect()
    await pair(client, programs, folder)
    count = tmp_path / "count"
    command = python(f"import time; open({str(count)!r}, 'a').write('x'); time.sleep(3); print('done')")
    asking = asyncio.create_task(client.call("run", command=command, on=["web1"], wait=40, token="t-1"))
    await until(count.exists)
    kill((await connect("another").call("status"))["pid"])
    result = await asking
    assert result["job"] == "j1" and result["outputs"][0]["pieces"][0]["text"] == "done\n"
    assert count.read_text() == "x"


async def test_programs_that_start_together_start_one_hub(connect):
    clients = [connect(str(number)) for number in range(6)]
    states = await asyncio.gather(*(client.call("status") for client in clients))
    assert len({state["pid"] for state in states}) == 1


async def test_a_hub_that_cannot_start_says_why(connect, folder):
    (folder / "machines.json").write_text("{broken")
    with pytest.raises(HubError, match=r"machines\.json"):
        await connect().call("status")


# Who may talk to it -------------------------------------------------------------------------------------
async def test_a_program_without_the_key_gets_nothing(served, folder):
    told = json.loads((folder / "hub.json").read_text())
    if os.name != "nt":
        assert (folder / "hub.json").stat().st_mode & 0o777 == 0o600
    reader, writer = await asyncio.open_connection("127.0.0.1", told["port"])
    writer.write(device.encode({"id": 1, "method": "hello", "params": {"api": [1], "nonce": "00" * 16, "client": {}}}))
    answer = json.loads(await reader.readline())
    assert "machines" not in str(answer) and told["key"] not in str(answer)
    writer.write(device.encode({"id": 2, "method": "enter", "params": {"proof": "00" * 32}}))
    assert "error" in json.loads(await reader.readline()) and await reader.read() == b""
    for early in ({"id": 1, "method": "machines"}, {"id": 1, "method": "enter", "params": {"proof": "00" * 32}}, {}):
        reader, writer = await asyncio.open_connection("127.0.0.1", told["port"])
        writer.write(device.encode(early))
        assert b"result" not in await reader.read()
    assert not served.clients


async def test_a_program_in_the_hubs_place_is_not_believed(folder):
    # The hub died and something else got its port. It does not know the key, and is told nothing.
    heard = []

    async def pretend(reader, writer):
        with contextlib.suppress(OSError):
            heard.append(json.loads(await reader.readline()))
            writer.write(
                device.encode({"id": 1, "result": {"api": 1, "version": "9", "nonce": "00" * 16, "proof": "00" * 32}})
            )
            heard.append(await reader.readline())
            writer.close()

    server = await asyncio.start_server(pretend, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    device.write_private(folder / "hub.json", json.dumps({"port": port, "key": "ab" * 32, "pid": 1, "version": "9"}))
    client = HubClient("a test", folder=folder, launch=lambda _: None)
    client.patience = 1.0
    with pytest.raises(HubError):
        await client.call("machines")
    assert heard[0]["method"] == "hello" and "ab" * 32 not in str(heard) and set(heard[1::2]) == {b""}
    server.close()


async def test_only_this_computer_can_reach_it(served, folder):
    port = json.loads((folder / "hub.json").read_text())["port"]
    assert [address[0] for address in served.addresses()] == ["127.0.0.1"]
    assert socket.create_connection(("127.0.0.1", port), timeout=2).close() is None


async def test_a_limited_client_cannot_look_or_reach_further(served, hub, programs, folder):
    whole, limited = HubClient("whole", folder=folder), HubClient("limited", folder=folder, only="prod")
    try:
        await pair(whole, programs, folder, "web1")
        await pair(whole, programs, folder, "db1")
        await whole.call("machine/label", on=["web1"], add=["prod"])
        assert [row["name"] for row in (await limited.call("machines"))["machines"]] == ["web1"]
        for method, params in {
            "machine/label": {"on": ["web1"], "add": ["x"]},
            "machine/rename": {"machine": "web1", "name": "x"},
            "machine/remove": {"machine": "web1"},
            "pair/open": {},
            "pair/line": {},
            "pair/code": {"code": "x"},
            "requests": {},
            "pair/answer": {"request": "r1", "yes": True},
            "config": {},
            "stop": {},
            "journal": {},
        }.items():
            with pytest.raises(HubError, match="--only"):
                await limited.call(method, **params)
        with pytest.raises(HubError, match="no machine fits db1"):
            await limited.call("run", command="echo hi", on=["db1"], wait=5)
    finally:
        await whole.close()
        await limited.close()


async def test_mistakes_are_answered_in_words(served, folder):
    client = HubClient("a test", folder=folder)
    try:
        for method, params, words in (
            ("no/such", {}, "no/such"),
            ("run", {"command": "x", "on": ["web1"]}, "no machines yet"),
            ("run", {"command": 5, "on": ["web1"]}, "command"),
            ("run", {"command": "x", "on": "web1"}, "on"),
            ("job/read", {"job": "j1"}, "no job"),
            ("pair/code", {"code": "MP-1"}, "27 characters"),
            ("pair/answer", {"request": "r9", "yes": True}, "no machine waits"),
            ("config", {"set": {"port": "x"}}, "port"),
            ("machine/rename", {"machine": "x", "name": "y"}, "no machines yet"),
        ):
            with pytest.raises(HubError, match=words):
                await client.call(method, **params)
        assert (await client.call("status"))["listening"] == []
    finally:
        await client.close()


async def test_the_name_of_a_reason_reaches_the_program_that_asked(served, hub, folder, servers):
    servers.add("web1", error="maria@web1: Permission denied (publickey).")
    client = HubClient("an app", folder=folder)
    with pytest.raises(HubError) as told:
        await client.call("server/add", target="maria@web1")
    assert told.value.reason == "not_let_in" and "Permission denied" in told.value.words
    with pytest.raises(HubError) as told:
        await client.call("machine/rename", machine="nobody", name="x")
    assert told.value.reason == ""  # most have none
    await client.close()


async def test_a_long_journal_is_given_as_far_as_it_fits(served, hub, folder):
    for number in range(80):
        hub.journal.write("run", number=number, command="x" * 100_000)
    client = HubClient("a test", folder=folder)
    entries = (await client.call("journal", count=10_000))["entries"]
    assert 5 < len(entries) < 80 and entries[-1]["number"] == 79
    assert [entry["number"] for entry in entries] == list(range(80 - len(entries), 80))
    await client.close()


async def test_a_watching_client_hears_of_changes(served, hub, folder):
    client = HubClient("a test", folder=folder)
    heard = []

    async def listen():
        async for what in client.watch():
            heard.append(what)

    listening = asyncio.create_task(listen())
    await until(lambda: heard == ["all"])  # from here on nothing is missed: now is the time to look at everything
    await hub.open_window(30)
    await until(lambda: "window" in heard)
    listening.cancel()
    await client.close()


# Its life -----------------------------------------------------------------------------------------------
async def test_edits_are_not_sent_a_second_time(folder, monkeypatch):
    client, asked = HubClient("a test", folder=folder), []

    class Ending:
        """The hub ends whenever it is asked something."""

        async def ask(self, method, patience, **params):
            asked.append(method)
            raise LinkLost("the hub ended")

    async def connected():
        return Ending()

    monkeypatch.setattr(client, "_connected", connected)
    # An edit fits once: a second time it would fail, though it was made.
    with pytest.raises(HubError, match="Read them to see"):
        await client.call("file/write", on=["web1"], path="x", edits=[{"old": "a", "new": "b"}])
    assert asked == ["file/write"]
    with pytest.raises(HubError, match="ended 5 times"):  # a whole file can be written again
        await client.call("file/write", on=["web1"], path="x", content="x")
    assert len(asked) == 6


async def test_an_answer_that_cannot_be_put_into_words_is_an_error_at_once(served, hub, folder, monkeypatch):
    monkeypatch.setattr(hub.machines, "public", lambda only="": [{"size": 10**5000}])
    client = HubClient("a test", folder=folder, launch=lambda _: None)
    began = time.monotonic()
    with pytest.raises(HubError, match="mistake"):
        await client.call("machines")
    assert time.monotonic() - began < 10 and (await client.call("status"))["pid"]
    await client.close()


async def test_a_hub_that_takes_too_long_is_not_said_to_have_ended(served, folder, monkeypatch):
    client = HubClient("a test", folder=folder)

    async def never(*_):
        await asyncio.sleep(60)

    served._for_all["jobs"] = never
    monkeypatch.setattr(control, "ANSWER", 0.5)
    with pytest.raises(HubError, match="the hub is there, but it did not answer jobs"):
        await client.call("jobs")
    assert await client.call("status")  # over the same connection
    await client.close()


async def test_a_newer_client_replaces_an_older_hub(connect):
    older = connect("older")
    before = (await older.call("status"))["pid"]
    after = (await connect("newer", version="99.0.0").call("status"))["pid"]
    assert after != before and not alive(before)
    assert (await older.call("status"))["pid"] == after


async def test_a_hub_in_the_middle_of_a_rollout_is_left_alone(connect, programs, folder):
    client = connect("older")
    await pair(client, programs, folder, "a1")
    await pair(client, programs, folder, "a2")
    await client.call("run", command=python("import time; time.sleep(5)"), on=["all"], wait=0.5, one_by_one=True)
    assert (await connect("newer", version="99.0.0").call("status"))["pid"] == (await client.call("status"))["pid"]
    await client.call("job/stop", job="j1")


async def test_a_program_older_than_the_channel_is_told_to_update(served, folder, monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.control.API", 2)
    monkeypatch.setattr("machine_pilot.hub.control.__version__", "9.0.0")
    client = HubClient("old", folder=folder, launch=lambda _: None)
    with pytest.raises(HubError, match=r"9\.0\.0.*update"):
        await client.call("status")
    await client.close()


async def test_a_newer_program_replaces_a_hub_of_an_older_channel(served, folder, monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.control.API", 0)
    client = HubClient("new", folder=folder, launch=lambda _: None, version="9.0.0")
    client.patience = 7.0
    with pytest.raises(HubError, match="older hub"):  # in this process it stays, though it was asked to go
        await client.call("status")
    assert served._done.is_set()
    await client.close()


async def test_a_hub_that_lacks_something_new_is_told_apart(served, folder):
    # Two builds with one version number: nothing has asked the older hub to make room.
    client = HubClient("new", folder=folder)
    with pytest.raises(
        HubError, match=r"does not know screen/paint: it is older than this program\. `machine-pilot-mcp"
    ):
        await client.call("screen/paint", on=["laptop"])
    await client.close()


async def test_a_hub_without_clients_ends(folder):
    running = asyncio.create_task(process.serve(folder, idle=1.0))
    client = HubClient("a test", folder=folder, launch=lambda _: None)
    await client.call("status")
    await asyncio.sleep(1.5)
    assert not running.done()  # somebody is there
    await client.close()
    assert await asyncio.wait_for(running, 10) == 0
    assert not (folder / "hub.json").exists()


async def test_a_second_hub_goes_at_once(folder):
    first = asyncio.create_task(process.serve(folder, idle=30.0))
    await until((folder / "hub.json").exists)
    assert await asyncio.wait_for(process.serve(folder, idle=30.0), 5) == 0
    client = HubClient("a test", folder=folder, launch=lambda _: None)
    await client.call("stop")
    assert await asyncio.wait_for(first, 10) == 0
    await client.close()


def test_a_hub_starts_from_a_copy_that_another_program_brings_along(folder, tmp_path):
    # Nothing is installed there: the modules lie in folders that only that program knows.
    parts = tmp_path / "brought"
    shutil.copytree(Path(machine_pilot.__file__).parent, parts / "machine_pilot")
    shutil.copy(device.__file__, parts)
    (parts / "machine_pilot" / "__init__.py").write_text('__version__ = "0.0.7"\n')
    started = control.launch_hub(folder, [parts, *map(Path, site.getsitepackages())])
    try:
        assert eventually(lambda: device.read_json(folder / "hub.json").get("version")) == "0.0.7"
    finally:
        started.kill()
        started.wait(10)


def test_the_hub_process_leaves_no_window_and_no_open_streams(folder):
    started = control.launch_hub(folder)
    try:
        assert eventually((folder / "hub.json").exists)
        assert started.stdin is None and started.stdout is None and started.poll() is None
    finally:
        kill(json.loads((folder / "hub.json").read_text())["pid"])
        started.wait(10)
    assert "Traceback" not in (folder / "hub.log").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("one", "other", "newer"),
    [
        ("0.2.0", "0.1.9", True),
        ("0.10.0", "0.9.0", True),
        ("1.0", "1.0.0", False),
        ("0.1.0", "0.1.0", False),
        ("0.1.0", "0.2.0", False),
        ("x", "0.1.0", False),
    ],
)
def test_versions_are_compared_by_their_numbers(one, other, newer):
    assert control.is_newer(one, other) is newer
    assert sys.version_info >= (3, 11)
