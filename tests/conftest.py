import json

import machine_pilot_device as device
import pytest
from bench import Program, free_port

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
