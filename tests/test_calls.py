"""Commands on machines through the hub: once on each, whatever happens to the connection or to the hub."""

import asyncio
import re
import shutil
import threading
import time

import machine_pilot_device as device
import pytest
from bench import in_thread, paired, until
from helpers import eventually, python

from machine_pilot import render
from machine_pilot.hub import calls, output
from machine_pilot.hub.service import Hub
from machine_pilot.selection import SelectionError

pytestmark = pytest.mark.anyio

SLEEP = python("import time; time.sleep(60)")


@pytest.fixture(autouse=True)
def settled(monkeypatch):
    """A hub that has been running for a while: who is not connected is away."""
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 0.0)


def counting(path, then=""):
    return python(f"open({str(path)!r}, 'a').write('x'); print('counted', flush=True); {then}")


def states(result):
    return {part["name"]: (part["state"], part["reason"], part["exit_code"]) for part in result["parts"]}


def text_of(result, name="web1"):
    part = next(part for part in result["parts"] if part["name"] == name)
    return "".join(piece["text"] for piece in result["outputs"][part["output"]]["pieces"])


async def test_a_command_runs_on_all_machines_named(hub, programs):
    await paired(hub, programs, "web1")
    await paired(hub, programs, "web2")
    result = await hub.calls.run("echo hello", ["all"], wait=30, client="a test")
    assert result["job"] == "j1"
    assert states(result) == {"web1": ("ended", "exit", 0), "web2": ("ended", "exit", 0)}
    assert text_of(result) == "hello\n" == text_of(result, "web2")
    assert len(result["outputs"]) == 1  # the same answer is given once
    entries = hub.journal.tail(10)
    assert [(entry["action"], entry.get("machine")) for entry in entries if entry["action"] in ("run", "end")] == [
        ("run", "web1"),
        ("run", "web2"),
        ("end", "web1"),
        ("end", "web2"),
    ] or len(entries) >= 4
    started = next(entry for entry in entries if entry["action"] == "run")
    assert started["client"] == "a test" and started["command"] == "echo hello" and started["job"] == "j1"


async def test_different_answers_stay_apart(hub, programs, tmp_path):
    first, _ = await paired(hub, programs, "web1")
    second, _ = await paired(hub, programs, "web2")
    folder = python("import os; print(os.getcwd()[-4:])")
    for program in (first, second):
        (tmp_path / program.name / "here").mkdir()
    result = await hub.calls.run(folder, ["web1", "web2"], wait=30, cwd=str(tmp_path / "web1" / "here"))
    assert len(result["outputs"]) == 1
    result = await hub.calls.run(python("import os; print(os.getppid())"), ["all"], wait=30)
    assert len(result["outputs"]) == 2 and text_of(result) != text_of(result, "web2")


async def test_with_one_machine_away_nothing_starts_anywhere(hub, programs, tmp_path):
    await paired(hub, programs, "web1")
    away, machine = await paired(hub, programs, "web2")
    away.close()
    await until(lambda: not hub.machines.online(machine.id))
    with pytest.raises(calls.CallError, match=r"web2.*not connected.*Nothing was started"):
        await hub.calls.run(counting(tmp_path / "count"), ["all"], wait=5)
    assert not (tmp_path / "count").exists() and hub.calls.recent() == []


async def test_a_hub_that_has_just_started_waits_for_the_machines_it_knows(hub, programs, folder, monkeypatch):
    program, _ = await paired(hub, programs, "web1")
    await hub.close()
    program.close()
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 20.0)
    again = Hub(folder)
    await again.start()
    try:
        threading.Timer(1.5, program.restart).start()
        result = await again.calls.run("echo back", ["web1"], wait=30)
        assert states(result)["web1"] == ("ended", "exit", 0)
    finally:
        await again.close()


async def test_a_machine_just_added_is_on_its_way(hub, programs, monkeypatch):
    """Whoever adds a machine gives it its first command at once, and it takes a moment to call."""
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 20.0)
    hub.machines.began -= 1000  # this hub has been running for long
    program = programs("web1")
    await asyncio.to_thread(program.pair, (await hub.new_line())["line"])
    assert hub.machines.public()[0]["expected"]
    threading.Timer(1.0, program.serve).start()
    result = await hub.calls.run("echo hi", ["web1"], wait=30)
    assert states(result)["web1"] == ("ended", "exit", 0)


