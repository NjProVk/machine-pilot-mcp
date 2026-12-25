"""The commands that a person is told to run."""

import machine_pilot_device as device
import pytest

from machine_pilot import guide

CACHE = "/home/maria/.cache/uv/archive-v0/x1Y2z3/bin/machine-pilot-mcp"


@pytest.mark.parametrize(
    ("found", "command"),
    [
        (None, "uvx machine-pilot-mcp"),  # started from its folder
        (CACHE, "uvx machine-pilot-mcp"),  # on the PATH of what uvx has started, and of nothing else
        ("/home/maria/.local/bin/machine-pilot-mcp", "machine-pilot-mcp"),
    ],
)
def test_this_program_is_named_as_it_is_called_here(monkeypatch, found, command):
    monkeypatch.setattr("machine_pilot.guide.shutil.which", lambda name: found)
    guide.called.cache_clear()
    try:
        assert guide.called() == command
    finally:
        guide.called.cache_clear()


def test_the_other_machine_can_be_started_from_any_shell():
    opened = {"until": 0, "addresses": ["192.168.1.20"], "port": 47123}
    with_uv, shell, powershell = guide.commands()
    text = guide.how_to_add(opened)
    assert all(line in text for line in (with_uv, shell, powershell)) and "for PowerShell" in text
    assert (
        "&&" in shell and "&&" not in powershell and powershell.startswith("curl.exe ")
    )  # curl is something else there
    assert all(line.endswith(" --hub 192.168.1.20:47123") for line in guide.commands("--hub 192.168.1.20:47123"))
    usual = guide.how_to_add({**opened, "port": device.DEFAULT_PORT})
    assert "If it does not find this computer, add: --hub 192.168.1.20" in usual
