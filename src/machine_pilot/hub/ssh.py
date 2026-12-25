"""Servers reached through the user's own `ssh`, with nothing installed on them.

The hub starts `ssh`, sends the device program through the connection to a Python on the server, and speaks with it over
ssh's pipes the same protocol as with a paired machine. One connection serves everything until it is not needed: ssh on
Windows cannot share one (no ControlMaster), and logging in anew for every command would be slow.

Keys, agent, jump hosts and known hosts are the user's. The hub keeps none of them and never relaxes a check.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import machine_pilot_device as device

from . import agent
from .links import LinkLost, NotConnected, Stream
from .store import Config

_NO_WINDOW = 0
if sys.platform == "win32":
    _NO_WINDOW = subprocess.CREATE_NO_WINDOW

PATIENCE = 40.0  # for a connection through jump hosts until the program there speaks. A client may wait for a minute
NOISE = 64 * 1024  # what a login shell may print before that

OPTIONS = {
    "BatchMode": "yes",  # nobody is there to answer a question
    "RequestTTY": "no",
    "ClearAllForwardings": "yes",
    "ForwardAgent": "no",  # the connection stays open: the server must not have the user's keys at hand all the time
    "ForwardX11": "no",
    "PermitLocalCommand": "no",
    "RemoteCommand": "none",
    "ControlMaster": "no",  # a master that the user has is still used
    "ConnectTimeout": "15",
    "ServerAliveInterval": "15",
    "ServerAliveCountMax": "3",
    "LogLevel": "ERROR",
}

# The device program comes over standard input. The first line of it says how to read the rest. Between double quotes,
# without quotes, dollars or exclamation marks in them, these words are the same for every shell.
_RUN = '-I -c "import sys;exec(sys.stdin.buffer.readline())"'
_NAMES = " ".join(["python3", "python", *(f"python3.{minor}" for minor in range(15, 7, -1))])
PLACES = "/usr/bin/python3 /usr/local/bin/python3 /opt/homebrew/bin/python3 /opt/local/bin/python3"
NO_PYTHON = 97
STARTS = {
    # Any login shell can start `sh`, and `sh` finds a Python that is new enough.
    "sh": (
        f"sh -c 'for p in {_NAMES} {PLACES} $HOME/.local/bin/python3; do "
        'if $p -I -c "import sys;sys.exit(sys.version_info<(3,8))" </dev/null >/dev/null 2>&1; '
        f"then exec $p {_RUN}; fi; done; exit {NO_PYTHON}'"
    ),
    # A Windows server has cmd or PowerShell there. It is asked where its Python is first (_SEARCH).
    "python": f"python {_RUN}",
    "py": f"py -3 {_RUN}",
}

# On Windows a Python is often installed and in no PATH: its installer leaves PATH as it was, and some versions of the
# SSH server lose the user's part of it. So the server is asked for one. The question goes over standard input as plain
# text: nothing in it is for one shell or another, and it does not look like what a protection against viruses stops. It
# looks only where no other user of that computer can put a program: neither in the root of a disk nor in ProgramData.
# The install manager of Python would download one when it is asked for what is not there.
_SEARCH_WITH = "powershell -NoProfile -NonInteractive -Command -"
_SEARCH_MARK = "machine-pilot-python "
_SEARCH = r"""
$ErrorActionPreference = 'SilentlyContinue'; $ProgressPreference = 'SilentlyContinue';
$env:PYTHON_MANAGER_AUTOMATIC_INSTALL = 'false';
$places = @(Get-Command python, python3, py -CommandType Application -All | ForEach-Object { $_.Path });
$places += foreach ($folder in "$env:LOCALAPPDATA\Programs\Python", "$env:LOCALAPPDATA\Python",
    $env:ProgramFiles) {
    Get-ChildItem "$folder\Python*\python.exe" |
    Sort-Object { [int]('0' + ($_.Directory.Name -replace '\D')) } -Descending | ForEach-Object { $_.FullName } };
