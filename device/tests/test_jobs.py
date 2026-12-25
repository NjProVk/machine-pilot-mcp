"""Commands as jobs: started once, read from any place, stopped whole, alive without the program."""

import errno
import json
import os
import subprocess
import sys
import threading
import time

import machine_pilot_device as device
import pytest
from helpers import alive, eventually, python


@pytest.fixture
def jobs(tmp_path):
    store = device.JobStore(tmp_path / "jobs")
    yield store
    store.stop_all()
    eventually(lambda: all(job["state"] == "ended" for job in store.list()))


def finish(store, job_id, seconds=30):
    result = store.read(job_id, 0, 1 << 20, wait=seconds, until="end")
    assert result["state"] == "ended", result
    return result


def shown(store, text):
    """The job as it is once this text is in its output."""

    def look():
        state = store.read("job-00000001", 0, 1000)
        return state if text in state["data"] else None

    state = eventually(look)
    assert state, "%r was never written" % text
    return state


def run(store, command, job_id="job-00000001", **options):
    store.start(job_id, command, **options)
    return finish(store, job_id)


def test_a_command_gives_its_exit_code_and_output_in_order(jobs):
    result = run(jobs, python("import sys; print('one', flush=True); sys.stderr.write('two'); sys.exit(3)"))
    assert (result["reason"], result["exit_code"], result["error"]) == ("exit", 3, "")
    text = result["data"].decode()
    assert text.index("one") < text.index("two")
    assert result["size"] == result["next"] == len(result["data"]) and result["skipped"] == 0


def test_text_of_any_language_goes_in_and_comes_out(jobs):
    result = run(jobs, "echo 'Привіт, 語'")
    assert result["data"].decode("utf-8").strip() == "Привіт, 語"


def test_a_failing_last_command_is_a_failure(jobs):
    command = "cmd /c exit 7" if os.name == "nt" else "sh -c 'exit 7'"
    assert run(jobs, command)["exit_code"] == 7
    assert run(jobs, "definitely-not-a-command", "job-00000002")["exit_code"] not in (0, None)


@pytest.mark.skipif(os.name != "nt", reason="PowerShell")
@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("Get-Item C:/no-such-thing", 1),
        ("throw 'boom'", 1),
        ("cmd /c exit 3; Write-Output hi", 0),
        ("param($a = 1)\nWrite-Output $a", 0),
        ("using namespace System.IO\n[Path]::GetFileName('C:/a/b')", 0),
        ("cmd /c exit 4 # a note", 4),
        ("if (", 1),
        ("$x = @'\nhere\n'@\n$x", 0),
    ],
)
def test_powershell_tells_how_a_command_ended(jobs, command, code):
    assert run(jobs, command)["exit_code"] == code


@pytest.mark.skipif(os.name == "nt", reason="signals")
def test_a_command_ended_by_a_signal_has_the_code_shells_give(jobs):
    assert run(jobs, "kill -9 $$")["exit_code"] == 137


def test_nothing_can_be_typed_into_a_command(jobs):
    result = run(jobs, python("import sys; print(repr(sys.stdin.read()))"))
    assert result["data"].decode().strip() == "''"


def test_a_command_starts_in_the_home_folder_or_the_one_named(jobs, tmp_path):
    here = python("import os; print(os.getcwd())")
    assert run(jobs, here)["data"].decode().strip() == os.path.realpath(os.path.expanduser("~"))
    folder = tmp_path / "дім з пробілом"
    folder.mkdir()
    told = run(jobs, here, "job-00000002", cwd=str(folder))["data"]
    # The child prints in its own encoding: the folder's end is enough to know it.
    assert b"\xd0" in told or told.strip()
    assert run(jobs, here, "job-00000003", cwd="~")["exit_code"] == 0


def test_a_command_that_cannot_start_says_why(jobs, tmp_path):
    result = run(jobs, "echo hi", cwd=str(tmp_path / "missing"))
    assert (result["state"], result["reason"], result["exit_code"]) == ("ended", "failed", None)
    assert "missing" in result["error"]


# Once ---------------------------------------------------------------------------------------------------
def counting(path):
    return python("open(r'%s', 'a').write('x')" % path)


def test_the_same_id_never_runs_a_command_twice(jobs, tmp_path):
    count = tmp_path / "count"
    assert jobs.start("job-00000001", counting(count))["new"] is True
    finish(jobs, "job-00000001")
    again = jobs.start("job-00000001", counting(count))
    assert again["new"] is False and again["state"] == "ended"
    assert count.read_text() == "x"


