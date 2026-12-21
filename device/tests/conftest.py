import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]  # the program is one file: no install is needed to test it

import machine_pilot_device as device  # noqa: E402
from standin import StandInHub  # noqa: E402


@pytest.fixture(autouse=True)
def nothing_leaves_this_computer(monkeypatch, tmp_path):
    """No test touches the real network or the pairing this computer may have."""
    monkeypatch.setattr(device, "own_addresses", list)
    monkeypatch.setenv(device.HOME_VARIABLE, str(tmp_path / "home"))


@pytest.fixture
def hub():
    made = StandInHub()
    yield made
    made.close()


@pytest.fixture
def stranger():
    """Another program on the network, with a certificate of its own."""
    made = StandInHub("other")
    yield made
    made.close()