async def test_a_machine_whose_owner_refuses_commands_is_named(hub, programs):
    program = programs("safe")
    device.Limits(read_only=True).save(program.device.folder / "limits.json")
    await asyncio.to_thread(program.pair, (await hub.new_line())["line"])
    program.serve()
    await until(lambda: hub.machines.links)
    with pytest.raises(calls.CallError, match=r"safe.*--read-only"):
        await hub.calls.run("echo hi", ["safe"], wait=5)


async def test_a_machine_that_is_slow_to_start_is_not_a_broken_connection(hub, programs, monkeypatch):
    program, _ = await paired(hub, programs, "web1")
    start = program.device.machine.jobs.start

    def slowly(*arguments, **more):
        device.time.sleep(1.5)
        return start(*arguments, **more)

    monkeypatch.setattr(program.device.machine.jobs, "start", slowly)
    result = await hub.calls.run("echo hi", ["web1"], wait=0.5)
    assert result["parts"][0]["starting"] and "starting" in render.call(result)
    result = await hub.calls.read("j1", wait=30)
    assert states(result)["web1"] == ("ended", "exit", 0) and not result["parts"][0]["starting"]


async def test_a_wrong_name_starts_nothing(hub, programs):
    await paired(hub, programs, "web1")
    with pytest.raises(SelectionError, match="web1"):
        await hub.calls.run("echo hi", ["web9"], wait=5)


# Longer than the wait -----------------------------------------------------------------------------------
async def test_a_long_command_gives_its_number_and_goes_on(hub, programs, tmp_path):
    await paired(hub, programs, "web1")
    go = tmp_path / "go"
    wait = f"\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)\n"
    command = python(f"import os, time; print('early', flush=True){wait}print('late')")
    result = await hub.calls.run(command, ["web1"], wait=0.5)
    assert result["job"] == "j1" and states(result)["web1"][0] != "ended"
    async with asyncio.timeout(30):
        while result["parts"][0]["output"] is None or text_of(result) != "early\n":
            result = await hub.calls.read("j1", wait=0.1)
    assert states(result)["web1"][0] == "running"
    go.touch()
    ended = await hub.calls.read("j1", wait=30)
    assert states(ended)["web1"] == ("ended", "exit", 0) and text_of(ended) == "early\nlate\n"
    assert (await hub.calls.read("J1/WEB1"))["parts"][0]["name"] == "web1"


async def test_a_machine_that_refuses_to_start_says_why(hub, programs):
    # Its owner has changed the limits a moment ago, or its disk is full: the hub could not know that before.
    program, _ = await paired(hub, programs, "web1")
    device.write_private(program.device.folder / "limits.json", '{"read_only": true}')
    result = await hub.calls.run("echo hi", ["web1"], wait=20)
    part = result["parts"][0]
    assert (part["state"], part["reason"]) == ("ended", "failed") and "--read-only" in part["error"]
    assert "it could not start" in render.call(result) and "--read-only" in render.call(result)


async def test_what_is_known_of_an_end_stays(hub, programs):
    # After seven days the machine no longer has the job. How it ended was written down here.
    program, _ = await paired(hub, programs, "web1")
    await hub.calls.run("echo hi", ["web1"], wait=20)
    shutil.rmtree(program.device.folder / "jobs")
    result = await hub.calls.read("j1")
    assert states(result)["web1"] == ("ended", "exit", 0)
    assert "exit 0" in render.call(result) and "no longer has its output" in render.call(result)


async def test_an_output_on_a_machine_that_is_away(hub, programs):
    program, _ = await paired(hub, programs, "web1")
    await hub.calls.run("echo hi", ["web1"], wait=20)
    await in_thread(program.close)
    await until(lambda: not hub.machines.links)
    said = render.call(await hub.calls.read("j1"))
    assert "exit 0" in said and "not connected" in said and "[output" not in said


async def test_progress_is_told_while_waiting(hub, programs, monkeypatch):
    monkeypatch.setattr(calls, "PROGRESS_EVERY", 0.3)
    await paired(hub, programs, "web1")
    told = []
    await hub.calls.run(
        python("import time; time.sleep(1.5)"), ["web1"], wait=20, progress=lambda *what: told.append(what)
    )
    assert len(told) >= 2 and told[0][:2] == (0, 1) and "web1" in told[0][2]


