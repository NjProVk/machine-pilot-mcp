"""A paired machine at work: what it tells the hub, what it answers, how it comes back after a break."""

import asyncio
import base64
import hashlib
import os
import socket
import sys
import threading
import time

import machine_pilot_device as device
import pytest
from helpers import Console, eventually, python
from people import Running, Someone
from standin import StandInHub


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(device, "RETRY_FIRST", 0.05)
    monkeypatch.setattr(device, "SEEK_SECONDS", 0.3)


@pytest.fixture
def program(hub):
    made = paired_with(hub)
    yield made
    made.stop()
    made.machine.jobs.stop_all()


def paired_with(hub, **options):
    folder = device.make_private(device.state_folder() / "device")
    device.Pairing(hub.fingerprint, ["127.0.0.1"], hub.port, "m1", "s3cret", "DESK").save(folder / "pairing.json")
    return device.Device(person=Someone(present=False), **options)


def welcome(hub, wait=15):
    caller = hub.caller(wait)
    hello = caller.read()
    assert hello["method"] == "hello"
    caller.result(hello, protocol=1)
    return caller, hello["params"]


def test_a_hub_that_is_where_it_was_is_not_kept_waiting_by_the_search(hub, monkeypatch):
    monkeypatch.setattr(device, "SEEK_SECONDS", 30.0)
    program, began = paired_with(hub), time.monotonic()
    program._dial(program.pairing).close()
    assert time.monotonic() - began < 15


def test_the_machine_says_who_it_is(hub, program):
    Running(program.serve)
    _, hello = welcome(hub)
    assert (hello["id"], hello["secret"], hello["protocols"]) == ("m1", "s3cret", [1])
    machine = hello["machine"]
    assert machine["hostname"] == socket.gethostname() and machine["program"] == device.VERSION
    assert machine["os"] and machine["system"] and machine["user"] and machine["home"]
    assert machine["shell"] in ("powershell", "pwsh", "bash", "sh")
    for key in ("encoding", "file_encoding"):
        assert machine[key].startswith("cp") if os.name == "nt" else machine[key] == "utf-8"
    assert hello["allows"] == ["read", "write", "run"] and hello["max_timeout"] == 0


def test_a_job_over_the_wire(hub, program):
    Running(program.serve)
    caller, _ = welcome(hub)
    started = caller.ask(1, "job/start", id="job-00000001", command=python("print('hi')"))["result"]
    assert started["new"] is True
    ended = caller.ask(2, "job/read", id="job-00000001", offset=0, limit=100, wait=20, until="end")["result"]
    assert (ended["state"], ended["exit_code"]) == ("ended", 0)
    assert base64.b64decode(ended["data"]).strip() == b"hi"
    assert caller.ask(3, "job/list")["result"]["jobs"][0]["id"] == "job-00000001"
    assert caller.ask(4, "job/stop", id="job-00000001")["result"]["reason"] == "exit"
    assert "job-00000001" in program.person.text and "exec(" in program.person.text  # its owner sees each command
    journal = (device.state_folder() / "device" / "journal.log").read_text(encoding="utf-8")
    assert "job-00000001" in journal and "exec(" in journal


def test_waiting_for_one_job_does_not_hold_up_the_rest(hub, program):
    Running(program.serve)
    caller, _ = welcome(hub)
    caller.ask(1, "job/start", id="job-00000001", command=python("import time; time.sleep(30)"))
    for number in range(10, 30):
        caller.write(
            {
                "jsonrpc": "2.0",
                "id": number,
                "method": "job/read",
                "params": {"id": "job-00000001", "wait": 20, "until": "end"},
            }
        )
    started = time.monotonic()
    assert caller.ask(2, "ping")["result"] == {}
    assert caller.ask(3, "job/stop", id="job-00000001")["result"]["reason"] == "stopped"
    for number in range(10, 30):
        assert caller.answer(number)["result"]["state"] == "ended"
    assert time.monotonic() - started < 15


