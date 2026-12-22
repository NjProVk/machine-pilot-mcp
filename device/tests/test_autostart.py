"""Starting the program with the machine. Nothing is registered with the system that runs these tests: they look at what
would be given to it, and let it check the syntax where it can do that without keeping anything."""

import json
import os
import plistlib
import shutil
import subprocess
import sys
import xml.etree.ElementTree as tree
from pathlib import Path

import machine_pilot_device as device
import pytest
from helpers import eventually
from people import Running, Someone

NAME = "machine-pilot-device"


def pairing_of(hub):
    return device.Pairing(hub.fingerprint, ["127.0.0.1"], hub.port, "m1", "s3cret", "DESK")


class System:
    """Notes the commands and answers them. By default everything works."""

    def __init__(self):
        self.asked, self.codes = [], {}

    def __call__(self, *command):
        self.asked.append(command)
        line = " ".join(command)
        code, words = next((answer for part, answer in self.codes.items() if part in line), (0, ""))
        return code, words

    def __contains__(self, words):
        return any(words in " ".join(command) for command in self.asked)


@pytest.fixture
def system(monkeypatch, tmp_path):
    made = System()
    monkeypatch.setattr(device, "_call", made)
    monkeypatch.setattr(device, "SERVICE_WAIT", 0.0)
    monkeypatch.setattr(device.Path, "home", lambda: tmp_path)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return made


@pytest.fixture
def folder(hub):
    """The folder of a machine that is paired."""
    path = device.make_private(device.state_folder() / "device")
    pairing_of(hub).save(path / "pairing.json")
    return path


def use(monkeypatch, kind):
    monkeypatch.setattr(device, "_starter", lambda: kind())


# What is given to each system -----------------------------------------------------------------------------
def test_a_service_of_systemd(monkeypatch, system, folder, tmp_path):
    use(monkeypatch, device.Systemd)
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "bin"), "/usr/bin"]))
    text = device.autostart("on", folder)
    unit = (tmp_path / ".config" / "systemd" / "user" / (NAME + ".service")).read_text(encoding="utf-8")
    lines = dict(line.split("=", 1) for line in unit.splitlines() if "=" in line)
    program = folder / "machine_pilot_device.py"
    assert str(program).replace("\\", "\\\\") in lines["ExecStart"] and "_service" in lines["ExecStart"]
    assert lines["Restart"] == "on-failure" and lines["WantedBy"] == "default.target"
    assert lines["KillMode"] == "process"  # commands go on when the program is started anew
    assert program.read_bytes() == Path(device.__file__).read_bytes()
    assert json.loads((folder / "service.json").read_text())["path"] == os.environ["PATH"]
    assert "--user daemon-reload" in system and "--user enable " + NAME in system
    assert "--user restart " + NAME in system and "log in" in text
    assert "is on" in device.autostart("status", folder)
    assert "off" in device.autostart("off", folder)
    assert "--user disable --now " + NAME in system
    assert not program.exists() and not (tmp_path / ".config" / "systemd" / "user" / (NAME + ".service")).exists()
    assert "is off" in device.autostart("status", folder)


def test_a_machine_nobody_logs_in_to(monkeypatch, system, folder):
    use(monkeypatch, device.Systemd)
    system.codes = {"show-user": (0, "Linger=no\n")}
    assert "loginctl enable-linger" in device.autostart("on", folder)
    system.codes = {"show-user": (0, "Linger=yes\n")}
    assert "loginctl enable-linger" not in device.autostart("on", folder)


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="there is no systemd here")
def test_systemd_takes_the_unit(folder, tmp_path):
    folder = device.make_private(tmp_path / 'a "strange" folder %n $HOME')
    text = device.Systemd.unit([sys.executable, "-I", str(folder / "x.py"), "_service", str(folder)])
    (tmp_path / (NAME + ".service")).write_text(text)
    checked = subprocess.run(
        ["systemd-analyze", "verify", "--user", str(tmp_path / (NAME + ".service"))],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )
    assert checked.returncode == 0 and NAME not in checked.stdout, checked.stdout


def test_an_agent_of_launchd(monkeypatch, system, folder, tmp_path):
    use(monkeypatch, device.Launchd)
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    device.autostart("on", folder)
    path = tmp_path / "Library" / "LaunchAgents" / (NAME + ".plist")
    with open(str(path), "rb") as stream:
        given = plistlib.load(stream)
    assert given["Label"] == NAME and given["RunAtLoad"] is True
    assert given["ProgramArguments"][-2:] == ["_service", str(folder.parent)]
    assert given["KeepAlive"] == {"SuccessfulExit": False} and given["AbandonProcessGroup"] is True
    assert "launchctl bootstrap gui/501 " + str(path) in system
    device.autostart("off", folder)
    assert "launchctl bootout gui/501/" + NAME in system and not path.exists()