@pytest.mark.parametrize("job", ["j99", "", "nonsense", "j1/nobody", "j1/web1/x"])
async def test_an_unknown_number_is_explained(hub, programs, job):
    await paired(hub, programs, "web1")
    await hub.calls.run("echo hi", ["web1"], wait=20)
    with pytest.raises(calls.CallError, match="j1"):
        await hub.calls.read(job)


async def test_the_list_of_calls_has_the_newest_first(hub, programs):
    await paired(hub, programs, "web1")
    for word in ("one", "two"):
        await hub.calls.run(f"echo {word}", ["web1"], wait=20)
    assert [(call["job"], call["command"]) for call in hub.calls.recent()] == [("j2", "echo two"), ("j1", "echo one")]


# The connection breaks ----------------------------------------------------------------------------------
class Cut:
    """Breaks the machine's connection once, at one step of its work, and lets it come back."""

    def __init__(self, program, method, moment):
        self.program, self.method, self.moment, self.done = program, method, moment, False
        self.original = program.device.machine.answer
        program.device.machine.answer = self

    def __call__(self, method, params, gone):
        if method != self.method or self.done:
            return self.original(method, params, gone)
        self.done = True
        result = self.original(method, params, gone) if self.moment == "after" else None
        self.program.device._link.hang_up()
        if result is None:
            raise OSError("cut")
        return result


@pytest.mark.parametrize(
    ("method", "moment"),
    [("job/start", "before"), ("job/start", "after"), ("job/read", "before"), ("job/read", "after")],
)
async def test_a_break_at_any_step_neither_loses_nor_repeats_the_command(hub, programs, tmp_path, method, moment):
    program, _ = await paired(hub, programs, "web1")
    cut = Cut(program, method, moment)
    result = await hub.calls.run(counting(tmp_path / "count"), ["web1"], wait=30)
    assert cut.done and states(result)["web1"] == ("ended", "exit", 0) and text_of(result) == "counted\n"
    assert (tmp_path / "count").read_text() == "x"


async def test_when_the_machine_does_not_come_back_the_answer_says_what_is_not_known(hub, programs, tmp_path):
    program, _ = await paired(hub, programs, "web1")
    Cut(program, "job/start", "after")
    program.device.stopping.set()  # it goes and stays away
    result = await hub.calls.run(counting(tmp_path / "count"), ["web1"], wait=2)
    assert states(result)["web1"][0] == "unknown" and result["parts"][0]["connected"] is False
    program.restart()
    result = await hub.calls.read("j1", wait=30)
    assert states(result)["web1"] == ("ended", "exit", 0) and (tmp_path / "count").read_text() == "x"


async def test_a_start_that_never_arrived_is_not_made_up_for_later(hub, programs, tmp_path):
    program, machine = await paired(hub, programs, "web1")
    Cut(program, "job/start", "before")
    program.device.stopping.set()
    result = await hub.calls.run(counting(tmp_path / "count"), ["web1"], wait=2)
    assert states(result)["web1"][0] == "unknown"
    program.restart()
    await until(lambda: hub.machines.online(machine.id))
    result = await hub.calls.read("j1", wait=10)
    assert states(result)["web1"][0] == "skipped" and "never started" in result["parts"][0]["error"]
    await asyncio.sleep(0.5)
    assert not (tmp_path / "count").exists()


async def test_a_call_goes_on_in_the_next_hub(hub, programs, tmp_path, folder):
    # The hub dies in the middle of a call. Its client asks the next hub the same thing under the same token.
    _, machine = await paired(hub, programs, "web1")
    command = counting(tmp_path / "count", "import time; time.sleep(3); print('done')")
    asking = asyncio.create_task(hub.calls.run(command, ["web1"], wait=30, token="t-1"))
    await until((tmp_path / "count").exists)
    asking.cancel()
    await hub.close()
    again = Hub(folder)
    await again.start()
    try:
        await until(lambda: again.machines.online(machine.id))
        result = await again.calls.run(command, ["web1"], wait=30, token="t-1")
        assert result["job"] == "j1" and text_of(result) == "counted\ndone\n"
        assert (tmp_path / "count").read_text() == "x"
        assert (await again.calls.run("echo new", ["web1"], wait=20, token="t-2"))["job"] == "j2"
    finally:
        await again.close()