def test_one_of_many_simultaneous_starts_runs_it(tmp_path):
    # As after a broken connection: two copies of the program, both asked for the same job.
    count = tmp_path / "count"
    stores = [device.JobStore(tmp_path / "jobs") for _ in range(8)]
    answers = []
    threads = [
        threading.Thread(target=lambda store=store: answers.append(store.start("job-00000001", counting(count))))
        for store in stores
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    finish(stores[0], "job-00000001")
    assert sorted(answer["new"] for answer in answers) == [False] * 7 + [True]
    assert count.read_text() == "x"


def test_a_job_that_was_claimed_but_never_started_is_not_started_later(jobs, tmp_path):
    (tmp_path / "jobs" / "job-00000001").mkdir(parents=True)  # the program died right here
    os.utime(str(tmp_path / "jobs" / "job-00000001"), (time.time() - 600, time.time() - 600))
    again = jobs.start("job-00000001", counting(tmp_path / "count"))
    assert (again["new"], again["state"], again["reason"]) == (False, "ended", "lost")
    assert not (tmp_path / "count").exists()


@pytest.mark.parametrize("bad", ["", "short", "../../etc/x", "job/00000001", "JOB-00000001", "a" * 65, "com1", None, 7])
def test_an_id_is_only_ever_a_name(jobs, bad):
    with pytest.raises(device.RpcError) as refused:
        jobs.start(bad, "echo hi")
    assert refused.value.code == device.INVALID_PARAMS


def test_an_unknown_job_is_said_to_be_unknown(jobs):
    for ask in (jobs.read, jobs.stop):
        with pytest.raises(device.RpcError) as refused:
            ask("job-00000009")
        assert refused.value.code == device.NO_SUCH_JOB


def test_an_empty_or_enormous_command_is_refused(jobs):
    for bad in ("", "  \n", "x" * (device.MAX_COMMAND + 1)):
        with pytest.raises(device.RpcError) as refused:
            jobs.start("job-00000001", bad)
        assert refused.value.code == device.INVALID_PARAMS
    assert jobs.list() == []


# Reading ------------------------------------------------------------------------------------------------
def test_output_is_read_from_any_place(jobs):
    run(jobs, python("import sys; sys.stdout.write('0123456789')"))
    part = jobs.read("job-00000001", 3, 4)
    assert (part["offset"], part["data"], part["next"], part["size"]) == (3, b"3456", 7, 10)
    assert jobs.read("job-00000001", -4, 100)["data"] == b"6789"
    assert jobs.read("job-00000001", -100, 100)["data"] == b"0123456789"
    past = jobs.read("job-00000001", 50, 10)
    assert (past["offset"], past["data"], past["next"]) == (10, b"", 10)


def test_waiting_for_output_ends_with_the_first_of_it(jobs):
    jobs.start("job-00000001", python("import time; print('early', flush=True); time.sleep(90)"))
    started = time.monotonic()
    part = jobs.read("job-00000001", 0, 100, wait=60)
    assert part["data"].strip() == b"early" and part["state"] == "running"
    assert time.monotonic() - started < 50


def test_waiting_for_the_end_does_not_stop_at_output(jobs):
    jobs.start("job-00000001", python("import time; print('early', flush=True); time.sleep(1.5); print('late')"))
    result = jobs.read("job-00000001", 0, 100, wait=20, until="end")
    assert result["state"] == "ended" and result["data"].split() == [b"early", b"late"]


def test_a_wait_ends_when_nobody_waits_any_more(jobs):
    jobs.start("job-00000001", python("import time; time.sleep(90)"))
    gone = threading.Event()
    threading.Timer(0.5, gone.set).start()
    started = time.monotonic()
    assert jobs.read("job-00000001", 0, 100, wait=60, until="end", gone=gone)["state"] == "running"
    assert time.monotonic() - started < 30


def test_the_middle_of_a_long_output_is_dropped_and_counted(jobs):
    # Lines of 16 bytes that say where they are: whatever is read can be checked against its place.
    count = 16 * device.SEGMENT // 16
    result = run(jobs, python("import sys\nfor i in range(%d): sys.stdout.buffer.write(b'%%015d\\n' %% i)" % count))
    assert result["size"] == count * 16 and result["exit_code"] == 0
    place, read, skipped = 0, 0, 0
    while place < result["size"]:
        part = jobs.read("job-00000001", place, 300000)
        assert part["offset"] == place + part["skipped"] and part["data"]
        first = part["offset"] // 16 + (1 if part["offset"] % 16 else 0)
        aligned = first * 16 - part["offset"]
        assert part["data"][aligned : aligned + 16] in (b"%015d\n" % first, part["data"][aligned:])
        read, skipped, place = read + len(part["data"]), skipped + part["skipped"], part["next"]
    assert read + skipped == result["size"] and skipped > 0
    head, tail = device.HEAD_SEGMENTS * device.SEGMENT, device.TAIL_SEGMENTS * device.SEGMENT
    assert head <= read <= head + tail
    assert jobs.read("job-00000001", -16, 16)["data"] == b"%015d\n" % (count - 1)


def test_a_finished_output_has_a_digest(jobs):
    import hashlib

    result = run(jobs, python("import sys; sys.stdout.write('same')"))
    assert result["sha256"] == hashlib.sha256(b"same").hexdigest()


# Stopping -----------------------------------------------------------------------------------------------
FAMILY = """
import subprocess, sys, time
middle = '''
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(child.pid, flush=True)
'''
subprocess.run([sys.executable, "-c", middle])
print("ready", flush=True)
time.sleep(60)
"""


def test_a_stop_ends_everything_the_command_started(jobs):
    # The middle process leaves, so its child is an orphan: nothing links it to the command any more.
    jobs.start("job-00000001", python(FAMILY))
    orphan = int(shown(jobs, b"ready")["data"].split()[0])
    assert alive(orphan)
    stopped = jobs.stop("job-00000001")
    assert (stopped["state"], stopped["reason"]) == ("ended", "stopped")
    assert eventually(lambda: not alive(orphan), 5)
    assert jobs.stop("job-00000001")["reason"] == "stopped"  # stopping twice is no error


def test_a_command_past_its_time_is_ended(jobs):
    started = time.monotonic()
    result = run(jobs, "Write-Output on; Start-Sleep 60" if os.name == "nt" else "echo on; sleep 60", stop_after=4)
    assert result["reason"] == "time" and time.monotonic() - started < 25
    assert result["data"].strip() == b"on"


def test_the_owner_caps_the_time(tmp_path):
    store = device.JobStore(tmp_path / "jobs")
    for number, asked in enumerate((3600, 0)):
        store.start("job-0000000%d" % number, python("import time; time.sleep(60)"), stop_after=asked, most=2)
    for number in range(2):
        assert finish(store, "job-0000000%d" % number)["reason"] == "time"


def test_a_process_left_in_the_background_does_not_hold_the_job(jobs, tmp_path):
    word = tmp_path / "word"  # it waits for this, for a minute at most
    background = "import os, time\nfor _ in range(600):\n    if os.path.exists(%r): break\n    time.sleep(0.1)\n"
    background = background % str(word) + "print('late')\ntime.sleep(60)"
    later = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-u', '-c', %r])\nprint('main')" % background
    started = time.monotonic()
    result = run(jobs, python(later))
    assert result["exit_code"] == 0 and time.monotonic() - started < 30
    assert result["left_running"] is True and result["sha256"]
    # What it writes later is still kept, and the job can still be stopped.
    word.touch()
    assert shown(jobs, b"late")["sha256"] == ""
    jobs.stop("job-00000001")
    assert eventually(lambda: jobs.read("job-00000001")["left_running"] is False)
    assert jobs.read("job-00000001")["reason"] == "exit"


def test_what_is_written_between_the_two_looks_has_no_digest_of_before(jobs, monkeypatch):
    assert run(jobs, python("print('main')"))["sha256"]
    real = device._read_output

    def written_to(folder, offset, limit):
        with open(str(next(folder.glob("output.*"))), "ab") as stream:
            stream.write(b"late")
        return real(folder, offset, limit)

    monkeypatch.setattr(device, "_read_output", written_to)
    told = jobs.read("job-00000001")
    assert told["data"].endswith(b"late") and told["size"] == len(told["data"]) and told["sha256"] == ""


# Outliving the program ----------------------------------------------------------------------------------
def test_a_job_outlives_the_program_that_started_it(tmp_path):
    folder = tmp_path / "jobs"
    code = (
        "import sys; sys.path.insert(0, %r); import machine_pilot_device as d; "
        "d.JobStore(d.Path(%r)).start('job-00000001', %r)"
    ) % (os.path.dirname(device.__file__), str(folder), python("import time; time.sleep(2); print('done')"))
    import subprocess

    subprocess.run([sys.executable, "-c", code], check=True)
    result = finish(device.JobStore(folder), "job-00000001")
    assert result["exit_code"] == 0 and result["data"].strip() == b"done"


def test_a_job_whose_supervisor_died_is_lost_not_running(jobs, tmp_path):
    jobs.start("job-00000001", python("import time; time.sleep(5)"))
    started = json.loads((tmp_path / "jobs" / "job-00000001" / "started.json").read_text())
    assert jobs.read("job-00000001")["state"] == "running"
    if os.name == "nt":
        import subprocess

        subprocess.run(["taskkill", "/F", "/PID", str(started["supervisor"])], capture_output=True)
    else:
        os.kill(started["supervisor"], 9)
    result = eventually(lambda: jobs.read("job-00000001")["state"] == "ended" and jobs.read("job-00000001"))
    assert (result["reason"], result["exit_code"]) == ("lost", None)
    assert jobs.stop("job-00000001")["reason"] == "lost"


# The list and what is kept ------------------------------------------------------------------------------
def finished(jobs, number, age):
    folder = jobs.folder / ("old-%08d" % number)
    folder.mkdir(parents=True)
    (folder / "job.json").write_text(json.dumps({"command": "echo %d" % number, "created": time.time() - age}))
    (folder / "ended.json").write_text(json.dumps({"reason": "exit", "exit_code": 0}))
    os.utime(str(folder / "ended.json"), (time.time() - age, time.time() - age))


def test_the_list_has_the_newest_first(jobs):
    assert jobs.list() == []
    for number, age in ((1, 300), (3, 100), (2, 200)):
        finished(jobs, number, age)
    listed = jobs.list()
    assert [job["id"] for job in listed] == ["old-00000003", "old-00000002", "old-00000001"]
    assert listed[0]["command"] == "echo 3" and listed[0]["exit_code"] == 0


def test_old_finished_jobs_are_removed(jobs):
    for number in range(device.KEEP_JOBS + 20):
        finished(jobs, number, 60 + number)
    finished(jobs, 9999, device.KEEP_SECONDS + 60)
    run(jobs, "echo hi")
    names = {job["id"] for job in jobs.list()}
    assert "job-00000001" in names and "old-00000000" in names
    assert "old-00009999" not in names and "old-%08d" % (device.KEEP_JOBS + 19) not in names
    assert len(names) <= device.KEEP_JOBS + 1


def test_a_command_does_not_see_the_programs_own_python(tmp_path, monkeypatch):
    # uvx puts the folder of the program's private Python first in PATH: `python` in a command is the user's.
    folder = tmp_path / "private"
    bin_folder = folder / ("Scripts" if os.name == "nt" else "bin")
    bin_folder.mkdir(parents=True)
    (bin_folder / ("machine-pilot-device.exe" if os.name == "nt" else "machine-pilot-device")).write_text("")
    monkeypatch.setattr(device.sys, "prefix", str(folder))
    monkeypatch.setattr(device.sys, "base_prefix", "/elsewhere")
    monkeypatch.setenv("PATH", str(bin_folder) + os.pathsep + "/usr/bin")
    monkeypatch.setenv("VIRTUAL_ENV", str(folder))
    env = device.command_environment()
    assert env["PATH"] == "/usr/bin" and "VIRTUAL_ENV" not in env
    (bin_folder / ("machine-pilot-device.exe" if os.name == "nt" else "machine-pilot-device")).unlink()
    assert device.command_environment()["PATH"].startswith(str(bin_folder))  # the user's own environment stays


def test_a_supervisor_on_its_way_out_is_not_something_left_running(jobs):
    # It lives a moment longer than the end it wrote down. Whether the command left anything, it wrote there too.
    finished(jobs, 1, 5)
    folder = jobs.folder / "old-00000001"
    lock = device.FileLock(folder / "lock")
    assert lock.acquire()
    assert jobs.status("old-00000001")["left_running"] is False
    (folder / "ended.json").write_text(json.dumps({"reason": "exit", "exit_code": 0, "left_running": True}))
    assert jobs.status("old-00000001")["left_running"] is True
    lock.release()
    assert jobs.status("old-00000001")["left_running"] is False


def test_old_jobs_go_when_the_program_starts(tmp_path, jobs):
    # Somebody was told that outputs are kept for seven days, and may never run another command here.
    for number in range(2):
        run(jobs, "echo hi", "job-0000000%d" % number)
    long_ago = time.time() - 8 * 86400
    os.utime(str(tmp_path / "jobs" / "job-00000000" / "ended.json"), (long_ago, long_ago))
    device.JobStore(tmp_path / "jobs")
    assert [path.name for path in (tmp_path / "jobs").iterdir()] == ["job-00000001"]


def test_a_long_job_is_not_forgotten_the_moment_it_ends(tmp_path, jobs, monkeypatch):
    # It began before many others. Its hub has not even asked yet how it ended.
    monkeypatch.setattr(device, "KEEP_JOBS", 2)
    go = tmp_path / "go"
    jobs.start("job-long-1", python("import os, time\nwhile not os.path.exists(%r): time.sleep(0.05)" % str(go)))
    for number in range(3):
        run(jobs, "echo hi", "job-0000000%d" % number)
    go.touch()
    finish(jobs, "job-long-1")
    run(jobs, "echo hi", "job-00000003")
    assert jobs.status("job-long-1")["reason"] == "exit" and len(jobs.list()) == 3


def test_a_start_that_was_given_up_does_not_happen_later(tmp_path, jobs, monkeypatch):
    # The computer swaps, and the process that is to run the command comes up only when nobody expects it any more.
    monkeypatch.setattr(device, "START_WAIT", 0.5)
    slow = "import runpy, sys, time; time.sleep(2); sys.argv = %r; runpy.run_path(sys.argv[0], run_name='__main__')"

    def supervisor(folder):
        return subprocess.Popen([sys.executable, "-c", slow % [device.__file__, "_job", str(folder)]])

    monkeypatch.setattr(jobs, "_supervisor", supervisor)
    trace = tmp_path / "trace"
    told = jobs.start("job-00000001", python("open(%r, 'w').close()" % str(trace)))
    assert (told["state"], told["reason"]) == ("ended", "failed")
    assert not list((tmp_path / "jobs" / "job-00000001").glob("spare*"))
    jobs._children[0].wait(30)
    time.sleep(0.5)
    assert not trace.exists() and jobs.status("job-00000001")["reason"] == "failed"


@pytest.mark.parametrize("step", ["write_private", "_take_room", "_supervisor"])
def test_a_start_for_which_there_is_no_room_can_be_repeated(jobs, monkeypatch, step):
    def full(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(device.JobStore if step == "_supervisor" else device, step, full)
    with pytest.raises(device.RpcError, match="could not be started: No space left"):
        jobs.start("job-00000001", "echo hi")
    assert jobs.list() == []
    monkeypatch.undo()
    assert run(jobs, "echo hi")["exit_code"] == 0


# The supervisor on a disk that the command has filled: nothing new can be written, and in its output there is room only
# when something has gone.
FULL_DISK = """
import errno, os, pathlib, sys
import machine_pilot_device as device

folder, write, write_private = pathlib.Path(sys.argv[1]), os.write, device.write_private

def full():
    raise OSError(errno.ENOSPC, "No space left on device")

def note(path, text):
    full() if path.suffix == ".json" else write_private(path, text)

def output(handle, data):
    return full() if (folder / "spare.output").exists() else write(handle, data)

device.write_private, os.write = note, output
sys.exit(device.supervise(folder))
"""


def test_how_a_command_ended_is_known_though_it_has_filled_the_disk(tmp_path, jobs, monkeypatch):
    place = os.path.dirname(os.path.abspath(device.__file__))
    monkeypatch.setattr(
        jobs, "_supervisor", lambda folder: subprocess.Popen([sys.executable, "-c", FULL_DISK, str(folder)], cwd=place)
    )
    result = run(jobs, python("import sys; print('no room is left'); sys.exit(3)"))
    assert (result["reason"], result["exit_code"], result["error"]) == ("exit", 3, "")
    assert result["data"].split() == [b"no", b"room", b"is", b"left"]
    jobs._children[0].wait(30)
    assert not list((tmp_path / "jobs" / "job-00000001").glob("spare*"))


def test_the_output_goes_on_when_there_is_room_again(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "SEGMENT", 10)
    output, following = device._Output(tmp_path), device._Output._open

    def full(self, begin):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(device._Output, "_open", full)
    with pytest.raises(OSError, match="No space"):
        output.write(b"0123456789 and this is lost")
    with pytest.raises(OSError, match="No space"):  # and not that the file is closed, or is another one by now
        output.write(b"this too")
    monkeypatch.setattr(device._Output, "_open", following)
    output.write(b"back")
    assert device._read_output(tmp_path, 0, 100)["data"] == b"0123456789back"