$places += foreach ($key in Get-ItemProperty 'HKCU:\Software\Python\*\*\InstallPath',
    'HKLM:\Software\Python\*\*\InstallPath', 'HKLM:\Software\WOW6432Node\Python\*\*\InstallPath') {
    if ($key.ExecutablePath) { $key.ExecutablePath }
    elseif ($key.'(default)') { Join-Path $key.'(default)' python.exe } };
$places += foreach ($name in 'miniconda3', 'anaconda3', 'miniforge3') { "$env:USERPROFILE\$name\python.exe" };
$places += Get-ChildItem "$env:USERPROFILE\.local\bin\python3*.exe" | ForEach-Object { $_.FullName };
$places += "$env:USERPROFILE\scoop\apps\python\current\python.exe";
$python = ''; foreach ($place in $places) { if (-not $python -and (Test-Path -LiteralPath $place -PathType Leaf)) {
    $null | & $place -I -c 'import sys; sys.exit(sys.version_info < (3, 8))' *> $null;
    if ($LASTEXITCODE -eq 0) { $python = $place } } };
$shell = (Get-ItemProperty 'HKLM:\SOFTWARE\OpenSSH').DefaultShell;
'machine-pilot-python ' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("$shell|$python"))
"""


def _question() -> bytes:
    """The search in one line: PowerShell takes what comes over standard input line by line."""
    return " ".join(_SEARCH.split()).encode("ascii") + b"\n\n"


def _starts(shell: str, python: str) -> list[str]:
    """The words that start this Python on a Windows server, for the shell that it uses first. No name of a shell means
    cmd with the server of Microsoft; another server may still have PowerShell there."""
    ways = [f'"{python}" {_RUN}', "& '{}' {}".format(python.replace("'", "''"), _RUN)]
    name = re.split(r"[\\/]", shell)[-1].casefold()
    if "powershell" in name or "pwsh" in name:
        return ways[::-1]
    return [f"{shlex.quote(python)} {_RUN}"] if name.removesuffix(".exe") in ("bash", "sh", "zsh") else ways


_LOADER = """
import importlib.util, os, sys, zlib
source = zlib.decompress(sys.stdin.buffer.read({size}))
home = os.environ.get({variable!r}) or os.path.join("~", {folder!r})
folder = os.path.join(os.path.expanduser(home), "device", "programs")
os.makedirs(folder, mode=0o777 if os.name == "nt" else 0o700, exist_ok=True)
path = os.path.join(folder, {name!r})
try:
    with open(path, "rb") as stream:
        there = stream.read() == source
except OSError:
    there = False
if not there:
    with open(path + "." + str(os.getpid()), "wb") as stream:
        stream.write(source)
    os.replace(stream.name, path)
