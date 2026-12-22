#!/usr/bin/env python3
"""machine-pilot-device: lets machine-pilot-mcp on another computer work on this machine.

    machine-pilot-device                  connect to the computer this machine is paired with; when it is
                                          not paired yet, find one on this network and pair by six digits
    machine-pilot-device pair mp1:...     pair with the line that computer shows (over a VPN, on a server)
    machine-pilot-device code             show a code to pair by: type it there, or give the agent there
                                          a screenshot of it
    machine-pilot-device autostart on     start this program by itself from now on
    machine-pilot-device status           what this machine is paired with and what it allows
    machine-pilot-device forget           end the pairing, and the commands that run

Started from the file it is `python3 machine_pilot_device.py ...`. It needs Python 3.8 or newer and
nothing else: Windows, macOS, Linux, Android in Termux, iPhone and iPad in iSH.

What pairing gives away: the paired computer can run any command here as the user who started this
program, and read and change that user's files, as with an SSH key of its owner in ~/.ssh/authorized_keys.
The owner of this machine can narrow that with --read-only and --max-timeout, at any time; the other side
cannot change them. --read-only still lets it read every file this user can read, keys and passwords included.

How it is kept safe:
  * This program only dials out and opens no port. The connection is TLS, and the certificate of the paired
    computer is pinned: another program in its place is refused.
  * Nobody becomes "the paired computer" without a yes given here. The six digits are confirmed on both
    machines; a pairing line and a code carry a one-time key that proves the same thing.
  * Every request is printed and written to ~/.machine-pilot/device/journal.log.

The protocol is described in docs/PROTOCOL.md of https://github.com/NjProVk/machine-pilot-mcp

MIT License. Copyright (c) 2026 NjProVk
"""

from __future__ import annotations

import sys

if __name__ == "__main__" and sys.path:
    # Started as a file, often from a downloads folder: a json.py lying next to it must not be imported.
    import os.path

    if os.path.abspath(sys.path[0] or ".") == os.path.dirname(os.path.abspath(__file__)):
        del sys.path[0]

import argparse
import base64
import contextlib
import errno
import functools
import getpass
import hashlib
import hmac
import io
import ipaddress
import json
import os
import platform
import plistlib
import queue
import random
import re
import select
import shlex
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import threading
import time
import traceback
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Iterator, List, Optional, Set, Tuple, TypeVar
from xml.sax.saxutils import escape

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes
else:
    import fcntl

VERSION = "0.1.0"
PROTOCOLS = (1,)

# The names, in one place.
PROGRAM = "machine-pilot-device"
HUB_PROGRAM = "machine-pilot-mcp"
LINE_PREFIX = "mp1:"
CODE_PREFIX = "MP-"
HOME_VARIABLE = "MACHINE_PILOT_HOME"
HOME_FOLDER = ".machine-pilot"

CODE_FILE = "machine-pilot-code.txt"
PROGRAM_FILE = "machine_pilot_device.py"
RELEASE = "https://github.com/NjProVk/machine-pilot-mcp/releases/latest"

DEFAULT_PORT = 47900
MULTICAST = "239.255.47.90"  # kept to one network by its TTL of 1, whatever the mask of that network is
MAX_LINE = 4 * 1024 * 1024
MAX_READ = 1024 * 1024
MAX_WAIT = 60.0
MAX_REQUESTS = 64

CONNECT_SECONDS = 8.0
ANSWER_SECONDS = 30.0
IDLE = 75.0  # the hub pings every 20 s: after this long without a word the connection is dead
WATCH_EVERY = 3.0  # for what the owner does in another terminal
ASLEEP = 20.0  # when a look comes so much too late, the machine was asleep
FORGET_WAIT = 20.0  # for the program that is running to end
RETRY_FIRST, RETRY_MAX = 1.0, 15.0  # a hub that has just started waits 20 s for the machines it knows
ASK_EVERY = 2.0
SEEK_SECONDS = 2.0
SEARCH_SECONDS, SETTLE_SECONDS = 600.0, 2.0
ASK_AGAIN = 3.0
CODE_SECONDS = 600.0
CONFIRM_SECONDS = 330.0  # the person at the other computer has five minutes
BLUETOOTH_CHANNEL = 22


# ==========================================================================================================
# What is carried between two machines by people: lines, codes, digits
# ==========================================================================================================
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford's base32: no I, L, O or U to misread
_VALUES = {char: index for index, char in enumerate(ALPHABET)}
_VALUES.update({"I": 1, "L": 1, "O": 0})
_SPACES = "- \t\r\n"


def b32encode(data: bytes) -> str:
    if not data:
        return ""
    bits = len(data) * 8
    count = (bits + 4) // 5
    number = int.from_bytes(data, "big") << (count * 5 - bits)
    return "".join(ALPHABET[(number >> (5 * (count - 1 - index))) & 31] for index in range(count))


def b32decode(text: str) -> bytes:
    chars = [char for char in text.upper() if char not in _SPACES]
    number = 0
    for char in chars:
        if char not in _VALUES:
            raise ValueError("a character that base32 does not have: %r" % char)
        number = number << 5 | _VALUES[char]
    size = len(chars) * 5 // 8
    return (number >> (len(chars) * 5 - size * 8)).to_bytes(size, "big")


# The records of a pairing line. The numbers are fixed; a reader skips the types it does not know.
IPV4, IPV6, HOST, PORT, FINGERPRINT, KEY, UNTIL = 1, 2, 3, 4, 5, 6, 7
Record = Tuple[int, bytes]


@dataclass
class PairingLine:
    """Where a hub is, how to know that it is the one, and a key good for one device."""

    addresses: List[str]
    port: int
    fingerprint: bytes
    key: bytes
    until: int


def _address_record(address: str) -> Record:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return HOST, address.encode("idna")
    return (IPV4 if parsed.version == 4 else IPV6), parsed.packed


def line_records(line: PairingLine) -> List[Record]:
    return [_address_record(address) for address in line.addresses] + [
        (PORT, line.port.to_bytes(2, "big")),
        (FINGERPRINT, line.fingerprint),
        (KEY, line.key),
        (UNTIL, line.until.to_bytes(4, "big")),
    ]


def pack_line(records: List[Record]) -> str:
    body = b"".join(bytes([kind, len(value)]) + value for kind, value in records)
    return LINE_PREFIX + b32encode(body + hashlib.sha256(body).digest()[:4])


def make_line(line: PairingLine) -> str:
    return pack_line(line_records(line))


def _unpack(text: str) -> List[Record]:
    if text[: len(LINE_PREFIX)].lower() != LINE_PREFIX:
        raise ValueError("no prefix")
    data = b32decode(text[len(LINE_PREFIX) :])
    body, check = data[:-4], data[-4:]
    if len(check) != 4 or hashlib.sha256(body).digest()[:4] != check:
        raise ValueError("the check does not match")
    records, place = [], 0
    while place < len(body):
        kind, size = body[place], body[place + 1]
        value = body[place + 2 : place + 2 + size]
        if len(value) != size:
            raise ValueError("cut short")
        records.append((kind, value))
        place += 2 + size
    return records


def read_line(text: str) -> PairingLine:
    found = PairingLine([], 0, b"", b"", 0)
    try:
        for kind, value in _unpack(str(text or "").strip()):
            if kind in (IPV4, IPV6):
                found.addresses.append(str(ipaddress.ip_address(value)))
            elif kind == HOST:
                found.addresses.append(value.decode("ascii"))
            elif kind == PORT:
                found.port = int.from_bytes(value, "big")
            elif kind == FINGERPRINT:
                found.fingerprint = value
            elif kind == KEY:
                found.key = value
            elif kind == UNTIL:
                found.until = int.from_bytes(value, "big")
        if (
            not found.addresses
            or not 0 < found.port < 65536
            or len(found.fingerprint) != 32
            or len(found.key) != 16
            or not found.until
        ):
            raise ValueError("a record is missing")
    except (ValueError, IndexError) as exc:
        raise ValueError(
            "this is not a whole pairing line. It starts with %s and is copied as one piece (%s)" % (LINE_PREFIX, exc)
        ) from exc
    return found


def _check_character(data: str) -> str:
    return ALPHABET[hashlib.sha256(data.encode("ascii")).digest()[0] & 31]


def make_code(key: bytes) -> str:
    """A 16-byte key as a person or a camera reads it: 26 characters and one that checks them."""
    data = b32encode(key)
    whole = data + _check_character(data)
    return CODE_PREFIX + "-".join(whole[index : index + 5] for index in range(0, len(whole), 5))


def read_code(text: str) -> bytes:
    """The key of a code in any case, with I and L read as 1 and O as 0."""
    chars = "".join(char for char in str(text or "").upper() if char not in _SPACES)
    prefix = CODE_PREFIX.strip("-")
    if chars.startswith(prefix) and len(chars) == 27 + len(prefix):
        chars = chars[len(prefix) :]
    if len(chars) != 27:
        raise ValueError("a code has 27 characters after %s, this one has %d" % (CODE_PREFIX, len(chars)))
    if any(char not in _VALUES for char in chars):
        raise ValueError("the code has a character that codes never have")
    exact = "".join(ALPHABET[_VALUES[char]] for char in chars)
    if _check_character(exact[:26]) != exact[26]:
        raise ValueError("the code was misread somewhere: its last character does not match. Read it again")
    return b32decode(exact[:26])


def proof(key: bytes, label: str, *parts: bytes) -> bytes:
    """HMAC-SHA256 over a label and parts, each with its length, so that no two inputs run together."""
    mac = hmac.new(key, digestmod=hashlib.sha256)
    for part in (label.encode("utf-8"), *parts):
        mac.update(len(part).to_bytes(4, "big"))
        mac.update(part)
    return mac.digest()


def commitment(nonce: bytes) -> str:
    """Sent before the number itself: whoever sent it cannot pick another number after seeing the hub's."""
    return hashlib.sha256(b"machine-pilot commit" + nonce).hexdigest()


def check_digits(fingerprint: bytes, device_nonce: bytes, hub_nonce: bytes) -> str:
    """The six digits both screens show. Each side takes the certificate it sees itself, so a program in the
    middle, which has a certificate of its own, makes them differ."""
    digest = hashlib.sha256(b"machine-pilot digits" + fingerprint + device_nonce + hub_nonce).digest()
    value = int.from_bytes(digest[:8], "big") % 1000000
    return "%03d %03d" % divmod(value, 1000)


def code_tag(key: bytes) -> str:
    """How a device names its code on the network without telling it."""
    return proof(key, "tag")[:8].hex()


def seek_tag(fingerprint: bytes, nonce: bytes) -> str:
    """How a paired device asks for its hub: only that hub can tell that it is meant, and two questions have
    nothing in common, so a laptop is not recognised from network to network."""
    return proof(fingerprint, "seek", nonce)[:8].hex()


def hub_tag(fingerprint: bytes) -> str:
    return hashlib.sha256(fingerprint).digest()[:8].hex()


# ==========================================================================================================
# Messages
# ==========================================================================================================
def encode(message: Dict[str, Any]) -> bytes:
    # "replace": half a letter, which some names of files have, must not keep an answer from being sent.
    return (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "replace")


def _number_of(text: str) -> float:
    """Python would also read NaN, Infinity and 1e400. Whoever counts with those fails far from here."""
    value = float(text)
    if value - value != 0:
        raise ValueError("%s is not a number" % text[:20])
    return value


def _integer_of(text: str) -> int:
    """None here needs more than 64 bits. One with thousands of digits costs everybody who only looks at it."""
    if len(text) > 20:
        raise ValueError("%s... is too long a number" % text[:20])
    return int(text)


def decode(line: bytes) -> Dict[str, Any]:
    if len(line) > MAX_LINE:
        raise ValueError("a message longer than %d bytes" % MAX_LINE)
    try:
        value = json.loads(
            line.decode("utf-8"), parse_int=_integer_of, parse_constant=_number_of, parse_float=_number_of
        )
    except RecursionError:
        raise ValueError("a message nested too deeply") from None
    if not isinstance(value, dict):
        raise ValueError("a message is a JSON object")
    return value


# Characters that nobody sees, though Unicode counts them among letters and marks. With those that it calls control and
# format characters they are what it names "default ignorable"; the last two are blanks.
_UNNOTICED = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\ufe00-\ufe0f\U000e0100-\U000e01ef\u3164\uffa0\u2800]"
)


def clean(text: Any, limit: int) -> str:
    """Text another machine sent, for a screen: one line, nothing that moves the cursor or turns the text
    around, nothing that is there and not seen, and no longer than the limit."""
    kept = "".join(
        " " if char.isspace() else char
        for char in _UNNOTICED.sub("", str(text if text is not None else ""))
        if char.isspace() or unicodedata.category(char)[0] != "C"
    )
    return " ".join(kept.split())[:limit].strip()


# The errors of the protocol: JSON-RPC's own, and what a hub or a device can refuse.
INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32600, -32601, -32602, -32603
UNKNOWN_DEVICE, REVOKED, NO_COMMON_PROTOCOL = 1001, 1002, 1003
PAIRING_REFUSED, PAIRING_EXPIRED, NOT_PAIRING = 1004, 1005, 1006
NOT_ALLOWED, NO_SUCH_JOB, BUSY = 2001, 2002, 2003
NO_SUCH_FILE, EXISTS, CHANGED, FILE_FAILED = 2004, 2005, 2006, 2007


