"""What a person does on the machine that is to be added, in the same words for the terminal and for a model."""

from __future__ import annotations

import functools
import shutil
import time
from pathlib import Path
from typing import Any

import machine_pilot_device as device

FILE = "machine_pilot_device.py"


@functools.cache
def called() -> str:
    """How this program is called in a terminal here: by its name where it is installed, else with uvx, which keeps what
    it starts in its cache and puts nothing on the PATH."""
    found = shutil.which(device.HUB_PROGRAM)
    installed = found is not None and "archive-v0" not in Path(found).resolve().parts
    return device.HUB_PROGRAM if installed else f"uvx {device.HUB_PROGRAM}"


def commands(arguments: str = "") -> list[str]:
    """How to start the device program there: with uv, or with the Python that the machine has, in a shell and in the
    PowerShell of Windows."""
    tail = f" {arguments}" if arguments else ""
    file = f"{device.RELEASE}/download/{FILE}"
    return [
        f"uvx {device.PROGRAM}{tail}",
        f"curl -fsSLO {file} && python3 {FILE}{tail}",
        f"curl.exe -fsSLO {file}; python {FILE}{tail}",
    ]


def how_to_add(opened: dict[str, Any]) -> str:
    """After `pair/open`: what to run on the other machine, while this computer adds machines."""
    until = time.strftime("%H:%M", time.localtime(opened["until"]))
    place = opened["addresses"][0] if opened["addresses"] else ""
    if opened["port"] != device.DEFAULT_PORT:
        place = f"[{place}]:{opened['port']}" if ":" in place else f"{place}:{opened['port']}"
    # A machine looks for hubs at the usual port. One at another port has to be named.
    there = commands("" if opened["port"] == device.DEFAULT_PORT else f"--hub {place}")
    lines = [
        f"This computer adds machines until {until}. On the other machine run one of these:",
        f"    {there[0]}",
        f"    {there[1]}",
        f"    {there[2]}",
        "The first needs uv (https://docs.astral.sh/uv), the others Python 3.8 or newer; the last is for PowerShell.",
    ]
    if opened["port"] == device.DEFAULT_PORT and place:
        lines.append(f"If it does not find this computer, add: --hub {place}")
    if opened.get("bluetooth"):
        lines.append(f"Over Bluetooth: {commands('--bluetooth ' + opened['bluetooth'])[0]}")
    lines.append("Then both show six digits. They must be the same, and each side is asked.")
    return "\n".join(lines)