def test_files_over_the_wire(hub, program, tmp_path):
    Running(program.serve)
    caller, _ = welcome(hub)
    path, content = str(tmp_path / "notes" / "file"), b"\x00one\n" * 100
    data, digest = base64.b64encode(content).decode(), hashlib.sha256(content).hexdigest()
    written = caller.ask(1, "file/write", id="write-0001", path=path, offset=0, data=data, last=True, sha256=digest)
    assert written["result"] == {"path": path, "size": len(content), "result": "created"}
    read = caller.ask(2, "file/read", path=path, offset=5, limit=10)["result"]
    assert base64.b64decode(read["data"]) == content[5:15] and read["size"] == len(content)
    assert caller.ask(3, "file/read", path=path, line=-1, digest=True)["result"]["sha256"] == digest
    assert caller.ask(4, "folder/make", path=str(tmp_path / "notes" / "sub"))["result"]["created"] is True
    listed = caller.ask(5, "file/read", path=str(tmp_path / "notes"))["result"]
    assert [entry["name"] for entry in listed["entries"]] == ["file", "sub"]
    caller.ask(6, "file/write", id="write-0002", path=path, offset=0, data=data)
    assert caller.ask(7, "file/drop", id="write-0002", path=path)["result"] == {}
    assert sorted(os.listdir(str(tmp_path / "notes"))) == ["file", "sub"]
    assert "write    " + path in program.person.text and "read     " + path in program.person.text


def test_the_owner_can_let_others_only_read(hub, tmp_path):
    program = paired_with(hub)
    device.Limits(read_only=True).save(program.folder / "limits.json")
    Running(program.serve)
    caller, hello = welcome(hub)
    assert hello["allows"] == ["read"]
    path = str(tmp_path / "file")
    # Whoever can write files can run commands: a profile, a scheduled task. So both go together.
    write = {"id": "write-0001", "path": path, "data": "", "last": True, "sha256": hashlib.sha256().hexdigest()}
    for number, (method, params) in enumerate(
        [
            ("job/start", {"id": "job-00000001", "command": "echo hi"}),
            ("file/write", write),
            ("file/drop", {"id": "write-0001", "path": path}),
            ("folder/make", {"path": path}),
        ]
    ):
        refused = caller.ask(number, method, **params)["error"]
        assert refused["code"] == device.NOT_ALLOWED and "--read-only" in refused["message"]
    assert not os.path.exists(path) and caller.ask(9, "file/read", path=str(tmp_path))["result"]["kind"] == "folder"
    program.stop()


def test_a_paired_machine_keeps_its_own_journal(hub, program):
    # It is the record of its owner. The other computer cannot take it away.
    Running(program.serve)
    caller, _ = welcome(hub)
    caller.ask(1, "job/start", id="job-aaaa-1", command=python("print('hi')"))
    caller.ask(2, "job/read", id="job-aaaa-1", wait=20, until="end")
    assert caller.ask(3, "clean", hub="aaaa")["result"] == {"others": False}
    assert caller.ask(4, "job/list")["result"]["jobs"] == []
    journal = (device.state_folder() / "device" / "journal.log").read_text(encoding="utf-8")
    assert "job-aaaa-1" in journal and '"clean"' in journal and "clean" in program.person.text