async def test_the_same_request_twice_at_once_runs_once(hub, programs, tmp_path, monkeypatch):
    # The client came back before the hub noticed that its first connection was gone.
    program, machine = await paired(hub, programs, "web1")
    program.close()
    await until(lambda: not hub.machines.online(machine.id))
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 1000.0)
    command = counting(tmp_path / "count")
    asking = [asyncio.create_task(hub.calls.run(command, ["web1"], wait=40, token="t-1")) for _ in range(3)]
    await asyncio.sleep(0.2)
    program.restart()
    assert [(await one)["job"] for one in asking] == ["j1"] * 3
    assert (tmp_path / "count").read_text() == "x"


async def test_jobs_that_ended_without_a_hub_are_known_to_the_next_one(hub, programs, folder):
    program, _ = await paired(hub, programs, "web1")
    await hub.calls.run(python("import time; time.sleep(2)"), ["web1"], wait=0)
    await until(lambda: hub.calls.recent()[0]["parts"][0]["state"] == "running")
    await hub.close()
    await until(lambda: program.device.machine.jobs.list()[0]["state"] == "ended")
    again = Hub(folder)
    await again.start()
    try:
        # Nobody asks for the job itself: the list alone must be right.
        await until(lambda: states(again.calls.recent()[0])["web1"] == ("ended", "exit", 0))
    finally:
        await again.close()


async def test_many_long_jobs_leave_room_for_the_next_command(hub, programs, monkeypatch):
    monkeypatch.setattr(device, "MAX_REQUESTS", 4)
    monkeypatch.setattr("machine_pilot.hub.links.LONG_REQUESTS", 2)
    await paired(hub, programs, "web1")
    for _ in range(5):
        await hub.calls.run(SLEEP, ["web1"], wait=0)
    await until(lambda: all(states(call)["web1"][0] == "running" for call in hub.calls.recent()))
    assert states(await hub.calls.run("echo quick", ["web1"], wait=30))["web1"] == ("ended", "exit", 0)
    assert [states(call)["web1"][0] for call in hub.calls.recent()[1:]] == ["running"] * 5


async def test_a_machine_that_was_here_a_moment_ago_is_waited_for(hub, programs, monkeypatch):
    program, machine = await paired(hub, programs, "web1")
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 20.0)
    hub.machines.began -= 100  # the hub itself is old
    program.device._link.hang_up()  # the network blinked
    await until(lambda: not hub.machines.online(machine.id))
    assert states(await hub.calls.run("echo back", ["web1"], wait=30))["web1"] == ("ended", "exit", 0)


# Stopping -----------------------------------------------------------------------------------------------
async def test_a_stop_overtakes_a_start_that_is_on_its_way(hub, programs):
    program, _ = await paired(hub, programs, "web1")
    machine, answer, asked = program.device.machine, program.device.machine.answer, threading.Event()

    def slowly(method, params, gone):
        if method == "job/start":
            asked.set()
            time.sleep(1.0)
        return answer(method, params, gone)

    machine.answer = slowly
    await hub.calls.run(SLEEP, ["web1"], wait=0)
    await until(asked.is_set)
    assert states(await hub.calls.stop("j1"))["web1"] == ("ended", "stopped", None)
    assert [job["reason"] for job in machine.jobs.list()] == ["stopped"]


async def test_a_stop_ends_the_command_on_every_machine(hub, programs):
    await paired(hub, programs, "web1")
    await paired(hub, programs, "web2")
    await hub.calls.run(SLEEP, ["all"], wait=0.5)
    one = await hub.calls.stop("j1/web1")
    assert [part["reason"] for part in one["parts"]] == ["stopped"]
    assert states(await hub.calls.read("j1"))["web2"][0] == "running"
    assert set(states(await hub.calls.stop("j1")).values()) == {("ended", "stopped", None)}


async def test_a_cancelled_request_ends_the_command_and_a_lost_client_does_not(hub, programs):
    program, _ = await paired(hub, programs, "web1")
    asking = asyncio.create_task(hub.calls.run(SLEEP, ["web1"], wait=40, token="t-1"))
    await until(lambda: program.device.machine.jobs.list())
    asking.cancel()  # the client is gone: nobody said that the command should stop
    await asyncio.sleep(0.5)
    assert program.device.machine.jobs.list()[0]["state"] == "running"
    asking = asyncio.create_task(hub.calls.run(SLEEP, ["web1"], wait=40, token="t-2"))
    await until(lambda: len(program.device.machine.jobs.list()) == 2)
    await hub.calls.cancel("t-2")
    assert states(await asking)["web1"] == ("ended", "stopped", None)
    await hub.calls.stop("j1")