class RpcError(Exception):
    """A refusal that travels to the other side as a JSON-RPC error."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ==========================================================================================================
# Files
# ==========================================================================================================
LOG_SIZE = 1024 * 1024


def state_folder() -> Path:
    """Not under AppData: programs started from a packaged (MSIX) client see a private copy of that."""
    return Path(os.environ.get(HOME_VARIABLE) or Path.home() / HOME_FOLDER).expanduser()


def make_private(folder: Path) -> Path:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


T = TypeVar("T")


def _when_free(action: Callable[[], T]) -> T:
    """Windows refuses to open or to replace a file at the moment when another program does the other of the two."""
    for _ in range(100 if sys.platform == "win32" else 0):
        try:
            return action()
        except PermissionError:
            time.sleep(0.01)
    return action()


def write_private(path: Path, text: str) -> None:
    """The whole file or nothing of it, for this user only."""
    temporary = path.with_name("%s.%d-%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
    handle = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        _when_free(lambda: os.replace(str(temporary), str(path)))
    except OSError:
        _unlink(temporary)
        raise


def append(path: Path, line: str) -> None:
    """Add a line to a log. When it is long, it becomes the old one, and the old one goes."""
    try:
        make_private(path.parent)
        if path.exists() and path.stat().st_size > LOG_SIZE:
            os.replace(str(path), str(path) + ".1")
        handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(handle, "a", encoding="utf-8", errors="replace", newline="\n") as stream:
            stream.write(line + "\n")
    except OSError:
        pass  # a full disk must not stop the work


def read_json(path: Path) -> Dict[str, Any]:
    try:
        value = json.loads(_when_free(lambda: path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class FileLock:
    """An operating system lock on a file. It goes when its holder does, however that ends, so it tells a
    running program from a dead one, where a process number may by now belong to another program."""

    def __init__(self, path: Path):
        self.path = path
        self._handle: Optional[int] = None

    def acquire(self, wait: float = 0.0, shared: bool = False) -> bool:
        handle = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + wait
        while not self._try(handle, shared):
            if time.monotonic() >= deadline:
                os.close(handle)
                return False
            time.sleep(0.01)
        self._handle = handle
        return True

    @staticmethod
    def _try(handle: int, shared: bool) -> bool:
        try:
            if sys.platform == "win32":
                os.lseek(handle, 0, os.SEEK_SET)
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def release(self) -> None:
        if self._handle is not None:
            os.close(self._handle)
            self._handle = None

    @classmethod
    def held(cls, path: Path) -> bool:
        if not path.exists():
            return False
        # Windows has no shared lock here: two programs that look at once must not take each other for the
        # holder, so the look is repeated for a moment.
        probe = cls(path)
        if not probe.acquire(wait=0.03 if sys.platform == "win32" else 0.0, shared=True):
            return True
        probe.release()
        return False


# ==========================================================================================================
# Commands as jobs
# ==========================================================================================================
SEGMENT = 512 * 1024  # a job's output is kept in files of this size, named by where they begin
HEAD_SEGMENTS, TAIL_SEGMENTS = 2, 4  # of a longer output, the first and the last of them stay
MAX_COMMAND = 100000  # Linux takes no single argument over 128 KiB
KEEP_JOBS, KEEP_SECONDS = 100, 7 * 86400
KEEP_PROGRAMS = 30 * 86400
STOP_AFTER = 3600
START_WAIT = 30.0
STOP_GRACE = 3.0
# Room that is taken before a command begins, by what it is for: the command may fill the disk. How it ended is told all
# the same, and so are its last words, which may say why.
SPARE = {"started.json": 4096, "ended.json": 4096, "output": 64 * 1024}
_JOB_ID = re.compile(r"[a-z0-9][a-z0-9-]{7,63}")  # a folder's name: never a path, never a device of Windows

# What PowerShell is given to run: the job's own command file. Its text as an argument would be limited to
# 32 KB and as -EncodedCommand looks like malware to an antivirus. Whether the last command failed is noted
# inside the block, where $? is still its own.
_POWERSHELL = (
    "try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch {}\n"
    "try { $OutputEncoding = [Console]::OutputEncoding } catch {}\n"
    "$ProgressPreference = 'SilentlyContinue'\n"
    "$global:MachinePilotOk = $true\n"
    "try { . ([scriptblock]::Create([IO.File]::ReadAllText('%s') + \"`n`n`$global:MachinePilotOk = `$?\")) }\n"
    "catch { [Console]::Error.WriteLine(($_ | Out-String).TrimEnd()); exit 1 }\n"
    "if (-not $global:MachinePilotOk) { if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }\n"
    "exit 0\n"
)


def shell() -> str:
    """PowerShell on Windows (the new one if it is there), bash or sh elsewhere."""
    if sys.platform == "win32":
        return shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    return shutil.which("bash") or shutil.which("sh") or "/bin/sh"


def command_line(command: str, folder: Path) -> List[str]:
    if sys.platform != "win32":
        return [shell(), "-c", command]
    path = folder / "command.ps1"
    write_private(path, command)
    return [
        shell(),
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-OutputFormat",
        "Text",
        "-Command",
        _POWERSHELL % str(path).replace("'", "''"),
    ]


def command_environment() -> Dict[str, str]:
    env = dict(os.environ)
    # uvx and pipx run this program from a Python of its own and may put it first in PATH: a command that
    # says `python` means the user's.
    own = Path(sys.prefix) / ("Scripts" if sys.platform == "win32" else "bin")
    if sys.prefix != sys.base_prefix and any((own / (PROGRAM + end)).exists() for end in ("", ".exe")):
        places = env.get("PATH", "").split(os.pathsep)
        env["PATH"] = os.pathsep.join(place for place in places if not place or Path(place) != own)
        if env.get("VIRTUAL_ENV") and Path(env["VIRTUAL_ENV"]) == Path(sys.prefix):
            del env["VIRTUAL_ENV"]
    # Nobody can answer a question here: programs are told not to ask.
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "PIP_NO_INPUT": "1",
            "DEBIAN_FRONTEND": "noninteractive",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


class Unbroken:
    """Work that is worse half done than not done at all: to start a job, to write a file. Before the program ends it
    waits for such work, and begins no more of it."""

    def __init__(self) -> None:
        self._changed, self._running, self._over = threading.Condition(), 0, False

    def __enter__(self) -> None:
        with self._changed:
            if self._over:
                raise RpcError(BUSY, "this program is ending")
            self._running += 1

    def __exit__(self, *_: object) -> None:
        with self._changed:
            self._running -= 1
            self._changed.notify_all()

    def finish(self, wait: float = 600.0) -> None:
        deadline = time.monotonic() + wait
        while True:
            try:
                with self._changed:
                    self._over = True
                    self._changed.wait_for(lambda: not self._running, max(0.0, deadline - time.monotonic()))
                return
            except (KeyboardInterrupt, SystemExit):
                continue  # the program is ending already, and this is what it waits for


class JobStore:
    """The jobs of this machine, each a folder:

        job.json        the command and when it was asked for; written once, by whoever claimed the folder
        begun           made once: by the supervisor when it starts the command, or by whoever gives it up before
        started.json    the process numbers; written once, by the supervisor
        output.N        the output from byte N on
        stop            asks the supervisor to end the command
        ended.json      how it ended; written once, by the supervisor
        spare.*         room for the two of these and for output, while the command runs
        lock            held by the supervisor while it lives

    The supervisor is this same program in a process of its own, so a job does not notice when the connection
    breaks or the program that started it ends."""

    def __init__(self, folder: Path):
        self.folder = folder
        self._children: List["subprocess.Popen[bytes]"] = []
        self._file = Path(os.path.abspath(__file__))
        self._source = self._file.read_bytes()
        self._prune()

    def _place(self, job_id: Any) -> Path:
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            raise RpcError(INVALID_PARAMS, "a job id is 8 to 64 lower-case letters, digits and hyphens")
        return self.folder / job_id

    def _known(self, job_id: Any) -> Path:
        folder = self._place(job_id)
        if not folder.is_dir():
            raise RpcError(NO_SUCH_JOB, "there is no job %s on this machine" % job_id)
        return folder

    def start(
        self,
        job_id: Any,
        command: Any,
        cwd: str = "",
        stop_after: float = STOP_AFTER,
        most: float = 0.0,
        announce: Callable[[], None] = lambda: None,
    ) -> Dict[str, Any]:
        """Start a command under an id. An id that is known already starts nothing: whoever lost the answer
        to a start can ask again and learns what became of it. most: the longest its owner lets it run, 0 for ever.
        announce: called before a command that is new here can run."""
        folder = self._place(job_id)
        if not isinstance(command, str) or not command.strip():
            raise RpcError(INVALID_PARAMS, "the command is empty")
        if len(command.encode("utf-8", "replace")) > MAX_COMMAND:
            raise RpcError(
                INVALID_PARAMS, "the command is longer than %d bytes: put it into a file and run that" % MAX_COMMAND
            )
        limits = [seconds for seconds in (stop_after, most) if seconds > 0]
        job = {"command": command, "cwd": cwd, "stop_after": min(limits) if limits else 0, "created": time.time()}
        while True:
            make_private(self.folder)
            try:
                folder.mkdir(mode=0o700)  # the claim: of all who ask, one gets past this line, once
                break
            except FileExistsError:
                return dict(self.status(job_id), new=False)
            except FileNotFoundError:
                continue  # another hub has cleaned up here at this very moment
        try:
            announce()
            write_private(folder / "job.json", json.dumps(job))
            _take_room(folder)
            child = self._supervisor(folder)
        except OSError as exc:
            shutil.rmtree(str(folder), ignore_errors=True)  # nothing has begun: whoever asks again may have more luck
            raise RpcError(INTERNAL_ERROR, "it could not be started: %s" % (exc.strerror or exc)) from None
        self._prune()
        self._children = [other for other in self._children if other.poll() is None] + [child]
        deadline, again = time.monotonic() + START_WAIT, True
        while not (folder / "started.json").exists() and not (folder / "ended.json").exists():
            if child.poll() is not None and again and not self._file.exists():
                again = False  # the same, but it took the program away before that process had read it
                child = self._supervisor(folder)
            elif child.poll() is not None or time.monotonic() > deadline:
                if _is_first(folder / "begun"):  # else it has come up just now, and tells the rest itself
                    _write_end(folder, "failed", None, "the supervising process did not start (code %s)" % child.poll())
                    _give_room(folder)
                break
            time.sleep(0.01)
        return dict(self.status(job_id), new=True)

    def _program(self) -> str:
        """This file. Every job is started from it, so whoever removes it while the program runs gets it back."""
        if not self._file.exists():
            place = make_private(self.folder.parent / "programs")
            self._file = place / ("%s-%s.py" % (VERSION, hashlib.sha256(self._source).hexdigest()[:12]))
            if not self._file.exists():
                write_private(self._file, self._source.decode("utf-8"))
        return str(self._file)

    def _supervisor(self, folder: Path) -> "subprocess.Popen[bytes]":
        argv = [sys.executable, "-I", self._program(), "_job", str(folder)]
        quiet: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "cwd": str(self.folder),
        }
        if sys.platform != "win32":
            return subprocess.Popen(argv, start_new_session=True, **quiet)
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            # Out of the job object of whatever started this program, or it would end with that.
            return subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **quiet)
        except PermissionError:
            return subprocess.Popen(argv, creationflags=flags, **quiet)

    def status(self, job_id: Any) -> Dict[str, Any]:
        folder = self._known(job_id)
        started = read_json(folder / "started.json")
        ended = read_json(folder / "ended.json")
        alive = FileLock.held(folder / "lock")
        if not ended and not alive:
            # Ended between the two looks, about to start, or its supervisor is gone.
            ended = read_json(folder / "ended.json")
            if not ended and (started or time.time() - _modified(folder) > START_WAIT):
                ended = {
                    "reason": "lost",
                    "error": "the machine restarted or the supervising process was killed: "
                    "how the command ended is not known",
                }
        size = _output_size(_segments(folder))
        now = time.time()
        return {
            "id": job_id,
            "state": "ended" if ended else "running",
            "reason": ended.get("reason", ""),
            "exit_code": ended.get("exit_code"),
            "error": ended.get("error", ""),
            "size": size,
            "sha256": ended.get("sha256", "") if ended.get("size") == size else "",
            "seconds": ended.get("seconds", 0) if ended else max(0.0, round(now - started.get("at", now), 3)),
            # The supervisor writes whether there is something to stay for; its lock tells whether it still stays.
            "left_running": bool(ended.get("left_running") and alive),
        }

    def read(
        self,
        job_id: Any,
        offset: int = 0,
        limit: int = 65536,
        wait: float = 0.0,
        until: str = "output",
        gone: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """The state of a job and its output from a byte on; from its end when the offset is negative. Waits
        for something past the offset or, with until="end", for the end of the command."""
        folder = self._known(job_id)
        gone = gone or threading.Event()
        deadline, pause, looked = time.monotonic() + wait, 0.01, time.monotonic()
        while time.monotonic() < deadline and not (folder / "ended.json").exists():
            if until == "output" and (offset < 0 or _output_size(_segments(folder)) > offset):
                break
            if gone.wait(min(pause, max(0.0, deadline - time.monotonic()))):
                break
            pause = min(pause * 1.5, 0.2)
            if time.monotonic() - looked > 1.0:  # rarely, as it costs more: is anybody still running it?
                looked = time.monotonic()
                if self.status(job_id)["state"] == "ended":
                    break
        # The state first: what a job wrote before it ended is then in the output that is read after.
        state = self.status(job_id)
        state.update(_read_output(folder, offset, limit))
        return state

    def stop(self, job_id: Any, wait: float = 10.0) -> Dict[str, Any]:
        folder = self._known(job_id)
        state = self.status(job_id)
        if state["state"] == "running" or state["left_running"]:
            (folder / "stop").touch()
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and (state["state"] == "running" or state["left_running"]):
                time.sleep(0.05)
                state = self.status(job_id)
        return state

    def stop_all(self, beginning: str = "") -> None:
        """End the jobs whose ids begin like this."""
        for job in self.list():
            if job["id"].startswith(beginning) and (job["state"] == "running" or job["left_running"]):
                (self.folder / job["id"] / "stop").touch()

    def remove(self, beginning: str) -> None:
        """End the jobs whose ids begin like this, and remove what they left."""
        ids = [folder.name for _, folder in self._folders() if folder.name.startswith(beginning)]
        self.stop_all(beginning)
        for job_id in ids:
            if self.stop(job_id)["state"] == "ended":  # else it could never be ended again
                shutil.rmtree(str(self.folder / job_id), ignore_errors=True)

    def _folders(self) -> List[Tuple[float, Path]]:
        """The newest first."""
        try:
            folders = [path for path in self.folder.iterdir() if path.is_dir() and _JOB_ID.fullmatch(path.name)]
        except OSError:
            return []
        dated = [(float(read_json(path / "job.json").get("created") or _modified(path)), path) for path in folders]
        return sorted(dated, key=lambda item: item[0], reverse=True)

    def list(self) -> List[Dict[str, Any]]:
        result = []
        for created, folder in self._folders():
            try:
                state = self.status(folder.name)
            except RpcError:
                continue  # removed meanwhile
            state.update(command=str(read_json(folder / "job.json").get("command") or ""), created=created)
            result.append(state)
        return result

    def _prune(self) -> None:
        """Those that ended last are kept: a long one has begun before many others, and may have ended just now."""
        over = []
        for created, folder in self._folders():
            ended = _modified(folder / "ended.json")
            if ended or time.time() - created > KEEP_SECONDS:
                over.append((ended or created, folder))
        over.sort(key=lambda one: one[0], reverse=True)
        for index, (at, folder) in enumerate(over):
            if (index >= KEEP_JOBS or time.time() - at > KEEP_SECONDS) and not FileLock.held(folder / "lock"):
                shutil.rmtree(str(folder), ignore_errors=True)


def _take_room(folder: Path) -> None:
    for name, size in SPARE.items():
        (folder / ("spare." + name)).write_bytes(bytes(size))


def _give_room(folder: Path) -> None:
    for name in SPARE:
        _unlink(folder / ("spare." + name))


def _put_down(folder: Path, name: str, what: Dict[str, Any]) -> None:
    """Write one of the files of a job, on a full disk into the room that was taken for it."""
    text, spare = json.dumps(what), folder / ("spare." + name)
    try:
        write_private(folder / name, text)
    except OSError:
        if not spare.exists():
            raise
        with open(str(spare), "r+b") as stream:
            stream.write(text.encode("utf-8"))
            stream.truncate()
        _when_free(lambda: os.replace(str(spare), str(folder / name)))


def _is_first(path: Path) -> bool:
    """Whether nobody has made this file before."""
    try:
        os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return False
    return True


def _rmdir(folder: Path) -> bool:
    """Remove a folder if nothing is in it. Gives whether it is gone."""
    try:
        folder.rmdir()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


Segment = Tuple[int, int, str]  # where it begins, its size, its path


def _segments(folder: Path) -> List[Segment]:
    found = []
    try:
        with os.scandir(str(folder)) as entries:
            for entry in entries:
                name, _, begin = entry.name.partition(".")
                if name == "output" and begin.isdigit():
                    # Not entry.stat(): Windows keeps an old size there while the file is being written.
                    found.append((int(begin), os.stat(entry.path).st_size, entry.path))
    except OSError:
        pass
    return sorted(found)


def _output_size(segments: List[Segment]) -> int:
    return segments[-1][0] + segments[-1][1] if segments else 0


def _read_output(folder: Path, offset: int, limit: int) -> Dict[str, Any]:
    while True:
        segments = _segments(folder)
        size = _output_size(segments)
        asked = max(0, size + offset) if offset < 0 else min(offset, size)
        begin, data = asked, b""
        try:
            for start, length, path in segments:
                if start + length <= asked:
                    continue
                if not data:
                    begin = max(asked, start)
                elif start != begin + len(data):
                    break  # a dropped middle: the next read begins here and says how much is missing
                if len(data) >= limit:
                    break
                with open(path, "rb") as stream:
                    stream.seek(begin + len(data) - start)
                    data += stream.read(limit - len(data))
        except FileNotFoundError:
            continue  # this part was dropped just now: look again
        return {
            "offset": begin,
            "data": data,
            "next": begin + len(data),
            "size": max(size, begin + len(data)),
            "skipped": begin - asked,
        }


# The supervisor ------------------------------------------------------------------------------------------
class _Output:
    """Writes a command's output into the job's folder, dropping the middle of a long one."""

    def __init__(self, folder: Path):
        self.folder, self.size, self.busy, self.error = folder, 0, False, ""
        self._digest = hashlib.sha256()
        self._spare: Optional[Path] = folder / "spare.output"
        self._begins = [0]
        self._dropped: List[Path] = []
        self._handle = self._open(0)

    def _path(self, begin: int) -> Path:
        return self.folder / ("output.%015d" % begin)

    def _open(self, begin: int) -> int:
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
        return os.open(str(self._path(begin)), flags, 0o600)

    def digest(self) -> str:
        return self._digest.hexdigest()

    def pump(self, pipe: int) -> None:
        while True:
            try:
                data = os.read(pipe, 65536)
            except OSError:
                return
            if not data:
                return
            self.busy = True
            try:
                self.write(data)
            except OSError as exc:  # a full disk: the command goes on, its output is lost from here
                self.error = "the output could not be kept: %s" % exc
            self.busy = False

    def write(self, data: bytes) -> None:
        self._digest.update(data)
        while data:
            try:
                room = SEGMENT - (self.size - self._begins[-1])
                if not room:
                    self._rotate()
                    continue
                written = os.write(self._handle, data[:room])
            except OSError:
                if self._spare is None:
                    raise
                _unlink(self._spare)
                self._spare = None
                continue
            self.size += written
            data = data[written:]

    def _rotate(self) -> None:
        following = self._open(self.size)  # on a full disk this fails, and the old one must not be closed twice
        os.close(self._handle)
        self._handle = following
        self._begins.append(self.size)
        while len(self._begins) > HEAD_SEGMENTS + TAIL_SEGMENTS:
            self._dropped.append(self._path(self._begins.pop(HEAD_SEGMENTS)))
        for path in list(self._dropped):
            try:
                path.unlink()
                self._dropped.remove(path)
            except OSError:
                pass  # on Windows it cannot go while somebody reads it: it goes at the next turn


class _Tree:
    """Everything a command started. POSIX: its process group. Windows: a job object this supervisor puts
    itself into before it starts the command, as taskkill /T loses the children of a process that has left."""

    def __init__(self) -> None:
        self._job: Any = None
        if sys.platform == "win32":
            kernel = self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.restype = kernel.GetCurrentProcess.restype = wintypes.HANDLE
            kernel.OpenProcess.restype = wintypes.HANDLE
            job = wintypes.HANDLE(kernel.CreateJobObjectW(None, None))
            if kernel.AssignProcessToJobObject(job, wintypes.HANDLE(kernel.GetCurrentProcess())):
                self._job = job

    def end(self, process: "subprocess.Popen[bytes]") -> None:
        if sys.platform == "win32":
            self._end_windows(process)
        else:
            for wanted in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(process.pid, wanted)
                except OSError:
                    break  # nobody is left in the group
                try:
                    process.wait(STOP_GRACE)
                except subprocess.TimeoutExpired:
                    pass
        try:
            process.wait(STOP_GRACE)
        except subprocess.TimeoutExpired:
            pass

    if sys.platform == "win32":

        def _members(self) -> List[int]:
            size = 256
            while True:
                buffer = (ctypes.c_size_t * (size + 1))()  # two DWORDs, then the process numbers
                if self._kernel.QueryInformationJobObject(self._job, 3, buffer, ctypes.sizeof(buffer), None):
                    count = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD))[1]
                    first = 8 // ctypes.sizeof(ctypes.c_size_t)
                    return [int(buffer[first + index]) for index in range(count)]
                if ctypes.get_last_error() != 234 or size > 1 << 20:  # ERROR_MORE_DATA
                    return []
                size *= 4

        def _end_windows(self, process: "subprocess.Popen[bytes]") -> None:
            if self._job is None:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                return
            deadline = time.monotonic() + 2 * STOP_GRACE
            while time.monotonic() < deadline:
                others = [pid for pid in self._members() if pid != os.getpid()]
                if not others:
                    return
                for pid in others:
                    # PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION; a number may have been reused.
                    handle = wintypes.HANDLE(self._kernel.OpenProcess(0x1001, False, pid))
                    inside = wintypes.BOOL()
                    if handle and self._kernel.IsProcessInJob(handle, self._job, ctypes.byref(inside)) and inside:
                        self._kernel.TerminateProcess(handle, 1)
                    if handle:
                        self._kernel.CloseHandle(handle)
                time.sleep(0.05)


def _write_end(
    folder: Path,
    reason: str,
    exit_code: Optional[int],
    error: str = "",
    seconds: float = 0.0,
    output: Optional[_Output] = None,
    left_running: bool = False,
) -> None:
    end = {
        "reason": reason,
        "exit_code": exit_code,
        "error": error,
        "seconds": round(seconds, 3),
        "at": time.time(),
        "size": output.size if output else 0,
        "sha256": output.digest() if output else hashlib.sha256().hexdigest(),
        "left_running": left_running,
    }
    _put_down(folder, "ended.json", end)


def supervise(folder: Path) -> int:
    """`_job FOLDER`: run the job's command, keep its output, write down how it ended."""
    lock = FileLock(folder / "lock")
    if not lock.acquire(wait=5.0):
        return 1
    try:
        _supervise(folder)
    except Exception:  # nobody sees this process: what went wrong goes into the job
        write_private(folder / "supervisor.log", traceback.format_exc())
        if not (folder / "ended.json").exists():
            _write_end(folder, "failed", None, traceback.format_exc().strip().splitlines()[-1])
        return 1
    finally:
        _give_room(folder)
    return 0