@pytest.mark.parametrize(
    ("method", "params", "code"),
    [
        ("nothing/here", {}, device.METHOD_NOT_FOUND),
        ("job/start", {}, device.INVALID_PARAMS),
        ("job/start", {"id": "job-00000001", "command": 5}, device.INVALID_PARAMS),
        ("job/start", {"id": "job-00000001", "command": "echo hi", "stop_after": "soon"}, device.INVALID_PARAMS),
        ("job/start", {"id": "job-00000001", "command": "echo hi", "cwd": 5}, device.INVALID_PARAMS),
        ("job/start", {"id": "../../00000001", "command": "echo hi"}, device.INVALID_PARAMS),
        ("job/read", {"id": "job-00000001"}, device.NO_SUCH_JOB),
        ("job/read", {"id": "job-00000001", "offset": True}, device.INVALID_PARAMS),
        ("job/read", {"id": "job-00000001", "limit": -1}, device.INVALID_PARAMS),
        ("job/read", {"id": "job-00000001", "wait": 1e9}, device.NO_SUCH_JOB),
        ("job/stop", {}, device.INVALID_PARAMS),
        ("job/stop", [], device.INVALID_REQUEST),
        ("file/read", {}, device.INVALID_PARAMS),
        ("file/read", {"path": "nowhere-at-all"}, device.NO_SUCH_FILE),
        ("file/read", {"path": "/", "line": "last"}, device.INVALID_PARAMS),
        ("file/write", {"path": "x", "id": "write-0001", "data": "*"}, device.INVALID_PARAMS),
        ("file/write", {"path": "x", "id": "write-0001", "data": "", "last": True}, device.INVALID_PARAMS),
        ("file/write", {"path": "x", "id": "write-0001", "data": "", "offset": -1}, device.INVALID_PARAMS),
        ("folder/make", {"path": 7}, device.INVALID_PARAMS),
    ],
)
def test_a_wrong_request_is_answered_and_harms_nothing(hub, program, method, params, code):
    Running(program.serve)
    caller, _ = welcome(hub)
    caller.write({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert caller.answer(1)["error"]["code"] == code
    assert caller.ask(2, "ping")["result"] == {}


@pytest.mark.parametrize("value", [b"NaN", b"Infinity", b"-Infinity", b"1e400", b"-1e400", b"1" * 21])
def test_numbers_that_are_none_are_not_taken(value):
    # Python would read them, and whoever counts with them would fail far from here.
    with pytest.raises(ValueError):
        device.decode(b'{"size": ' + value + b"}\n")


@pytest.mark.parametrize(
    "garbage",
    [b"GET / HTTP/1.1\r\n\r\n", b"[1, 2]\n", b"\x00\xff\xfe\n", b'{"id": 1, "met', b"x" * (device.MAX_LINE + 2)],
    ids=["http", "list", "bytes", "cut", "endless"],
)
def test_garbage_ends_the_connection_not_the_program(hub, program, garbage):
    Running(program.serve)
    caller, _ = welcome(hub)
    try:
        caller.raw(garbage)
    except OSError:
        pass  # it was cut off before the end of it
    caller.close()
    again, _ = welcome(hub)
    assert again.ask(1, "ping")["result"] == {}


def test_a_job_goes_on_while_the_connection_is_gone(hub, program, tmp_path):
    count = tmp_path / "count"
    command = python("import time; open(%r, 'a').write('x'); time.sleep(1.5); print('done')" % str(count))
    Running(program.serve)
    caller, _ = welcome(hub)
    # The connection breaks right after the request: the hub does not know whether it arrived.
    caller.write({"id": 1, "method": "job/start", "params": {"id": "job-00000001", "command": command}})
    assert eventually(count.exists)
    caller.close()
    again, _ = welcome(hub)
    assert again.ask(1, "job/start", id="job-00000001", command=command)["result"]["new"] is False
    ended = again.ask(2, "job/read", id="job-00000001", wait=20, until="end")["result"]
    assert ended["exit_code"] == 0 and count.read_text() == "x"


def test_silence_means_the_connection_is_dead(hub, program, monkeypatch):
    monkeypatch.setattr(device, "IDLE", 0.5)
    Running(program.serve)
    welcome(hub)
    welcome(hub)


def test_another_program_in_the_hubs_place_is_refused(hub, stranger, program):
    program.pairing.port = stranger.port
    serving = Running(program.serve)
    assert eventually(lambda: "another certificate" in program.person.text)
    assert stranger.learned_nothing()
    program.stop()
    serving.end()
    assert device.Pairing.load(device.state_folder() / "device" / "pairing.json")


def test_the_hub_is_found_at_its_new_place(hub):
    # The address is known, the port behind it is not: the hub answers the question for itself.
    moved = StandInHub()
    program = paired_with(hub)
    hub.deaf()
    serving = Running(program.serve)
    asked, source = hub.datagram()
    assert asked["type"] == "seek" and program.pairing.fingerprint.hex() not in str(asked)
    assert asked["tag"] == device.seek_tag(hub.fingerprint, bytes.fromhex(asked["nonce"]))
    hub.tell(source, type="here", port=moved.port)
    welcome(moved)
    assert eventually(lambda: program.pairing.port == moved.port)
    program.stop()
    serving.end()
    moved.close()


# The end of a pairing -----------------------------------------------------------------------------------
@pytest.mark.parametrize("word", ["revoked", "replaced", "forget"])
def test_the_end_waits_for_a_file_that_is_being_written_over(hub, program, tmp_path, monkeypatch, watchful, word):
    target, new = tmp_path / "file", b"n" * 100000
    target.write_bytes(b"o" * 100000)
    os.link(str(target), str(tmp_path / "other name"))
    copy, begun = device.shutil.copyfileobj, threading.Event()

    def slowly(source, out, size):
        begun.set()
        time.sleep(1.0)
        copy(source, out, size)

    monkeypatch.setattr(device.shutil, "copyfileobj", slowly)
    serving = Running(program.serve)
    caller, _ = welcome(hub)
    data = base64.b64encode(new).decode()
    more = {"last": True, "sha256": hashlib.sha256(new).hexdigest()}
    ask = dict(more, id="write-aaaa-1", path=str(target), offset=0, data=data)
    caller.write({"jsonrpc": "2.0", "id": 1, "method": "file/write", "params": ask})
    assert begun.wait(10)
    if word == "forget":
        (program.folder / "pairing.json").unlink()
    else:
        caller.write({"jsonrpc": "2.0", "method": word})
    serving.end()
    assert target.read_bytes() == new


def test_only_the_jobs_of_the_hub_that_leaves_are_ended(hub, program):
    # Another computer works in this account over ssh.
    serving = Running(program.serve)
    caller, _ = welcome(hub)
    names = [hub.job(), "job-bbbb2222-1"]
    for number, name in enumerate(names):
        caller.ask(number, "job/start", id=name, command=python("import time; time.sleep(60)"))
    caller.write({"jsonrpc": "2.0", "method": "revoked"})
    assert serving.end().value == 3
    jobs = program.machine.jobs
    assert eventually(lambda: jobs.status(names[0])["reason"] == "stopped")
    assert jobs.status(names[1])["state"] == "running"


def test_a_revoked_machine_forgets_the_hub_and_ends_its_jobs(hub, program):
    device.Limits(max_timeout=90).save(program.folder / "limits.json")
    serving = Running(program.serve)
    caller, _ = welcome(hub)
    caller.ask(1, "job/start", id=hub.job(), command=python("import time; time.sleep(60)"))
    caller.write({"jsonrpc": "2.0", "method": "revoked"})
    assert serving.end().value == 3
    assert not (program.folder / "pairing.json").exists() and (program.folder / "limits.json").exists()
    assert eventually(lambda: program.machine.jobs.status(hub.job())["reason"] == "stopped")


@pytest.mark.parametrize("code", [device.UNKNOWN_DEVICE, device.REVOKED])
def test_a_hub_that_does_not_know_the_machine_ends_the_pairing(hub, program, code):
    serving = Running(program.serve)
    caller = hub.caller()
    caller.error(caller.read(), code, "not one of my machines")
    assert serving.end().value == 3 and "not one of my machines" in program.person.text
    assert not (program.folder / "pairing.json").exists()


def test_without_a_common_protocol_the_person_reads_what_to_do(hub, program):
    Running(program.serve)
    for _ in range(3):
        caller = hub.caller()
        caller.error(caller.read(), device.NO_COMMON_PROTOCOL, "this hub speaks 2 and newer")
    assert eventually(lambda: "machine-pilot-device@latest" in program.person.text)
    assert program.person.text.count("this hub speaks 2") == 1  # said once, not at every attempt
    assert (program.folder / "pairing.json").exists()


def test_a_copy_of_this_machine_makes_the_program_stop(hub, program):
    serving = Running(program.serve)
    caller, _ = welcome(hub)
    caller.write({"jsonrpc": "2.0", "method": "replaced"})
    assert serving.end().value == 1 and "another program" in program.person.text.lower()
    assert (program.folder / "pairing.json").exists()


def test_a_machine_that_was_asleep_connects_anew_at_once(hub, program, monkeypatch):
    # The hub has long given it up. The clock that measures silence stands still during the sleep on most systems.
    monkeypatch.setattr(device, "WATCH_EVERY", 0.2)
    Running(program.serve)
    before, _ = welcome(hub)
    assert hub.quiet(1.0)
    clock = device.time.time
    monkeypatch.setattr(device.time, "time", lambda: clock() + 3600)
    after, hello = welcome(hub, 5)
    assert hello["id"] == "m1" and hub.quiet(1.0) and before is not after  # once


def test_a_console_that_takes_nothing_does_not_keep_the_machine_away(hub, program, monkeypatch):
    # Somebody has marked text in the window when the connection broke, and has gone to lunch.
    program.person, console = device.Person(), Console()
    program.machine.say = program.person.tell
    monkeypatch.setattr(sys, "stdout", console)
    Running(program.serve)
    try:
        for _ in range(2):
            caller, _ = welcome(hub)
            assert caller.ask(1, "folder/make", path=str(program.folder / "new"))["result"]
            caller.close()
    finally:
        console.free.set()


def test_the_program_runs_once_on_a_machine(hub, program):
    Running(program.serve)
    welcome(hub)
    second = device.Device(person=Someone(present=False))
    assert second.serve() == 1 and "already" in second.person.text


# What its owner says in another terminal ------------------------------------------------------------------
@pytest.fixture
def watchful(monkeypatch):
    monkeypatch.setattr(device, "WATCH_EVERY", 0.2)


def test_forgetting_ends_the_program_that_is_running(hub, program, watchful, capsys):
    serving = Running(program.serve)
    caller, _ = welcome(hub)
    caller.ask(1, "job/start", id=hub.job(), command=python("import time; time.sleep(60)"))
    assert device.main(["forget"]) == 0
    assert serving.end().value == 3 and "ended on this machine" in program.person.text
    assert not (program.folder / "pairing.json").exists() and hub.quiet(1.0)
    assert eventually(lambda: program.machine.jobs.status(hub.job())["reason"] == "stopped")
    assert "has ended" in capsys.readouterr().out


def test_a_pairing_that_is_being_read_is_forgotten_all_the_same(program):
    # The running program looks into that file all the time, and Windows removes no file that is open.
    path = program.folder / "pairing.json"
    with path.open("rb"):
        forgetting = Running(program.forget)
        time.sleep(0.2)
    assert forgetting.end().error is None and not path.exists()


def test_after_forgetting_not_one_more_request_is_answered(hub, program, monkeypatch):
    monkeypatch.setattr(device, "WATCH_EVERY", 60.0)  # so that only the request itself can notice
    Running(program.serve)
    caller, _ = welcome(hub)
    (program.folder / "pairing.json").unlink()
    refused = caller.ask(1, "job/start", id="job-aaaa-1", command=python("print('hi')"))["error"]
    assert refused["code"] == device.REVOKED and program.machine.jobs.list() == []


def test_a_pairing_that_is_gone_is_not_written_again(hub, program, monkeypatch):
    monkeypatch.setattr(device, "WATCH_EVERY", 60.0)
    program.pairing.addresses = ["127.0.0.9", "127.0.0.1"]  # it finds the hub at the second and would note that
    dial = program._dial

    def forgetting(pairing):
        (program.folder / "pairing.json").unlink()
        return dial(pairing)

    program._dial = forgetting
    serving = Running(program.serve)
    caller, _ = welcome(hub)
    assert program.pairing.addresses[0] == "127.0.0.1" and not (program.folder / "pairing.json").exists()
    caller.close()
    assert serving.end().value == 3


def test_forgetting_ends_a_program_that_only_waits_for_its_hub(hub, program, watchful, monkeypatch):
    monkeypatch.setattr(device, "RETRY_FIRST", 60.0)
    hub.close()
    serving = Running(program.serve)
    assert eventually(lambda: "Not connected" in program.person.text)
    assert device.main(["forget"]) == 0 and serving.end(5).value == 3


def test_forgetting_ends_a_program_whose_hub_says_nothing(hub, program, watchful):
    serving = Running(program.serve)
    caller = hub.caller()
    assert caller.read()["method"] == "hello"  # and there is no answer to it
    assert device.main(["forget"]) == 0 and serving.end(5).value == 3
    caller.close()


def test_a_new_pairing_is_taken_up(hub, program, watchful):
    serving = Running(program.serve)
    welcome(hub)
    other = StandInHub()
    new = device.Pairing(other.fingerprint, ["127.0.0.1"], other.port, "m2", "s", "OFFICE")
    new.save(program.folder / "pairing.json")  # `pair LINE` in another terminal
    _, hello = welcome(other)
    assert hello["id"] == "m2" and serving.thread.is_alive()
    program.stop()
    other.close()


def test_the_hub_before_cannot_end_the_new_pairing(hub, program, monkeypatch):
    monkeypatch.setattr(device, "WATCH_EVERY", 60.0)  # so that it has not noticed by itself yet
    serving = Running(program.serve)
    caller, _ = welcome(hub)
    other = StandInHub()
    new = device.Pairing(other.fingerprint, ["127.0.0.1"], other.port, "m2", "s", "OFFICE")
    new.save(program.folder / "pairing.json")
    caller.write({"jsonrpc": "2.0", "method": "revoked"})
    _, hello = welcome(other)
    assert hello["id"] == "m2" and (program.folder / "pairing.json").exists() and serving.thread.is_alive()
    program.stop()
    other.close()


def test_whoever_pairs_beside_the_running_program_is_told_that_it_goes_on(hub, program, monkeypatch, capsys):
    Running(program.serve)
    welcome(hub)

    def pair(self, line):
        self.pairing = device.Pairing.load(self.folder / "pairing.json")

    monkeypatch.setattr(device.Device, "pair_by_line", pair)
    assert device.main(["pair", "a line"]) == 0
    assert "running here" in capsys.readouterr().out


def test_new_limits_hold_for_the_next_request(hub, program, monkeypatch, capsys):
    monkeypatch.setattr(device, "WATCH_EVERY", 60.0)
    Running(program.serve)
    caller, _ = welcome(hub)
    assert device.main(["--read-only"]) == 0 and "goes by it from now on" in capsys.readouterr().out
    assert caller.ask(1, "job/start", id="job-aaaa-1", command="echo hi")["error"]["code"] == device.NOT_ALLOWED
    assert device.main(["--full-access", "--max-timeout", "1"]) == 0
    caller.ask(2, "job/start", id="job-aaaa-2", command=python("import time; time.sleep(60)"))
    assert caller.ask(3, "job/read", id="job-aaaa-2", wait=30, until="end")["result"]["reason"] == "time"


def test_who_waits_is_woken_by_another_thread_and_closes_the_connection_itself(hub):
    raw = socket.create_connection(("127.0.0.1", hub.port), 10)
    link, said = device.Connection(raw, "the hub"), []

    def read():
        with link:
            try:
                link.receive(60)
            except OSError as exc:  # Windows says that the socket is none any more
                said.append(str(exc))

    reading = threading.Thread(target=read, daemon=True)
    reading.start()
    time.sleep(0.3)
    link.hang_up()
    reading.join(10)
    assert not reading.is_alive() and said and raw.fileno() == -1


def test_the_hub_hears_of_new_limits(hub, program, watchful):
    Running(program.serve)
    callers = [welcome(hub)[0]]
    assert device.main(["--read-only"]) == 0
    caller, hello = welcome(hub)
    callers.append(caller)
    assert hello["allows"] == ["read"] and "Not connected" not in program.person.text
    assert device.main(["--full-access", "--max-timeout", "7"]) == 0
    caller, hello = welcome(hub)
    callers.append(caller)
    assert "run" in hello["allows"] and hello["max_timeout"] == 7


def test_limits_that_cannot_be_read_allow_less_and_not_more(program):
    (program.folder / "limits.json").write_text('{"read_only": tr')
    assert program.machine.limits.read_only and program.machine.introduction()["allows"] == ["read"]


# Its journal --------------------------------------------------------------------------------------------
def test_no_way_of_reading_is_left_out_of_the_journal(hub, program, tmp_path):
    Running(program.serve)
    caller, _ = welcome(hub)
    path, ways = tmp_path / "key", [{"offset": -(1 << 40)}, {"offset": 3}, {"line": -1}, {"digest": True, "limit": 0}]
    for number, how in enumerate(ways):
        file = path.with_name("key%d" % number)
        file.write_text("secret")
        caller.ask(number, "file/read", path=str(file), **how)
    for offset in (100, 200, 300):  # a long file is read in many pieces: that is told once
        caller.ask(offset, "file/read", path=str(path.with_name("key1")), offset=offset)
    caller.ask(400, "file/digest", path=str(path.with_name("key1")), size=400)  # and so ends its copying
    journal = (program.folder / "journal.log").read_text(encoding="utf-8")
    assert [journal.count("key%d" % number) for number in range(4)] == [1, 1, 1, 1]


# The stream ---------------------------------------------------------------------------------------------
def test_long_messages_pass_both_ways_at_once(hub):
    # An echo on asyncio, which reads and writes at once as the real hub does.
    ready, port, ends = threading.Event(), [], []

    async def echo(reader, writer):
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
        writer.close()

    async def listen():
        end, loop = asyncio.Event(), asyncio.get_running_loop()
        ends.append(lambda: loop.call_soon_threadsafe(end.set))
        server = await asyncio.start_server(echo, "127.0.0.1", 0, ssl=hub.context)
        port.append(server.sockets[0].getsockname()[1])
        ready.set()
        await end.wait()
        server.close()

    listening = Running(lambda: asyncio.run(listen()))
    assert ready.wait(10)
    link = device.Connection(socket.create_connection(("127.0.0.1", port[0])), "here")
    texts = [chr(97 + number) * 1000000 for number in range(5)]
    sending = Running(lambda: [link.send({"text": text}) for text in texts])
    assert [link.receive(20)["text"] for _ in texts] == texts
    assert sending.end().error is None
    link.close()
    ends[0]()
    listening.end()


def test_a_message_is_sent_while_the_reader_waits(hub):
    # Reading and writing one SSLSocket from two threads has hung in released versions of Python.
    link = device.Connection(socket.create_connection(("127.0.0.1", hub.port)), "here")
    caller = hub.caller()
    waiting = Running(lambda: link.receive(20))
    time.sleep(0.3)
    link.send({"id": 1})
    assert caller.read(5) == {"id": 1}
    caller.write({"id": 2})
    assert waiting.end().value == {"id": 2}
    link.close()


# Bluetooth and iSH --------------------------------------------------------------------------------------
def test_bluetooth_carries_the_same_connection(hub, monkeypatch):
    asked = []

    def stand_in(address, channel, timeout):
        asked.append((address, channel))
        return socket.create_connection(("127.0.0.1", hub.port), timeout)

    monkeypatch.setattr(device, "bluetooth_connect", stand_in)
    folder = device.make_private(device.state_folder() / "device")
    device.Pairing(hub.fingerprint, [], hub.port, "m1", "s", "DESK", "C0:BF:BE:9B:D7:D7").save(folder / "pairing.json")
    program = device.Device(person=Someone(present=False))
    Running(program.serve)
    caller, _ = welcome(hub)
    assert caller.ask(1, "ping")["result"] == {} and asked[0] == ("C0:BF:BE:9B:D7:D7", device.BLUETOOTH_CHANNEL)
    program.stop()


def test_a_bluetooth_address_is_checked():
    assert device.read_bluetooth("c0:bf:be:9b:d7:d7") == ("C0:BF:BE:9B:D7:D7", device.BLUETOOTH_CHANNEL)
    assert device.read_bluetooth("C0:BF:BE:9B:D7:D7@5") == ("C0:BF:BE:9B:D7:D7", 5)
    for bad in ("", "C0:BF", "C0:BF:BE:9B:D7:ZZ", "C0:BF:BE:9B:D7:D7@0", "C0:BF:BE:9B:D7:D7@31", "C0:BF:BE:9B:D7:D7@x"):
        with pytest.raises(ValueError, match="Bluetooth"):
            device.read_bluetooth(bad)


def test_ish_is_told_apart(monkeypatch):
    monkeypatch.setattr(device.platform, "release", lambda: "4.20.69-ish")
    assert device.is_ish() and not device.bluetooth_available()
    monkeypatch.setattr(device.platform, "system", lambda: "Linux")
    assert device.machine_info("")["os"] == "iOS (iSH)"