def test_a_task_of_windows(monkeypatch, system, folder):
    use(monkeypatch, device.TaskScheduler)
    monkeypatch.setattr(device, "_account", lambda: "PC\\maria & co", raising=False)
    kept = []
    monkeypatch.setattr(
        device,
        "_call",
        lambda *command: (
            kept.append(Path(command[command.index("/XML") + 1]).read_bytes()) if "/XML" in command else None,
            system(*command),
        )[1],
    )
    device.autostart("on", folder)
    root = tree.fromstring(kept[0].decode("utf-16"))
    space = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    def said(path):
        return root.find("./" + "/".join("t:" + part for part in path.split("/")), space).text

    assert said("Triggers/LogonTrigger/UserId") == said("Principals/Principal/UserId") == "PC\\maria & co"
    assert said("Settings/ExecutionTimeLimit") == "PT0S"  # else it is ended after three days
    assert said("Settings/DisallowStartIfOnBatteries") == said("Settings/StopIfGoingOnBatteries") == "false"
    assert said("Settings/MultipleInstancesPolicy") == "IgnoreNew" and said("Settings/RestartOnFailure/Interval")
    assert "_service" in said("Actions/Exec/Arguments") and said("Principals/Principal/RunLevel") == "LeastPrivilege"
    assert "schtasks /Run /TN " + NAME in system
    device.autostart("off", folder)
    assert "schtasks /Delete /TN " + NAME + " /F" in system


@pytest.mark.skipif(os.name != "nt", reason="needs the Task Scheduler")
def test_windows_takes_the_task(tmp_path):
    folder = device.make_private(tmp_path / "a folder & more")
    task = tmp_path / "task.xml"
    task.write_bytes(
        device.TaskScheduler.task(
            [sys.executable, "-I", str(folder / "x.py"), "_service", str(folder)], device._account()
        )
    )
    # 1 is TASK_VALIDATE_ONLY: the syntax is checked, and nothing is registered.
    script = (
        "$s = New-Object -ComObject Schedule.Service; $s.Connect(); "
        "$x = [IO.File]::ReadAllText('%s'); "
        "$null = $s.GetFolder('\\').RegisterTask('machine-pilot-device-check', $x, 1, $null, $null, 3); 'taken'"
    ) % str(task).replace("'", "''")
    checked = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )
    assert checked.stdout.strip() == "taken", checked.stdout
    found = subprocess.run(["schtasks", "/Query", "/TN", "machine-pilot-device-check"], capture_output=True)
    assert found.returncode != 0


def test_a_script_of_termux(monkeypatch, system, folder, tmp_path):
    use(monkeypatch, device.TermuxBoot)
    text = device.autostart("on", folder)
    script = tmp_path / ".termux" / "boot" / NAME
    said = script.read_text(encoding="utf-8")
    assert "termux-wake-lock" in said and "_service" in said and "Termux:Boot" in text
    if os.name != "nt":
        assert os.access(str(script), os.X_OK)
        assert subprocess.run(["sh", "-n", str(script)]).returncode == 0
    device.autostart("off", folder)
    assert not script.exists()


@pytest.mark.parametrize(
    ("argv", "prefix", "expected"),
    [
        ("/home/maria/Downloads/machine_pilot_device.py", "/usr", "machine_pilot_device.py autostart on"),
        ("/usr/local/bin/machine-pilot-device", "/usr", "  machine-pilot-device autostart on"),
        ("/home/maria/.cache/uv/archive-v0/x/bin/machine-pilot-device", "/home/maria/.cache/uv/archive-v0/x", "uvx "),
    ],
)
def test_who_has_just_paired_hears_how_to_switch_it_on(hub, monkeypatch, argv, prefix, expected):
    monkeypatch.setattr(sys, "argv", [argv])
    monkeypatch.setattr(sys, "prefix", prefix)
    made = device.Device(person=Someone())
    link = type("Link", (), {"fingerprint": hub.fingerprint})()
    made._enroll({"id": "m1", "secret": "s"}, link, hub.port, ["127.0.0.1"], "DESK")
    assert expected in made.person.text and "autostart on" in made.person.text


# What can stand in the way ------------------------------------------------------------------------------
def test_a_machine_that_is_not_paired_has_nothing_to_start(monkeypatch, system):
    use(monkeypatch, device.Systemd)
    folder = device.make_private(device.state_folder() / "device")
    with pytest.raises(device.AutostartError, match="not paired"):
        device.autostart("on", folder)
    assert not system.asked and not (folder / "machine_pilot_device.py").exists()


def test_a_system_without_a_way_is_told_the_command(monkeypatch, system, folder):
    monkeypatch.setattr(device, "_starter", lambda: None)
    with pytest.raises(device.AutostartError, match="_service"):
        device.autostart("on", folder)