def _supervise(folder: Path) -> None:
    job = read_json(folder / "job.json")
    asked_to_stop = threading.Event()
    if sys.platform != "win32":
        signal.signal(signal.SIGTERM, lambda *_: asked_to_stop.set())
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    stop = folder / "stop"
    began = time.monotonic()
    tree, output = _Tree(), _Output(folder)
    cwd = os.path.expanduser(str(job.get("cwd") or "~"))
    try:
        if not os.path.isdir(cwd):
            raise OSError("there is no folder %s" % cwd)
        if not _is_first(folder / "begun"):
            return  # whoever asked for this has given it up, and said so
        process = subprocess.Popen(
            command_line(str(job["command"]), folder),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=cwd,
            env=command_environment(),
            start_new_session=sys.platform != "win32",
        )
    except (OSError, ValueError) as exc:
        _write_end(folder, "failed", None, "the command could not start: %s" % exc)
        return
    _put_down(folder, "started.json", {"pid": process.pid, "supervisor": os.getpid(), "at": time.time()})
    assert process.stdout is not None
    pump = threading.Thread(target=output.pump, args=(process.stdout.fileno(),), daemon=True)
    pump.start()
    limit, reason = float(job.get("stop_after") or 0), "exit"
    while True:
        try:
            process.wait(0.1)
            break
        except subprocess.TimeoutExpired:
            pass
        if stop.exists() or asked_to_stop.is_set():
            reason = "stopped"
        elif limit and time.monotonic() - began > limit:
            reason = "time"
        else:
            continue
        tree.end(process)
        break
    seconds = time.monotonic() - began
    # What the command wrote last is still on its way through the pipe. A process it left in the background
    # may hold the pipe open for days, so the wait is for silence, not for the pipe's end.
    size, patience = -1, time.monotonic() + 5.0
    while pump.is_alive() and (output.busy or output.size != size) and time.monotonic() < patience:
        size = output.size
        pump.join(0.2)
    code = process.returncode
    if reason != "exit":
        code = None  # the code of a killed process says nothing about the command
    elif code is not None and code < 0:
        code = 128 - code  # ended by a signal, in the numbers shells use
    _write_end(folder, reason, code, output.error, seconds, output, pump.is_alive())
    while pump.is_alive():
        pump.join(0.5)
        if stop.exists() or asked_to_stop.is_set():
            tree.end(process)
            pump.join(STOP_GRACE)
            break


# ==========================================================================================================
# Files of this machine
# ==========================================================================================================
MAX_ENTRIES = 2000  # of a folder, in one answer
WHOLE = 64 * 1024 * 1024  # of a longer file the lines are not counted and no digest is made
BLOCK = 1024 * 1024
KEEP_PIECES, SWEEP_EVERY = 86400, 3600


def _blocks(stream: BinaryIO) -> Iterator[bytes]:
    return iter(lambda: stream.read(BLOCK), b"")


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(str(path), "rb") as stream:
        for block in _blocks(stream):
            digest.update(block)
    return digest.hexdigest()


def _count_lines(stream: BinaryIO) -> int:
    stream.seek(0)
    count, last = 0, b"\n"
    for block in _blocks(stream):
        count, last = count + block.count(b"\n"), block[-1:]
    return count + (last != b"\n")


def _after_lines(stream: BinaryIO, lines: int) -> int:
    """Where the line begins that comes after so many others; the end of the file when there is none."""
    if lines <= 0:
        return 0
    stream.seek(0)
    place = 0
    for block in _blocks(stream):
        here = block.count(b"\n")
        if here >= lines:
            end = -1
            for _ in range(lines):
                end = block.find(b"\n", end + 1)
            return place + end + 1
        place, lines = place + len(block), lines - here
    return place


def _last_lines(stream: BinaryIO, size: int, lines: int) -> int:
    """Where the last so many lines begin, looked for from the end."""
    stream.seek(size - 1)
    lines += stream.read(1) == b"\n"  # this one ends the last line and begins none
    place = size
    while place:
        begin = max(0, place - BLOCK)
        stream.seek(begin)
        block = stream.read(place - begin)
        here = block.count(b"\n")
        if here >= lines:
            end = len(block)
            for _ in range(lines):
                end = block.rfind(b"\n", 0, end)
            return begin + end + 1
        place, lines = begin, lines - here
    return 0


def _find_line(stream: BinaryIO, size: int, line: int) -> Tuple[int, Optional[int], Optional[int]]:
    """Where a line begins, its number, and how many there are. Of a very long file no more is read than it takes
    to find the line, and what is not known then is None."""
    if size <= WHOLE:
        lines = _count_lines(stream)
        number = min(line, lines + 1) if line > 0 else max(1, lines + 1 + line)
        return _after_lines(stream, number - 1), number, lines
    if line > 0:
        return _after_lines(stream, line - 1), line, None
    return _last_lines(stream, size, -line), None, None


def _describe_entry(entry: "os.DirEntry[str]") -> Dict[str, Any]:
    name, kind, size, modified = entry.name, "other", 0, 0.0
    more: Dict[str, Any] = {}
    try:
        info = entry.stat(follow_symlinks=False)
        # A junction of Windows is a link to a folder and does not call itself one.
        junction = getattr(info, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)
        if junction or stat.S_ISLNK(info.st_mode):
            kind = "link"
        elif stat.S_ISDIR(info.st_mode):
            kind = "folder"
            if sys.platform != "win32":
                more["mode"] = stat.S_IMODE(info.st_mode) & 0o777
        elif stat.S_ISREG(info.st_mode):
            kind, size = "file", info.st_size
        modified = info.st_mtime
        name.encode("utf-8")
    except OSError:
        pass  # it has gone meanwhile
    except UnicodeEncodeError:  # a name that is not text: it can be shown, but not asked for
        name, kind = "".join("\ufffd" if "\ud800" <= char <= "\udfff" else char for char in name), "other"
    return dict(more, name=name, kind=kind, size=size, modified=modified)


def leads_elsewhere(path: str) -> bool:
    """As \\\\server\\share does: Windows would go there at once, only to look, and introduce the user to whoever
    answers."""
    return sys.platform == "win32" and re.match(r"[\\/](?:[\\/]|\?\?)", path) is not None