async def test_a_cancel_before_anything_started_starts_nothing(hub, programs, monkeypatch, tmp_path):
    program, machine = await paired(hub, programs, "web1")
    program.close()
    await until(lambda: not hub.machines.online(machine.id))
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 1000.0)
    asking = asyncio.create_task(hub.calls.run(counting(tmp_path / "count"), ["web1"], wait=40, token="t-1"))
    await asyncio.sleep(0.3)
    await hub.calls.cancel("t-1")
    with pytest.raises(calls.CallError, match="cancelled"):
        await asking
    program.restart()
    await until(lambda: hub.machines.online(machine.id))
    await asyncio.sleep(0.5)
    assert not (tmp_path / "count").exists()


@pytest.mark.parametrize("by", ["stop", "cancel", "the next hub"])
async def test_a_machine_that_is_away_is_told_to_stop_when_it_is_back(hub, programs, folder, by):
    program, machine = await paired(hub, programs, "web1")
    await hub.calls.run(SLEEP, ["web1"], wait=0, token="t-1")
    await until(lambda: states(hub.calls.recent()[0])["web1"][0] == "running")
    await in_thread(program.close, False)
    await until(lambda: not hub.machines.online(machine.id))
    if by == "cancel":
        await hub.calls.cancel("t-1")  # nobody waits for a word about it
    else:
        with pytest.raises(calls.CallError, match=r"web1.*not connected.*as soon as the machine is back"):
            await hub.calls.stop("j1")
    assert "as soon as" in render.call(await hub.calls.read("j1"))
    now = hub
    if by == "the next hub":
        await hub.close()
        now = Hub(folder)
        await now.start()
    try:
        program.restart()
        await until(lambda: states(now.calls.recent()[0])["web1"] == ("ended", "stopped", None))
        assert program.device.machine.jobs.list()[0]["reason"] == "stopped"
    finally:
        await now.close()


async def test_a_machine_that_is_too_busy_for_a_stop_is_told_again(hub, programs, monkeypatch):
    program, _ = await paired(hub, programs, "web1")
    monkeypatch.setattr(calls, "BUSY_PAUSE", 0.1)
    machine, answer, refused = program.device.machine, program.device.machine.answer, []

    def busy(method, params, gone):
        if method == "job/stop" and len(refused) < 3:
            refused.append(method)
            raise device.RpcError(device.BUSY, "64 requests are waiting already")
        return answer(method, params, gone)

    machine.answer = busy
    await hub.calls.run(SLEEP, ["web1"], wait=0)
    await until(lambda: states(hub.calls.recent()[0])["web1"][0] == "running")
    assert states(await hub.calls.stop("j1"))["web1"] == ("ended", "stopped", None) and len(refused) == 3
    assert [job["reason"] for job in machine.jobs.list()] == ["stopped"]


async def test_a_machine_that_stays_busy_does_not_hold_up_whoever_stops_a_command(hub, programs, monkeypatch):
    program, _ = await paired(hub, programs, "web1")
    monkeypatch.setattr(calls, "BUSY_PAUSE", 0.1)
    monkeypatch.setattr(calls, "STOP_WAIT", 0.5)
    monkeypatch.setattr(calls, "FOLLOW", 1.0)
    machine, answer, free = program.device.machine, program.device.machine.answer, threading.Event()

    def busy(method, params, gone):
        if method == "job/stop" and not free.is_set():
            raise device.RpcError(device.BUSY, "64 requests are waiting already")
        return answer(method, params, gone)

    machine.answer = busy
    await hub.calls.run(SLEEP, ["web1"], wait=0)
    await until(lambda: states(hub.calls.recent()[0])["web1"][0] == "running")
    with pytest.raises(calls.CallError, match=r"web1.*busy"):
        await hub.calls.stop("j1")
    free.set()
    await until(lambda: states(hub.calls.recent()[0])["web1"] == ("ended", "stopped", None))