def test_a_refusal_of_the_system_is_told_and_leaves_nothing(monkeypatch, system, folder, tmp_path):
    use(monkeypatch, device.Systemd)
    system.codes = {"enable": (1, "Failed to connect to bus")}
    with pytest.raises(device.AutostartError, match="Failed to connect to bus"):
        device.autostart("on", folder)
    assert not list((tmp_path / ".config").rglob("*.service")) and not (folder / "machine_pilot_device.py").exists()


@pytest.mark.parametrize("kind", ["Systemd", "Launchd", "TaskScheduler"])
def test_what_works_already_is_not_broken_by_a_second_attempt(monkeypatch, system, folder, tmp_path, kind):
    use(monkeypatch, getattr(device, kind))
    system.codes = {"show-user": (0, ""), "print": (113, "")}
    device.autostart("on", folder)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    system.codes.update({"--user enable": (1, "no"), "bootstrap": (5, "no"), "/Create": (1, "no")})
    system.asked.clear()
    with pytest.raises(device.AutostartError, match="as it was"):
        device.autostart("on", folder)
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
    assert "disable" not in system and "/Delete" not in system
    assert {"Systemd": "start", "Launchd": "bootstrap", "TaskScheduler": "/Run"}[kind] in system.asked[-1]
    system.codes = {"print": (113, "")}
    assert "is on" in device.autostart("status", folder)


def test_launchd_is_asked_again_while_the_old_one_is_on_its_way_out(monkeypatch, system, folder):
    use(monkeypatch, device.Launchd)
    monkeypatch.setattr(device, "OUT_WAIT", 0.0)
    answers = iter([(5, "Input/output error"), (5, "Input/output error"), (0, "")])
    monkeypatch.setattr(device, "_call", lambda *command: next(answers) if "bootstrap" in command else system(*command))
    assert "From now on" in device.autostart("on", folder)


# The program that the system starts ---------------------------------------------------------------------
def service(folder):
    command = [sys.executable, "-I", device.__file__, "_service", str(folder.parent)]
    return subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def test_the_service_connects_and_ends_for_good_when_the_machine_is_removed(hub, folder):
    # In this process, where the network of this computer is out of reach.
    running = Running(lambda: device.run_service(str(folder.parent)))
    caller = hub.caller()
    hello = caller.read()
    caller.result(hello, protocol=1)
    assert hello["params"]["id"] == "m1"
    log = folder / "service.log"
    assert eventually(lambda: log.exists() and "Connected to DESK" in log.read_text(encoding="utf-8"))
    caller.write({"jsonrpc": "2.0", "method": "revoked"})
    running.end()
    assert running.error is None and running.value == 0  # so that the system does not start it again
    assert not (folder / "pairing.json").exists()
    assert "ended the pairing" in log.read_text(encoding="utf-8")


def test_the_service_has_nothing_to_do(folder):
    alone = device.FileLock(folder / "running.lock")
    assert alone.acquire()
    running = service(folder)
    out, _ = running.communicate(timeout=20)
    alone.release()
    assert running.returncode == 0 and b"already running" in out
    (folder / "pairing.json").unlink()
    running = service(folder)
    out, _ = running.communicate(timeout=20)
    assert running.returncode == 0 and b"not paired" in out


def test_the_service_finds_the_programs_of_the_terminal(folder, monkeypatch):
    monkeypatch.setenv("PATH", "before")
    device.write_private(folder / "service.json", json.dumps({"path": "/opt/tools" + os.pathsep + "/usr/bin"}))
    device._prepare_service(folder.parent)
    assert os.environ["PATH"].startswith("/opt/tools") and "before" in os.environ["PATH"]


def test_the_log_of_the_service_does_not_grow_without_end(folder, monkeypatch, capsys):
    monkeypatch.setattr(device, "LOG_SIZE", 1000)
    log = device.Log(folder / "service.log")
    for number in range(100):
        log.say("a line with the number %d" % number)
    kept = [path for path in folder.iterdir() if path.name.startswith("service.log")]
    assert len(kept) == 2 and sum(path.stat().st_size for path in kept) < 2500
    assert "number 99" in (folder / "service.log").read_text(encoding="utf-8") and not log.present()


def test_the_interpreter_outlives_the_environment_of_uvx(tmp_path):
    python = device._lasting_python()
    said = subprocess.run([python, "-I", "-c", "print('hi')"], stdout=subprocess.PIPE).stdout
    assert Path(python).exists() and said.strip() == b"hi"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "env")], check=True)
    inside = tmp_path / "env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    code = "import machine_pilot_device as d; print(d._lasting_python())"
    environment = dict(os.environ, PYTHONPATH=str(Path(device.__file__).parent))
    found = subprocess.run([str(inside), "-c", code], stdout=subprocess.PIPE, env=environment).stdout.decode().strip()
    assert str(tmp_path) not in found and Path(found).exists()