@contextlib.contextmanager
def _place_of(path: Any) -> Iterator[Path]:
    """The place that a path means, from the home folder on when it does not say where it begins. What the system
    refuses there goes to the hub in the system's words."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise RpcError(INVALID_PARAMS, "path is the path of a file or a folder")
    if leads_elsewhere(path):
        raise RpcError(INVALID_PARAMS, "a path to another computer is not opened here. If it is wanted, a command can")
    place = Path(os.path.join(os.path.expanduser("~"), os.path.expanduser(path)))
    try:
        yield place
    except OSError as exc:
        missing = isinstance(exc, (FileNotFoundError, NotADirectoryError))
        words = "%s: %s" % (place, exc.strerror or exc)
        raise RpcError(NO_SUCH_FILE if missing else FILE_FAILED, words) from None
    except UnicodeEncodeError:
        raise RpcError(INVALID_PARAMS, "the path is not text") from None


class Files:
    """Reads files and folders, and writes files: the whole of one or nothing.

    What is written comes in pieces. They gather in a file beside the one that is meant and take its place when the
    last of them is there and the digest fits. Each request may come twice, as it does when a connection broke and
    nobody knows what had arrived."""

    def __init__(self, folder: Path):
        self.folder = folder  # for the pieces of a file that lies where nothing new can be made
        self._guard, self._swept = threading.Lock(), 0.0
        self._writes: Dict[str, threading.Lock] = {}
        self.sweep()

    def answer(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        path, offset = params.get("path"), _number(params, "offset", 0, -(1 << 50), 1 << 50)
        if method == "file/digest":
            return self.digest(path, _number(params, "size", 0, 0, 1 << 60))
        if method == "file/read":
            limit, line = _number(params, "limit", 65536, 0, MAX_READ), _number(params, "line", 0, -(1 << 50), 1 << 50)
            digest, steady = params.get("digest") is True, params.get("steady") is True
            result = self.read(path, offset, limit, line, digest, params.get("after"), steady)
            if "data" in result:
                result["data"] = base64.b64encode(result["data"]).decode("ascii")
            return result
        if method == "file/write":
            data, sha256, if_sha256 = (params.get(name, "") for name in ("data", "sha256", "if_sha256"))
            if not all(isinstance(value, str) for value in (data, sha256, if_sha256)) or offset < 0:
                raise RpcError(INVALID_PARAMS, "data, sha256 and if_sha256 are texts, and offset is not negative")
            try:
                piece = base64.b64decode(data, validate=True)
            except ValueError:
                raise RpcError(INVALID_PARAMS, "data is in base64") from None
            mode = None if params.get("mode") is None else _number(params, "mode", 0, 0, 0o7777)
            last, overwrite = params.get("last") is True, params.get("overwrite", True) is not False
            return self.write(path, params.get("id"), offset, piece, last, sha256, if_sha256, overwrite, mode)
        if method == "file/drop":
            self.drop(path, params.get("id"))
            return {}
        return self.make_folder(path, None if params.get("mode") is None else _number(params, "mode", 0, 0, 0o7777))

    # Reading ---------------------------------------------------------------------------------------------
    def read(
        self,
        path: Any,
        offset: int = 0,
        limit: int = 65536,
        line: int = 0,
        digest: bool = False,
        after: Any = None,
        steady: bool = False,
    ) -> Dict[str, Any]:
        """A part of a file, or of the list of what is in a folder, from the end when the offset is negative. With a
        line it is the part that begins with that line: they count from 1, and from the end when negative. after: the
        end of the page of a folder before this one. steady: what was there as a whole at one moment."""
        with _place_of(path) as place:
            info = os.stat(str(place))
            result: Dict[str, Any] = {"path": str(place), "modified": info.st_mtime}
            if sys.platform != "win32":
                result["mode"] = stat.S_IMODE(info.st_mode) & 0o777
            if stat.S_ISDIR(info.st_mode):  # its entries are counted like lines
                return dict(result, **self._list(place, offset if not line else line - (line > 0), limit, after))
            if not stat.S_ISREG(info.st_mode):  # to read from a pipe or a device may take for ever
                raise RpcError(FILE_FAILED, "%s is not a file" % place)
            with open(str(place), "rb") as stream:
                result.update(self._part(stream, os.fstat(stream.fileno()).st_size, offset, limit, line))
                if steady:
                    result["data"], result["steady"] = self._settled(stream, result["offset"], result["data"])
            if digest:
                result["sha256"] = _digest(place) if info.st_size <= WHOLE else ""
            return result

    @staticmethod
    def _settled(stream: BinaryIO, begin: int, data: bytes) -> Tuple[bytes, bool]:
        """What stands there, once two looks in a row have seen the same: then the file had it all at one moment. Else
        it could be half of one version and half of the next. Gives also whether that came about."""
        for _ in range(10):
            if abs(time.time() - os.fstat(stream.fileno()).st_mtime) < 0.3:
                time.sleep(0.1)  # somebody may be in the middle of writing it
            stream.seek(begin)
            again = stream.read(len(data))
            if again == data:
                return data, True
            data = again
        return data, False

    @staticmethod
    def digest(path: Any, size: int) -> Dict[str, Any]:
        """The SHA-256 of the first so many bytes of a file, and how many there were."""
        with _place_of(path) as place:
            if not stat.S_ISREG(os.stat(str(place)).st_mode):
                raise RpcError(FILE_FAILED, "%s is not a file" % place)
            digest, count = hashlib.sha256(), 0
            with open(str(place), "rb") as stream:
                while count < size:
                    block = stream.read(min(BLOCK, size - count))
                    if not block:
                        break
                    digest.update(block)
                    count += len(block)
            return {"size": count, "sha256": digest.hexdigest()}

    @staticmethod
    def _list(place: Path, offset: int, limit: int, after: Any) -> Dict[str, Any]:
        def order(name: str) -> Tuple[str, str]:
            return name.casefold(), name

        with os.scandir(str(place)) as found:
            entries = sorted(found, key=lambda entry: order(entry.name))
        if after is None:
            begin = max(0, len(entries) + offset) if offset < 0 else min(offset, len(entries))
        else:
            try:
                last = order(os.fsdecode(bytes.fromhex(after)))
            except (TypeError, ValueError):
                raise RpcError(INVALID_PARAMS, "after is what `next` said on the page before") from None
            begin = sum(order(entry.name) <= last for entry in entries)
        page = entries[begin : begin + min(limit, MAX_ENTRIES)]
        shown = [_describe_entry(entry) for entry in page]
        result: Dict[str, Any] = {"kind": "folder", "size": len(entries), "offset": begin, "entries": shown}
        if page and begin + len(page) < len(entries):
            result["next"] = os.fsencode(page[-1].name).hex()
        return result

    @staticmethod
    def _part(stream: BinaryIO, size: int, offset: int, limit: int, line: int) -> Dict[str, Any]:
        result: Dict[str, Any] = {"kind": "file", "size": size}
        begin = max(0, size + offset) if offset < 0 else offset
        if line:
            if size <= WHOLE and stream.read(2) in (b"\xff\xfe", b"\xfe\xff"):
                # UTF-16, as Windows writes some text. Its lines can be found when it is turned into UTF-8.
                stream.seek(0)
                data = stream.read().decode("utf-16", "replace").encode("utf-8", "replace")
                stream, size = io.BytesIO(data), len(data)
            begin, result["line"], result["lines"] = _find_line(stream, size, line)
        stream.seek(begin)
        data = stream.read(limit)
        if data and begin + len(data) > size:  # it has grown, or it is one of /proc, which do not tell their size
            result["size"] = begin + len(data)
        return dict(result, data=data, offset=begin if data else min(begin, size))

    # Writing ---------------------------------------------------------------------------------------------
    @contextlib.contextmanager
    def _alone(self, identifier: str) -> Iterator[None]:
        """The same piece may come over a new connection while the old one is still at work on it."""
        with self._guard:
            lock = self._writes.setdefault(identifier, threading.Lock())
        try:
            with lock:
                yield
        finally:
            with self._guard:
                self._writes.pop(identifier, None)

    def write(
        self,
        path: Any,
        identifier: Any,
        offset: int,
        data: bytes,
        last: bool,
        sha256: str = "",
        if_sha256: str = "",
        overwrite: bool = True,
        mode: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Take a piece of a file. The last one comes with the digest of the whole file, and with if_sha256 the file is
        replaced only when it still is the one that has that digest."""
        if not isinstance(identifier, str) or not _JOB_ID.fullmatch(identifier):
            raise RpcError(INVALID_PARAMS, "the id of a write is 8 to 64 lower-case letters, digits and hyphens")
        if last and not sha256:
            raise RpcError(INVALID_PARAMS, "the last piece comes with the sha256 of the whole file")
        with _place_of(path) as place, self._alone(identifier):
            target = Path(os.path.realpath(str(place))) if place.is_symlink() else place
            old = os.stat(str(target)) if os.path.lexists(str(target)) else None
            told: Dict[str, Any] = {"path": str(target), "size": offset + len(data)}
            try:
                if old is not None and self._is_there(target, old, told["size"], sha256, last, overwrite):
                    self._drop(target, identifier)
                    return dict(told, result="same")
                part = self._gather(target, identifier, offset, data, last, old, mode)
                if not last:
                    return told
                if _digest(part) != sha256:
                    raise RpcError(FILE_FAILED, "%s arrived damaged and was not put in its place" % target)
                with self._deciding(target):
                    if if_sha256 and (old is None or _digest(target) != if_sha256):
                        raise RpcError(CHANGED, "%s was changed meanwhile" % target)
                    self._put(part, target, old, mode, overwrite)
                self._forget(identifier)
            except _Damaged:
                self._forget(identifier)
                raise
            except (RpcError, OSError) as exc:
                if isinstance(exc, RpcError) and exc.code == BUSY:
                    raise  # the hub asks again, and then the pieces are needed
                self._drop(target, identifier)
                # Over ssh, the program of a connection that broke may have finished this very file meanwhile.
                if last and self._has(target, told["size"], sha256):
                    return dict(told, result="same")
                raise
            return dict(told, result="created" if old is None else "replaced")

    @contextlib.contextmanager
    def _deciding(self, target: Path) -> Iterator[None]:
        """Between the look at a file and its replacement nobody else may replace it: two who edit it at the same time
        would undo each other's work. Over ssh the other one may be at it in a program of its own."""
        name = hashlib.sha256(os.path.normcase(str(target)).encode("utf-8", "replace")).hexdigest()[:2]
        lock = FileLock(make_private(self.folder) / ("%s.lock" % name))  # a few files for all, and none for each
        if not lock.acquire(wait=30.0):
            raise RpcError(BUSY, "somebody else is writing here")
        try:
            yield
        finally:
            lock.release()

    @staticmethod
    def _has(target: Path, size: int, sha256: str) -> bool:
        try:
            info = os.stat(str(target))
            return stat.S_ISREG(info.st_mode) and info.st_size == size and _digest(target) == sha256
        except OSError:
            return False

    @staticmethod
    def _is_there(target: Path, old: os.stat_result, size: int, sha256: str, last: bool, overwrite: bool) -> bool:
        """Whether the file is already what it is to become. RpcError when it must not become that."""
        if stat.S_ISDIR(old.st_mode):
            raise RpcError(EXISTS, "%s is a folder" % target)
        if not stat.S_ISREG(old.st_mode):
            raise RpcError(FILE_FAILED, "%s is not a file" % target)
        if last and old.st_size == size and _digest(target) == sha256:
            return True
        if not overwrite:
            raise RpcError(EXISTS, "%s is there already" % target)
        if not os.access(str(target), os.W_OK):  # to replace it would work, against the wish of whoever set that
            raise RpcError(FILE_FAILED, "%s may not be changed by this user" % target)
        return False

    @staticmethod
    def _part_name(identifier: str) -> str:
        return ".machine-pilot-%s.part" % identifier

    def _gather(
        self,
        target: Path,
        identifier: str,
        offset: int,
        data: bytes,
        last: bool,
        old: Optional[os.stat_result],
        mode: Optional[int],
    ) -> Path:
        name = self._part_name(identifier)
        part = next((folder / name for folder in (target.parent, self.folder) if (folder / name).exists()), None)
        if part is None:
            if offset:
                raise RpcError(INVALID_PARAMS, "there is a gap before byte %d: what came first is not here" % offset)
            part = self._begin(identifier, target.parent / name, old, mode)
        with open(str(part), "r+b") as stream:
            if stream.seek(0, os.SEEK_END) < offset:
                raise RpcError(INVALID_PARAMS, "there is a gap before byte %d" % offset)
            stream.seek(offset)
            stream.write(data)
            if last:
                stream.truncate()
            if last and old is not None:  # what it takes the place of must not be lost by a power cut
                stream.flush()
                os.fsync(stream.fileno())
        return part

    def _begin(self, identifier: str, part: Path, old: Optional[os.stat_result], mode: Optional[int]) -> Path:
        """An empty file for the pieces, seen by nobody who will not see the whole."""
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        rights = 0o600 | (0 if old is not None else 0o666 if mode is None else mode & 0o777)
        self._remember(identifier, part)
        try:
            if old is None:
                part.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(str(part), flags, rights))
        except OSError:
            if old is None:
                raise
            # The user may change this file, but may not make another one beside it.
            part = make_private(self.folder) / part.name
            self._remember(identifier, part)
            os.close(os.open(str(part), flags, 0o600))
        return part

    def _remember(self, identifier: str, part: Path) -> None:
        """A note among this program's own files. When nobody finishes the file, the pieces are found by it."""
        if time.monotonic() - self._swept > SWEEP_EVERY:
            self.sweep()
        with open(str(make_private(self.folder) / (identifier + ".at")), "w", encoding="utf-8") as stream:
            stream.write(str(part))

    def _forget(self, identifier: str) -> None:
        _unlink(self.folder / (identifier + ".at"))

    def sweep(self) -> None:
        """Remove the pieces of files that nobody has gone on with for a day."""
        self._swept = time.monotonic()
        for note in list(self.folder.glob("*.at")):
            part = self._noted(note)
            if time.time() - (_modified(part) or _modified(note)) > KEEP_PIECES:
                _unlink(part)
                _unlink(note)

    def _noted(self, note: Path) -> Path:
        """The pieces that a note is about. One that is damaged is about none."""
        try:
            part = Path(note.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return note
        return part if part.name == self._part_name(note.stem) else note

    def _put(
        self, part: Path, target: Path, old: Optional[os.stat_result], mode: Optional[int], overwrite: bool
    ) -> None:
        if old is None:
            if sys.platform != "win32":
                # The system has taken off what the user's umask forbids. The owner's own right to write was added.
                rights = 0o666 if mode is None else mode & 0o777
                os.chmod(str(part), stat.S_IMODE(os.stat(str(part)).st_mode) & rights)
            if overwrite:
                os.replace(str(part), str(target))
            elif not self._take_a_free_name(part, target):
                raise RpcError(EXISTS, "%s is there already" % target)
        elif not self._replace(part, target, old):
            _write_into(part, target)

    @staticmethod
    def _take_a_free_name(part: Path, target: Path) -> bool:
        try:
            if sys.platform == "win32":
                os.rename(str(part), str(target))  # refuses when the name is taken
                return True
            os.link(str(part), str(target))
        except FileExistsError:
            return False
        except OSError:  # a disk without hard links, such as the shared one of a phone
            if os.path.lexists(str(target)):
                return False
            os.replace(str(part), str(target))
            return True
        os.unlink(str(part))
        return True

    @staticmethod
    def _replace(part: Path, target: Path, old: os.stat_result) -> bool:
        """Put the new file in the place of the old one, in one step. Not where the old one would lose something by it:
        another of its names, its owner, its rights, or a mount that stands on it."""
        if part.parent != target.parent or old.st_nlink > 1:
            return False
        try:
            if sys.platform == "win32":
                # This hands the rights and the attributes of the old file on to the new one.
                if ctypes.windll.kernel32.ReplaceFileW(str(target), str(part), None, 0, None, None):
                    return True
                if os.path.lexists(str(target)):
                    return False
            else:
                new = os.stat(str(part))
                if (old.st_uid, old.st_gid) != (new.st_uid, new.st_gid):
                    os.chown(str(part), old.st_uid, old.st_gid)
                os.chmod(str(part), stat.S_IMODE(old.st_mode) & 0o777)
            os.replace(str(part), str(target))
        except OSError:
            return False
        return True

    def _drop(self, target: Path, identifier: str) -> None:
        for folder in (target.parent, self.folder):
            _unlink(folder / self._part_name(identifier))
        self._forget(identifier)

    def remove(self, middle: str) -> None:
        """Remove the pieces whose ids have this in them."""
        for note in list(self.folder.glob("*%s*.at" % middle)):
            _unlink(self._noted(note))
            _unlink(note)

    def leave(self) -> bool:
        """Remove the folder when nobody else has something on its way. Gives whether it is gone."""
        if not list(self.folder.glob("*.at")):
            for lock in list(self.folder.glob("*.lock")):
                _unlink(lock)
        return _rmdir(self.folder)

    def drop(self, path: Any, identifier: Any) -> None:
        """Forget the pieces of a file that will not be finished."""
        if not isinstance(identifier, str) or not _JOB_ID.fullmatch(identifier):
            raise RpcError(INVALID_PARAMS, "there is no such write")
        with _place_of(path) as place, self._alone(identifier):
            self._drop(Path(os.path.realpath(str(place))) if place.is_symlink() else place, identifier)

    def make_folder(self, path: Any, mode: Optional[int] = None) -> Dict[str, Any]:
        """A folder, with those it lies in. Its owner can always write into a new one: something is to go there."""
        with _place_of(path) as place:
            try:
                place.parent.mkdir(parents=True, exist_ok=True)
                place.mkdir(0o777 if mode is None else (mode & 0o777) | 0o700)
            except (FileExistsError, NotADirectoryError):
                if place.is_dir():
                    return {"path": str(place), "created": False}
                wrong = next((one for one in (place, *place.parents) if os.path.lexists(str(one))), place)
                raise RpcError(EXISTS, "%s is there already and is not a folder" % wrong) from None
            return {"path": str(place), "created": True}


class _Damaged(RpcError):
    """A file was lost in the middle of its writing. The pieces are all that is left, so they stay."""


def _reserve(stream: BinaryIO, size: int, wanted: int) -> None:
    """Take the room for a longer file before a byte of the old one is lost. OSError when there is none."""
    if wanted <= size:
        return
    try:
        if hasattr(os, "posix_fallocate"):
            os.posix_fallocate(stream.fileno(), size, wanted - size)
        elif sys.platform == "win32":
            stream.truncate(wanted)  # here this takes the room, too
        else:
            stream.seek(size)
            for place in range(size, wanted, BLOCK):
                stream.write(bytes(min(BLOCK, wanted - place)))
            stream.flush()
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS):
            return  # this disk cannot say it beforehand
        stream.truncate(size)
        raise
    finally:
        stream.seek(0)


def _write_into(part: Path, target: Path) -> None:
    """The content of one file into another that has to stay the same file."""
    with open(str(part), "rb") as source, open(str(target), "r+b") as out:
        _reserve(out, os.fstat(out.fileno()).st_size, os.fstat(source.fileno()).st_size)
        try:
            shutil.copyfileobj(source, out, BLOCK)
            out.truncate()
            out.flush()
            os.fsync(out.fileno())
        except OSError as exc:
            words = "%s is damaged now: writing it broke off, %s. What it was to hold is whole in %s"
            raise _Damaged(FILE_FAILED, words % (target, exc.strerror or exc, part)) from None
    _unlink(part)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# ==========================================================================================================
# This machine
# ==========================================================================================================
def is_ish() -> bool:
    """iSH: a Linux in an iPhone or iPad app. iOS lets it send no broadcasts and pauses it in the background."""
    return "-ish" in platform.release().lower() or os.path.isdir("/proc/ish")


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # some Android builds have no login name
        return ""


def _system() -> Tuple[str, str]:
    """The family of the operating system, and its name as people say it."""
    name = platform.system()
    if is_ish():
        return "iOS (iSH)", "iOS (iSH)"
    if "ANDROID_ROOT" in os.environ or "com.termux" in sys.prefix:
        return "Android", "Android"
    if sys.platform == "win32":
        return "Windows", "Windows %s" % ("11" if sys.getwindowsversion().build >= 22000 else platform.release())
    if name == "Darwin":
        return "macOS", "macOS " + platform.mac_ver()[0]
    try:
        release = Path("/etc/os-release").read_text(encoding="utf-8")
        pretty = re.search(r'^PRETTY_NAME="?([^"\n]+)', release, re.MULTILINE)
    except (OSError, ValueError):
        pretty = None
    return name or "unknown", pretty.group(1) if pretty else "%s %s" % (name, platform.release())


def machine_info(name: str = "") -> Dict[str, str]:
    family, system = _system()
    host = socket.gethostname()
    encoding = file_encoding = "utf-8"
    if sys.platform == "win32":  # what programs write that do not know UTF-8: to the console, and into files
        kernel = ctypes.windll.kernel32
        encoding, file_encoding = "cp%d" % kernel.GetOEMCP(), "cp%d" % kernel.GetACP()
    return {
        "name": name or host,
        "hostname": host,
        "os": family,
        "system": system,
        "user": _user(),
        "home": str(Path.home()),
        "shell": Path(shell()).stem.lower(),
        "encoding": encoding,
        "file_encoding": file_encoding,
        "program": VERSION,
        "python": platform.python_version(),
    }


@dataclass
class Limits:
    """What the owner of this machine allows. Kept apart from the pairing, so that pairing again does not
    quietly allow what was refused before."""

    read_only: bool = False
    max_timeout: int = 0

    @classmethod
    def load(cls, path: Path) -> "Limits":
        data = read_json(path)
        if not data and os.path.lexists(str(path)):  # it is damaged: rather too little is allowed than too much
            return cls(True)
        limit = data.get("max_timeout")
        return cls(bool(data.get("read_only")), limit if isinstance(limit, int) and limit > 0 else 0)

    def save(self, path: Path) -> None:
        write_private(path, json.dumps(asdict(self), indent=2))


Number = TypeVar("Number", int, float)


def _number(params: Dict[str, Any], name: str, default: Number, least: float, most: float) -> Number:
    value = params.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < least:
        raise RpcError(INVALID_PARAMS, "%s is a number, not less than %d" % (name, least))
    return type(default)(min(value, most))