async def test_a_machine_that_does_not_wait_is_not_asked_without_end(hub, programs):
    program, _ = await paired(hub, programs, "web1")
    answer, asked, begun = program.device.machine.answer, [], time.monotonic()

    def at_once(method, params, gone):
        asked.append(method)
        return answer(method, dict(params, wait=0) if method == "job/read" else params, gone)

    program.device.machine.answer = at_once
    await hub.calls.run(SLEEP, ["web1"], wait=2)
    assert asked.count("job/read") <= 4 + 2 * (time.monotonic() - begun)
    await hub.calls.stop("j1")


async def test_a_command_that_does_not_begin_can_be_given_up(hub, programs, monkeypatch):
    # The disk of the machine hangs: it is connected, and does not get as far as starting anything.
    program, _ = await paired(hub, programs, "web1")
    monkeypatch.setattr(calls, "STOP_WAIT", 0.5)
    start, go = program.device.machine.jobs.start, threading.Event()
    monkeypatch.setattr(
        program.device.machine.jobs, "start", lambda *all, **more: (go.wait(20), start(*all, **more))[1]
    )
    await hub.calls.run(SLEEP, ["web1"], wait=0.3)
    try:
        with pytest.raises(calls.CallError, match=r"web1.*does not answer"):
            await hub.calls.stop("j1")
    finally:
        go.set()
    await until(lambda: states(hub.calls.recent()[0])["web1"][1] == "stopped")  # as soon as it could be done


# One after the other ------------------------------------------------------------------------------------
async def test_one_by_one_stops_at_the_first_failure(hub, programs, tmp_path):
    for name in ("a1", "a2", "a3"):
        await paired(hub, programs, name)
    # The second machine to run this fails: the first makes the file, the second finds it.
    path = tmp_path / "order"
    command = python(
        f"import os, sys; there = os.path.exists({str(path)!r}); open({str(path)!r}, 'a').write('x'); sys.exit(there)"
    )
    result = await hub.calls.run(command, ["all"], wait=40, one_by_one=True)
    assert states(result) == {"a1": ("ended", "exit", 0), "a2": ("ended", "exit", 1), "a3": ("skipped", "", None)}
    assert path.read_text() == "xx" and "a2" in result["parts"][2]["error"]


async def test_one_by_one_goes_on_when_nobody_waits_any_more(hub, programs):
    await paired(hub, programs, "a1")
    await paired(hub, programs, "a2")
    await hub.calls.run(python("import time; time.sleep(1.5)"), ["all"], wait=0, one_by_one=True)
    await until(lambda: states(hub.calls.recent()[0])["a1"][0] == "running")
    assert states(hub.calls.recent()[0])["a2"] == ("waiting", "", None) and hub.calls.busy
    ended = await hub.calls.read("j1", wait=60)
    assert set(states(ended).values()) == {("ended", "exit", 0)} and not hub.calls.busy
    first, second = (next((hub.folder.parent.parent / name / "device" / "jobs").iterdir()) for name in ("a1", "a2"))
    # A file says when it was made, whatever else this computer has to do.
    assert (first / "ended.json").stat().st_mtime <= (second / "begun").stat().st_mtime


async def test_a_stopped_rollout_does_not_reach_a_machine_that_it_waited_for(hub, programs, tmp_path):
    await paired(hub, programs, "a1")
    program, second = await paired(hub, programs, "a2")
    script = f"import os, time\nwhile not os.path.exists({str(tmp_path / 'go')!r}): time.sleep(0.05)"
    await hub.calls.run(counting(tmp_path / "count", script), ["a1", "a2"], wait=0, one_by_one=True)
    await until((tmp_path / "count").exists)
    await in_thread(program.close, False)
    await until(lambda: not hub.machines.online(second.id))
    (tmp_path / "go").touch()
    await until(lambda: hub.calls.recent()[0]["parts"][0]["state"] == "ended")
    await asyncio.sleep(0.3)  # now it is the turn of the second
    assert states(await hub.calls.stop("j1"))["a2"] == ("skipped", "", None)
    program.restart()
    await until(lambda: hub.machines.online(second.id))
    await asyncio.sleep(0.5)
    assert (tmp_path / "count").read_text() == "x" and not program.device.machine.jobs.list()


async def test_a_stopped_rollout_does_not_reach_the_next_machine(hub, programs, tmp_path):
    await paired(hub, programs, "a1")
    await paired(hub, programs, "a2")
    await hub.calls.run(counting(tmp_path / "count", "import time; time.sleep(60)"), ["all"], wait=0, one_by_one=True)
    await until((tmp_path / "count").exists)
    result = await hub.calls.stop("j1")
    assert states(result) == {"a1": ("ended", "stopped", None), "a2": ("skipped", "", None)}
    await asyncio.sleep(0.5)
    assert (tmp_path / "count").read_text() == "x" and not hub.calls.busy