os.utime(path)
spec = importlib.util.spec_from_file_location("machine_pilot_device", path)
module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
sys.exit(module.serve_pipes({mark!r}))
"""

_TARGET = re.compile(
    r"(?:(?P<user>[A-Za-z0-9_][A-Za-z0-9_.\\@+-]*)@)?"
    r"(?:\[(?P<bracketed>[0-9A-Fa-f:.]+(?:%[A-Za-z0-9_.-]+)?)\]|(?P<host>[A-Za-z0-9_][A-Za-z0-9_.-]*))"
    r"(?::(?P<port>[0-9]{1,5}))?"
)


class Unreachable(NotConnected):
    """A server that ssh does not get to. The text says why, and what to do where that is known."""


@dataclass(frozen=True)
class Target:
    """Whom ssh is to call: a host name, an address or a name from ~/.ssh/config. Everything else is refused, as
    ssh would take `-oProxyCommand=...` for an order to run a program on this computer."""

    host: str
    user: str = ""
    port: int = 0

    @classmethod
    def read(cls, text: str) -> Target:
        text = text.strip()
        if re.fullmatch(r"[0-9A-Fa-f:.]+(%[A-Za-z0-9_.-]+)?", text):  # else the zone could hold anything
            try:
                return cls(str(ipaddress.IPv6Address(text)))  # the one kind of address with colons and no brackets
            except ValueError:
                pass
        found = _TARGET.fullmatch(text) if len(text) < 256 else None
        port = int(found["port"]) if found and found["port"] else 0
        if found is None or (found["port"] and not 0 < port < 65536):
            raise ValueError(
                f"{text[:60]!r} is not a server: write user@host, user@host:port or a name from ~/.ssh/config"
            )
        return cls(found["bracketed"] or found["host"], found["user"] or "", port)

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return (f"{self.user}@" if self.user else "") + host + (f":{self.port}" if self.port else "")

    def arguments(self) -> list[str]:
        user = ["-l", self.user] if self.user else []
        return [*user, *(["-p", str(self.port)] if self.port else []), "--", self.host]

    def by_hand(self) -> str:
        """What a person types to get there."""
        port = f"-p {self.port} " if self.port else ""
        return f"ssh {port}{self.user}{'@' if self.user else ''}{self.host}"


def program(setting: str) -> list[str]:
    """The `ssh` to use. On Windows the system's own: the ssh of Git does not find the agent of Windows."""
    if setting:
        return [setting]
    if sys.platform == "win32":
        own = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
        if own.exists():
            return [str(own)]
    return [shutil.which("ssh") or "ssh"]


def _payload(mark: str) -> bytes:
    source = Path(device.__file__).read_bytes()
    packed = zlib.compress(source, 9)
    loader = _LOADER.format(
        size=len(packed),
        name=f"{device.VERSION}-{hashlib.sha256(source).hexdigest()[:12]}.py",
        variable=device.HOME_VARIABLE,
        folder=device.HOME_FOLDER,
        mark=mark,
    )
    return f"exec(bytes.fromhex('{loader.encode().hex()}').decode())\n".encode() + packed


class Session(Stream):
    """An `ssh` that runs, and the device program at its other end."""

    def __init__(self, process: asyncio.subprocess.Process, target: Target):
        assert process.stdin and process.stdout and process.stderr
        super().__init__(process.stdout, process.stdin, str(target), "ssh")
        self.hello: dict[str, Any] = {}
        self.start = ""
        self.noise = ""
        self._process, self._errors, self._stderr = process, bytearray(), process.stderr
        self._exit = asyncio.create_task(process.wait())
        self._tasks = [self._exit, asyncio.create_task(self._listen()), asyncio.create_task(self._watch())]
        self._ending: asyncio.Task[None] | None = None

    async def _listen(self) -> None:
        while data := await self._stderr.read(4096):
            self._errors += data
            del self._errors[:-8192]

    async def _exited(self) -> None:
        """Until ssh has ended. Before Python 3.13 wait() waits also for whoever else holds its pipes."""
        while self._process.returncode is None:
            await asyncio.wait({self._exit}, timeout=1.0 if sys.version_info < (3, 13) else None)

    async def _watch(self) -> None:
        """The end of ssh is the end of the connection, whoever else still holds its pipes."""
        await self._exited()
        await asyncio.sleep(0.5)
        self._reader.set_exception(LinkLost("the connection was closed"))

    async def begin(self, mark: str) -> None:
        """Send the program and wait until it speaks."""
        self._writer.write(_payload(mark))
        while True:
            line = (await self._line(NOISE)).strip()
            if line == mark.encode():
                break
            self.noise = (self.noise + line.decode("utf-8", "replace") + "\n")[-NOISE:]
        message = await self.read(None)
        params = message.get("params")
        if message.get("method") != "hello" or not isinstance(params, dict):
            raise LinkLost("the program there said something unexpected")
        self.hello = params
        await self.answer(message.get("id"), protocol=device.PROTOCOLS[-1])

    @property
    def over(self) -> bool:
        return self._ending is not None and self._ending.done()

    async def end(self) -> tuple[int | None, str]:
        """Close it and wait for its end. Gives ssh's exit code and its last words."""
        self.close()
        assert self._ending is not None
        await self._ending
        return self._process.returncode, self._errors.decode("utf-8", "replace")

    def close(self) -> None:
        super().close()  # the program at the other end leaves when its input ends, and ssh after it
        if self._ending is None:
            self._ending = asyncio.create_task(self._end())

    async def _end(self) -> None:
        try:
            async with asyncio.timeout(3.0):
                await self._exited()
        except TimeoutError:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass
            await self._exited()
        _, pending = await asyncio.wait(self._tasks, timeout=1.0)
        for task in pending:
            task.cancel()


