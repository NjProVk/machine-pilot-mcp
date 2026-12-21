"""What a person does on the machine that is to be added, in the same words for the terminal and for a model."""

from __future__ import annotations

import time
from typing import Any

import machine_pilot_device as device

FILE = "machine_pilot_device.py"


def commands(arguments: str = "") -> list[str]:
    """How to start the device program there: with uv, or with the Python that the machine has."""
    tail = f" {arguments}" if arguments else ""
    return [
        f"uvx {device.PROGRAM}{tail}",
        f"curl -fsSLO {device.RELEASE}/download/{FILE} && python3 {FILE}{tail}",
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
        "The first needs uv (https://docs.astral.sh/uv), the second Python 3.8 or newer.",
    ]
    if opened["port"] == device.DEFAULT_PORT and place:
        lines.append(f"If it does not find this computer, add: --hub {place}")
    if opened.get("bluetooth"):
        lines.append(f"Over Bluetooth: {commands('--bluetooth ' + opened['bluetooth'])[0]}")
    lines.append("Then both show six digits. They must be the same, and each side is asked.")
    return "\n".join(lines)
