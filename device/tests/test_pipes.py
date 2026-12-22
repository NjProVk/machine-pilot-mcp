"""The program at the end of an ssh session: the same protocol over its standard input and output."""

import base64
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time

import machine_pilot_device as device
import pytest
from helpers import eventually, python


class Session:
    """The hub's end of an ssh session."""

    def __init__(self, home, *arguments):
        env = dict(os.environ, **{device.HOME_VARIABLE: str(home)})
        argv = [sys.executable, "-I", device.__file__, "_pipes", "the-mark", *arguments]
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        while self.process.stdout.readline().strip() != b"the-mark":
            assert self.process.poll() is None
        self.hello = self.read()

    def read(self):
        return json.loads(self.process.stdout.readline())

    def write(self, **message):
        self.process.stdin.write(json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n")
        self.process.stdin.flush()

    def ask(self, number, method, **params):
        self.write(id=number, method=method, params=params)
        answer = self.read()
        assert answer["id"] == number, answer
        return answer

    def close(self):
        self.process.stdin.close()
        self.process.wait(20)
        self.process.stdout.close()


@pytest.fixture
def session(tmp_path):
    made = Session(tmp_path / "server")
    made.write(id=made.hello["id"], result={"protocol": 1})
    yield made
    made.close()
    device.JobStore(tmp_path / "server" / "device" / "jobs").stop_all()


def test_it_speaks_the_protocol_without_a_secret(session):
    hello = session.hello
    assert hello["method"] == "hello" and hello["params"]["protocols"] == [1] and "run" in hello["params"]["allows"]
    assert hello["params"]["machine"]["hostname"] and not {"id", "secret"} & set(hello["params"])
    assert session.ask(1, "ping")["result"] == {}
    session.ask(2, "job/start", id="job-00000001", command=python("print('hi')"))
    ended = session.ask(3, "job/read", id="job-00000001", wait=30, until="end")["result"]
    assert ended["exit_code"] == 0 and base64.b64decode(ended["data"]).strip() == b"hi"


def test_a_job_goes_on_when_the_session_ends(session, tmp_path):
    session.ask(1, "job/start", id="job-00000001", command=python("import time; time.sleep(2); print('done')"))
    session.close()
    assert session.process.returncode == 0
    again = Session(tmp_path / "server")
    again.write(id=again.hello["id"], result={"protocol": 1})
    ended = again.ask(1, "job/read", id="job-00000001", wait=30, until="end")["result"]
    assert ended["exit_code"] == 0 and base64.b64decode(ended["data"]).strip() == b"done"
    again.close()


def test_the_owners_limits_hold_over_ssh_too(tmp_path):
    folder = device.make_private(tmp_path / "server" / "device")
    device.Limits(read_only=True).save(folder / "limits.json")
    session = Session(tmp_path / "server")
    session.write(id=session.hello["id"], result={"protocol": 1})
    assert session.hello["params"]["allows"] == ["read"]
    assert session.ask(1, "job/start", id="job-00000001", command="echo hi")["error"]["code"] == device.NOT_ALLOWED
    session.close()


def test_cleaning_is_for_one_hub(session, tmp_path):
    # A desktop and a laptop of one person use the same account of a server.
    folder = tmp_path / "server" / "device"
    sleep = python("import time; time.sleep(60)")
    for number, name in enumerate(("job-aaaa-1", "job-bbbb-1")):
        session.ask(number, "job/start", id=name, command=sleep)
    session.ask(2, "file/write", id="write-aaaa-1", path=str(tmp_path / "file"), offset=0, data="")
    assert session.ask(3, "clean", hub="aaaa")["result"] == {"others": True}
    left = session.ask(4, "job/list")["result"]["jobs"]
    assert [(job["id"], job["state"]) for job in left] == [("job-bbbb-1", "running")]
    assert (folder / "journal.log").exists() and [path.name for path in tmp_path.iterdir()] == ["server"]
    assert session.ask(5, "clean", hub="bbbb")["result"] == {"others": False}
    assert not folder.exists()
    assert session.ask(6, "job/start", id="job-aaaa-2", command="echo hi")["result"]["state"]  # and it goes on
    ended = session.ask(7, "job/read", id="job-aaaa-2", wait=30, until="end")["result"]
    assert ended["reason"] == "exit" and ended["exit_code"] == 0


@pytest.mark.parametrize("hub", [None, "", "a", "../x", "AAAA", 7])
def test_cleaning_needs_to_know_whose(session, hub):
    assert session.ask(1, "clean", hub=hub)["error"]["code"] == device.INVALID_PARAMS


def test_cleaning_leaves_only_what_the_owner_decided(session, tmp_path):
    folder = tmp_path / "server" / "device"
    session.ask(1, "job/start", id="job-aaaa-1", command=python("import time; time.sleep(60)"))
    device.make_private(folder / "programs")
    (folder / "programs" / "old.py").write_text("x")
    device.make_private(folder / "pieces")
    assert session.ask(2, "clean", hub="aaaa")["result"] == {"others": False}
    assert not folder.exists() and not (tmp_path / "server").exists()
    session.close()
    device.make_private(folder)
    device.Limits(max_timeout=5).save(folder / "limits.json")
    again = Session(tmp_path / "server")
    again.write(id=again.hello["id"], result={"protocol": 1})
    assert again.ask(1, "clean", hub="aaaa")["result"] == {"others": False}
    assert [path.name for path in folder.iterdir()] == ["limits.json"]
    again.close()


def test_a_session_whose_other_end_is_gone_does_not_stay(monkeypatch):
    # The hub's computer went to sleep: sshd may keep the session for hours, and each return would add another.
    from_hub, to_program = os.pipe()
    from_program, to_hub = os.pipe()
    wire = device.Pipes(from_hub, to_hub)
    began = time.monotonic()
    with pytest.raises(ConnectionError, match="silent"):
        wire.receive(0.5)
    assert time.monotonic() - began < 5
    os.write(to_program, b'{"id": 1}\n{"id"')
    assert wire.receive(5) == {"id": 1}
    threading.Timer(0.2, os.write, (to_program, b": 2}\n")).start()
    assert wire.receive(5) == {"id": 2}
    wire.send({"id": 3})
    assert os.read(from_program, 100) == b'{"id":3}\n'
    os.close(to_program)
    with pytest.raises(ConnectionError, match="closed"):
        wire.receive(5)
    for handle in (from_program,):
        os.close(handle)


def test_old_copies_of_the_program_are_removed(tmp_path):
    folder = device.make_private(tmp_path / "server" / "device" / "programs")
    for name, days in (("old", 40), ("recent", 2)):
        (folder / (name + ".py")).write_text("x")
        moment = time.time() - days * 86400
        os.utime(str(folder / (name + ".py")), (moment, moment))
    Session(tmp_path / "server").close()
    assert eventually(lambda: [path.name for path in folder.iterdir()] == ["recent.py"], 5)


@pytest.mark.parametrize("pause", [0.0, 0.005, 0.02, 0.05])
def test_a_job_that_was_claimed_is_started_though_the_session_ends(tmp_path, pause):
    # Else the machine would say later that nobody knows how it ended.
    store = device.JobStore(tmp_path / "server" / "device" / "jobs")
    for number in range(3):
        session = Session(tmp_path / "server")
        session.write(id=session.hello["id"], result={"protocol": 1})
        params = {"id": "job-aaaa-%d" % number, "command": python("print('hi')")}
        session.write(id=1, method="job/start", params=params)
        time.sleep(pause)
        session.close()
        if (store.folder / params["id"]).exists():
            ended = store.read(params["id"], wait=30, until="end")
            assert (ended["reason"], ended["exit_code"]) == ("exit", 0)


@pytest.mark.skipif(os.name == "nt", reason="Windows ends programs without a word")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "the connection breaks, then SIGTERM"])
def test_a_file_that_is_being_written_over_is_finished_first(session, tmp_path, name):
    target, size = tmp_path / "file", 300 << 20
    with open(str(target), "wb") as stream:
        stream.write(b"o" * size)
    os.link(str(target), str(tmp_path / "other name"))  # so it is written over and not replaced
    part, digest = b"n" * (1 << 20), hashlib.sha256()
    for number in range(size >> 20):
        digest.update(part)
        more = {"last": True, "sha256": digest.hexdigest()} if number == (size >> 20) - 1 else {}
        data = base64.b64encode(part).decode()
        ask = dict(more, id="write-aaaa-1", path=str(target), offset=number << 20, data=data)
        session.write(id=number, method="file/write", params=ask)
        if not more:
            assert "result" in session.read()

    def begins():
        with open(str(target), "rb") as stream:
            return stream.read(1) == b"n"

    assert eventually(begins, 30)
    if "breaks" in name:  # as when a server is shut down
        session.process.stdin.close()
        time.sleep(0.02)
    for _ in range(3):  # the system may say it more than once
        session.process.send_signal(getattr(signal, name.split()[-1]))
        time.sleep(0.02)
    session.process.wait(60)
    with open(str(target), "rb") as stream:
        assert set(stream.read()) == {ord("n")}