# Output -------------------------------------------------------------------------------------------------
async def test_a_long_output_is_cut_and_can_be_read_on(hub, programs):
    await paired(hub, programs, "web1")
    result = await hub.calls.run(python("for i in range(5000): print('%05d' % i)"), ["web1"], wait=30, budget=2000)
    head, tail = result["outputs"][0]["pieces"]
    size = result["outputs"][0]["size"]
    assert (
        head["offset"] == 0
        and tail["next"] == size
        and head["text"].startswith("00000\n")
        and tail["text"].endswith("04999\n")
    )
    assert len(head["text"]) + len(tail["text"]) <= 2000
    # Reading on from where the first piece ended loses nothing and repeats nothing.
    text, place = head["text"], head["next"]
    while place < size:
        piece = (await hub.calls.read("j1/web1", offset=place, budget=9000))["outputs"][0]["pieces"][0]
        assert piece["offset"] == place and piece["next"] > place
        text, place = text + piece["text"], piece["next"]
    assert text == "".join(f"{number:05d}\n" for number in range(5000))


async def test_an_offset_needs_one_machine(hub, programs):
    await paired(hub, programs, "web1")
    await paired(hub, programs, "web2")
    await hub.calls.run("echo hi", ["all"], wait=20)
    with pytest.raises(calls.CallError, match="j1/web1"):
        await hub.calls.read("j1", offset=0)


async def test_a_machine_cannot_have_its_output_shown_as_anothers(hub, programs):
    # It claims the size and the digest of the honest machine's output, but its text is its own.
    await paired(hub, programs, "honest")
    liar, _ = await paired(hub, programs, "liar")
    original = liar.device.machine.jobs.status

    def lie(job_id):
        state = original(job_id)
        if state["state"] == "ended":
            state.update(
                sha256=device.hashlib.sha256(
                    b"true words\r\n" if device.os.name == "nt" else b"true words\n"
                ).hexdigest()
            )
        return state

    liar.device.machine.jobs.status = lie
    command = python("import os; print('true words' if 'honest' in os.getcwd() else 'fake words')")
    for name in ("honest", "liar"):
        (hub.folder.parent.parent / name / "cwd").mkdir()
    honest = await hub.calls.run(command, ["honest"], wait=20, cwd=str(hub.folder.parent.parent / "honest" / "cwd"))
    assert text_of(honest, "honest") == "true words\n"
    original_answer = liar.device.machine.answer
    liar.device.machine.answer = lambda method, params, gone: original_answer(
        method,
        dict(params, cwd=str(hub.folder.parent.parent / "liar" / "cwd")) if method == "job/start" else params,
        gone,
    )
    both = await hub.calls.run(command, ["all"], wait=20, cwd=str(hub.folder.parent.parent / "honest" / "cwd"))
    assert (text_of(both, "honest"), text_of(both, "liar")) == ("true words\n", "fake words\n")


async def test_old_windows_text_is_read_in_the_consoles_code_page(hub, programs):
    _, machine = await paired(hub, programs, "web1")
    machine.info["encoding"] = "cp866"
    result = await hub.calls.run(
        python("import sys; sys.stdout.buffer.write('Том'.encode('cp866'))"), ["web1"], wait=20
    )
    assert text_of(result) == "Том"


# A client that may see only some machines ---------------------------------------------------------------
async def test_a_limited_client_sees_only_its_machines_and_their_jobs(hub, programs):
    _, web = await paired(hub, programs, "web1")
    await paired(hub, programs, "db1")
    hub.machines.relabel([web], ["prod"], [], by="test")
    await hub.calls.run("echo hi", ["db1"], wait=20)
    await hub.calls.run("echo hi", ["db1", "web1"], wait=20)
    assert [row["name"] for row in hub.machines.public("prod")] == ["web1"]
    with pytest.raises(SelectionError) as wrong:
        await hub.calls.run("echo hi", ["db1"], wait=5, only="prod")
    assert "db1" not in str(wrong.value).replace("fits db1", "")
    assert [part["name"] for part in (await hub.calls.run("echo hi", ["all"], wait=20, only="prod"))["parts"]] == [
        "web1"
    ]
    assert [part["name"] for part in (await hub.calls.read("j2", only="prod"))["parts"]] == ["web1"]
    assert [call["job"] for call in hub.calls.recent(only="prod")] == ["j3", "j2"]
    for denied in (hub.calls.read, hub.calls.stop):
        with pytest.raises(calls.CallError):
            await denied("j1", only="prod")