class Machine:
    """What a hub can ask of this machine."""

    def __init__(self, folder: Path, name: str = "", say: Callable[[str], None] = print, guest: bool = False):
        self.folder, self.name, self.say = folder, name, say
        self.guest = guest  # started over ssh by the hub's own user, and by nobody on this machine
        self.unbroken = Unbroken()
        self.jobs, self.files = JobStore(folder / "jobs"), Files(folder / "pieces")
        self._journal = threading.Lock()
        self._read: Dict[str, float] = {}  # when a file was read last

    @property
    def limits(self) -> Limits:
        """Read each time: the owner may change them in another terminal, and means this program too."""
        return Limits.load(self.folder / "limits.json")

    def permits(self) -> Dict[str, Any]:
        limits = self.limits
        return {
            "allows": ["read"] if limits.read_only else ["read", "write", "run"],
            "max_timeout": limits.max_timeout,
        }

    def introduction(self, permits: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return dict(permits or self.permits(), protocols=list(PROTOCOLS), machine=machine_info(self.name))

    def answer(self, method: str, params: Dict[str, Any], gone: threading.Event) -> Dict[str, Any]:
        if method == "ping":
            return {}
        if method in ("job/start", "file/write", "file/drop", "folder/make", "clean"):
            with self.unbroken:
                return self._change(method, params)
        if method == "job/read":
            until = params.get("until", "output")
            if until not in ("output", "end"):
                raise RpcError(INVALID_PARAMS, 'until is "output" or "end"')
            offset = _number(params, "offset", 0, -(1 << 50), 1 << 50)
            limit, wait = _number(params, "limit", 65536, 0, MAX_READ), _number(params, "wait", 0.0, 0, MAX_WAIT)
            result = self.jobs.read(params.get("id"), offset, limit, wait, until, gone)
            result["data"] = base64.b64encode(result["data"]).decode("ascii")
            return result
        if method == "job/stop":
            self.log("stop", str(params.get("id")))
            return self.jobs.stop(params.get("id"))
        if method == "job/list":
            return {"jobs": self.jobs.list()}
        if method in ("file/read", "file/digest"):  # the second comes when a file has been read in pieces
            self._note_reading(str(params.get("path")), params.get("offset", 0) if method == "file/read" else 1)
            return self.files.answer(method, params)
        raise RpcError(METHOD_NOT_FOUND, "this program does not know %s" % method)

    def _change(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """Whatever changes something here. Its line in the journal belongs to it."""
        if method == "job/start":
            return self._start(params)
        if method == "clean":
            return self._clean(params.get("hub"))
        self._need_more_than_reading("%s %s" % (method, params.get("path")))
        result = self.files.answer(method, params)
        if result.get("created") or result.get("result") in ("created", "replaced"):
            self.log("write", str(result["path"]))
        return result

    def _start(self, params: Dict[str, Any]) -> Dict[str, Any]:
        command, cwd = params.get("command"), params.get("cwd", "")
        self._need_more_than_reading(str(command))
        if not isinstance(cwd, str):
            raise RpcError(INVALID_PARAMS, "cwd is the path of a folder")
        stop_after = _number(params, "stop_after", float(STOP_AFTER), 0, 1e9)
        said = functools.partial(self.log, "run", "%s  %s" % (params.get("id"), command))
        return self.jobs.start(params.get("id"), command, cwd, stop_after, self.limits.max_timeout, said)

    def _need_more_than_reading(self, what: str) -> None:
        if self.limits.read_only:
            self.log("refused", what)
            raise RpcError(NOT_ALLOWED, "the owner of this machine lets others only read its files (--read-only)")

    def _note_reading(self, path: str, offset: Any) -> None:
        """A long file is read in many pieces, and one line of the journal tells of them. Whatever does not go on with
        what was read a moment ago begins anew."""
        now = time.monotonic()
        if not isinstance(offset, int) or offset <= 0 or now - self._read.get(path, -1e9) > 600:
            self.log("read", path)
        if len(self._read) > 1000:
            self._read.clear()
        self._read[path] = now

    def _clean(self, hub: Any) -> Dict[str, Any]:
        """Remove what is left here of one hub: its jobs with their outputs, and its pieces of files. Several may use
        one account over ssh, so the rest goes with the last of them. What the owner decided stays, and so does the
        journal of a paired machine: it is the owner's record of what was done here."""
        if not isinstance(hub, str) or not re.fullmatch("[a-z0-9]{4,32}", hub):
            raise RpcError(INVALID_PARAMS, "hub is the mark in the ids of its jobs: job-MARK-...")
        self._need_more_than_reading("clean")
        self.log("clean", "outputs of the other computer")
        self.jobs.remove("job-%s-" % hub)
        self.files.remove("-%s-" % hub)
        if not self.guest:
            return {"others": any(not job["id"].startswith("job-%s-" % hub) for job in self.jobs.list())}
        # Nothing that another hub has begun in this very moment is taken away: a folder goes only when it is empty.
        no_jobs, no_pieces = _rmdir(self.jobs.folder), self.files.leave()
        if no_jobs and no_pieces:
            with self._journal:
                shutil.rmtree(str(self.folder / "programs"), ignore_errors=True)
                for name in ("journal.log", "journal.log.1"):
                    _unlink(self.folder / name)
                if _rmdir(self.folder):
                    _rmdir(self.folder.parent)
        return {"others": not (no_jobs and no_pieces)}

    def log(self, action: str, detail: str) -> None:
        self.say("%s  %-7s  %s" % (time.strftime("%H:%M:%S"), action, clean(detail, 300)))
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        line = json.dumps({"at": now, "action": action, "detail": detail}, ensure_ascii=False)
        with self._journal:
            append(self.folder / "journal.log", line)


# ==========================================================================================================
# The connection
# ==========================================================================================================
class PinError(ConnectionError):
    """Another program answers in the place of the paired computer: it has another certificate."""


class Wire:
    """The protocol, whatever carries it: one JSON object a line, both ways. One thread reads, any may write."""

    def __init__(self, place: str):
        self.place = place
        self._buffer, self._searched = bytearray(), 0
        self._number = 0

    def _flush(self, data: bytes = b"") -> None:
        raise NotImplementedError

    def _more(self, wait: float) -> bytes:
        """What came next; nothing at the end; socket.timeout after a silence of this many seconds."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def send(self, message: Dict[str, Any]) -> None:
        self._flush(encode(message))

    def receive(self, wait: float) -> Dict[str, Any]:
        """The next message. ConnectionError when there will be none: closed, silent for too long, or
        something that is not the protocol."""
        try:
            while True:
                end = self._buffer.find(b"\n", self._searched)
                if end >= 0:
                    line = bytes(self._buffer[: end + 1])
                    del self._buffer[: end + 1]
                    self._searched = 0
                    return decode(line)
                self._searched = len(self._buffer)
                if self._searched > MAX_LINE:
                    raise ValueError("too long")
                data = self._more(wait)
                if not data:
                    raise ConnectionError("%s closed the connection" % self.place)
                self._buffer += data
        except socket.timeout:
            raise ConnectionError("%s was silent for %d s" % (self.place, wait)) from None
        except ValueError as exc:
            raise ConnectionError("%s sent something that is not the protocol (%s)" % (self.place, exc)) from None

    def notify(self, method: str, **params: Any) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, **params: Any) -> int:
        self._number += 1
        self.send({"jsonrpc": "2.0", "id": self._number, "method": method, "params": params})
        return self._number

    def result(self, message: Dict[str, Any], number: int) -> Dict[str, Any]:
        """What a message gives as the answer to our request; RpcError when the hub refused it."""
        error, result = message.get("error"), message.get("result")
        if message.get("id") != number or "method" in message or not isinstance(result or error or {}, dict):
            raise ConnectionError("%s sent something else than an answer" % self.place)
        if isinstance(error, dict):
            code, message_text = error.get("code"), clean(error.get("message"), 300)
            raise RpcError(code if isinstance(code, int) else INTERNAL_ERROR, message_text or "refused")
        return result or {}

    def ask(self, method: str, wait: float = ANSWER_SECONDS, **params: Any) -> Dict[str, Any]:
        """Send a request and read its answer: for the beginning, while the hub asks nothing itself."""
        number = self.request(method, **params)
        return self.result(self.receive(wait), number)


class Connection(Wire):
    """TLS to a hub over any stream socket.

    The TLS state lives in memory and is touched under a lock; the socket is waited on outside it. Reading
    and writing one SSLSocket from two threads is not promised by OpenSSL and has hung in released versions
    of Python, and RFCOMM sockets cannot be wrapped everywhere."""

    def __init__(self, raw: socket.socket, place: str, timeout: float = 15.0):
        super().__init__(place)
        self._raw = raw
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # the pin or the six digits are the check here, not an authority
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._in, self._out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self._tls = context.wrap_bio(self._in, self._out)
        self._state, self._wire = threading.Lock(), threading.Lock()
        try:
            raw.settimeout(timeout)
            while True:
                try:
                    self._tls.do_handshake()
                    break
                except ssl.SSLWantReadError:
                    self._flush()
                    if not self._fill():
                        raise ConnectionError("%s closed the connection" % place) from None
            self._flush()
        except BaseException:
            raw.close()
            raise
        self.fingerprint = hashlib.sha256(self._tls.getpeercert(binary_form=True) or b"").digest()

    def _flush(self, data: bytes = b"") -> None:
        # What TLS has made is taken out only under the lock of the wire: records must leave in their order.
        with self._wire:
            with self._state:
                if data:
                    self._tls.write(data)
                out = self._out.read()
            if out:
                self._raw.sendall(out)

    def _fill(self) -> bool:
        data = self._raw.recv(65536)
        with self._state:
            if data:
                self._in.write(data)
            else:
                self._in.write_eof()
        return bool(data)

    def _more(self, wait: float) -> bytes:
        self._raw.settimeout(wait)
        while True:
            with self._state:
                try:
                    data: Optional[bytes] = self._tls.read(65536)
                except ssl.SSLWantReadError:
                    data = None
                except ssl.SSLError:
                    data = b""
                answers = self._out.pending
            if answers:
                self._flush()
            if data is not None:
                return data
            self._fill()

    def close(self) -> None:
        try:
            self._raw.shutdown(socket.SHUT_RDWR)  # wakes a thread that waits in recv()
        except OSError:
            pass
        self._raw.close()

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class Pipes(Wire):
    """The two pipes of an ssh session. ssh has proved both sides, so there is no TLS and no secret here."""

    def __init__(self, reading: int, writing: int):
        super().__init__("the hub")
        self._writing = writing
        self._writes = threading.Lock()
        # A thread that reads, as Windows cannot wait for a pipe and give up after a while.
        self._come: "queue.Queue[bytes]" = queue.Queue(64)
        threading.Thread(target=self._read, args=(reading,), daemon=True).start()

    def _read(self, reading: int) -> None:
        data = b"-"
        while data:
            try:
                data = os.read(reading, 65536)
            except OSError:
                data = b""
            self._come.put(data)

    def _more(self, wait: float) -> bytes:
        try:
            return self._come.get(timeout=wait)
        except queue.Empty:
            raise socket.timeout() from None

    def _flush(self, data: bytes = b"") -> None:
        with self._writes:
            while data:
                data = data[os.write(self._writing, data) :]

    def close(self) -> None:
        pass  # the pipes go with the program


class Ear:
    """The next message of a connection, heard while a person thinks. Nobody else reads meanwhile."""

    def __init__(self, link: Connection, wait: float):
        self.message: Dict[str, Any] = {}
        self.error: Optional[OSError] = None
        self._link, self._wait = link, wait
        self._thread = threading.Thread(target=self._listen, daemon=True)
        self._thread.start()

    def _listen(self) -> None:
        try:
            self.message = self._link.receive(self._wait)
        except OSError as exc:
            self.error = exc

    @property
    def heard(self) -> bool:
        return not self._thread.is_alive()

    def wait(self) -> Dict[str, Any]:
        self._thread.join()
        if self.error is not None:
            raise self.error
        return self.message


Place = Tuple[str, int]


def read_place(text: str) -> Place:
    """HOST, HOST:PORT, an IPv6 address, or [IPv6]:PORT."""
    text = text.strip()
    host, port = text, str(DEFAULT_PORT)
    bracketed = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", text)
    if bracketed:
        host, port = bracketed.group(1), bracketed.group(2) or port
    elif text.count(":") == 1:
        host, port = text.split(":")
    if not re.fullmatch(r"[A-Za-z0-9._:%-]+", host) or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError("%r is not an address: write HOST or HOST:PORT" % text)
    return host, int(port)


def connect_first(places: Iterator[Place], pin: Optional[bytes]) -> Tuple[Connection, Place]:
    """A connection to the first of the places that answers and has the right certificate, all tried at once:
    a line can name six addresses of which one leads anywhere. Places may keep coming while others are tried."""
    changed = threading.Condition()
    winners: List[Tuple[Connection, Place]] = []
    errors: List[Exception] = []
    asked: Set[Place] = set()
    running = [0]

    def attempt(place: Place) -> None:
        link: Optional[Connection] = None
        try:
            raw = socket.create_connection(place, timeout=CONNECT_SECONDS)
            link = Connection(raw, "%s:%d" % place, CONNECT_SECONDS)
            if pin is not None and not hmac.compare_digest(link.fingerprint, pin):
                raise PinError("%s:%d has another certificate: it is not the computer this machine means" % place)
        except (OSError, ValueError) as exc:  # ValueError: a host name that cannot be written in DNS
            if link is not None:
                link.close()
                link = None
            errors.append(exc)
        with changed:
            running[0] -= 1
            if link is not None and winners:
                link.close()
            elif link is not None:
                winners.append((link, place))
            changed.notify()

    for place in places:
        with changed:
            if winners:
                break
            if place in asked:
                continue
            asked.add(place)
            running[0] += 1
        threading.Thread(target=attempt, args=(place,), daemon=True).start()
    with changed:
        changed.wait_for(lambda: bool(winners) or not running[0])
        if winners:
            return winners[0]
    for error in errors:
        if isinstance(error, PinError):
            raise error
    raise ConnectionError("; ".join("%s" % error for error in errors[-3:]) or "nothing answered")


# Asking the network --------------------------------------------------------------------------------------
def own_addresses() -> List[Tuple[str, str]]:
    """This machine's addresses on its networks, each with its broadcast address where that is known."""
    found: List[Tuple[str, str]] = []
    if sys.platform != "win32":
        try:
            found = _interface_addresses()
        except Exception:  # no ctypes, or an Android that does not let a program ask
            found = []
    if not found:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("10.255.255.255", 1))  # sends nothing: only the route is looked up
                found.append((probe.getsockname()[0], ""))
        except OSError:
            pass
        try:
            found += [(str(row[4][0]).split("%")[0], "") for row in socket.getaddrinfo(socket.gethostname(), None)]
        except OSError:
            pass
    result: Dict[str, str] = {}
    for address, broadcast in found:
        parsed = ipaddress.ip_address(address)
        if not parsed.is_loopback and not parsed.is_link_local and not parsed.is_unspecified:
            result.setdefault(address, broadcast)
    return list(result.items())


def _interface_addresses() -> List[Tuple[str, str]]:
    import ctypes as c

    class Interface(c.Structure):
        pass

    Interface._fields_ = [
        ("next", c.POINTER(Interface)),
        ("name", c.c_char_p),
        ("flags", c.c_uint),
        ("address", c.c_void_p),
        ("mask", c.c_void_p),
        ("broadcast", c.c_void_p),
        ("data", c.c_void_p),
    ]

    def read(pointer: Optional[int]) -> str:
        if not pointer:
            return ""
        start = c.string_at(pointer, 2)
        family = start[1] if sys.platform == "darwin" or "bsd" in sys.platform else int.from_bytes(start, "little")
        if family == socket.AF_INET:
            return socket.inet_ntop(socket.AF_INET, c.string_at(pointer + 4, 4))
        if family == socket.AF_INET6:
            return socket.inet_ntop(socket.AF_INET6, c.string_at(pointer + 8, 16))
        return ""

    library = c.CDLL(None, use_errno=True)
    first = c.POINTER(Interface)()
    if library.getifaddrs(c.byref(first)) != 0:
        raise OSError(c.get_errno(), "getifaddrs")
    found, item = [], first
    try:
        while item:
            row = item.contents
            address = read(row.address)
            if address and row.flags & 1:  # IFF_UP
                broadcast = read(row.broadcast) if row.flags & 2 and ":" not in address else ""  # IFF_BROADCAST
                found.append((address, broadcast))
            item = row.next
    finally:
        library.freeifaddrs(first)
    return found


class Shout:
    """A question to the computers around and their answers. It goes from each of this machine's addresses as
    a broadcast and as a multicast, and to the places named; with everywhere=False only to those."""

    def __init__(self, places: List[Place], port: int, everywhere: bool = True):
        self.places, self.port, self.everywhere = places, port, everywhere

    def _open(self) -> List[Tuple[socket.socket, List[Place]]]:
        opened: List[Tuple[socket.socket, List[Place]]] = []
        for host, port in self.places:
            try:
                family, kind, protocol, _, target = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)[0]
                udp = socket.socket(family, kind, protocol)
                udp.connect(target)  # bound to the one address that leads there, and deaf to others
                opened.append((udp, []))
            except (OSError, ValueError):
                continue
        for address, broadcast in own_addresses() if self.everywhere else []:
            if ":" in address:
                continue
            targets = {"255.255.255.255", broadcast or address.rpartition(".")[0] + ".255", MULTICAST}
            try:
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                udp.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                udp.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
                udp.bind((address, 0))
                opened.append((udp, [(target, self.port) for target in sorted(targets)]))
            except OSError:
                continue
        return opened

    @staticmethod
    def _send(opened: List[Tuple[socket.socket, List[Place]]], data: bytes) -> None:
        for udp, targets in opened:
            try:
                if not targets:
                    udp.send(data)
            except OSError:
                pass
            for target in targets:
                try:
                    udp.sendto(data, target)
                except OSError:
                    pass  # this network does not take it

    def ask(
        self, message: Dict[str, Any], wait: float, stop: Optional[threading.Event] = None
    ) -> Iterator[Tuple[Dict[str, Any], str]]:
        data = encode(dict(message, mp=1))
        opened = self._open()
        end, turn = time.monotonic() + wait, 0.0
        try:
            while time.monotonic() < end and not (stop is not None and stop.is_set()):
                if time.monotonic() >= turn:
                    turn = time.monotonic() + ASK_EVERY
                    self._send(opened, data)
                pause = min(0.2, max(0.0, end - time.monotonic()))
                if not opened:
                    time.sleep(pause)
                    continue
                for udp in select.select([udp for udp, _ in opened], [], [], pause)[0]:
                    try:
                        answer, source = udp.recvfrom(4096)
                        value = decode(answer)
                    except (OSError, ValueError):  # Windows tells of a closed port this way
                        continue
                    if value.get("mp") == 1:
                        yield value, str(source[0])
        finally:
            for udp, _ in opened:
                udp.close()


