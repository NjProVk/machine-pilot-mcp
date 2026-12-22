"""Where this user's ssh agent is, the program that holds the unlocked keys.

`ssh` finds it through SSH_AUTH_SOCK, and the hub often has none: whoever needs the hub first starts it, and MCP
clients give the programs they start a bare environment. An IdentityAgent in ~/.ssh/config comes before all of this,
and ssh sees to that itself. Windows has one agent, on a pipe that its own ssh knows.
"""

from __future__ import annotations

import os
import re
import socket
import stat
import subprocess
import sys
from dataclasses import dataclass

VARIABLE = "SSH_AUTH_SOCK"


@dataclass(frozen=True)
class Agent:
    path: str
    where: str  # environment, terminal, system, windows or none


def alive(path: str) -> bool:
    """A socket of this user that somebody listens to. What a terminal told of long ago may be gone by now, or its
    name may belong to somebody else."""
    if sys.platform == "win32" or not path:
        return False
    try:
        found = os.stat(path)
        if not stat.S_ISSOCK(found.st_mode) or found.st_uid != os.getuid():
            return False
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(1.0)
            probe.connect(path)
    except (OSError, ValueError):
        return False
    return True


def ask_system() -> str:
    """What the user's session knows: launchd on macOS, the user's systemd on Linux."""
    macos = sys.platform == "darwin"
    command = ["launchctl", "getenv", VARIABLE] if macos else ["systemctl", "--user", "show-environment"]
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    if macos:
        return done.stdout.strip()
    found = re.search(rf"^{VARIABLE}=(.+)$", done.stdout, re.MULTILINE)
    return found.group(1).strip("\"'") if found else ""


def find(told: str) -> Agent:
    """The agent for a connection that is about to be made. told: the path that a terminal brought last."""
    if sys.platform == "win32":
        return Agent("", "windows")
    for path, where in ((os.environ.get(VARIABLE, ""), "environment"), (told, "terminal")):
        if alive(path):
            return Agent(path, where)
    path = ask_system()
    return Agent(path, "system") if alive(path) else Agent("", "none")