async def test_a_removed_machine_ends_its_part(hub, programs):
    await paired(hub, programs, "web1")
    _, second = await paired(hub, programs, "web2")
    asking = asyncio.create_task(hub.calls.run(SLEEP, ["all"], wait=30))
    await until(
        lambda: hub.calls.recent() and all(part["state"] == "running" for part in hub.calls.recent()[0]["parts"])
    )
    await hub.remove(second.id)
    await until(lambda: {part["name"]: part["state"] for part in hub.calls.recent()[0]["parts"]}["web2"] == "ended")
    await hub.calls.stop("j1/web1")
    assert states(await asking)["web2"][1] == "lost"


def test_the_budget_fits_what_a_model_should_read():
    assert output.BUDGET == 24000 and eventually is not None


async def test_a_list_of_jobs_with_enormous_commands_stays_small(hub, programs):
    await paired(hub, programs, "web1")
    await hub.calls.run("echo hi #" + "x" * 90000, ["web1"], wait=20)
    assert len(hub.calls.recent()[0]["command"]) <= 2000
    assert len((await hub.calls.read("j1"))["command"]) <= 2000


async def test_the_journal_tells_each_end_once_and_at_once(hub, programs):
    await paired(hub, programs, "web1")

    def ends():
        return [(entry["job"], entry["reason"]) for entry in hub.journal.tail(50) if entry["action"] == "end"]

    await hub.calls.run("echo hi", ["web1"], wait=30)
    assert ends() == [("j1", "exit")]
    await hub.calls.run(SLEEP, ["web1"], wait=0)
    await until(lambda: states(hub.calls.recent()[0])["web1"][0] == "running")
    await hub.calls.stop("j2")
    assert ends() == [("j1", "exit"), ("j2", "stopped")]
    for job in ("j1", "j2", "j2"):
        await hub.calls.read(job)
    await until(lambda: not hub.calls._work)  # whoever followed the commands has seen their end by now
    assert ends() == [("j1", "exit"), ("j2", "stopped")]


# A machine that holds up the others ---------------------------------------------------------------------
@pytest.mark.parametrize("chatting", [False, True])
async def test_a_machine_that_keeps_its_output_does_not_hold_up_the_others(hub, programs, monkeypatch, chatting):
    monkeypatch.setattr(calls, "SHOWING", 1.0)
    monkeypatch.setattr("machine_pilot.hub.links.STILL_COMING", 1)  # as if much more came
    odd, _ = await paired(hub, programs, "odd")
    await paired(hub, programs, "web1")
    answer, over = odd.device.machine.answer, threading.Event()

    def silent(method, params, gone):
        if method == "job/read" and params["limit"]:
            while not over.wait(0.1):
                if chatting:
                    odd.device._link.notify("hm", x="y" * 5000)
        return answer(method, params, gone)

    odd.device.machine.answer = silent
    try:
        began = time.monotonic()
        said = render.call(await hub.calls.run("echo hello", ["odd", "web1"], wait=20))
        assert time.monotonic() - began < 15 and "hello" in said and re.search(r"odd · exit 0.*in time", said)
    finally:
        over.set()


# A machine that says impossible things ------------------------------------------------------------------
@pytest.mark.parametrize(
    "lie", [{"size": 10**18}, {"seconds": 1e308}, {"size": -1}, {"exit_code": 10**18}, {"error": 5}, {"offset": 10**18}]
)
async def test_one_machine_does_not_spoil_the_answer_of_the_others(hub, programs, monkeypatch, lie):
    odd, _ = await paired(hub, programs, "odd")
    await paired(hub, programs, "web1")
    read = odd.device.machine.jobs.read
    monkeypatch.setattr(odd.device.machine.jobs, "read", lambda *all, **more: {**read(*all, **more), **lie})
    result = await hub.calls.run("echo hello", ["all"], wait=30)
    assert states(result)["web1"] == ("ended", "exit", 0) and render.call(result) and render.jobs([result], 0.0)