# Bluetooth -----------------------------------------------------------------------------------------------
def bluetooth_available() -> bool:
    """RFCOMM sockets: Python has them on Linux and Windows, not on macOS or in the apps of a phone."""
    return hasattr(socket, "AF_BLUETOOTH") and hasattr(socket, "BTPROTO_RFCOMM") and not is_ish()


def read_bluetooth(text: str) -> Tuple[str, int]:
    match = re.fullmatch(r"((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})(?:@(\d{1,2}))?", text.strip())
    channel = int(match.group(2) or BLUETOOTH_CHANNEL) if match else 0
    if not match or not 1 <= channel <= 30:
        raise ValueError("%r is not a Bluetooth address: write AA:BB:CC:DD:EE:FF or AA:BB:CC:DD:EE:FF@CHANNEL" % text)
    return match.group(1).upper(), channel


def bluetooth_connect(address: str, channel: int, timeout: float) -> socket.socket:
    if sys.platform == "darwin" or not bluetooth_available():
        raise ConnectionError("this Python has no Bluetooth (RFCOMM) sockets")
    raw = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    try:
        raw.settimeout(timeout)
        raw.connect((address, channel))
    except BaseException:
        raw.close()
        raise
    return raw


# ==========================================================================================================
# Answering a hub
# ==========================================================================================================
def serve_hub(link: Wire, machine: Machine, still_paired: Callable[[], bool] = lambda: True) -> str:
    """Answer the requests of a hub until it says goodbye: "revoked" or "replaced". ConnectionError when the
    connection breaks before."""
    gone, slots = threading.Event(), threading.BoundedSemaphore(MAX_REQUESTS)

    def answer(number: Any, method: str, params: Any) -> None:
        reply: Dict[str, Any] = {"jsonrpc": "2.0", "id": number}
        try:
            if not isinstance(params, dict):
                raise RpcError(INVALID_REQUEST, "params is an object")
            if method != "ping" and not still_paired():
                raise RpcError(REVOKED, "the pairing was ended on that machine")
            reply["result"] = machine.answer(method, params, gone)
        except RpcError as exc:
            reply["error"] = {"code": exc.code, "message": exc.message}
        except Exception as exc:  # one bad request must not end the others
            reply["error"] = {"code": INTERNAL_ERROR, "message": "%s: %s" % (type(exc).__name__, exc)}
        try:
            link.send(reply)
        except (OSError, ValueError):
            pass  # the connection went first: the hub asks again when this machine is back

    def answer_and_free(number: Any, method: str, params: Any) -> None:
        try:
            answer(number, method, params)
        finally:
            slots.release()

    try:
        while True:
            message = link.receive(IDLE)
            method, number, params = message.get("method"), message.get("id"), message.get("params", {})
            if method in ("revoked", "replaced"):
                return str(method)
            if not isinstance(method, str) or number is None:
                continue
            if method == "ping":  # at once, however many requests are waiting
                answer(number, method, params)
            elif slots.acquire(blocking=False):
                threading.Thread(target=answer_and_free, args=(number, method, params), daemon=True).start()
            else:
                busy = {"code": BUSY, "message": "%d requests are waiting already" % MAX_REQUESTS}
                link.send({"jsonrpc": "2.0", "id": number, "error": busy})
    finally:
        gone.set()


def serve_pipes(mark: str) -> int:
    """`_pipes MARK`: what a hub starts here over ssh, after it has sent this file. There is nobody to pair with:
    whoever can log in may run commands anyway."""
    # Our own copies of the pipes. What else may print or read in this process gets nothing of the protocol.
    reading, writing = os.dup(0), os.dup(1)
    nothing = os.open(os.devnull, os.O_RDWR)
    os.dup2(nothing, 0)
    os.dup2(nothing, 1)
    if sys.platform == "win32":
        for handle in (reading, writing):
            msvcrt.setmode(handle, os.O_BINARY)
    folder = make_private(state_folder() / "device")
    _remove_old_programs(folder / "programs")
    machine = Machine(folder, say=lambda text: None, guest=True)
    heed_signals()
    link = Pipes(reading, writing)
    try:
        # A shell may have written something of its own before this program began: the hub skips all before the mark.
        link._flush(("\n%s\n" % mark).encode("ascii"))
        link.ask("hello", **machine.introduction())
        serve_hub(link, machine)
    except (OSError, RpcError):
        pass  # the hub has gone. The jobs go on
    finally:
        machine.unbroken.finish()
    return 0


def heed_signals() -> None:
    """End in order when the system says so, instead of in the middle of something. A signal that whoever started the
    program had switched off, as nohup does, stays so."""
    numbers = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]

    def end(*_: object) -> None:
        for number in numbers:  # said once is enough: what is being finished must not be broken off by the next one
            signal.signal(number, signal.SIG_IGN)
        raise SystemExit(0)

    if threading.current_thread() is threading.main_thread():
        for number in numbers:
            if signal.getsignal(number) == signal.SIG_DFL:
                signal.signal(number, end)


def _remove_old_programs(folder: Path) -> None:
    """A hub leaves a copy of each version of this file here, for the jobs that it supervises."""
    try:
        for path in folder.iterdir():
            if path != Path(os.path.abspath(__file__)) and time.time() - _modified(path) > KEEP_PROGRAMS:
                shutil.rmtree(str(path)) if path.is_dir() else path.unlink()
    except OSError:
        pass


# ==========================================================================================================
# The person at this machine
# ==========================================================================================================
class Interrupted(Exception):
    """The question no longer stands: its text says why."""


def forget_typed() -> None:
    """Drop what was typed before there was a question to answer."""
    try:
        if sys.platform == "win32":
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios

            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:  # not a terminal that can do it
        pass


class Person:
    """Whoever sits at this machine, if there is somebody."""

    def __init__(self) -> None:
        self._lines: "queue.Queue[str]" = queue.Queue(1000)
        self._telling: Optional[threading.Thread] = None

    def present(self) -> bool:
        return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())

    def say(self, text: str = "") -> None:
        until = time.monotonic() + 1.0
        while self._lines.unfinished_tasks and time.monotonic() < until:
            time.sleep(0.01)
        self._print(text)

    @staticmethod
    def _print(text: str) -> None:
        try:
            print(text, flush=True)
        except (OSError, ValueError):
            pass  # no output (a service), or a console that cannot show the text

    def tell(self, text: str) -> None:
        """The same without waiting for it. A console in which somebody marks text with the mouse takes nothing until
        they are done, and the work must not wait for that."""
        if self._telling is None:
            self._telling = threading.Thread(target=self._tell, daemon=True)
            self._telling.start()
        try:
            self._lines.put_nowait(text)
        except queue.Full:
            pass  # the journal has all of it

    def _tell(self) -> None:
        while True:
            self._print(self._lines.get())
            self._lines.task_done()

    def ask(self, question: str, interrupted: Callable[[], str]) -> str:
        """The line typed as an answer. Asks interrupted() meanwhile whether the question still stands."""
        forget_typed()
        sys.stdout.write(question)
        sys.stdout.flush()
        typed: List[bytes] = []
        # os.read and not input(): a thread left waiting in input() makes Python crash at its exit.
        reader = threading.Thread(target=lambda: typed.append(os.read(sys.stdin.fileno(), 1024)), daemon=True)
        reader.start()
        while reader.is_alive():
            why = interrupted()
            if why:
                self.say()
                raise Interrupted(why)
            reader.join(0.1)
        return typed[0].decode("utf-8", "replace").strip() if typed else ""


