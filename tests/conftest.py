import json
import sys
from pathlib import Path

import machine_pilot_device as device
import pytest
from bench import AtHome, Program, Servers, free_port, paired

from machine_pilot.hub import ssh
from machine_pilot.hub.control import Control
from machine_pilot.hub.service import Hub


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def nothing_leaves_this_computer(monkeypatch, tmp_path):
    """No test touches the real network, or the machines and the pairing this computer may have."""
    monkeypatch.setattr(device, "own_addresses", list)
    monkeypatch.setattr(device, "RETRY_FIRST", 0.05)
    monkeypatch.setattr(device, "SEEK_SECONDS", 0.3)
    monkeypatch.setenv(device.HOME_VARIABLE, str(tmp_path / "home"))


@pytest.fixture
def folder(tmp_path):
    """A hub's folder whose hub listens on 127.0.0.1 only."""
    path = device.make_private(tmp_path / "home" / "hub")
    (path / "config.json").write_text(json.dumps({"listen": "127.0.0.1", "port": free_port(), "name": "DESK"}))
    return path


@pytest.fixture
async def hub(folder):
    made = Hub(folder)
    await made.start()
    yield made
    await made.close()


@pytest.fixture
async def served(hub):
    """The hub with its control channel, in the test's own process."""
    made = Control(hub)
    await made.start()
    yield made
    await made.close()


@pytest.fixture
def programs(tmp_path):
    """Makes device programs, each with a home of its own, and ends them after the test."""
    made: list[Program] = []

    def make(name, *answers, **options):
        made.append(Program(tmp_path / name, name, *answers, **options))
        return made[-1]

    yield make
    for program in made:
        program.close()


@pytest.fixture
async def web(hub, programs, monkeypatch, tmp_path):
    """Two machines, web1 and web2, and the folders in which their files are."""
    places = {}
    for name in ("web1", "web2"):
        program, _ = await paired(hub, programs, name)
        folder = places[name] = tmp_path / f"{name}-files"
        folder.mkdir()
        monkeypatch.setattr(program.device.machine, "files", AtHome(program.device.machine.files, folder))
    return places


@pytest.fixture
def servers(tmp_path, monkeypatch):
    (tmp_path / "servers").mkdir()
    made = Servers(tmp_path / "servers")
    monkeypatch.setenv("FAKE_SSH", str(made.file))
    monkeypatch.setattr(ssh, "program", lambda _: [sys.executable, str(Path(__file__).with_name("fake_ssh.py"))])
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 0.0)
    made.add("web1")
    yield made
    for host in made.plan:
        made.jobs(host).stop_all()
