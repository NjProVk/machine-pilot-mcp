"""`machine-pilot-mcp doctor`: looks at everything that a connection to a machine needs, and says what to do where
something is missing. It changes nothing."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import machine_pilot_device as device

from . import __version__, guide, render
from .client import HubClient, is_newer

OK, NOTE, PROBLEM = "ok", "--", "!!"
PROGRAM = device.HUB_PROGRAM

# Read through this interface, as the commands of PowerShell for the firewall need an administrator.
_FIREWALL = """
$ErrorActionPreference = 'Stop'
$firewall = New-Object -ComObject HNetCfg.FwPolicy2
$now = $firewall.CurrentProfileTypes
$on = @(1, 2, 4 | Where-Object { ($now -band $_) -and $firewall.FirewallEnabled($_) })
$rules = @($firewall.Rules | Where-Object {
    $_.Enabled -and $_.Direction -eq 1 -and ($_.Profiles -band $now) -and ($_.ApplicationName -eq $env:MP_IMAGE -or
    (-not $_.ApplicationName -and @("$($_.LocalPorts)" -split ',') -contains $env:MP_PORT))
} | ForEach-Object { @{ name = $_.Name; allow = ($_.Action -eq 1); protocol = $_.Protocol } })
$shut = @($on | Where-Object { $firewall.BlockAllInboundTraffic($_) })
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
ConvertTo-Json -Compress -Depth 4 @{ public = [bool]($now -band 4); on = $on; shut = $shut; rules = $rules }
"""


@dataclass(frozen=True)
class Finding:
    state: str
    text: str
    advice: str = ""

    def __str__(self) -> str:
        return "\n".join([f"[{self.state}] {self.text}", *(f"     {line}" for line in self.advice.splitlines())])


def _said(command: list[str], **environment: str) -> tuple[int, str]:
    """The answer of a program of the system, which is only asked and never told to change anything."""
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        done = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            check=False,
            env={**os.environ, **environment},
            **options,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return done.returncode, (done.stdout or done.stderr).decode("utf-8", "replace").strip()


async def examine(hub: HubClient) -> list[Finding]:
    """Everything, in the order in which one thing needs the other."""
    findings = [Finding(OK, f"{PROGRAM} {__version__}, Python {platform.python_version()}, {device._system()[1]}")]
    state = await hub.call("status")
    rows, found = await asyncio.gather(hub.call("machines", wait=20), hub.call("examine"))
    off = [row["name"] for row in rows["machines"] if row.get("off")]
    paired = [row for row in rows["machines"] if row["kind"] == "device" and not row.get("off")]
    servers = [row for row in rows["machines"] if row["kind"] == "ssh" and not row.get("off")]
    findings += _hub(state, found)
    findings += await asyncio.to_thread(lambda: list(_port(state, paired, found["image"])))
    findings += _ssh(found["ssh"], servers)
    findings += _paired(paired)
    tried = await asyncio.gather(*(hub.call("machine/try", machine=row["id"]) for row in servers))
    findings += [_server(row, one) for row, one in zip(servers, tried, strict=True)]
    open_to_agents = [row["id"] for row in rows["machines"] if _screen_is_open(row)]
    if open_to_agents:
        findings += _screens((await hub.call("screen/state", on=open_to_agents))["machines"])
    if off:
        findings.append(Finding(NOTE, f"Switched off, so not tried: {', '.join(off)}", f"{guide.called()} on {off[0]}"))
    if not rows["machines"]:
        findings.append(
            Finding(NOTE, "There are no machines yet", f"{guide.called()} add user@host\n{guide.called()} pair")
        )
    return findings


# The hub ------------------------------------------------------------------------------------------------
def _hub(state: dict[str, Any], found: dict[str, Any]) -> Iterator[Finding]:
    yield Finding(OK, f"The hub runs: version {state['version']}, process {state['pid']}, files in {state['folder']}")
    if is_newer(state["version"], __version__):
        yield Finding(NOTE, f"The hub is newer than this program, which is {__version__}", "Update this program too.")
    if found["readable_by_others"]:
        folder = os.path.dirname(state["folder"])
        yield Finding(
            PROBLEM,
            "Other users of this computer can read the files of the hub, and with them reach your machines",
            f"chmod -R go= {folder}",
        )


# The port and what stands before it ---------------------------------------------------------------------
def _port(state: dict[str, Any], paired: list[dict[str, Any]], image: str) -> Iterator[Finding]:
    port = state["port"]
    radio = state["bluetooth"]
    if radio["on"]:
        trouble = radio["error"]
        where = (
            f": {radio['address']}, channel {radio['channel']}" if radio["address"] else ", closed until it is needed"
        )
        yield Finding(PROBLEM if trouble else OK, f"Bluetooth is on{f', but {trouble}' if trouble else where}")
    if state["port_error"]:
        yield Finding(PROBLEM, f"Machines cannot call: {state['port_error']}")
        return
    if not state["listening"] and not any(row["via"] == "network" for row in paired):
        taken = _taken(port)
        if taken:
            yield Finding(
                PROBLEM,
                f"Port {port} is needed to pair a machine, and another program has it",
                f"Choose another one:  {guide.called()} config port NUMBER",
            )
        else:
            yield Finding(OK, f"Port {port} is closed, as no machine needs it, and it is free")
        return
    if not state["listening"]:
        yield Finding(PROBLEM, "This computer has no address on any network, so no machine can call it")
        return
    yield Finding(OK, f"Port {port} is open for machines at {', '.join(state['listening'])}")
    if all(address.startswith("127.") for address in state["listening"]):
        yield Finding(NOTE, "Only this computer itself can call that address", f"{guide.called()} config listen ''")
        return
    yield from _firewall(port, image)


def _taken(port: int) -> bool:
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        with socket.socket(socket.AF_INET, kind) as probe:
            try:
                if sys.platform == "win32":
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                elif kind == socket.SOCK_STREAM:  # as the hub does: connections that have ended hold up nobody
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("0.0.0.0", port))  # it does not listen, so no firewall asks about it
            except OSError:
                return True
    return False


def _firewall(port: int, image: str) -> Iterator[Finding]:
    if sys.platform == "win32":
        yield from _firewall_of_windows(port, image)
    elif sys.platform == "darwin":
        _, words = _said(["/usr/libexec/ApplicationFirewall/socketfilterfw", "--getglobalstate"])
        if "enabled" in words.lower():
            where = "System Settings > Network > Firewall > Options"
            yield Finding(
                NOTE, "The firewall of macOS is on", f"If machines do not get through, allow Python in {where}"
            )
    else:
        opened = {
            "ufw": f"sudo ufw allow {port}",
            "firewalld": f"sudo firewall-cmd --permanent --add-port={port}/tcp --add-port={port}/udp && "
            "sudo firewall-cmd --reload",
        }
        for name, command in opened.items():
            if shutil.which("systemctl") and _said(["systemctl", "is-active", name]) == (0, "active"):
                yield Finding(NOTE, f"The firewall {name} is on", f"If machines do not get through:  {command}")


def _firewall_of_windows(port: int, image: str) -> Iterator[Finding]:
    code, words = _said(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _FIREWALL], MP_IMAGE=image, MP_PORT=str(port)
    )
    try:
        found = json.loads(words) if code == 0 else {}
        public, on, shut, rules = (found[key] for key in ("public", "on", "shut", "rules"))
    except (KeyError, TypeError, ValueError):
        yield Finding(NOTE, "Windows Firewall could not be asked what it lets in")
        return
    rules = [rules] if isinstance(rules, dict) else rules or []
    let_in = (
        "In PowerShell as administrator:\n"
        f"'TCP','UDP' | ForEach-Object {{ New-NetFirewallRule -DisplayName '{PROGRAM}' -Direction Inbound "
        f"-Action Allow -Protocol $_ -LocalPort {port} -Profile Private }}"
    )
    own = (
        "\nWindows takes this network for a public one. If it is your own, first make it private: Settings > Network & "
        "internet > the properties of the network"
        if public
        else ""
    )
    if not on:
        yield Finding(OK, "Windows Firewall is off")
    elif shut:
        yield Finding(PROBLEM, "Windows Firewall lets nothing in on this network, whatever the rules say")
    elif any(not rule["allow"] for rule in rules):
        yield Finding(
            PROBLEM,
            f"Windows Firewall refuses calls to {image}: somebody said no when Windows asked",
            "In PowerShell as administrator:\n"
            f"Get-NetFirewallApplicationFilter -Program '{image}' | Get-NetFirewallRule | "
            f"Where-Object Action -eq Block | Remove-NetFirewallRule\n{let_in}{own}",
        )
    elif any(rule["protocol"] in (6, 256) for rule in rules):
        yield Finding(OK, "Windows Firewall lets machines in")
    else:
        yield Finding(PROBLEM, "Windows Firewall has no rule that lets machines in on this network", let_in + own)


# ssh ----------------------------------------------------------------------------------------------------
def _ssh(found: dict[str, Any], servers: list[dict[str, Any]]) -> Iterator[Finding]:
    if not found["version"]:
        state = PROBLEM if servers else NOTE
        yield Finding(
            state, f"There is no ssh here: {found['trouble']}", "Servers are reached with OpenSSH. Install it."
        )
        return
    yield Finding(OK, f"ssh: {found['version']}, {found['program']}")
    keys = {None: "", 0: ", without any key", 1: ", with 1 key"}.get(found["keys"], f", with {found['keys']} keys")
    ways = {
        "environment": f"The ssh agent is the one of the hub's own environment, {found['agent']}{keys}",
        "terminal": f"The ssh agent is the one that a terminal told of, {found['agent']}{keys}",
        "system": f"The ssh agent is the one of your login session, {found['agent']}{keys}",
        "windows": f"The ssh agent of Windows runs{keys}",
    }
    named = found["named"]
    if found["where"] == "windows" and found["keys"] is None:
        yield Finding(
            NOTE,
            "The ssh agent of Windows does not run: a key with a passphrase cannot be used",
            "In PowerShell as administrator:\n"
            "Set-Service ssh-agent -StartupType Automatic; Start-Service ssh-agent\n"
            "Then, as yourself:  ssh-add",
        )
    elif found["where"] in ways:
        yield Finding(OK, ways[found["where"]])
    elif len(named) < len(servers) or not servers:
        yield Finding(
            NOTE,
            "There is no ssh agent: keys are taken from their files, and one with a passphrase cannot be used",
            f"Run `{guide.called()} list` once in a terminal that has an agent, or write IdentityAgent into "
            "~/.ssh/config",
        )
    for path in sorted(set(named.values())):
        names = ", ".join(name for name, other in named.items() if other == path)
        yield Finding(OK, f"For {names} the ssh agent is the one that ~/.ssh/config names, {path}")


def _server(row: dict[str, Any], tried: dict[str, Any]) -> Finding:
    if tried["problem"]:
        return Finding(
            PROBLEM, f"{row['name']}: {tried['problem']}" + (f": {tried['words']}" if tried["words"] else "")
        )
    return Finding(OK, f"{row['name']} answers over ssh, after {render.duration(tried['seconds'])}")


# Screens ------------------------------------------------------------------------------------------------
def _screen_is_open(row: dict[str, Any]) -> bool:
    """Whether agents may see this one. Whether they can is known of machines that are here."""
    return row.get("screen", "off") != "off" and not row.get("off") and bool(row["online"])


def _screens(rows: list[dict[str, Any]]) -> Iterator[Finding]:
    for row in filter(_screen_is_open, rows):  # one may have gone while the others were asked
        may, can, name = row["screen"], row["screen_can"], row["name"]
        words = f": {row['screen_words']}" if row["screen_words"] else ""
        if can == "control" or can == may:
            use = " and its mouse and keyboard used" if may == "control" else ""
            yield Finding(OK, f"The screen of {name} can be seen{use}")
        elif can == "look":
            yield Finding(PROBLEM, f"The screen of {name} can be seen, but not used: {row['screen_text']}{words}")
        else:
            state = PROBLEM if row["screen_reason"] in ("old_program", "owner", "tools", "permission", "none") else NOTE
            yield Finding(state, f"The screen of {name} cannot be seen now: {row['screen_text']}{words}")


# Paired machines ----------------------------------------------------------------------------------------
def _paired(rows: list[dict[str, Any]]) -> Iterator[Finding]:
    here = [row["name"] for row in rows if row["online"]]
    if here:
        yield Finding(OK, f"Connected: {', '.join(here)}")
    for row in rows:
        if not row["online"]:
            yield Finding(
                PROBLEM,
                f"{row['name']} is not connected, last seen {render.ago(time.time() - row['seen'])}",
                f"Is it on, and does {device.PROGRAM} run there? What that program prints says why it does not get "
                "through",
            )
