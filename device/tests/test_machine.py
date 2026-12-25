"""What a hub can ask of a machine, when the program there is ending, or another hub is at work in the same account."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
import time

import machine_pilot_device as device
import pytest
from helpers import Console, eventually, python
from people import Running

GONE = threading.Event()


@pytest.fixture
def folder(tmp_path):
    return device.make_private(tmp_path / "account" / "device")


def machine(folder, **options):
    return device.Machine(folder, say=lambda text: None, **options)


def rights(path):
    """Who may do what at a path, as Windows has it."""
    said = subprocess.run(["icacls", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
    lines = said.decode("ascii", "replace").splitlines()
    return [line.replace(str(path), "").strip() for line in lines if ":(" in line]


def writing(path, identifier, offset, data, whole=None):
    ask = {"id": identifier, "path": str(path), "offset": offset, "data": base64.b64encode(data).decode()}
    return dict(ask, last=True, sha256=hashlib.sha256(whole).hexdigest()) if whole is not None else ask


# The end of the program ---------------------------------------------------------------------------------
def test_what_comes_too_late_is_refused_before_anything_is_touched(folder, tmp_path):
    one, target = machine(folder), tmp_path / "file"
    one.answer("file/write", writing(target, "write-aaaa-1", 0, b"abc"), GONE)
    one.unbroken.finish()
    for method, params in (
        ("file/write", writing(target, "write-aaaa-1", 3, b"def", b"abcdef")),
        ("job/start", {"id": "job-aaaa-1", "command": "echo hi"}),
        ("folder/make", {"path": str(tmp_path / "new")}),
    ):
        with pytest.raises(device.RpcError) as refused:
            one.answer(method, params, GONE)
        assert refused.value.code == device.BUSY
    assert not (tmp_path / "new").exists()
    # The hub asks again over the next connection.
    told = machine(folder).answer("file/write", writing(target, "write-aaaa-1", 3, b"def", b"abcdef"), GONE)
    assert told["result"] == "created" and target.read_bytes() == b"abcdef"


@pytest.mark.parametrize("sign", [KeyboardInterrupt, SystemExit])
def test_a_signal_does_not_end_the_wait_for_what_must_not_break(monkeypatch, sign):
    unbroken, came = device.Unbroken(), []
    wait_for = threading.Condition.wait_for

    def interrupted(self, check, timeout=None):
        if len(came) < 3:  # Ctrl+C again and again, or the terminal is closed as well
            came.append(sign)
            raise sign
        return wait_for(self, check, timeout)

    monkeypatch.setattr(threading.Condition, "wait_for", interrupted)
    with unbroken:
        ending = Running(unbroken.finish)
        time.sleep(0.3)
        assert ending.thread.is_alive()
    ending.end(5)
    assert len(came) == 3 and ending.error is None


# Its journal --------------------------------------------------------------------------------------------
def test_a_command_is_in_the_journal_before_it_runs(folder, monkeypatch):
    # A hostile hub could end the connection in just that moment, and the owner would never see what ran.
    one, seen = machine(folder), []
    start = device.JobStore._supervisor

    def looking(self, place):
        seen.append((folder / "journal.log").read_text(encoding="utf-8"))
        return start(self, place)

    monkeypatch.setattr(device.JobStore, "_supervisor", looking)
    for _ in range(2):  # the hub asks again, as after a broken connection
        one.answer("job/start", {"id": "job-aaaa-1", "command": "echo hi"}, GONE)
    assert len(seen) == 1 and "echo hi" in seen[0]
    lines = (folder / "journal.log").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["action"] for line in lines] == ["run"]


# Two hubs in one account ----------------------------------------------------------------------------------
def test_cleaning_leaves_what_another_hub_begins_meanwhile(folder, tmp_path):
    one, other = machine(folder, guest=True), machine(folder, guest=True)
    one.answer("job/start", {"id": "job-aaaa-1", "command": python("import time; time.sleep(60)")}, GONE)
    other.answer("file/write", writing(tmp_path / "file", "copy-bbbb-1", 0, b"abc"), GONE)
    stop = one.jobs.stop

    def slowly(job_id, *more):  # while the first command is ended, the other hub starts one
        other.answer("job/start", {"id": "job-bbbb-1", "command": python("print('done')")}, GONE)
        return stop(job_id, *more)

    one.jobs.stop = slowly
    assert one.answer("clean", {"hub": "aaaa"}, GONE) == {"others": True}
    ended = other.answer("job/read", {"id": "job-bbbb-1", "wait": 30, "until": "end"}, GONE)
    assert (ended["reason"], base64.b64decode(ended["data"]).strip()) == ("exit", b"done")
    told = other.answer("file/write", writing(tmp_path / "file", "copy-bbbb-1", 3, b"def", b"abcdef"), GONE)
    assert told["result"] == "created"
    assert other.answer("clean", {"hub": "bbbb"}, GONE) == {"others": False} and not folder.exists()


def test_the_journal_of_a_machine_that_is_paired_as_well_stays(folder):
    # The last hub that comes over ssh leaves. What the owner pairs with and can read later is not its own to remove.
    one = machine(folder, guest=True)
    (folder / "pairing.json").write_text("{}")
    one.answer("job/start", {"id": "job-aaaa-1", "command": "echo hi"}, GONE)
    one.answer("job/read", {"id": "job-aaaa-1", "wait": 30, "until": "end"}, GONE)
    assert one.answer("clean", {"hub": "aaaa"}, GONE) == {"others": False}
    assert sorted(path.name for path in folder.iterdir()) == ["journal.log", "pairing.json"]
    assert "echo hi" in (folder / "journal.log").read_text(encoding="utf-8")


def test_a_hub_that_only_copies_is_another_hub_too(folder, tmp_path):
    one, other = machine(folder, guest=True), machine(folder, guest=True)
    other.answer("file/write", writing(tmp_path / "file", "copy-bbbb-1", 0, b"abc"), GONE)
    assert one.answer("clean", {"hub": "aaaa"}, GONE) == {"others": True}
    told = other.answer("file/write", writing(tmp_path / "file", "copy-bbbb-1", 3, b"def", b"abcdef"), GONE)
    assert told["result"] == "created"


def test_a_job_starts_though_its_folder_is_cleaned_away_in_that_moment(folder, monkeypatch):
    one, done = machine(folder), []
    make = device.make_private

    def cleaned(place):
        made = make(place)
        if place == one.jobs.folder and not done:
            done.append(1)
            place.rmdir()
        return made

    monkeypatch.setattr(device, "make_private", cleaned)
    one.answer("job/start", {"id": "job-aaaa-1", "command": python("print('hi')")}, GONE)
    ended = one.answer("job/read", {"id": "job-aaaa-1", "wait": 30, "until": "end"}, GONE)
    assert done and ended["reason"] == "exit"


# One account in two ways ----------------------------------------------------------------------------------
@pytest.mark.skipif(os.name != "nt", reason="rights as Windows has them")
def test_what_an_administrator_makes_over_ssh_does_not_shut_out_the_same_person_at_the_screen(folder, tmp_path):
    # Python 3.13 gives a folder that is made for the owner alone to its owner, who is "Administrators" then.
    one = machine(folder, guest=True)
    one.answer("job/start", {"id": "job-aaaa-1", "command": "echo hi"}, GONE)
    one.answer("folder/make", {"path": str(tmp_path / "copy"), "mode": 0o700}, GONE)  # as it had them on Linux
    one.answer("file/write", writing(tmp_path / "file", "write-aaaa-1", 0, b"abc"), GONE)
    for path in (folder, folder / "jobs", folder / "jobs" / "job-aaaa-1", folder / "pieces", tmp_path / "copy"):
        usual = path.parent / "usual"  # made in the ordinary way
        usual.mkdir(exist_ok=True)
        assert rights(path) == rights(usual) != [], path
    one.answer("job/read", {"id": "job-aaaa-1", "wait": 30, "until": "end"}, GONE)


@pytest.mark.skipif(os.name != "nt", reason="PATH as Windows has it")
def test_commands_over_ssh_find_what_the_user_has_installed(monkeypatch):
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            own = os.path.expandvars(winreg.QueryValueEx(key, "Path")[0])
        except FileNotFoundError:
            own = ""
    system = os.path.join(os.environ["SYSTEMROOT"], "System32")
    monkeypatch.setenv("PATH", system)  # what some versions of the SSH server leave of it
    for _ in range(2):  # and nothing comes in twice
        device.complete_path()
        places = os.environ["PATH"].split(os.pathsep)
        assert places[0] == system and {place.rstrip("\\").lower() for place in own.split(os.pathsep) if place} <= {
            place.rstrip("\\").lower() for place in places
        }
        assert len({os.path.normcase(place.rstrip("\\")) for place in places}) == len(places)


# The console --------------------------------------------------------------------------------------------
def test_a_console_that_takes_nothing_holds_up_no_request(folder, monkeypatch):
    # Whoever marks text with the mouse in a console of Windows stops its output until they are done.
    person, console = device.Person(), Console()
    monkeypatch.setattr(sys, "stdout", console)
    one = device.Machine(folder, say=person.tell)
    began = time.monotonic()
    for number in range(3):
        one.answer("folder/make", {"path": str(folder.parent / str(number))}, GONE)
    assert time.monotonic() - began < 5
    console.free.set()
    person.say("the end")  # after all that was told before
    said = "".join(console.shown)
    assert said.count("write") == 3 and said.index("write") < said.index("the end")
    assert eventually(lambda: "the end" in "".join(console.shown))