class Log(Person):
    """In the place of the person when the system has started the program: a file that somebody may read later."""

    def __init__(self, path: Path):
        super().__init__()
        self.path = path
        self._lock = threading.Lock()

    def present(self) -> bool:
        return False

    def tell(self, text: str) -> None:
        self.say(text)

    def say(self, text: str = "") -> None:
        super().say(text)
        with self._lock:
            append(self.path, "%s  %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))


# ==========================================================================================================
# The device
# ==========================================================================================================
class PairError(Exception):
    """This machine was not paired: the text says why and what to do."""


@dataclass
class Pairing:
    """What a machine keeps of its hub. The fingerprint tells it that it talks to that hub; the secret tells
    the hub that it is this machine."""

    fingerprint: bytes
    addresses: List[str]
    port: int
    device_id: str
    secret: str
    hub_name: str = ""
    bluetooth: str = ""

    @property
    def jobs(self) -> str:
        """How the ids of all jobs begin that this hub has started here, also over ssh."""
        return "job-%s-" % self.fingerprint.hex()[:8]

    @classmethod
    def load(cls, path: Path) -> Optional["Pairing"]:
        data = read_json(path)
        try:
            found = cls(
                bytes.fromhex(data["fingerprint"]),
                [str(address) for address in data["addresses"]],
                int(data["port"]),
                str(data["device_id"]),
                str(data["secret"]),
                str(data.get("hub_name") or ""),
                str(data.get("bluetooth") or ""),
            )
        except (KeyError, TypeError, ValueError):
            return None
        return found if len(found.fingerprint) == 32 and found.device_id and found.secret else None

    def save(self, path: Path) -> None:
        fields = dict(asdict(self), fingerprint=self.fingerprint.hex())
        write_private(path, json.dumps(fields, indent=2, ensure_ascii=False))

    @property
    def name(self) -> str:
        return self.hub_name or "the hub"


@dataclass
class Offer:
    """A computer that says it adds machines. Nothing of this is trusted: the six digits are."""

    name: str
    addresses: List[str]
    port: int
    tag: str


class Device:
    """This machine towards its hub: pairing, and staying connected."""

    def __init__(self, person: Optional[Person] = None, hub: str = "", name: str = "", bluetooth: str = ""):
        self.person = person or Person()
        self.hub, self.name, self.bluetooth = hub, name, bluetooth
        self.folder = make_private(state_folder() / "device")
        self.pairing = Pairing.load(self.folder / "pairing.json")
        self.machine = Machine(self.folder, name, self.person.tell)
        self.stopping, self._again = threading.Event(), threading.Event()  # the second: there is no need to wait
        self._link: Optional[Connection] = None
        self._told: Optional[Dict[str, Any]] = None  # what the hub at the other end believes to be permitted

    def stop(self) -> None:
        self.stopping.set()
        self._connect_anew()

    def _connect_anew(self) -> None:
        self._again.set()
        link = self._link
        if link is not None:
            link.close()

    def forget(self) -> None:
        self.pairing = None
        try:
            _when_free((self.folder / "pairing.json").unlink)
        except FileNotFoundError:
            pass

    # Pairing ---------------------------------------------------------------------------------------------
    def _enroll(self, result: Dict[str, Any], link: Connection, port: int, addresses: List[str], name: str) -> None:
        device_id, secret, hub = result.get("id"), result.get("secret"), result.get("hub")
        if not isinstance(device_id, str) or not isinstance(secret, str) or not device_id or not secret:
            raise PairError("the other computer said yes but sent no credentials")
        if isinstance(hub, dict) and hub.get("name"):
            name = clean(hub["name"], 40)
        self.pairing = Pairing(link.fingerprint, addresses, port, device_id, secret, name, self.bluetooth)
        self.pairing.save(self.folder / "pairing.json")
        self.person.say(
            "Paired with %s. From now on it can %s here as %s."
            % (
                self.pairing.name,
                "read files" if self.machine.limits.read_only else "run commands and change files",
                _user() or "this user",
            )
        )
        if not is_ish():
            self.person.say("To have this program start by itself from now on:  %s autostart on" % _how_started())

    def pair_by_digits(self) -> None:
        """Both people compare six digits, and both say yes. Without the question on this side any program on
        the network could answer in the hub's place, say yes to itself and get a command line here."""
        if not self.person.present():
            raise PairError(
                "there is no terminal to ask in, and the six digits need a yes from a person here. Pair "
                "by a line instead: run `%s pair --line` on the other computer and start this program "
                "with what it shows" % HUB_PROGRAM
            )
        link, offer, nonce, first = self._ask_to_be_added()
        with link:
            try:
                name, hub_nonce = self._read_offer(first, offer)
                if {"id", "secret"} & set(link.ask("pair/reveal", nonce=nonce.hex())):
                    raise PairError(self._too_early(name))
                ear = Ear(link, CONFIRM_SECONDS)
                if not self._confirmed(ear, name, check_digits(link.fingerprint, nonce, hub_nonce)):
                    link.notify("pair/refuse")
                    raise PairError("the answer here was no")
                self.person.say("Waiting for the yes on %s." % name)
                number = link.request("pair/confirm")
                message = ear.wait()
                if message.get("method") == "pair/refused":
                    raise PairError(self._refusal(message, name))
                result = link.result(message, number)
            except RpcError as exc:
                raise PairError("the other computer refused: %s" % exc) from None
            except OSError as exc:
                raise PairError("%s" % exc) from None
            self._enroll(result, link, offer.port, offer.addresses, name)

    def _ask_to_be_added(self) -> Tuple[Connection, Offer, bytes, Dict[str, Any]]:
        """A hub that adds machines now, the number promised to it and what it answered. This program may be
        started before the person at the hub is ready: then it waits."""
        if not self.bluetooth:
            self._say_how()
        end, waiting = time.monotonic() + SEARCH_SECONDS, False
        while True:
            link, offer = self._reach_a_hub()
            nonce = os.urandom(16)
            try:
                first = link.ask("pair/request", commit=commitment(nonce), **self.machine.introduction())
                return link, offer, nonce, first
            except RpcError as exc:
                link.close()
                if exc.code != NOT_PAIRING or time.monotonic() > end:
                    raise PairError("the other computer refused: %s" % exc) from None
                if not waiting:
                    waiting = True
                    self.person.say("%s. Waiting for that; Ctrl+C ends this program." % ("%s" % exc).rstrip("."))
            except OSError as exc:
                link.close()
                raise PairError("%s" % exc) from None
            if self.stopping.wait(ASK_AGAIN):
                raise PairError("stopped")

    def _say_how(self) -> None:
        say = self.person.say
        say("Looking for a computer that adds machines. On that computer run:  %s pair" % HUB_PROGRAM)
        if is_ish() and not self.hub:
            say(
                "iOS lets iSH send no broadcasts. If nothing is found, start this program again with --hub and the "
                "address which that command shows."
            )

    @staticmethod
    def _too_early(name: str) -> str:
        return (
            "%s sent credentials before anybody here said yes. A hub never does that, so the connection was "
            "closed and nothing was kept" % name
        )

    @staticmethod
    def _read_offer(answer: Dict[str, Any], offer: Offer) -> Tuple[str, bytes]:
        try:
            nonce = bytes.fromhex(answer["nonce"])
        except (KeyError, TypeError, ValueError):
            nonce = b""
        if len(nonce) != 16:
            raise PairError("the other computer sent a wrong number: it is not a hub this program understands")
        hub = answer.get("hub")
        return clean(hub.get("name") if isinstance(hub, dict) else "", 40) or offer.name or "the other computer", nonce

    @staticmethod
    def _refusal(message: Dict[str, Any], name: str) -> str:
        params = message.get("params")
        return clean(params.get("message") if isinstance(params, dict) else "", 200) or "%s refused this machine" % name

    def _confirmed(self, ear: Ear, name: str, digits: str) -> bool:
        say = self.person.say
        say()
        say("    %s" % digits)
        say()
        say(
            "%s should now show a request from this machine (%s) with the same six digits."
            % (name, self.name or socket.gethostname())
        )
        say(
            "Answer y only if it does. No request there, or other digits, means that some other program on this "
            "network answered in its place: then answer n."
        )

        def interrupted() -> str:
            # Until the answer here, the hub has only one thing to say: that its person refused.
            if not ear.heard:
                return ""
            if ear.error is not None:
                return "%s" % ear.error
            refused = ear.message.get("method") == "pair/refused"
            return self._refusal(ear.message, name) if refused else self._too_early(name)

        try:
            answer = self.person.ask("Does %s show %s? [y/N] " % (name, digits), interrupted)
        except Interrupted as exc:
            raise PairError("%s" % exc) from None
        if interrupted():  # in the same moment as the answer
            raise PairError(interrupted())
        return answer.lower() in ("y", "yes")

    def _reach_a_hub(self) -> Tuple[Connection, Offer]:
        if self.bluetooth:
            address, channel = read_bluetooth(self.bluetooth)
            try:
                return self._open_bluetooth(address, channel), Offer("", [], DEFAULT_PORT, "")
            except OSError as exc:
                raise PairError("%s" % exc) from None
        end, said = time.monotonic() + SEARCH_SECONDS, ""
        while True:
            offer = self._choose(end)
            try:
                link, (address, _) = connect_first(iter([(address, offer.port) for address in offer.addresses]), None)
            except OSError as exc:
                if "%s" % exc != said:
                    said = "%s" % exc
                    self.person.say("Not reachable yet: %s" % said)
                if time.monotonic() > end or self.stopping.wait(ASK_AGAIN):
                    raise PairError(
                        "the computer could not be reached (%s). Run `%s pair` on it" % (said, HUB_PROGRAM)
                    ) from None
                continue
            if offer.tag and hub_tag(link.fingerprint) != offer.tag:
                link.close()
                raise PairError("%s has another certificate than the one it announced" % link.place)
            offer.addresses = [address] + [other for other in offer.addresses if other != address]
            return link, offer

    def _offers(self, wait: float) -> Iterator[Offer]:
        for answer, address in Shout([], DEFAULT_PORT).ask({"type": "find"}, wait, self.stopping):
            tag, port = answer.get("tag"), answer.get("port")
            if answer.get("type") == "hub" and isinstance(tag, str) and isinstance(port, int) and 0 < port < 65536:
                yield Offer(clean(answer.get("name"), 40) or address, [address], port, tag)

    def _choose(self, end: float) -> Offer:
        if self.hub:
            host, port = read_place(self.hub)
            return Offer("", [host], port, "")
        first = next(self._offers(max(0.0, end - time.monotonic())), None)
        if first is None:
            raise PairError(
                "no computer on this network adds machines now. Run `%s pair` on it, or start this program "
                "with --hub and its address" % HUB_PROGRAM
            )
        found = {first.tag: first}
        for offer in self._offers(SETTLE_SECONDS):
            known = found.setdefault(offer.tag, offer)
            known.addresses += [address for address in offer.addresses if address not in known.addresses]
        offers = list(found.values())
        if len(offers) == 1:
            self.person.say("Found %s (%s)." % (offers[0].name, ", ".join(offers[0].addresses)))
            return offers[0]
        self.person.say("Several computers here add machines:")
        for number, offer in enumerate(offers, 1):
            self.person.say("  %d. %s (%s)" % (number, offer.name, ", ".join(offer.addresses)))
        chosen = self.person.ask("Which one? [1-%d, Enter for none] " % len(offers), lambda: "")
        if chosen not in [str(number) for number in range(1, len(offers) + 1)]:
            raise PairError("no computer was chosen")
        return offers[int(chosen) - 1]

    def _prove(self, link: Connection, method: str, key: bytes, wait: float, **more: Any) -> Dict[str, Any]:
        nonce = os.urandom(16)
        try:
            return link.ask(
                method,
                wait,
                nonce=nonce.hex(),
                proof=proof(key, "device", link.fingerprint, nonce).hex(),
                **more,
                **self.machine.introduction(),
            )
        except RpcError as exc:
            raise PairError("the other computer refused: %s" % exc) from None

    def pair_by_line(self, text: str) -> None:
        """The line proves both sides by itself: the hub by its fingerprint, this machine by the key."""
        line = read_line(text)
        places = [(address, line.port) for address in line.addresses]
        if self.hub:
            places.insert(0, read_place(self.hub))
        try:
            link, (address, port) = connect_first(iter(places), line.fingerprint)
            with link:
                result = self._prove(link, "pair/line", line.key, ANSWER_SECONDS)
                addresses = [address] + [other for other in line.addresses if other != address]
                self._enroll(result, link, port, addresses, "")
        except OSError as exc:
            late = ""
            if line.until < time.time():
                late = ". The line was good until %s" % time.strftime("%H:%M", time.localtime(line.until))
            raise PairError("the other computer could not be reached: %s%s" % (exc, late)) from None

    def pair_by_code(self) -> None:
        """This machine shows a code. Whoever answers proves that it was given the code, so there is nothing to
        ask here: a stranger cannot make that proof."""
        key = os.urandom(16)
        code, tag = make_code(key), code_tag(key)
        say = self.person.say
        say(
            "To add this machine, type this code on the other computer (`%s pair --code CODE`) or give the agent "
            "there a screenshot of it:" % HUB_PROGRAM
        )
        say()
        say("    %s" % code)
        say()
        say("It is good for %d minutes and for one computer." % round(CODE_SECONDS / 60))
        file = self._write_code(code)
        if file is not None:
            say("It is also in the file %s" % file)
        places = [read_place(self.hub)] if self.hub else []
        shout = Shout(places, DEFAULT_PORT, everywhere=not places)
        try:
            for invite, address in shout.ask({"type": "announce", "tag": tag}, CODE_SECONDS, self.stopping):
                invited = self._read_invite(invite, key, tag)
                if invited is None:
                    continue
                port, fingerprint = invited
                try:
                    link, _ = connect_first(iter([(address, port)]), fingerprint)
                    say("The other computer has the code. Waiting for the yes there.")
                    with link:
                        result = self._prove(link, "pair/code", key, CONFIRM_SECONDS, tag=tag)
                        self._enroll(result, link, port, [address], "")
                    return
                except OSError as exc:
                    say("The computer at %s:%d could not be reached: %s" % (address, port, exc))
            raise PairError("stopped" if self.stopping.is_set() else "the code has expired: start again for a new one")
        finally:
            if file is not None:
                try:
                    file.unlink()
                except OSError:
                    pass

    @staticmethod
    def _read_invite(invite: Dict[str, Any], key: bytes, tag: str) -> Optional[Tuple[int, bytes]]:
        try:
            fingerprint, given = bytes.fromhex(invite["fingerprint"]), bytes.fromhex(invite["proof"])
            port = int(invite["port"])
            expected = proof(key, "invite", fingerprint, port.to_bytes(2, "big"))
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        # Only a computer that was given the code can make this proof: any other invite is dropped.
        if invite.get("type") != "invite" or invite.get("tag") != tag or not hmac.compare_digest(given, expected):
            return None
        return port, fingerprint

    def _write_code(self, code: str) -> Optional[Path]:
        text = "%s\n\nThis code adds the machine %s to %s on another computer. It is good for %d minutes.\n" % (
            code,
            self.name or socket.gethostname(),
            HUB_PROGRAM,
            round(CODE_SECONDS / 60),
        )
        for folder in (Path.cwd(), self.folder):
            try:
                write_private(folder / CODE_FILE, text)
                return folder / CODE_FILE
            except OSError:
                continue
        return None

    # Work ------------------------------------------------------------------------------------------------
    @staticmethod
    def _open_bluetooth(address: str, channel: int) -> Connection:
        try:
            return Connection(bluetooth_connect(address, channel, 2 * CONNECT_SECONDS), "Bluetooth %s" % address, 30.0)
        except OSError as exc:
            raise ConnectionError(
                "Bluetooth to %s failed: %s. The two computers must be paired in the system's own Bluetooth settings "
                "and be near each other, and Bluetooth must be switched on in the hub" % (address, exc)
            ) from None

    def _dial(self, pairing: Pairing) -> Connection:
        """The hub this machine is paired with, wherever it is by now."""
        if pairing.bluetooth:
            link = self._open_bluetooth(*read_bluetooth(pairing.bluetooth))
            if not hmac.compare_digest(link.fingerprint, pairing.fingerprint):
                link.close()
                raise PinError("%s has another certificate: it is not %s" % (link.place, pairing.name))
            return link
        known = [read_place(self.hub)] if self.hub else []
        known += [(address, pairing.port) for address in pairing.addresses]

        def places() -> Iterator[Place]:
            yield from known
            nonce = os.urandom(16)
            question = {"type": "seek", "nonce": nonce.hex(), "tag": seek_tag(pairing.fingerprint, nonce)}
            for answer, address in Shout(known, pairing.port).ask(question, SEEK_SECONDS, self.stopping):
                port = answer.get("port")
                if answer.get("type") == "here" and isinstance(port, int) and 0 < port < 65536:
                    yield address, port

        link, (address, port) = connect_first(places(), pairing.fingerprint)
        addresses = ([address] + [other for other in pairing.addresses if other != address])[:8]
        if (addresses, port) != (pairing.addresses, pairing.port):
            pairing.addresses, pairing.port = addresses, port
            if self._still_paired(pairing):
                pairing.save(self.folder / "pairing.json")
        return link

    def _still_paired(self, pairing: Pairing) -> bool:
        """The owner may have ended the pairing in another terminal, or made a new one. A file that is there and cannot
        be read says neither."""
        path = self.folder / "pairing.json"
        now = Pairing.load(path)
        if now is None:
            return os.path.lexists(str(path))
        return (now.device_id, now.fingerprint) == (pairing.device_id, pairing.fingerprint)

    def serve(self) -> int:
        """Stay connected to the hub until stopped. Gives the exit code: 3 when the pairing has ended."""
        if self.pairing is None:
            raise PairError("this machine is not paired")
        alone = FileLock(self.folder / "running.lock")
        if not alone.acquire():
            self.person.say("%s is already running on this machine." % PROGRAM)
            return 1
        over = threading.Event()
        threading.Thread(target=self._watch, args=(over,), daemon=True).start()
        self.machine.unbroken = Unbroken()
        try:
            return self._serve(self.pairing)
        finally:
            self.machine.unbroken.finish()
            over.set()
            alone.release()

    def _serve(self, pairing: Pairing) -> int:
        pause, said = RETRY_FIRST, ""
        while not self.stopping.is_set():
            self._again.clear()
            if not self._still_paired(pairing):
                new = Pairing.load(self.folder / "pairing.json")
                if new is None:
                    return self._forgotten(pairing)
                pairing = self.pairing = new
            problem = ""
            try:
                with self._dial(pairing) as link:
                    self._link = link
                    if self.stopping.is_set():
                        break
                    self._told = self.machine.permits()
                    introduction = self.machine.introduction(self._told)
                    link.ask("hello", id=pairing.device_id, secret=pairing.secret, **introduction)
                    pause, said = RETRY_FIRST, ""
                    self._greet(link, pairing)
                    code = self._session(link, pairing)
                    if code is not None:
                        return code
            except RpcError as exc:
                if exc.code in (UNKNOWN_DEVICE, REVOKED):  # the pinned hub itself says so
                    code = self._ended(pairing, "%s" % exc)
                    if code is not None:
                        return code
                problem = "%s" % exc
                if exc.code == NO_COMMON_PROTOCOL:
                    problem += ". Update this program: `uvx %s@latest`, or the file from %s" % (PROGRAM, RELEASE)
            except OSError as exc:
                problem = "%s" % exc
            finally:
                self._link = self._told = None
            if self.stopping.is_set():
                break
            if self._again.is_set():
                continue
            if problem and problem != said:
                said = problem
                self.person.tell("%s  Not connected to %s: %s" % (time.strftime("%H:%M:%S"), pairing.name, problem))
            self._again.wait(pause * random.uniform(0.8, 1.2))
            pause = min(pause * 2, RETRY_MAX)
        return 0

    def _greet(self, link: Connection, pairing: Pairing) -> None:
        self.person.tell(
            "%s  Connected to %s (%s). Ctrl+C ends this program."
            % (time.strftime("%H:%M:%S"), pairing.name, link.place)
        )
        if is_ish():
            self.person.tell(
                "iOS pauses iSH while another app is in front: this machine goes offline then and comes back by itself."
            )

    def _forgotten(self, pairing: Pairing) -> int:
        self.machine.jobs.stop_all(pairing.jobs)
        self.pairing = None
        self.person.say("The pairing with %s was ended on this machine." % pairing.name)
        return 3

    def _watch(self, over: threading.Event) -> None:
        """Whatever the owner does in another terminal holds for this program too: to end the pairing, to make a new
        one, to allow less or more. The hub hears of the last with the next hello. After a sleep the connection is dead,
        and most systems do not count that time as silence."""
        looked = time.time()
        while not over.wait(WATCH_EVERY):
            pairing, told, before, looked = self.pairing, self._told, looked, time.time()
            if pairing is None:
                return
            changed = not self._still_paired(pairing) or (told is not None and self.machine.permits() != told)
            if changed or looked - before > WATCH_EVERY + ASLEEP:
                self._connect_anew()

    def _ended(self, pairing: Pairing, why: str) -> Optional[int]:
        """The hub has ended the pairing. That says nothing about a new one that was made meanwhile."""
        self.machine.jobs.stop_all(pairing.jobs)
        if not self._still_paired(pairing):
            self._again.set()
            return None
        self.forget()
        self.person.say(
            "%s ended the pairing (%s). It is erased here too; to come back, pair again." % (pairing.name, why)
        )
        return 3

    def _session(self, link: Connection, pairing: Pairing) -> Optional[int]:
        """Answer the hub until the connection breaks (an exception) or the hub says goodbye (an exit code)."""
        if serve_hub(link, self.machine, functools.partial(self._still_paired, pairing)) == "revoked":
            return self._ended(pairing, "this machine was removed there")
        self.person.say(
            "Another program connected to %s as this machine: its pairing was copied to "
            "another computer. This program ends." % pairing.name
        )
        return 1


# ==========================================================================================================
# Starting with the machine
# ==========================================================================================================
SERVICE_WAIT, OUT_WAIT = 5.0, 1.0
SERVICE_PAUSE = 60.0


class AutostartError(Exception):
    """It cannot be done here. The text says why, and what else to do."""


def _call(*command: str) -> Tuple[int, str]:
    """Ask a program of the system. Gives its exit code and its words."""
    try:
        done = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "%s" % exc
    encoding = "utf-8"
    if sys.platform == "win32":
        encoding = "cp%d" % ctypes.windll.kernel32.GetOEMCP()
    return done.returncode, done.stdout.decode(encoding, "replace").strip()


def _need(*command: str) -> None:
    code, words = _call(*command)
    if code:
        raise AutostartError("`%s` failed (code %d): %s" % (" ".join(command), code, clean(words, 300)))


class Starter:
    """The way in which a system starts a program for its user."""

    called = ""  # what people know it as
    when = "when you log in"
    at_once = True  # it can start the program now
    more = ""
    files: Tuple[Path, ...] = ()  # those in which the system finds it

    def on(self, command: List[str]) -> None:
        raise NotImplementedError

    def again(self) -> None:
        """Start what was set up before, after its files were put back: a new one could not be set up."""

    def off(self) -> None:
        raise NotImplementedError

    def is_on(self) -> bool:
        raise NotImplementedError


class Systemd(Starter):
    called = "a user service of systemd"

    def __init__(self) -> None:
        config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        self.path = Path(config) / "systemd" / "user" / (PROGRAM + ".service")
        self.files = (self.path,)

    @staticmethod
    def unit(command: List[str]) -> str:
        def quoted(word: str) -> str:
            for char, instead in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%"), ("$", "$$")):
                word = word.replace(char, instead)
            return '"%s"' % word

        lines = [
            "[Unit]",
            "Description=Lets %s on another computer work on this machine" % HUB_PROGRAM,
            "",
            "[Service]",
            "ExecStart=" + " ".join(quoted(word) for word in command),
            "Restart=on-failure",
            "RestartSec=10",
            "# Commands that are running go on when this program is stopped or started anew.",
            "KillMode=process",
            "# A file that is being written over is finished first.",
            "TimeoutStopSec=600",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
        return "\n".join(lines)

    def on(self, command: List[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(self.unit(command), encoding="utf-8")
        _need("systemctl", "--user", "daemon-reload")
        _need("systemctl", "--user", "enable", PROGRAM)
        _need("systemctl", "--user", "restart", PROGRAM)
        if "Linger=no" in _call("loginctl", "show-user", _user(), "--property=Linger")[1]:
            self.more = "To have it start with the machine, before anybody logs in, run once:  loginctl enable-linger"

    def again(self) -> None:
        _call("systemctl", "--user", "daemon-reload")
        _call("systemctl", "--user", "start", PROGRAM)

    def off(self) -> None:
        _call("systemctl", "--user", "disable", "--now", PROGRAM)
        _unlink(self.path)
        _call("systemctl", "--user", "daemon-reload")

    def is_on(self) -> bool:
        return self.path.exists() and _call("systemctl", "--user", "is-enabled", PROGRAM)[0] == 0


class Launchd(Starter):
    called = "an agent of launchd"

    def __init__(self) -> None:
        self.path = Path(os.path.expanduser("~")) / "Library" / "LaunchAgents" / (PROGRAM + ".plist")
        self.files = (self.path,)
        self.domain = "gui/%d" % getattr(os, "getuid", lambda: 0)()

    def on(self, command: List[str]) -> None:
        agent = {
            "Label": PROGRAM,
            "ProgramArguments": command,
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "AbandonProcessGroup": True,  # commands that are running go on
            "ExitTimeOut": 600,  # a file that is being written over is finished first
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(plistlib.dumps(agent))
        _call("launchctl", "bootout", "%s/%s" % (self.domain, PROGRAM))  # an older one, if there is one
        for _ in range(5):  # it may still be on its way out
            if _call("launchctl", "bootstrap", self.domain, str(self.path))[0] == 0:
                return
            time.sleep(OUT_WAIT)
        _need("launchctl", "bootstrap", self.domain, str(self.path))

    def again(self) -> None:
        _call("launchctl", "bootstrap", self.domain, str(self.path))

    def off(self) -> None:
        _call("launchctl", "bootout", "%s/%s" % (self.domain, PROGRAM))
        _unlink(self.path)

    def is_on(self) -> bool:
        return self.path.exists()


# For one user, without a limit of three days, and on batteries too: none of that is the default.
_TASK = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{about}</Description></RegistrationInfo>
  <Triggers><LogonTrigger><UserId>{account}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author">
    <UserId>{account}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>255</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>{program}</Command><Arguments>{arguments}</Arguments></Exec></Actions>
</Task>
"""


class TaskScheduler(Starter):
    called = "a task of the Task Scheduler"

    @staticmethod
    def task(command: List[str], account: str) -> bytes:
        about = "Lets %s on another computer work on this machine" % HUB_PROGRAM
        values = {
            "about": about,
            "account": account,
            "program": command[0],
            "arguments": subprocess.list2cmdline(command[1:]),
        }
        return _TASK.format(**{name: escape(value) for name, value in values.items()}).encode("utf-16")

    def on(self, command: List[str]) -> None:
        silent = Path(command[0]).with_name(Path(command[0]).name.replace("python", "pythonw"))
        if silent.exists():  # the one without a window
            command = [str(silent), *command[1:]]
        file, older = state_folder() / "device" / "task.xml", self.is_on()
        file.write_bytes(self.task(command, _account()))
        try:
            _need("schtasks", "/Create", "/TN", PROGRAM, "/XML", str(file), "/F")
        finally:
            _unlink(file)
        if older:  # two of them would not run at once
            _call("schtasks", "/End", "/TN", PROGRAM)
            running, deadline = state_folder() / "device" / "running.lock", time.monotonic() + SERVICE_WAIT
            while FileLock.held(running) and time.monotonic() < deadline:
                time.sleep(0.1)
        _need("schtasks", "/Run", "/TN", PROGRAM)

    def again(self) -> None:
        _call("schtasks", "/Run", "/TN", PROGRAM)

    def off(self) -> None:
        _call("schtasks", "/End", "/TN", PROGRAM)
        _call("schtasks", "/Delete", "/TN", PROGRAM, "/F")

    def is_on(self) -> bool:
        return _call("schtasks", "/Query", "/TN", PROGRAM)[0] == 0


class TermuxBoot(Starter):
    called = "a script of Termux:Boot"
    when = "with the phone"
    at_once = False
    more = (
        "This needs the app Termux:Boot, from the same place as Termux itself. Open it once after installing it. Until "
        "the next start of the phone, run this program by hand."
    )

    def __init__(self) -> None:
        self.path = Path(os.path.expanduser("~")) / ".termux" / "boot" / PROGRAM
        self.files = (self.path,)

    def on(self, command: List[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "#!/data/data/com.termux/files/usr/bin/sh",
            "termux-wake-lock  # else Android lets it sleep with the screen",
            "exec " + " ".join(shlex.quote(word) for word in command),
            "",
        ]
        self.path.write_text("\n".join(lines), encoding="utf-8")
        self.path.chmod(0o700)

    def off(self) -> None:
        _unlink(self.path)

    def is_on(self) -> bool:
        return self.path.exists()


def _account() -> str:
    """The user as Windows names them, COMPUTER\\user: in a session of ssh the environment does not have it."""
    if sys.platform == "win32":
        size, name = wintypes.ULONG(256), ctypes.create_unicode_buffer(256)
        if ctypes.WinDLL("secur32").GetUserNameExW(2, name, ctypes.byref(size)):  # NameSamCompatible
            return name.value
    return _user()


def _starter() -> Optional[Starter]:
    if sys.platform == "win32":
        return TaskScheduler()
    if sys.platform == "darwin":
        return Launchd()
    if _system()[0] == "Android":
        return TermuxBoot()
    if shutil.which("systemctl") and _call("systemctl", "--user", "show-environment")[0] == 0:
        return Systemd()
    return None


def _lasting_python() -> str:
    """The interpreter that will still be there tomorrow. uvx and pipx run this program in an environment that they may
    remove at any time; what they made it from stays."""
    if sys.prefix == sys.base_prefix:
        return sys.executable
    base = str(getattr(sys, "_base_executable", "") or "")
    if os.path.exists(base) and Path(sys.prefix) not in Path(base).parents:
        return base
    return os.path.realpath(sys.executable)


def autostart(action: str, folder: Path) -> str:
    """`autostart on`, `off` or `status`. Gives what to tell the person."""
    starter, running = _starter(), folder / "running.lock"
    program, settings, log = folder / PROGRAM_FILE, folder / "service.json", folder / "service.log"
    here = " ".join(shlex.quote(word) for word in _service_command(Path(os.path.abspath(__file__)), folder))
    if starter is None and action != "status":
        raise AutostartError("this program does not know what starts programs on this system. It is to run:  %s" % here)
    if action == "status" or starter is None:
        now = "It is running." if FileLock.held(running) else "It is not running."
        if starter is None or not starter.is_on():
            return "Autostart is off. %s" % now
        return "Autostart is on: %s starts this program %s. %s Its log is %s" % (starter.called, starter.when, now, log)
    if action == "off":
        starter.off()
        _unlink(program)
        _unlink(settings)
        return "Autostart is off."
    if Pairing.load(folder / "pairing.json") is None:
        raise AutostartError("this machine is not paired yet. Start this program without `autostart` and pair it first")
    was_on = starter.is_on()
    another = FileLock.held(running) and not was_on
    kept = {path: path.read_bytes() for path in (program, settings, *starter.files) if path.exists()}
    try:
        # A copy of its own: this file may lie in a downloads folder or in a cache.
        write_private(program, Path(os.path.abspath(__file__)).read_text(encoding="utf-8"))
        write_private(settings, json.dumps({"path": command_environment().get("PATH", "")}))
        starter.on(_service_command(program, folder))
    except (AutostartError, OSError) as exc:
        if not was_on:
            starter.off()
            _unlink(program)
            _unlink(settings)
            raise AutostartError("%s" % exc) from None
        for path, content in kept.items():
            path.write_bytes(content)
        starter.again()
        raise AutostartError("%s. It is still on, as it was before" % exc) from None
    lines = ["From now on this program starts %s: %s, called %s." % (starter.when, starter.called, PROGRAM)]
    if another:
        lines.append("It runs already, from a terminal. To use the new one now, end it there and run this once more.")
    elif starter.at_once:
        deadline = time.monotonic() + SERVICE_WAIT
        while not FileLock.held(running) and time.monotonic() < deadline:
            time.sleep(0.1)
        lines.append("It is running now." if FileLock.held(running) else "It has not started yet: look into its log.")
    lines += [starter.more] if starter.more else []
    return "\n".join([*lines, "Its log is %s" % log])


def _how_started() -> str:
    """How the person here calls this program."""
    name = os.path.basename(sys.argv[0])
    if name.endswith(".py"):
        return "%s %s" % ("python" if sys.platform == "win32" else "python3", name)
    return ("uvx " if "archive-v0" in Path(sys.prefix).parts else "") + PROGRAM


def _service_command(program: Path, folder: Path) -> List[str]:
    return [_lasting_python(), "-I", str(program), "_service", str(folder.parent)]


def _prepare_service(home: Path) -> None:
    """Programs that the system starts have a bare PATH. Commands are to find what they find in the user's terminal."""
    os.environ[HOME_VARIABLE] = str(home)
    known = str(read_json(home / "device" / "service.json").get("path") or "").split(os.pathsep)
    now = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(dict.fromkeys(place for place in known + now if place))


def run_service(home: str) -> int:
    """`_service HOME`: what the system starts. Gives 0 when it is not to be started again."""
    _prepare_service(Path(home))
    heed_signals()
    folder = make_private(state_folder() / "device")
    log = Log(folder / "service.log")
    while True:
        device = Device(person=log)
        if device.pairing is None:
            log.say("This machine is not paired: there is nothing to connect to.")
            return 0
        try:
            device.serve()
            return 0
        except Exception:
            log.say(traceback.format_exc())
            time.sleep(SERVICE_PAUSE)


# ==========================================================================================================
# The command line
# ==========================================================================================================
def _describe(device: Device) -> str:
    info, limits, pairing = machine_info(device.name), device.machine.limits, device.pairing
    lines = ["%s %s on %s (%s, %s)" % (PROGRAM, VERSION, info["name"], info["system"], info["user"])]
    if pairing is None:
        lines.append("This machine is not paired.")
    else:
        places = ["%s:%d" % (address, pairing.port) for address in pairing.addresses]
        where = "Bluetooth " + pairing.bluetooth if pairing.bluetooth else ", ".join(places)
        lines.append("Paired with %s (%s)." % (pairing.name, where))
    user = info["user"] or "this user"
    allowed = "A paired computer can run commands, and read and change files, as %s." % user
    only_read = "A paired computer can only read files, as %s (--read-only)." % user
    lines.append(only_read if limits.read_only else allowed)
    if limits.max_timeout:
        lines.append("A command may run for at most %d s (--max-timeout)." % limits.max_timeout)
    lines.append("Its files are in %s" % device.folder)
    return "\n".join(lines)


def _checked(read: Callable[[str], Any]) -> Callable[[str], str]:
    def check(text: str) -> str:
        try:
            read(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("%s" % exc) from None
        return text

    return check


def _seconds(text: str) -> int:
    if not text.isdigit():
        raise argparse.ArgumentTypeError("%r is not a number of seconds" % text)
    return int(text)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Lets %s on another computer work on this machine. Without a command: connect, "
        "or pair first when this machine is not paired yet." % HUB_PROGRAM,
    )
    parser.add_argument("--version", action="version", version="%s %s" % (PROGRAM, VERSION))
    parser.add_argument(
        "--hub",
        metavar="HOST[:PORT]",
        type=_checked(read_place),
        help="where the other computer is, when it is not found by itself (a VPN, iSH)",
    )
    parser.add_argument("--name", default="", help="what this machine calls itself")
    parser.add_argument(
        "--bluetooth",
        metavar="ADDRESS[@CHANNEL]",
        type=_checked(read_bluetooth),
        help="pair over Bluetooth, after the two computers were paired in the system's settings",
    )
    limits = parser.add_argument_group("limits", "kept until changed; the other computer cannot change them")
    access = limits.add_mutually_exclusive_group()
    access.add_argument(
        "--read-only", action="store_true", default=None, help="refuse commands and changes: files are only read"
    )
    access.add_argument(
        "--full-access", dest="read_only", action="store_false", default=None, help="allow commands and changes again"
    )
    limits.add_argument(
        "--max-timeout", type=_seconds, metavar="SECONDS", help="the longest that one command may run; 0 for no limit"
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("pair", help="pair with the line the other computer shows").add_argument("line")
    commands.add_parser("code", help="show a code to pair by")
    starting = commands.add_parser("autostart", help="start this program at login or with the phone: on, off or status")
    starting.add_argument("switch", nargs="?", choices=["on", "off", "status"], default="status")
    commands.add_parser("status", help="what this machine is paired with and what it allows")
    commands.add_parser("forget", help="end the pairing, and the commands that run")
    return parser


def _work(device: Device, args: argparse.Namespace) -> int:
    before = device.pairing
    try:
        if args.command == "pair":
            device.pair_by_line(args.line)
        elif args.command == "code":
            device.pair_by_code()
        elif device.pairing is None:
            device.pair_by_digits()
        if device.pairing is not before and FileLock.held(device.folder / "running.lock"):
            device.person.say("The program that is running here goes on with this pairing.")
            return 0
        return device.serve()
    except (PairError, ValueError) as exc:
        device.person.say("Not paired: %s." % ("%s" % exc).rstrip("."))
        return 1


def main(argv: Optional[List[str]] = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["_job"] and len(arguments) == 2:
        return supervise(Path(arguments[1]))
    if arguments[:1] == ["_pipes"] and len(arguments) == 2:
        return serve_pipes(arguments[1])
    if arguments[:1] == ["_service"] and len(arguments) == 2:
        return run_service(arguments[1])
    args = _parser().parse_args(arguments)
    device = Device(hub=args.hub or "", name=args.name, bluetooth=args.bluetooth or "")
    running = device.folder / "running.lock"
    if args.read_only is not None or args.max_timeout is not None:
        limits = device.machine.limits
        if args.read_only is not None:
            limits.read_only = args.read_only
        if args.max_timeout is not None:
            limits.max_timeout = args.max_timeout
        limits.save(device.folder / "limits.json")
        if args.command is None and FileLock.held(running):
            print("Saved. The program that is running here goes by it from now on.")
            return 0
    if args.command == "status":
        print(_describe(device))
        return 0
    if args.command == "autostart":
        try:
            print(autostart(args.switch, device.folder))
        except AutostartError as exc:
            print("Autostart is not changed: %s." % ("%s" % exc).rstrip("."))
            return 1
        return 0
    if args.command == "forget":
        if device.pairing is not None:
            device.machine.jobs.stop_all(device.pairing.jobs)
        device.forget()
        was_running, deadline = FileLock.held(running), time.monotonic() + FORGET_WAIT
        while FileLock.held(running) and time.monotonic() < deadline:
            time.sleep(0.1)
        print("This machine is not paired any more. The other computer still lists it: remove it there too.")
        if was_running:
            print(
                "The program that was running here is still running: end it."
                if FileLock.held(running)
                else "The program that was running here has ended."
            )
        return 0
    # In a thread of its own: on Windows, Ctrl+C does not wake a program that waits for the network.
    outcome: List[int] = []
    worker = threading.Thread(target=lambda: outcome.append(_work(device, args)), daemon=True)
    heed_signals()
    worker.start()
    try:
        while worker.is_alive():
            worker.join(0.2)
    except (KeyboardInterrupt, SystemExit):
        device.stop()
        device.machine.unbroken.finish()
        worker.join(2.0)
        device.person.say("\nStopped. A job that was running goes on.")
        return 0
    return outcome[0] if outcome else 1


if __name__ == "__main__":
    sys.exit(main())