class Ssh:
    def __init__(self, config: Config, folder: Path):
        self.config, self._file = config, folder / "ssh-agent"
        self._sessions: set[Session] = set()
        try:
            self.agent_told = self._file.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            self.agent_told = ""

    def hear_of_agent(self, path: str) -> None:
        """A terminal tells where its agent is. Only the path is kept."""
        if path and path != self.agent_told:
            self.agent_told = path
            device.write_private(self._file, path + "\n")

    async def open(self, target: Target, start: str = "") -> Session:
        """Connect to a server and start the program there. start: the way that worked before, one of STARTS or the very
        words that a search has given."""
        found = await asyncio.to_thread(agent.find, self.agent_told)
        problem: Unreachable | None = None
        ways = list(dict.fromkeys([start or "sh", "sh", _SEARCH_WITH, "python", "py"]))
        while ways:
            way = ways.pop(0)
            if way == _SEARCH_WITH:
                there = await self._search(target, found)
                if not there and problem and problem.reason == "no_python":
                    break  # no Windows server, and it has said clearly what is missing
                ways = there + ways
                continue
            session = await self._begin(target, way, found)
            if session.hello:
                self._sessions = {one for one in self._sessions if not one.over} | {session}
                return session
            code, errors = await session.end()
            failure = Unreachable(*explain(target, code, errors, session.noise, found))
            if code in (255, None) or session.start:
                raise failure  # ssh itself failed, or the program there did not come to speak
            problem = problem or failure
        raise problem or Unreachable("there is no way to start a program there")

    async def _search(self, target: Target, found: agent.Agent) -> list[str]:
        """Ask a Windows server where its Python is. Gives the words that start it there, or none if nobody answered."""
        process = await self._call(target, _SEARCH_WITH, found)
        try:
            async with asyncio.timeout(PATIENCE):
                said, errors = await process.communicate(_question())
        except TimeoutError:
            return []
        finally:
            if process.returncode is None:
                process.kill()
        lines = said.decode("utf-8", "replace").splitlines()
        answer = next((line[len(_SEARCH_MARK) :] for line in lines if line.startswith(_SEARCH_MARK)), None)
        if answer is None:
            if process.returncode == 255:
                raise Unreachable(*explain(target, 255, errors.decode("utf-8", "replace"), "", found))
            return []
        try:
            shell, _, python = base64.b64decode(answer).decode("utf-8").partition("|")
        except ValueError:
            return []
        if not python:
            raise Unreachable(
                f"{target.host} has no Python 3.8 or newer. Install one there: winget install Python.Python.3.13",
                "",
                "no_python_windows",
            )
        return _starts(shell, python) if re.fullmatch(r'[^"\r\n]{1,1000}', python) else []

    async def look(self, targets: dict[str, Target]) -> dict[str, Any]:
        """For `doctor`: which ssh this is, where its agent was found, and for which of the servers ~/.ssh/config names
        another one. That comes before all others, and ssh sees to it itself."""

        def ask(*arguments: str) -> tuple[int, str]:
            try:
                done = subprocess.run(
                    [*command, *arguments],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=10,
                    check=False,
                    creationflags=_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return 127, str(exc)
            return done.returncode, (done.stdout or done.stderr).decode("utf-8", "replace").strip()

        def look() -> dict[str, Any]:
            code, words = ask("-V")
            found = agent.find(self.agent_told)
            told = {"program": command[-1], "version": words if code == 0 else "", "trouble": words if code else ""}
            named = {}
            for name, target in targets.items() if code == 0 else ():
                match = re.search(r"^identityagent (.+)$", ask("-G", *target.arguments())[1], re.MULTILINE)
                if match and match[1].strip() != agent.VARIABLE:
                    named[name] = match[1].strip()
            return {
                **told,
                "where": found.where,
                "agent": found.path,
                "keys": agent.keys(command[0], found),
                "named": named,
            }

        command = program(self.config.ssh)
        return await asyncio.to_thread(look)

    async def _call(self, target: Target, command: str, found: agent.Agent) -> asyncio.subprocess.Process:
        environment = {key: value for key, value in os.environ.items() if key != agent.VARIABLE}
        if found.path:
            environment[agent.VARIABLE] = found.path
        options = [word for key, value in OPTIONS.items() for word in ("-o", f"{key}={value}")]
        try:
            return await asyncio.create_subprocess_exec(
                *program(self.config.ssh),
                *options,
                *target.arguments(),
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
                creationflags=_NO_WINDOW,
            )
        except OSError as exc:
            raise Unreachable(
                f"the program ssh cannot be started ({exc.strerror or exc}). Is OpenSSH installed?"
            ) from None

    async def _begin(self, target: Target, way: str, found: agent.Agent) -> Session:
        session = Session(await self._call(target, STARTS.get(way, way), found), target)
        try:
            async with asyncio.timeout(PATIENCE):
                await session.begin(f"machine-pilot {secrets.token_hex(8)}")
            session.start = way
        except TimeoutError:
            session.noise, session.start = f"nothing came for {PATIENCE:.0f} s", way
        except LinkLost:
            pass
        except BaseException:
            session.close()
            raise
        return session

    async def close(self) -> None:
        await asyncio.gather(*(session.end() for session in self._sessions), return_exceptions=True)


def explain(target: Target, code: int | None, errors: str, noise: str, found: agent.Agent) -> tuple[str, str, str]:
    """Why a server was not reached, in words that help, what ssh said last, and a name for it. What ssh said may be the
    server speaking: what a server writes to its error output comes out here among the words of ssh itself."""
    lines = [line for line in (errors.strip() or noise.strip()).splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    if "REMOTE HOST IDENTIFICATION HAS CHANGED" in errors:
        text = (
            f"the key of {target.host} has changed since this computer saw it last. The server was set up anew, or "
            f"something stands between the two. Connect by hand and read what ssh says: {target.by_hand()}"
        )
        return text, "", "other_host"
    if "Host key verification failed" in errors:
        text = (
            f"this computer does not know {target.host} yet. Connect to it once by hand, compare the fingerprint and "
            f"say yes: {target.by_hand()}"
        )
        return text, "", "unknown_host"
    if "Permission denied" in errors:
        text = f"ssh was not let in. It has to work without typing anything: {target.by_hand()}"
        if found.where == "none":
            text += (
                f". No ssh agent was found: if the key has a passphrase, run `{device.HUB_PROGRAM} list` once in a "
                "terminal, or write IdentityAgent into ~/.ssh/config"
            )
        if found.where == "windows":
            text += ". A key with a passphrase has to be in the agent of Windows: the service ssh-agent, then ssh-add"
        return text, last, "not_let_in"
    if code == NO_PYTHON:
        text = (
            f"{target.host} has no Python 3.8 or newer. Install one there, such as: sudo apt install python3 (Debian, "
            "Ubuntu), sudo dnf install python3.12 (Red Hat, Fedora)"
        )
        return text, "", "no_python"
    if code == 255:
        return ("ssh did not get there" if last else "ssh did not get there and did not say why"), last, "no_way"
    return "the program could not be started there" + ("" if last else f" (code {code})"), last, "no_start"
