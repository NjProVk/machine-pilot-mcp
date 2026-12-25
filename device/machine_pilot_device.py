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
The owner of this machine can narrow that with --read-only, --max-timeout and --screen, at any time; the other
side cannot change them. --read-only still lets it read every file this user can read, keys and passwords included.

How it is kept safe:
  * This program only dials out and opens no port. The connection is TLS, and the certificate of the paired
    computer is pinned: another program in its place is refused.
  * Nobody becomes "the paired computer" without a yes given here. The six digits are confirmed on both
    machines; a pairing line and a code carry a one-time key that proves the same thing.
  * Every request is printed and written to ~/.machine-pilot/device/journal.log.
  * While an agent looks at this screen or uses the mouse and the keyboard, a sign says so, with a button that
    ends it. Pictures of the screen are sent and kept nowhere, and what was typed is in no journal.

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
import array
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
import operator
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
import struct
import subprocess
import tempfile
import threading
import time
import traceback
import unicodedata
import uuid
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Iterator, List, Optional, Set, Tuple, TypeVar, Union
from xml.sax.saxutils import escape

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes
else:
    import fcntl

VERSION = "0.2.0"
PROTOCOLS = (1,)

# The names, in one place.
PROGRAM = "machine-pilot-device"
HUB_PROGRAM = "machine-pilot-mcp"
HUB_COMMAND = "uvx " + HUB_PROGRAM  # what this program tells to run on the other computer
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
AT_ONCE = 0.5  # what comes this soon was there already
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
NO_SCREEN, SCREEN_STOPPED = 2008, 2009


class RpcError(Exception):
    """A refusal that travels to the other side as a JSON-RPC error. reason: a short name of what is wrong, where one
    code stands for several things."""

    def __init__(self, code: int, message: str, reason: str = ""):
        super().__init__(message)
        self.code, self.message, self.reason = code, message, reason


# ==========================================================================================================
# Files
# ==========================================================================================================
LOG_SIZE = 1024 * 1024


def state_folder() -> Path:
    """Not under AppData: programs started from a packaged (MSIX) client see a private copy of that."""
    return Path(os.environ.get(HOME_VARIABLE) or Path.home() / HOME_FOLDER).expanduser()


# A folder for this user alone. In Windows the home of a user is that anyway, and there these rights could shut out the
# very user: whoever comes over ssh as an administrator owns things as "Administrators", and Python 3.13 gives such a
# folder to nobody else. The program that the same person starts at the screen could not enter it.
PRIVATE = 0o777 if sys.platform == "win32" else 0o700


def make_private(folder: Path) -> Path:
    folder.mkdir(mode=PRIVATE, parents=True, exist_ok=True)
    return folder


def note(folder: Path, action: str, detail: str) -> None:
    """A line in the journal of this machine."""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    line = json.dumps({"at": now, "action": action, "detail": detail}, ensure_ascii=False)
    append(folder / "journal.log", line)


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


def complete_path() -> None:
    """Some versions of the SSH server of Windows leave out the user's own part of PATH, and with it Python, winget,
    npm and most of what people install for themselves. Commands are to find what they find in the user's terminal."""
    places = [place for place in os.environ.get("PATH", "").split(os.pathsep) if place]
    known = {os.path.normcase(place.rstrip("\\")) for place in places}
    for place in _users_path():
        name = os.path.normcase(place.rstrip("\\"))
        if name not in known:  # in the settings of Windows itself some stand twice
            known.add(name)
            places.append(place)
    os.environ["PATH"] = os.pathsep.join(places)


def _users_path() -> List[str]:
    """PATH as Windows makes it when this user signs in; nothing on other systems, which leave none of it out."""
    found = ""
    if sys.platform == "win32":
        token, block, users = wintypes.HANDLE(), ctypes.c_void_p(), ctypes.WinDLL("userenv")
        this = wintypes.HANDLE(-1)  # this process
        if not ctypes.WinDLL("advapi32").OpenProcessToken(this, 0x000A, ctypes.byref(token)):
            return []
        if users.CreateEnvironmentBlock(ctypes.byref(block), token, False) and block.value:
            place = block.value
            while True:  # NAME=value, each with a zero at its end; an empty one is the end of all
                entry = ctypes.wstring_at(place)
                if not entry:
                    break
                place += len(entry.encode("utf-16-le", "surrogatepass")) + 2
                if entry[:5].upper() == "PATH=":
                    found = entry[5:]
            users.DestroyEnvironmentBlock(block)
        ctypes.WinDLL("kernel32").CloseHandle(token)
    return [place for place in found.split(os.pathsep) if place]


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
                folder.mkdir(mode=PRIVATE)  # the claim: of all who ask, one gets past this line, once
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

    def program(self) -> str:
        """This file. Every job is started from it, so whoever removes it while the program runs gets it back."""
        if not self._file.exists():
            place = make_private(self.folder.parent / "programs")
            self._file = place / ("%s-%s.py" % (VERSION, hashlib.sha256(self._source).hexdigest()[:12]))
            if not self._file.exists():
                write_private(self._file, self._source.decode("utf-8"))
        return str(self._file)

    def _supervisor(self, folder: Path) -> "subprocess.Popen[bytes]":
        argv = [sys.executable, "-I", self.program(), "_job", str(folder)]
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
        size = state["size"]
        state.update(_read_output(folder, offset, limit))
        if state["size"] != size:  # something it left running wrote meanwhile
            state["sha256"] = ""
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
        if time.monotonic() - self._swept >= SWEEP_EVERY:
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
                place.mkdir(0o777 if mode is None or sys.platform == "win32" else (mode & 0o777) | 0o700)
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
    screen: str = ""  # one of SCREEN_RIGHTS; empty when the owner has not said anything about it

    @classmethod
    def load(cls, path: Path) -> "Limits":
        data = read_json(path)
        if not data and os.path.lexists(str(path)):  # it is damaged: rather too little is allowed than too much
            return cls(True)
        limit, screen = data.get("max_timeout"), data.get("screen", "")
        return cls(
            bool(data.get("read_only")),
            limit if isinstance(limit, int) and limit > 0 else 0,
            screen if screen in ("", *SCREEN_RIGHTS) else "off",
        )

    @property
    def at_the_screen(self) -> str:
        """What others may do with the screen. Whoever may run commands can get to it anyway, so it is open to them
        unless the owner says otherwise. And whoever has the keyboard can run commands: with read_only they can look
        at most, and only when the owner has said so."""
        if self.read_only:
            return "look" if self.screen in ("look", "control") else "off"
        return self.screen or "control"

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
        self.screen = Screen(folder, self.jobs.program)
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
            "screen": limits.at_the_screen,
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
        if method in ("screen/state", "screen/look", "screen/act", "screen/end"):
            return self._at_the_screen(method, params)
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
        said = functools.partial(self.log, "run", "%s: %s" % (params.get("id"), command))
        return self.jobs.start(params.get("id"), command, cwd, stop_after, self.limits.max_timeout, said)

    def _at_the_screen(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "screen/end":
            self.screen.hush()
            return {}
        right, who = self.limits.at_the_screen, clean(params.get("by"), 80)
        if method == "screen/state" and right != "off":
            return dict(self.screen.state())
        if right == "off" or (method == "screen/act" and right != "control"):
            self.log("refused", "%s at the screen, for %s" % (method[7:], who))
            may = "others only look at its screen" if right == "look" else "nobody look at its screen"
            raise RpcError(NOT_ALLOWED, "the owner of this machine lets %s (--screen %s)" % (may, right))
        if method == "screen/act":
            steps = "; ".join(told_step(step) for step in read_steps(params.get("steps")))
            self.log("control", "%s, for %s" % (steps, who))
        else:
            self.log("look", "at the screen, for %s" % who)
        return self.screen.ask(method, params)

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
            paired = (self.folder / "pairing.json").exists()  # with a computer that calls itself, beside this one
            with self._journal:
                shutil.rmtree(str(self.folder / "programs"), ignore_errors=True)
                _unlink(self.folder / "screen.json")
                for name in () if paired else ("journal.log", "journal.log.1", "helper.log"):
                    _unlink(self.folder / name)
                if _rmdir(self.folder):
                    _rmdir(self.folder.parent)
        return {"others": not (no_jobs and no_pieces)}

    def log(self, action: str, detail: str) -> None:
        self.say("%s  %-7s  %s" % (time.strftime("%H:%M:%S"), action, clean(detail, 300)))
        with self._journal:
            note(self.folder, action, detail)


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
            code, words, more = error.get("code"), clean(error.get("message"), 300), error.get("data")
            reason = clean(more.get("reason"), 40) if isinstance(more, dict) else ""
            raise RpcError(code if isinstance(code, int) else INTERNAL_ERROR, words or "refused", reason)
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

    def hang_up(self) -> None:
        """For another thread than the one that reads: that one is woken, and closes the connection itself. macOS does
        not wake who waits for a socket that is closed a moment later."""
        try:
            self._raw.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if sys.platform == "win32":  # there only this wakes it for certain
            self._raw.close()

    def close(self) -> None:
        self.hang_up()
        self._raw.close()

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class Pipes(Wire):
    """The two pipes of an ssh session. ssh has proved both sides, so there is no TLS and no secret here. The helper at
    the screen is spoken to in the same way."""

    def __init__(self, reading: int, writing: int, place: str = "the hub"):
        super().__init__(place)
        self._writing = writing
        self._writes = threading.Lock()
        self.over = threading.Event()  # nothing comes any more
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
            if not data:
                self.over.set()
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

    def hears(self, wait: float) -> bool:
        self._thread.join(wait)
        return self.heard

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
    a line can name six addresses of which one leads anywhere. Places may keep coming while others are tried, and the
    first connection does not wait for the last of them."""
    changed = threading.Condition()
    winners: List[Tuple[Connection, Place]] = []
    errors: List[Exception] = []
    asked: Set[Place] = set()
    running = [1]  # attempts, and who starts them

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

    def start() -> None:
        try:
            for place in places:
                with changed:
                    if winners:
                        break
                    if place in asked:
                        continue
                    asked.add(place)
                    running[0] += 1
                threading.Thread(target=attempt, args=(place,), daemon=True).start()
        except OSError as exc:
            errors.append(exc)
        with changed:
            running[0] -= 1
            changed.notify()

    threading.Thread(target=start, daemon=True).start()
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
# The screen of this machine
# ==========================================================================================================
SCREEN_RIGHTS = ("off", "look", "control")  # what others may do with it. Each has the one before it in it
EDGE = 1280  # of a picture. A part of the screen is asked for to see more of it:
PART_EDGE, PART_PIXELS = 1568, 1150000  # models make a larger one smaller, and then nothing is where they say
CLOSER, CLOSER_EDGE = 4, 1024  # a small part is shown up to so many times larger, up to this size
PICTURE_BYTES = 1000000
MAX_STEPS, MAX_TYPED, MAX_PAUSE = 30, 20000, 10.0
STEPS_SECONDS = 40.0  # for all the steps of a request: whoever waits for them may give up after a minute
QUIET, QUIET_WAIT = 3.0, 6.0  # so long after the person's own last move or key steps may go on; they wait for that
SIGN_STAYS = 60.0  # after the last look
HELPER_IDLE, HELPER_WAIT = 600.0, 15.0  # it ends when nobody has needed it for so long; it has so long to come up
OWN_EVENT = 0x4D50494C  # a mark on the moves and keys that are ours, where the system carries one

Area = Tuple[int, int, int, int]  # left, top, width and height, in pixels of the screen
Point = Tuple[int, int]


@dataclass
class Window:
    id: str
    title: str
    program: str
    area: Area
    process: int = 0
    front: bool = False
    part: str = ""  # of the system itself: "desktop" or "panel"


class BrokenOff(Exception):
    """The steps end here. why: person, stopped, changed, focus, protected or time; words are of the screen."""

    def __init__(self, why: str, words: str = ""):
        super().__init__(words or why)
        self.why, self.words = why, words


def no_screen(reason: str, message: str) -> RpcError:
    return RpcError(NO_SCREEN, message, reason)


def _within(area: Area, x: int, y: int) -> bool:
    return area[0] <= x < area[0] + area[2] and area[1] <= y < area[1] + area[3]


def _shared(one: Area, other: Area) -> Optional[Area]:
    left, top = max(one[0], other[0]), max(one[1], other[1])
    right = min(one[0] + one[2], other[0] + other[2])
    bottom = min(one[1] + one[3], other[1] + other[3])
    return (left, top, right - left, bottom - top) if right > left and bottom > top else None


def _around(areas: List[Area]) -> Area:
    left, top = min(area[0] for area in areas), min(area[1] for area in areas)
    right, bottom = max(area[0] + area[2] for area in areas), max(area[1] + area[3] for area in areas)
    return left, top, right - left, bottom - top


def _monitor_of(area: Area, monitors: List[Area]) -> int:
    """The number of the monitor that has the most of an area."""

    def room(monitor: Area) -> int:
        part = _shared(area, monitor)
        return part[2] * part[3] if part else 0

    return max(range(len(monitors)), key=lambda number: (room(monitors[number]), -number))


def picture_size(width: int, height: int, scale: float = 0.0, part: bool = False) -> Tuple[int, int]:
    """How large something is shown. scale: as the one who asks wants it, 1.0 for each pixel as it is. Else it is as it
    is when it fits, and smaller when it does not. A small part comes in a whole multiple of its size, to be read."""
    if not scale:
        edge = PART_EDGE if part else EDGE
        scale = min(1.0, edge / width, edge / height, (PART_PIXELS / (width * height)) ** 0.5)
        if part and scale == 1.0:
            scale = max(1, min(CLOSER, CLOSER_EDGE // max(width, height)))
    return max(1, round(width * scale)), max(1, round(height * scale))


def png(width: int, height: int, rgb: bytes) -> bytes:
    line = width * 3
    rows = b"".join(b"\0" + rgb[place : place + line] for place in range(0, len(rgb), line))

    def part(name: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", head) + part(b"IDAT", zlib.compress(rows, 4)) + part(b"IEND", b"")


def _rgb(raw: bytes) -> bytes:
    """Blue, green, red and a spare byte, as systems keep their screens, into red, green, blue."""
    made = bytearray(len(raw) // 4 * 3)
    made[0::3], made[1::3], made[2::3] = raw[2::4], raw[1::4], raw[0::4]
    return bytes(made)


class Desktop:
    """The screen, the mouse and the keyboard of the person who is signed in here, by what their system has. Each
    system has its own way below; this is what all of them can be asked."""

    missing, lacks = "", "tools"  # what this one lacks to use the mouse and the keyboard, and the name of that reason

    def trouble(self) -> Optional[RpcError]:
        """Why nothing can be seen now, such as a locked screen."""
        return None

    def monitors(self) -> List[Area]:
        """The main one first."""
        raise NotImplementedError

    def windows(self) -> List[Window]:
        """All that can be seen, the topmost first."""
        return []

    def grab(self, area: Area, width: int, height: int) -> bytes:
        """A part of the screen in this size: blue, green, red and a spare byte for each pixel."""
        raise NotImplementedError

    def jpeg(self, width: int, height: int, raw: bytes, quality: int) -> bytes:
        """The same as JPEG, where the system can make one; else nothing."""
        return b""

    def pointer(self) -> Optional[Point]:
        return None

    def begin(self) -> None:
        """Steps begin now: what moves from here on and is not ours is the person's."""

    def used(self) -> float:
        """When, of time.monotonic(), the person last used the mouse or the keyboard, as far as that can be told from
        what came from here."""
        return 0.0

    def twice(self) -> float:
        """Two clicks at one place within so many seconds are a double click."""
        return 0.5

    def move(self, x: int, y: int) -> None:
        raise NotImplementedError

    def button(self, name: str, down: bool) -> None:
        raise NotImplementedError

    def wheel(self, across: int, down: int) -> None:
        raise NotImplementedError

    def keys(self, names: List[str], down: bool) -> None:
        raise NotImplementedError

    def write(self, text: str) -> None:
        raise NotImplementedError

    def takes(self, x: int, y: int) -> Optional[Window]:
        """The window that a click there would go to."""
        return next((window for window in self.windows() if _within(window.area, x, y)), None)

    def front(self) -> Optional[Window]:
        """The window that the keys go to."""
        return next((window for window in self.windows() if window.front), None)

    def protected(self, window: Window) -> bool:
        """Whether the system lets no moves and keys of ours through to it."""
        return False

    def arrange(self, window: Window, action: str) -> bool:
        """Activate, minimize, maximize or restore a window. Gives whether that came about."""
        return False

    def leave(self) -> None:
        """Put back what was changed for all this."""


class Sign:
    """What tells the person here that somebody looks, and lets them stop it. This one is for a system that has none."""

    def __init__(self) -> None:
        self.pressed: Callable[[], None] = lambda: None
        self._closed = threading.Event()

    def show(self, who: str, right: str) -> bool:
        """Put it up, or keep it up. Gives whether it can be seen."""
        return False

    def hide(self) -> None:
        """Nobody looks any more."""

    def ended(self, who: str) -> None:
        """Say for a moment that the person here has stopped it."""

    def make_way(self, places: List[Point]) -> None:
        """Do not stand where a click is to go."""

    def run(self) -> None:
        """Until close(), in the main thread, as some systems want it."""
        self._closed.wait()

    def close(self) -> None:
        self._closed.set()


class Hands:
    """Does the steps of one request. Whatever is held down is let go in the end, however that comes. Before each move
    and key it is asked whether to go on: the person here may have taken over, or said stop."""

    def __init__(self, desktop: Desktop, sign: Sign, go_on: Callable[[], None]):
        self.desktop, self.sign, self.go_on = desktop, sign, go_on
        self.typed = 0  # characters of the text that is being typed
        self.last: Optional[Point] = None  # where something was done last
        self._held: List[Tuple[str, str]] = []
        self._clicked: Tuple[float, Optional[Point]] = 0.0, None

    def pause(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while True:
            self.go_on()
            left = until - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.05))

    def _hold(self, kind: str, name: str) -> None:
        self.go_on()
        self._held.append((kind, name))  # before: if it is broken off in between, it is let go once too often
        self._change(kind, name, True)

    def _change(self, kind: str, name: str, down: bool) -> None:
        if kind == "key":
            self.desktop.keys([name], down)
        else:
            self.desktop.button(name, down)

    def let_go(self) -> None:
        while self._held:
            kind, name = self._held.pop()
            try:
                self._change(kind, name, False)
            except Exception:  # the others are let go all the same
                continue

    @contextlib.contextmanager
    def _holding(self, modifiers: List[str]) -> Iterator[None]:
        for name in modifiers:
            self._hold("key", name)
        yield
        self.let_go()

    # Where it goes ---------------------------------------------------------------------------------------
    def _aim(self, x: int, y: int, seen: Any, first: bool) -> None:
        """Look at what is there before anything goes there. seen: the windows that the picture had at this place, the
        topmost first, each as [id, left, top, width, height, process]; None when the caller does not mind."""
        self.sign.make_way([(x, y)])
        if not any(_within(monitor, x, y) for monitor in self.desktop.monitors()):
            raise BrokenOff("changed", "there is no screen at this place any more")
        window = self.desktop.takes(x, y)
        if window is not None and self.desktop.protected(window):
            raise BrokenOff("protected", window.program)
        if seen is None or (window is None and not seen):
            return
        if window is None:
            raise BrokenOff("changed")
        there = [other for other in self.desktop.windows() if _within(other.area, x, y)]
        now = [[other.id, *other.area] for other in there]
        reach = [other.id for other in there].index(window.id) + 1 if window.id in [one.id for one in there] else 0
        if reach and now[:reach] == [list(one[:5]) for one in seen[:reach]]:
            return
        # What the steps before have opened, such as a menu, belongs to the program they went to.
        if not first and window.process and window.process in [one[5] for one in seen[:1]]:
            return
        raise BrokenOff("changed", window.title or window.program)

    def _go(self, x: int, y: int) -> None:
        self.go_on()
        self.desktop.move(x, y)
        self.last = (x, y)

    # The steps -------------------------------------------------------------------------------------------
    def do(self, step: Dict[str, Any], first: bool = True) -> None:
        getattr(self, "_do_" + step["tool"])(step, first)

    def _do_pause(self, step: Dict[str, Any], first: bool) -> None:
        self.pause(step["ms"] / 1000.0)

    def _do_mouse_move(self, step: Dict[str, Any], first: bool) -> None:
        self._aim(step["x"], step["y"], step.get("seen"), first)
        self._go(step["x"], step["y"])

    def _do_click(self, step: Dict[str, Any], first: bool) -> None:
        place, button = (step["x"], step["y"]), step["button"]
        self._aim(*place, step.get("seen"), first)
        at, where = self._clicked
        near = where is not None and abs(where[0] - place[0]) < 8 and abs(where[1] - place[1]) < 8
        if near:  # two steps that click are two clicks, and not a double click
            self.pause(max(0.0, at + self.desktop.twice() + 0.05 - time.monotonic()))
        self._go(*place)
        self.pause(0.03)
        with self._holding(step["modifiers"]):
            for number in range(step["count"]):
                if number:
                    self.pause(0.06)
                self._hold("button", button)
                try:
                    self.pause(max(0.02, step["hold_ms"] / 1000.0))
                finally:
                    self._held.remove(("button", button))
                    self._change("button", button, False)
        self._clicked = time.monotonic(), place

    def _do_drag(self, step: Dict[str, Any], first: bool) -> None:
        begin, end = (step["start_x"], step["start_y"]), (step["end_x"], step["end_y"])
        self._aim(*begin, step.get("seen"), first)
        self.sign.make_way([begin, end])
        self._go(*begin)
        self.pause(0.05)
        with self._holding(step["modifiers"]):
            self._hold("button", step["button"])
            self.pause(0.12)  # some programs begin a drag only when it is held for a moment
            for number in range(1, 25):
                part = number / 24.0
                part = part * part * (3 - 2 * part)
                self._go(*(round(begin[side] + (end[side] - begin[side]) * part) for side in (0, 1)))
                time.sleep(0.018)
            self.pause(0.12)

    def _do_scroll(self, step: Dict[str, Any], first: bool) -> None:
        if step.get("x") is not None:
            self._aim(step["x"], step["y"], step.get("seen"), first)
            self._go(step["x"], step["y"])
            self.pause(0.03)
        for across, down, times in ((0, step["dy"], abs(step["dy"])), (step["dx"], 0, abs(step["dx"]))):
            for _ in range(times):
                self.go_on()
                self.desktop.wheel((across > 0) - (across < 0), (down > 0) - (down < 0))
                time.sleep(0.02)

    def _do_window_control(self, step: Dict[str, Any], first: bool) -> None:
        self.go_on()
        window = self._window(step["window_id"])
        if not self.desktop.arrange(window, step["action"]):
            raise BrokenOff("focus", window.title or window.program)
        self.pause(0.2)

    def _window(self, wanted: str) -> Window:
        found = next((window for window in self.desktop.windows() if window.id == wanted), None)
        if found is None:
            raise BrokenOff("changed", "the window %s is not there any more" % wanted)
        return found

    def _keyboard(self, step: Dict[str, Any]) -> Callable[[], None]:
        """What the keys go to. Gives a check that it still is what they go to: keys that land in another window, such
        as a message that has just come up, do there whatever they mean there."""
        if step.get("window_id"):
            window = self._window(step["window_id"])
            if not window.front and not self.desktop.arrange(window, "activate"):
                raise BrokenOff("focus", window.title or window.program)

        begun = self.desktop.front()
        if begun is not None and self.desktop.protected(begun):
            raise BrokenOff("protected", begun.program)

        def check() -> None:
            self.go_on()
            now = self.desktop.front()
            if now is not None and begun is not None and now.process != begun.process:
                raise BrokenOff("focus", now.title or now.program)

        return check

    def _do_type_text(self, step: Dict[str, Any], first: bool) -> None:
        check = self._keyboard(step)
        self.typed = 0
        for piece in re.findall(r"\n|\t|[^\n\t]{1,16}", step["text"]):
            check()
            if piece in ("\n", "\t"):
                names = {"\t": ["tab"], "\n": step["newline"].split("+")}[piece]
                self.desktop.keys(names, True)
                self.desktop.keys(names[::-1], False)
            else:
                self.desktop.write(piece)
            self.typed += len(piece)
            time.sleep(0.001 * len(piece) + 0.005)  # for programs that take their time with each letter
        self.typed = 0

    def _do_press_keys(self, step: Dict[str, Any], first: bool) -> None:
        check = self._keyboard(step)
        for names in step["keys"] * step["repeat"]:
            check()
            self._held += [("key", name) for name in names]
            self.desktop.keys(names, True)
            time.sleep(0.01)
            self.let_go()
            self.pause(0.04)


BUTTONS = ("left", "right", "middle")
MODIFIERS = ("ctrl", "shift", "alt", "win")
KEY_NAMES = {
    "ctrl", "shift", "alt", "altgr", "win", "enter", "esc", "tab", "space", "backspace", "delete", "insert", "home",
    "end", "pageup", "pagedown", "up", "down", "left", "right", "capslock", "numlock", "scrolllock", "printscreen",
    "pause", "menu", "volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack", "add", "subtract",
    "multiply", "divide", "decimal", "numpadenter",
}  # fmt: skip
KEY_NAMES.update("f%d" % number for number in range(1, 25))
KEY_NAMES.update("numpad%d" % number for number in range(10))
KEY_NAMES.update("abcdefghijklmnopqrstuvwxyz0123456789`-=[]\\;',./")


def read_steps(given: Any) -> List[Dict[str, Any]]:
    """The steps of a request, each with all that it needs, or RpcError: what is wrong with one is said before the
    first of them is done."""
    if not isinstance(given, list) or not 0 < len(given) <= MAX_STEPS:
        raise RpcError(INVALID_PARAMS, "steps is a list of 1 to %d steps" % MAX_STEPS)
    return [_read_step(step) for step in given]


def _read_step(given: Any) -> Dict[str, Any]:
    step: Dict[str, Any] = dict(given) if isinstance(given, dict) else {}

    def whole(name: str, default: Optional[int], least: int, most: int) -> None:
        value = step.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
            raise RpcError(INVALID_PARAMS, "%s is a whole number from %d to %d" % (name, least, most))
        step[name] = value

    def one_of(name: str, default: str, words: Tuple[str, ...]) -> None:
        if step.setdefault(name, default) not in words:
            raise RpcError(INVALID_PARAMS, "%s is one of %s" % (name, ", ".join(words)))

    def places(*names: str) -> None:
        for name in names:
            whole(name, None, -100000, 100000)
        seen = step.get("seen")
        if seen is not None and not (
            isinstance(seen, list) and all(isinstance(one, list) and len(one) == 6 for one in seen)
        ):
            raise RpcError(INVALID_PARAMS, "seen is a list of windows")

    def modifiers() -> None:
        names = step.setdefault("modifiers", [])
        if not isinstance(names, list) or not all(name in MODIFIERS for name in names):
            raise RpcError(INVALID_PARAMS, "modifiers are some of %s" % ", ".join(MODIFIERS))

    tool = step.get("tool")
    if tool == "mouse_move":
        places("x", "y")
    elif tool == "click":
        places("x", "y")
        one_of("button", "left", BUTTONS)
        whole("count", 1, 1, 3)
        whole("hold_ms", 0, 0, 5000)
        modifiers()
    elif tool == "drag":
        places("start_x", "start_y", "end_x", "end_y")
        one_of("button", "left", BUTTONS)
        modifiers()
    elif tool == "scroll":
        if step.get("x") is not None:
            places("x", "y")
        for name in ("dx", "dy"):
            whole(name, 0, -100, 100)
    elif tool == "type_text":
        text = step.get("text")
        if not isinstance(text, str) or not text or len(text) > MAX_TYPED:
            raise RpcError(INVALID_PARAMS, "text is a text of up to %d characters" % MAX_TYPED)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        step["text"] = "".join(char for char in text if char in "\n\t" or unicodedata.category(char) != "Cc")
        one_of("newline", "enter", ("enter", "shift+enter", "ctrl+enter"))
    elif tool == "press_keys":
        keys = step.get("keys")
        if not isinstance(keys, list) or not 0 < len(keys) <= 100:
            raise RpcError(INVALID_PARAMS, "keys is a list of shortcuts, each a list of names")
        for names in keys:
            if not isinstance(names, list) or not names or not all(name in KEY_NAMES for name in names):
                raise RpcError(INVALID_PARAMS, "a shortcut is a list of names of keys")
        whole("repeat", 1, 1, 50)
    elif tool == "window_control":
        one_of("action", "activate", ("activate", "minimize", "maximize", "restore"))
    elif tool == "pause":
        whole("ms", None, 0, int(MAX_PAUSE * 1000))
    else:
        raise RpcError(INVALID_PARAMS, "this program does not know the step %r" % clean(tool, 40))
    if not isinstance(step.get("window_id", ""), str) or (tool == "window_control" and not step.get("window_id")):
        raise RpcError(INVALID_PARAMS, "window_id is the id of a window")
    return step


def told_step(step: Dict[str, Any]) -> str:
    """A step for the journal. What was typed is not in it, nor a single letter that was pressed as a key."""
    tool = step["tool"]
    if tool == "click":
        kind = {1: "click", 2: "double click", 3: "triple click"}[step["count"]]
        held = "+".join(step["modifiers"] + [""])
        return "%s%s%s at %d,%d" % (
            held,
            "" if step["button"] == "left" else step["button"] + " ",
            kind,
            step["x"],
            step["y"],
        )
    if tool == "mouse_move":
        return "move to %d,%d" % (step["x"], step["y"])
    if tool == "drag":
        return "drag from %d,%d to %d,%d" % (step["start_x"], step["start_y"], step["end_x"], step["end_y"])
    if tool == "scroll":
        return "scroll %d,%d" % (step["dx"], step["dy"])
    if tool == "type_text":
        return "type %d characters" % len(step["text"])
    if tool == "press_keys":
        shown = ["+".join(names) if len(names) > 1 or len(names[0]) > 1 else "a letter" for names in step["keys"]]
        return "press " + " ".join(shown) + (" x%d" % step["repeat"] if step["repeat"] > 1 else "")
    if tool == "window_control":
        return "%s a window" % step["action"]
    return "wait %d ms" % step["ms"]


# On Windows ----------------------------------------------------------------------------------------------
if sys.platform == "win32":
    _DWORD, _HWND, _LONG = wintypes.DWORD, wintypes.HWND, wintypes.LONG
    _NUMBER = ctypes.c_size_t  # as wide as an address
    _WINDOW_PROCEDURE = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, _HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    _EACH_WINDOW = ctypes.WINFUNCTYPE(wintypes.BOOL, _HWND, wintypes.LPARAM)
    _EACH_MONITOR = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )

    class _MouseInput(ctypes.Structure):
        _fields_ = [
            ("dx", _LONG),
            ("dy", _LONG),
            ("data", _DWORD),
            ("flags", _DWORD),
            ("time", _DWORD),
            ("extra", _NUMBER),
        ]

    class _KeyInput(ctypes.Structure):
        _fields_ = [
            ("key", wintypes.WORD),
            ("scan", wintypes.WORD),
            ("flags", _DWORD),
            ("time", _DWORD),
            ("extra", _NUMBER),
        ]

    class _AnyInput(ctypes.Union):
        _fields_ = [("mouse", _MouseInput), ("keyboard", _KeyInput)]

    class _Input(ctypes.Structure):
        _fields_ = [("kind", _DWORD), ("one", _AnyInput)]

    class _LastInput(ctypes.Structure):
        _fields_ = [("size", wintypes.UINT), ("time", _DWORD)]

    class _MonitorInfo(ctypes.Structure):
        _fields_ = [("size", _DWORD), ("all", wintypes.RECT), ("work", wintypes.RECT), ("flags", _DWORD)]

    class _WindowClass(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("procedure", _WINDOW_PROCEDURE),
            ("extra", ctypes.c_int),
            ("window_extra", ctypes.c_int),
            ("instance", wintypes.HINSTANCE),
            ("icon", wintypes.HICON),
            ("cursor", wintypes.HANDLE),
            ("background", wintypes.HBRUSH),
            ("menu", wintypes.LPCWSTR),
            ("name", wintypes.LPCWSTR),
        ]

    class _Paint(ctypes.Structure):
        _fields_ = [
            ("context", wintypes.HDC),
            ("erase", wintypes.BOOL),
            ("area", wintypes.RECT),
            ("restore", wintypes.BOOL),
            ("update", wintypes.BOOL),
            ("reserved", ctypes.c_byte * 32),
        ]

    class _SessionInfo(ctypes.Structure):
        _fields_ = [("id", _DWORD), ("station", wintypes.LPWSTR), ("state", ctypes.c_int)]

    class _Security(ctypes.Structure):
        _fields_ = [("size", _DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]

    class _Library:
        """Functions of a library of Windows, each with the types of what it gives and takes: without them half of a
        handle would be lost."""

        def __init__(self, name: str, **functions: Tuple[Any, ...]):
            library = ctypes.WinDLL(name, use_last_error=True)
            for called, (gives, *takes) in functions.items():
                function = getattr(library, called)
                function.restype, function.argtypes = gives, takes
                setattr(self, called, function)

        def __getattr__(self, name: str) -> Any:  # only for what is not there
            raise AttributeError(name)

    # Not when this file starts: whatever watches over a command has no need of windows.
    @functools.lru_cache(maxsize=None)
    def _user32() -> _Library:
        c, w, at = ctypes, wintypes, ctypes.POINTER
        return _Library(
            "user32",
            SendInput=(w.UINT, w.UINT, at(_Input), c.c_int),
            GetCursorPos=(w.BOOL, at(w.POINT)),
            SetCursorPos=(w.BOOL, c.c_int, c.c_int),
            GetSystemMetrics=(c.c_int, c.c_int),
            MapVirtualKeyW=(w.UINT, w.UINT, w.UINT),
            GetAsyncKeyState=(c.c_short, c.c_int),
            GetDoubleClickTime=(w.UINT,),
            GetLastInputInfo=(w.BOOL, at(_LastInput)),
            EnumWindows=(w.BOOL, _EACH_WINDOW, w.LPARAM),
            GetWindowTextW=(c.c_int, _HWND, w.LPWSTR, c.c_int),
            GetClassNameW=(c.c_int, _HWND, w.LPWSTR, c.c_int),
            IsWindowVisible=(w.BOOL, _HWND),
            FindWindowExW=(_HWND, _HWND, _HWND, w.LPCWSTR, w.LPCWSTR),
            IsIconic=(w.BOOL, _HWND),
            IsZoomed=(w.BOOL, _HWND),
            GetWindowRect=(w.BOOL, _HWND, at(w.RECT)),
            GetWindowLongW=(_LONG, _HWND, c.c_int),
            GetWindowThreadProcessId=(_DWORD, _HWND, at(_DWORD)),
            GetForegroundWindow=(_HWND,),
            SetForegroundWindow=(w.BOOL, _HWND),
            BringWindowToTop=(w.BOOL, _HWND),
            AttachThreadInput=(w.BOOL, _DWORD, _DWORD, w.BOOL),
            ShowWindowAsync=(w.BOOL, _HWND, c.c_int),
            WindowFromPoint=(_HWND, w.POINT),
            GetAncestor=(_HWND, _HWND, w.UINT),
            EnumDisplayMonitors=(w.BOOL, w.HDC, at(w.RECT), _EACH_MONITOR, w.LPARAM),
            GetMonitorInfoW=(w.BOOL, w.HMONITOR, at(_MonitorInfo)),
            GetDC=(w.HDC, _HWND),
            ReleaseDC=(c.c_int, _HWND, w.HDC),
            OpenInputDesktop=(w.HANDLE, _DWORD, w.BOOL, _DWORD),
            CloseDesktop=(w.BOOL, w.HANDLE),
            GetUserObjectInformationW=(w.BOOL, w.HANDLE, c.c_int, c.c_void_p, _DWORD, at(_DWORD)),
            RegisterClassW=(w.ATOM, at(_WindowClass)),
            CreateWindowExW=(_HWND, _DWORD, w.LPCWSTR, w.LPCWSTR, _DWORD)
            + (c.c_int,) * 4
            + (_HWND, w.HMENU, w.HINSTANCE, c.c_void_p),
            DefWindowProcW=(c.c_ssize_t, _HWND, w.UINT, w.WPARAM, w.LPARAM),
            DestroyWindow=(w.BOOL, _HWND),
            ShowWindow=(w.BOOL, _HWND, c.c_int),
            SetWindowPos=(w.BOOL, _HWND, _HWND) + (c.c_int,) * 4 + (w.UINT,),
            InvalidateRect=(w.BOOL, _HWND, c.c_void_p, w.BOOL),
            PostMessageW=(w.BOOL, _HWND, w.UINT, w.WPARAM, w.LPARAM),
            PostQuitMessage=(None, c.c_int),
            GetMessageW=(c.c_int, at(w.MSG), _HWND, w.UINT, w.UINT),
            DispatchMessageW=(c.c_ssize_t, at(w.MSG)),
            GetMessageExtraInfo=(w.LPARAM,),
            SetTimer=(_NUMBER, _HWND, _NUMBER, w.UINT, c.c_void_p),
            LoadCursorW=(w.HANDLE, w.HINSTANCE, c.c_void_p),
            RegisterHotKey=(w.BOOL, _HWND, c.c_int, w.UINT, w.UINT),
            BeginPaint=(w.HDC, _HWND, at(_Paint)),
            EndPaint=(w.BOOL, _HWND, at(_Paint)),
            FillRect=(c.c_int, w.HDC, at(w.RECT), w.HBRUSH),
            DrawTextW=(c.c_int, w.HDC, w.LPCWSTR, c.c_int, at(w.RECT), w.UINT),
        )

    @functools.lru_cache(maxsize=None)
    def _gdi32() -> _Library:
        c, w = ctypes, wintypes
        return _Library(
            "gdi32",
            CreateCompatibleDC=(w.HDC, w.HDC),
            CreateDIBSection=(w.HBITMAP, w.HDC, c.c_void_p, w.UINT, c.POINTER(c.c_void_p), w.HANDLE, _DWORD),
            SelectObject=(w.HGDIOBJ, w.HDC, w.HGDIOBJ),
            SetStretchBltMode=(c.c_int, w.HDC, c.c_int),
            StretchBlt=(w.BOOL, w.HDC) + (c.c_int,) * 4 + (w.HDC,) + (c.c_int,) * 4 + (_DWORD,),
            GdiFlush=(w.BOOL,),
            DeleteObject=(w.BOOL, w.HGDIOBJ),
            DeleteDC=(w.BOOL, w.HDC),
            CreateSolidBrush=(w.HBRUSH, w.COLORREF),
            CreateFontW=(w.HFONT,) + (c.c_int,) * 5 + (_DWORD,) * 8 + (w.LPCWSTR,),
            SetTextColor=(w.COLORREF, w.HDC, w.COLORREF),
            SetBkMode=(c.c_int, w.HDC, c.c_int),
            Ellipse=(w.BOOL, w.HDC) + (c.c_int,) * 4,
            RoundRect=(w.BOOL, w.HDC) + (c.c_int,) * 6,
            GetStockObject=(w.HGDIOBJ, c.c_int),
            GetTextExtentPoint32W=(w.BOOL, w.HDC, w.LPCWSTR, c.c_int, c.POINTER(w.SIZE)),
        )

    @functools.lru_cache(maxsize=None)
    def _kernel32() -> _Library:
        c, w = ctypes, wintypes
        return _Library(
            "kernel32",
            GetTickCount=(_DWORD,),
            GetCurrentProcessId=(_DWORD,),
            GetCurrentThreadId=(_DWORD,),
            ProcessIdToSessionId=(w.BOOL, _DWORD, c.POINTER(_DWORD)),
            OpenProcess=(w.HANDLE, _DWORD, w.BOOL, _DWORD),
            CloseHandle=(w.BOOL, w.HANDLE),
            QueryFullProcessImageNameW=(w.BOOL, w.HANDLE, _DWORD, w.LPWSTR, c.POINTER(_DWORD)),
            GetModuleHandleW=(w.HMODULE, w.LPCWSTR),
            CreateNamedPipeW=(w.HANDLE, w.LPCWSTR) + (_DWORD,) * 6 + (c.POINTER(_Security),),
            ConnectNamedPipe=(w.BOOL, w.HANDLE, c.c_void_p),
            GlobalSize=(_NUMBER, w.HANDLE),
            GlobalLock=(c.c_void_p, w.HANDLE),
            GlobalUnlock=(w.BOOL, w.HANDLE),
        )

    @functools.lru_cache(maxsize=None)
    def _advapi32() -> _Library:
        c, w = ctypes, wintypes
        return _Library(
            "advapi32",
            OpenProcessToken=(w.BOOL, w.HANDLE, _DWORD, c.POINTER(w.HANDLE)),
            GetTokenInformation=(w.BOOL, w.HANDLE, c.c_int, c.c_void_p, _DWORD, c.POINTER(_DWORD)),
            ConvertStringSecurityDescriptorToSecurityDescriptorW=(
                w.BOOL,
                w.LPCWSTR,
                _DWORD,
                c.POINTER(c.c_void_p),
                c.c_void_p,
            ),
        )

    @functools.lru_cache(maxsize=None)
    def _wtsapi32() -> _Library:
        c, w = ctypes, wintypes
        sessions, text = c.POINTER(c.POINTER(_SessionInfo)), c.POINTER(c.c_void_p)
        return _Library(
            "wtsapi32",
            WTSEnumerateSessionsW=(w.BOOL, w.HANDLE, _DWORD, _DWORD, sessions, c.POINTER(_DWORD)),
            WTSQuerySessionInformationW=(w.BOOL, w.HANDLE, _DWORD, c.c_int, text, c.POINTER(_DWORD)),
            WTSFreeMemory=(None, c.c_void_p),
        )

    @functools.lru_cache(maxsize=None)
    def _dwmapi() -> _Library:
        attribute = (ctypes.c_long, _HWND, _DWORD, ctypes.c_void_p, _DWORD)
        return _Library("dwmapi", DwmGetWindowAttribute=attribute, DwmSetWindowAttribute=attribute)

    # Sessions: only one of them is at the screen, and what ssh starts is in another ---------------------------
    ACTIVE, LISTENING = 0, 6  # states of a session

    def _own_session() -> int:
        number = _DWORD()
        _kernel32().ProcessIdToSessionId(_kernel32().GetCurrentProcessId(), ctypes.byref(number))
        return number.value

    def _asked_of_session(session: int, what: int) -> bytes:
        found, size = ctypes.c_void_p(), _DWORD()
        if not _wtsapi32().WTSQuerySessionInformationW(None, session, what, ctypes.byref(found), ctypes.byref(size)):
            return b""
        try:
            return ctypes.string_at(found, size.value) if found.value else b""
        finally:
            _wtsapi32().WTSFreeMemory(found)

    def _sessions() -> List[Tuple[int, int, str]]:
        """Those in which somebody is signed in: number, state, and whose it is."""
        found, count = ctypes.POINTER(_SessionInfo)(), _DWORD()
        if not _wtsapi32().WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(found), ctypes.byref(count)):
            return []
        try:
            sessions = [(int(found[index].id), int(found[index].state)) for index in range(count.value)]
        finally:
            _wtsapi32().WTSFreeMemory(found)
        named = []
        for number, state in sessions:
            user, domain = (
                _asked_of_session(number, what).decode("utf-16-le", "replace").rstrip("\0") for what in (5, 7)
            )
            if user and state != LISTENING:
                named.append((number, state, "%s\\%s" % (domain, user)))
        return named

    def _session_is_locked(session: int) -> bool:
        told = _asked_of_session(session, 25)  # WTSSessionInfoEx: level, number, state, flags
        return len(told) >= 20 and struct.unpack_from("<i", told, 16)[0] == 0

    def persons_session() -> int:
        """The session in which the user of this program is at a screen. RpcError when there is none."""
        own = _account().casefold()
        sessions = _sessions()
        mine = [(number, state) for number, state, user in sessions if user.casefold() == own]
        here = [number for number, state in mine if state == ACTIVE]
        if here:
            number = _own_session() if _own_session() in here else here[0]
            if _session_is_locked(number):
                raise no_screen("locked", "the screen is locked")
            return number
        if any(state == ACTIVE for _, state, _ in sessions):
            raise no_screen("other", "another user is signed in at the screen")
        if mine:
            raise no_screen("disconnected", "the user is signed in, and the session is on no screen now")
        raise no_screen("nobody", "nobody is signed in at the screen")

    def _input_desktop() -> str:
        """The name of the desktop that is on the screen: Default, or one that Windows keeps to itself."""
        desktop = _user32().OpenInputDesktop(0, False, 1)
        if not desktop:
            return ""
        try:
            name, size = ctypes.create_unicode_buffer(256), _DWORD()
            _user32().GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(size))
            return name.value
        finally:
            _user32().CloseDesktop(desktop)

    # Keys by their numbers in Windows. Those in the second list share a number with one of the number pad, and are told
    # from it by a flag.
    _KEYS = {
        "ctrl": 0x11, "shift": 0x10, "alt": 0x12, "altgr": 0xA5, "win": 0x5B, "enter": 0x0D, "numpadenter": 0x0D,
        "esc": 0x1B, "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x2E, "insert": 0x2D, "home": 0x24,
        "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
        "capslock": 0x14, "numlock": 0x90, "scrolllock": 0x91, "printscreen": 0x2C, "pause": 0x13, "menu": 0x5D,
        "multiply": 0x6A, "add": 0x6B, "subtract": 0x6D, "decimal": 0x6E, "divide": 0x6F, "volumemute": 0xAD,
        "volumedown": 0xAE, "volumeup": 0xAF, "nexttrack": 0xB0, "prevtrack": 0xB1, "playpause": 0xB3, ";": 0xBA,
        "=": 0xBB, ",": 0xBC, "-": 0xBD, ".": 0xBE, "/": 0xBF, "`": 0xC0, "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE,
    }  # fmt: skip
    _KEYS.update({"f%d" % number: 0x6F + number for number in range(1, 25)})
    _KEYS.update({"numpad%d" % number: 0x60 + number for number in range(10)})
    _KEYS.update({char: ord(char.upper()) for char in "abcdefghijklmnopqrstuvwxyz0123456789"})
    _BESIDE = {
        "numpadenter", "altgr", "win", "delete", "insert", "home", "end", "pageup", "pagedown", "left", "up", "right",
        "down", "numlock", "printscreen", "menu", "divide", "volumemute", "volumedown", "volumeup", "nexttrack",
        "prevtrack", "playpause",
    }  # fmt: skip
    _SIDES = {"shift": (0xA0, 0xA1), "ctrl": (0xA2, 0xA3), "alt": (0xA4, 0xA5), "altgr": (0x12, 0x11, 0xA2)}
    _BUTTONS = {"left": (1, 0x0002, 0x0004), "right": (2, 0x0008, 0x0010), "middle": (4, 0x0020, 0x0040)}

    def _box(rect: Any) -> Area:
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top

    class WindowsDesktop(Desktop):
        def __init__(self) -> None:
            # All places in pixels as they are, whatever size the person has chosen for text. Before any window is made.
            try:
                ctypes.WinDLL("user32").SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except (AttributeError, OSError):  # before Windows 10
                ctypes.WinDLL("user32").SetProcessDPIAware()
            self.api, self._gdi, self._kernel, self._dwm = _user32(), _gdi32(), _kernel32(), _dwmapi()
            self.own: Set[int] = set()  # windows of ours, of which nobody is told
            self.held: Set[int] = set()  # keys and buttons that we hold
            self._sent = 0.0  # when the last event of ours had left
            self._put: Optional[Point] = None  # where we have left the pointer
            self._used = 0.0
            self._raised = self._has_rights(self._kernel.GetCurrentProcessId())
            self._programs: Dict[int, str] = {}

        def trouble(self) -> Optional[RpcError]:
            if _input_desktop() == "Default":
                return None
            if _session_is_locked(_own_session()):
                return no_screen("locked", "the screen is locked")
            time.sleep(0.2)  # between two desktops there is a moment with none
            if _input_desktop() == "Default":
                return None
            return no_screen("secure", "Windows asks something there on a desktop that it keeps to itself")

        # Seeing -----------------------------------------------------------------------------------------
        def monitors(self) -> List[Area]:
            found: List[Tuple[bool, Area]] = []

            def each(monitor: Any, _context: Any, _rect: Any, _more: Any) -> bool:
                info = _MonitorInfo(ctypes.sizeof(_MonitorInfo))
                if self.api.GetMonitorInfoW(monitor, ctypes.byref(info)):
                    found.append((not info.flags & 1, _box(info.all)))
                return True

            self.api.EnumDisplayMonitors(None, None, _EACH_MONITOR(each), 0)
            if not found:
                raise no_screen("none", "Windows has no monitor now")
            return [area for _, area in sorted(found)]

        def _program(self, process: int) -> str:
            if process not in self._programs:
                name, size = ctypes.create_unicode_buffer(1024), _DWORD(1024)
                handle = self._kernel.OpenProcess(0x1000, False, process)  # PROCESS_QUERY_LIMITED_INFORMATION
                if handle:
                    self._kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size))
                    self._kernel.CloseHandle(handle)
                if len(self._programs) > 500:
                    self._programs.clear()  # numbers are given again
                self._programs[process] = name.value.rpartition("\\")[2]
            return self._programs[process]

        def _described(self, handle: int) -> Optional[Window]:
            """A window that somebody could see; None for one that nobody can."""
            api = self.api
            if handle in self.own or not api.IsWindowVisible(handle) or api.IsIconic(handle):
                return None
            if api.GetWindowLongW(handle, -20) & 0x20:  # WS_EX_TRANSPARENT: clicks go through it
                return None
            rect, hidden = wintypes.RECT(), _DWORD()
            self._dwm.DwmGetWindowAttribute(handle, 14, ctypes.byref(hidden), 4)  # DWMWA_CLOAKED: on another desktop
            if hidden.value:
                return None
            # DWMWA_EXTENDED_FRAME_BOUNDS: without the borders that are there and not seen.
            if self._dwm.DwmGetWindowAttribute(handle, 9, ctypes.byref(rect), 16):
                api.GetWindowRect(handle, ctypes.byref(rect))
            area = _box(rect)
            if area[2] <= 0 or area[3] <= 0:
                return None
            name, title, process = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(512), _DWORD()
            api.GetClassNameW(handle, name, 256)
            api.GetWindowTextW(handle, title, 512)
            api.GetWindowThreadProcessId(handle, ctypes.byref(process))
            parts = {"Progman": "desktop", "WorkerW": "desktop"}
            part = parts.get(name.value, "panel" if name.value.endswith("TrayWnd") else "")
            front = handle == api.GetForegroundWindow()
            program = self._program(process.value)
            return Window("win:%#x" % handle, title.value, program, area, process.value, front, part)

        def windows(self) -> List[Window]:
            handles: List[int] = []

            def each(handle: Any, _more: Any) -> bool:
                handles.append(handle or 0)
                return True

            self.api.EnumWindows(_EACH_WINDOW(each), 0)
            return [window for window in map(self._described, handles) if window is not None]

        def grab(self, area: Area, width: int, height: int) -> bytes:
            gdi, bits = self._gdi, ctypes.c_void_p()
            screen = self.api.GetDC(None)
            memory = gdi.CreateCompatibleDC(screen)
            head = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
            bitmap = gdi.CreateDIBSection(memory, head, 0, ctypes.byref(bits), None, 0)
            before = gdi.SelectObject(memory, bitmap)
            try:
                # HALFTONE makes a smaller picture an average, so small text stays legible. A larger one repeats pixels.
                gdi.SetStretchBltMode(memory, 4 if width < area[2] else 3)
                if not bitmap or not gdi.StretchBlt(memory, 0, 0, width, height, screen, *area, 0x00CC0020):
                    error = ctypes.get_last_error()
                    raise self.trouble() or no_screen("failed", "Windows gave no picture (error %d)" % error)
                gdi.GdiFlush()
                return ctypes.string_at(bits, width * height * 4)
            finally:
                gdi.SelectObject(memory, before)
                gdi.DeleteObject(bitmap)
                gdi.DeleteDC(memory)
                self.api.ReleaseDC(None, screen)

        def jpeg(self, width: int, height: int, raw: bytes, quality: int) -> bytes:
            try:
                return _jpeg(width, height, raw, quality)
            except (AttributeError, OSError):  # an edition of Windows without this library
                return b""

        # The person -------------------------------------------------------------------------------------
        def pointer(self) -> Optional[Point]:
            place = wintypes.POINT()
            return (place.x, place.y) if self.api.GetCursorPos(ctypes.byref(place)) else None

        def begin(self) -> None:
            self._put = self.pointer()

        def twice(self) -> float:
            return int(self.api.GetDoubleClickTime()) / 1000.0

        def _pressed(self) -> bool:
            """A key or a button is down that we do not hold. 0xE7 is what letters without a key come as."""
            down = (key for key in range(1, 0xFF) if self.api.GetAsyncKeyState(key) & 0x8000)
            return any(key not in self.held and key != 0xE7 for key in down)

        def used(self) -> float:
            # Windows knows when the last event came, and not whose it was. What came with ours is taken for ours: then
            # it is a pointer that is not where we left it, or a key that we do not hold, that gives the person away.
            info, now = _LastInput(ctypes.sizeof(_LastInput)), time.monotonic()
            self.api.GetLastInputInfo(ctypes.byref(info))
            last = now - ((self._kernel.GetTickCount() - info.time) & 0xFFFFFFFF) / 1000.0
            if last > self._sent + 0.06:
                self._used, self._put = max(self._used, last), None
            elif self._put is not None and self.pointer() != self._put:
                self._used, self._put = now, None
            elif self._pressed():
                time.sleep(0.005)  # the end of an event of ours may still be on its way
                if self._pressed():
                    self._used = time.monotonic()
            return self._used

        # Moves and keys ---------------------------------------------------------------------------------
        def _send(self, events: List[_Input]) -> None:
            if not events:
                return
            sent = self.api.SendInput(len(events), (_Input * len(events))(*events), ctypes.sizeof(_Input))
            error = ctypes.get_last_error()
            self._sent = time.monotonic()
            if sent != len(events):
                raise self.trouble() or no_screen("failed", "Windows did not take the input (error %d)" % error)

        def _mouse(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
            event = _MouseInput(dx, dy, data & 0xFFFFFFFF, flags, 0, OWN_EVENT)
            self._send([_Input(0, _AnyInput(mouse=event))])

        def move(self, x: int, y: int) -> None:
            left, top, width, height = (self.api.GetSystemMetrics(number) for number in (76, 77, 78, 79))
            across = min(65535, max(0, round((x - left + 0.5) * 65536 / max(width, 1))))
            down = min(65535, max(0, round((y - top + 0.5) * 65536 / max(height, 1))))
            self._put = None
            self._mouse(0x0001 | 0x4000 | 0x8000, across, down)
            until = time.monotonic() + 0.03
            while self.pointer() != (x, y):  # it is taken up in a moment, and may end up a pixel beside
                if time.monotonic() > until:
                    self.api.SetCursorPos(x, y)
                    self._sent = time.monotonic()
                    break
                time.sleep(0.001)
            self._put = self.pointer()

        def button(self, name: str, down: bool) -> None:
            if name != "middle" and self.api.GetSystemMetrics(23):  # the person has swapped them
                name = {"left": "right", "right": "left"}[name]
            key, press, release = _BUTTONS[name]
            self.held.add(key)
            self._mouse(press if down else release)
            if not down:
                self.held.discard(key)

        def wheel(self, across: int, down: int) -> None:
            if down:
                self._mouse(0x0800, data=-120 * down)
            if across:
                self._mouse(0x1000, data=120 * across)

        def keys(self, names: List[str], down: bool) -> None:
            events = []
            for name in names:
                key = _KEYS[name]
                flags = (0x0001 if name in _BESIDE else 0) | (0 if down else 0x0002)
                scan = self.api.MapVirtualKeyW(key, 0)
                events.append(_Input(1, _AnyInput(keyboard=_KeyInput(key, scan, flags, 0, OWN_EVENT))))
                counted = (key, *_SIDES.get(name, ()))  # Windows says of a side of these, too, that it is down
                self.held = self.held.union(counted) if down else self.held.difference(counted)
            self._send(events)

        def write(self, text: str) -> None:
            units = struct.iter_unpack("<H", text.encode("utf-16-le", "replace"))
            both = (0x0004, 0x0004 | 0x0002)  # KEYEVENTF_UNICODE, down and up: whatever layout the keyboard has
            keys = [_KeyInput(0, unit, flags, 0, OWN_EVENT) for (unit,) in units for flags in both]
            self._send([_Input(1, _AnyInput(keyboard=key)) for key in keys])

        # Windows ----------------------------------------------------------------------------------------
        def takes(self, x: int, y: int) -> Optional[Window]:
            handle = self.api.WindowFromPoint(wintypes.POINT(x, y))
            root = self.api.GetAncestor(handle, 2) if handle else None
            return self._described(root) if root else None

        def front(self) -> Optional[Window]:
            handle = self.api.GetForegroundWindow()
            return self._described(handle) if handle else None

        def _has_rights(self, process: int) -> bool:
            """Whether a process runs as administrator. One that does not let itself be asked does."""
            handle, token = self._kernel.OpenProcess(0x1000, False, process), wintypes.HANDLE()
            if not handle:
                return False
            try:
                if not _advapi32().OpenProcessToken(handle, 0x0008, ctypes.byref(token)):
                    return ctypes.get_last_error() == 5
                raised, size = _DWORD(), _DWORD()
                _advapi32().GetTokenInformation(token, 20, ctypes.byref(raised), 4, ctypes.byref(size))
                return bool(raised.value)
            finally:
                if token:
                    self._kernel.CloseHandle(token)
                self._kernel.CloseHandle(handle)

        def protected(self, window: Window) -> bool:
            return not self._raised and not window.part and self._has_rights(window.process)

        def arrange(self, window: Window, action: str) -> bool:
            api, handle = self.api, int(window.id[4:], 16)
            if action != "activate":
                api.ShowWindowAsync(handle, {"minimize": 6, "maximize": 3, "restore": 9}[action])
                done = {
                    "minimize": lambda: api.IsIconic(handle),
                    "maximize": lambda: api.IsZoomed(handle),
                    "restore": lambda: not api.IsIconic(handle) and not api.IsZoomed(handle),
                }[action]
                return self._comes(done, 1.5)

            def front() -> bool:
                return bool(api.GetForegroundWindow() == handle)

            if front():
                return True
            self._mouse(0)  # Windows lets only the program with the latest input bring a window to the front
            api.SetForegroundWindow(handle)
            if self._comes(front, 0.4):
                return True
            own, joined = self._kernel.GetCurrentThreadId(), []
            for other in {api.GetForegroundWindow(), handle} - {None}:
                thread = api.GetWindowThreadProcessId(other, None)
                if thread and thread != own and api.AttachThreadInput(own, thread, True):
                    joined.append(thread)
            try:
                api.BringWindowToTop(handle)
                api.SetForegroundWindow(handle)
            finally:
                for thread in joined:
                    api.AttachThreadInput(own, thread, False)
            return self._comes(front, 0.6)

        @staticmethod
        def _comes(check: Callable[[], Any], seconds: float) -> bool:
            until = time.monotonic() + seconds
            while not check():
                if time.monotonic() > until:
                    return False
                time.sleep(0.02)
            return True

    def _jpeg(width: int, height: int, raw: bytes, quality: int) -> bytes:
        """By GDI+, which every Windows with a desktop has."""

        class Start(ctypes.Structure):
            _fields_ = [("version", _DWORD), ("callback", ctypes.c_void_p), ("quiet", _LONG), ("codecs", _LONG)]

        class Parameters(ctypes.Structure):
            _fields_ = [
                ("count", wintypes.UINT),
                ("what", ctypes.c_byte * 16),
                ("values", _DWORD),
                ("kind", _DWORD),
                ("value", ctypes.c_void_p),
            ]

        def identifier(text: str) -> Any:
            return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)

        plus, ole = ctypes.WinDLL("gdiplus"), ctypes.WinDLL("ole32")
        token, bitmap, stream, memory = _NUMBER(), ctypes.c_void_p(), ctypes.c_void_p(), wintypes.HANDLE()
        if plus.GdiplusStartup(ctypes.byref(token), ctypes.byref(Start(1)), None):
            return b""
        try:
            line, kind = ctypes.c_int(width * 4), 0x00022009  # PixelFormat32bppRGB
            plus.GdipCreateBitmapFromScan0(width, height, line, kind, raw, ctypes.byref(bitmap))
            ole.CreateStreamOnHGlobal(None, True, ctypes.byref(stream))
            if not bitmap or not stream:
                return b""
            level = _LONG(quality)
            how = Parameters(1, identifier("1d5be4b5-fa4a-452d-9cdd-5db35105e7eb"), 1, 4, ctypes.addressof(level))
            encoder = identifier("557cf401-1a04-11d3-9a73-0000f81ef32e")
            if plus.GdipSaveImageToStream(bitmap, stream, ctypes.byref(encoder), ctypes.byref(how)):
                return b""
            ole.GetHGlobalFromStream(stream, ctypes.byref(memory))
            size, place = _kernel32().GlobalSize(memory), _kernel32().GlobalLock(memory)
            data = ctypes.string_at(place, size) if place else b""
            _kernel32().GlobalUnlock(memory)
            end = data.rfind(b"\xff\xd9")  # the memory is larger than what is in it
            return data[: end + 2] if data.startswith(b"\xff\xd8") and end > 0 else b""
        finally:
            if bitmap:
                plus.GdipDisposeImage(bitmap)
            if stream:  # its method Release, the third of every such object
                table = ctypes.cast(stream, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(table[2])(stream)
            plus.GdiplusShutdown(token)

    class WindowsSign(Sign):
        """A small window on top of all others. It is in none of the pictures, never takes the keyboard, and does not
        heed clicks of ours."""

        _SHOW, _CLOSE = 0x8001, 0x8002  # messages to it from other threads

        def __init__(self, desktop: WindowsDesktop):
            super().__init__()
            self.desktop, self.api, self._gdi = desktop, _user32(), _gdi32()
            self._handle: Any = None
            self._says: Tuple[str, int, bool] = "", 0, True  # its words, the colour of its dot, whether it has a button
            self._until, self._low = 0.0, False  # when it goes, and whether it stands at the lower edge
            self._made, self._shown = threading.Event(), threading.Event()
            self._area: Area = (0, 0, 0, 0)
            self._scale = 1.0

        def run(self) -> None:
            api = self.api
            self._procedure = _WINDOW_PROCEDURE(self._heed)  # kept: Windows only has its address
            made = _WindowClass()
            made.procedure, made.name = self._procedure, "MachinePilotSign"
            made.instance, made.cursor = _kernel32().GetModuleHandleW(None), api.LoadCursorW(None, 32512)
            api.RegisterClassW(ctypes.byref(made))
            style = 0x00000008 | 0x00000080 | 0x08000000  # on top, in no list of windows, never active
            self._handle = api.CreateWindowExW(
                style, made.name, PROGRAM, 0x80000000, 0, 0, 10, 10, None, None, made.instance, None
            )
            if self._handle:
                self.desktop.own.add(self._handle)
                try:
                    ctypes.WinDLL("user32").SetWindowDisplayAffinity(_HWND(self._handle), 0x11)  # in no picture
                except AttributeError:  # an older Windows: then the pictures show it
                    pass
                _dwmapi().DwmSetWindowAttribute(self._handle, 33, ctypes.byref(_DWORD(2)), 4)  # round corners
                api.SetTimer(self._handle, 1, 500, None)
                api.RegisterHotKey(self._handle, 1, 0x0001 | 0x0002 | 0x4000, 0x23)  # Ctrl+Alt+End
            self._made.set()
            message = wintypes.MSG()
            while self._handle and api.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                api.DispatchMessageW(ctypes.byref(message))

        def show(self, who: str, right: str) -> bool:
            if right == "control":
                return self._say(("%s uses the mouse and the keyboard" % who, 0x3C3CE8, True), SIGN_STAYS)
            return self._say(("%s sees this screen" % who, 0x00B0FF, True), SIGN_STAYS)

        def hide(self) -> None:
            self._until = 0.0

        def ended(self, who: str) -> None:
            self._say(("Stopped: %s sees and does nothing here any more" % who, 0x60C060, False), 4.0)

        def _say(self, says: Tuple[str, int, bool], seconds: float) -> bool:
            if not self._made.wait(5.0) or not self._handle:
                return False
            new, self._says, self._until = says != self._says, says, time.monotonic() + seconds
            if new or not self._shown.is_set():
                self._put_up()
            return self._shown.is_set()

        def _put_up(self) -> None:
            self._shown.clear()
            self.api.PostMessageW(self._handle, self._SHOW, 0, 0)
            if threading.current_thread() is not threading.main_thread():  # which does it
                self._shown.wait(2.0)

        def make_way(self, places: List[Point]) -> None:
            left, top, width, height = self._area
            near = (left - 12, top - 12, width + 24, height + 24)
            if self._shown.is_set() and any(_within(near, *place) for place in places):
                self._low = not self._low
                self._put_up()

        def close(self) -> None:
            if self._made.wait(5.0) and self._handle:
                self.api.PostMessageW(self._handle, self._CLOSE, 0, 0)

        # In its own thread ------------------------------------------------------------------------------
        def _heed(self, handle: Any, message: int, one: int, two: int) -> int:
            if message == self._SHOW:
                self._place()
            elif message == 0x0113:  # WM_TIMER
                if self._shown.is_set() and time.monotonic() > self._until:
                    self._shown.clear()
                    self.api.ShowWindow(handle, 0)
                elif self._shown.is_set():  # another window may have come on top
                    self.api.SetWindowPos(handle, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
            elif message == 0x000F:  # WM_PAINT
                self._paint(handle)
            elif message == 0x0201:  # WM_LBUTTONDOWN
                across, ours = ctypes.c_short(two & 0xFFFF).value, self.api.GetMessageExtraInfo() == OWN_EVENT
                if self._says[2] and across >= self._area[2] - self._wide(86) and not ours:
                    self.pressed()
            elif message == 0x0312:  # WM_HOTKEY
                if not self.desktop.held:  # else it was ours
                    self.pressed()
            elif message == 0x0021:  # WM_MOUSEACTIVATE
                return 3  # MA_NOACTIVATE
            elif message == self._CLOSE:
                self.api.DestroyWindow(handle)
            elif message == 0x0002:  # WM_DESTROY
                self.api.PostQuitMessage(0)
            else:
                return int(self.api.DefWindowProcW(handle, message, one, two))
            return 0

        def _wide(self, size: float) -> int:
            return round(size * self._scale)

        def _font(self) -> Any:
            return self._gdi.CreateFontW(-self._wide(14), 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")

        def _place(self) -> None:
            monitor, text, button = self.desktop.monitors()[0], self._says[0], self._says[2]
            try:
                self._scale = ctypes.WinDLL("user32").GetDpiForSystem() / 96.0
            except AttributeError:  # before Windows 10
                pass
            context, font, size = self.api.GetDC(self._handle), self._font(), wintypes.SIZE()
            before = self._gdi.SelectObject(context, font)
            self._gdi.GetTextExtentPoint32W(context, text, len(text), ctypes.byref(size))
            self._gdi.SelectObject(context, before)
            self._gdi.DeleteObject(font)
            self.api.ReleaseDC(self._handle, context)
            width, height = min(size.cx + self._wide(130 if button else 54), monitor[2]), self._wide(36)
            left = monitor[0] + (monitor[2] - width) // 2
            top = monitor[1] + (monitor[3] - height - self._wide(64) if self._low else self._wide(8))
            other = None
            while other := self.api.FindWindowExW(None, other, "MachinePilotSign", None):  # of another hub
                rect = wintypes.RECT()
                if other != self._handle and self.api.IsWindowVisible(other):
                    self.api.GetWindowRect(other, ctypes.byref(rect))
                    if abs(rect.top - top) < height:
                        top = rect.top - height - 4 if self._low else rect.bottom + 4
            self._area = (left, top, width, height)
            self.api.SetWindowPos(self._handle, -1, *self._area, 0x0010 | 0x0040)  # on top, shown, not active
            self.api.InvalidateRect(self._handle, None, True)
            self._shown.set()

        def _paint(self, handle: Any) -> None:
            gdi, paint, wide, (text, colour, button) = self._gdi, _Paint(), self._wide, self._says
            context = self.api.BeginPaint(handle, ctypes.byref(paint))
            _, _, width, height = self._area

            def shape(colour: int, draw: Callable[..., Any], *more: int) -> None:
                brush = gdi.CreateSolidBrush(colour)
                before = gdi.SelectObject(context, brush)
                draw(context, *more)
                gdi.SelectObject(context, before)
                gdi.DeleteObject(brush)

            back = gdi.CreateSolidBrush(0x282424)
            self.api.FillRect(context, ctypes.byref(wintypes.RECT(0, 0, width, height)), back)
            gdi.DeleteObject(back)
            gdi.SelectObject(context, gdi.GetStockObject(8))  # NULL_PEN: shapes without a line around them
            middle = height // 2
            shape(colour, gdi.Ellipse, wide(14), middle - wide(5), wide(25), middle + wide(6))
            font = self._font()
            before = gdi.SelectObject(context, font)
            gdi.SetBkMode(context, 1)  # TRANSPARENT
            gdi.SetTextColor(context, 0xFFFFFF)
            line = 0x0020 | 0x0004 | 0x0800 | 0x8000  # one line, in the middle, no underlined letters, dots at its end
            place = wintypes.RECT(wide(34), 0, width - wide(86 if button else 12), height)
            self.api.DrawTextW(context, text, -1, ctypes.byref(place), line)
            if button:
                left, top = width - wide(74), wide(6)
                shape(0xF0F0F0, gdi.RoundRect, left, top, width - wide(8), height - wide(6), wide(8), wide(8))
                gdi.SetTextColor(context, 0x202020)
                place = wintypes.RECT(left, 0, width - wide(8), height)
                self.api.DrawTextW(context, "Stop", -1, ctypes.byref(place), line | 0x0001)
            gdi.SelectObject(context, before)
            gdi.DeleteObject(font)
            self.api.EndPaint(handle, ctypes.byref(paint))

    # The helper, started from another session -----------------------------------------------------------------
    _ONCE = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{about}</Description></RegistrationInfo>
  <Principals><Principal id="Author">
    <UserId>{account}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <Priority>4</Priority>
  </Settings>
  <Actions Context="Author"><Exec><Command>{program}</Command><Arguments>{arguments}</Arguments></Exec></Actions>
</Task>
"""
    _PIPES = (("-asks", os.O_WRONLY), ("-answers", os.O_RDONLY))  # as the program that starts the helper opens them

    def start_by_task(command: List[str], folder: Path) -> "Helper":
        """What ssh has started cannot reach the screen: it is in a session of its own. The Task Scheduler starts
        programs in the session of the person who is signed in. The two have no pipes in common then, so the helper
        makes two with names that nobody can guess."""
        name = "machine-pilot-screen-%s" % os.urandom(16).hex()
        file = folder / (name[-12:] + ".xml")
        values = {
            "about": "Shows the screen to %s, once" % HUB_PROGRAM,
            "account": _account(),
            "program": command[0],
            "arguments": subprocess.list2cmdline([*command[1:], name]),
        }
        file.write_bytes(_ONCE.format(**{key: escape(value) for key, value in values.items()}).encode("utf-16"))
        try:
            for what, *more in (("/Create", "/XML", str(file), "/F"), ("/Run",)):
                code, words = _call("schtasks", what, "/TN", name, *more)
                if code:
                    raise no_screen("start", "the Task Scheduler does not start the helper: %s" % clean(words, 300))
            until = time.monotonic() + HELPER_WAIT
            asks, answers = (_open_pipe(name + end, flags, until) for end, flags in _PIPES)
            return Helper(answers, asks)
        finally:
            _unlink(file)
            _call("schtasks", "/Delete", "/TN", name, "/F")

    def _open_pipe(name: str, flags: int, until: float) -> int:
        while True:
            try:
                return os.open("\\\\.\\pipe\\" + name, flags | os.O_BINARY)
            except OSError:
                if time.monotonic() > until:
                    raise no_screen("start", "the helper did not come up in the session of the person") from None
                time.sleep(0.01)

    def make_pipes(name: str) -> Tuple[int, int]:
        """The helper's end of them: what it reads from, and what it writes to."""
        descriptor = ctypes.c_void_p()
        # For the system, administrators and whoever has made them. The one at the other end may be the same user with
        # the rights of an administrator, and that is another one to Windows.
        _advapi32().ConvertStringSecurityDescriptorToSecurityDescriptorW(
            "D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;OW)", 1, ctypes.byref(descriptor), None
        )
        security = _Security(ctypes.sizeof(_Security), descriptor.value, False)
        handles = []
        for (end, _), direction in zip(_PIPES, (0x1, 0x2)):  # in, out
            handle = _kernel32().CreateNamedPipeW(
                "\\\\.\\pipe\\" + name + end,
                direction | 0x00080000,  # FILE_FLAG_FIRST_PIPE_INSTANCE: nobody has made one with this name before
                0x8,  # bytes, and from this computer only
                1,
                1 << 20,
                1 << 20,
                0,
                ctypes.byref(security),
            )
            if handle in (None, wintypes.HANDLE(-1).value):
                raise OSError("no pipe: error %d" % ctypes.get_last_error())
            handles.append(handle)
        late = threading.Timer(HELPER_WAIT, os._exit, (1,))  # whoever wanted this has gone
        late.daemon = True
        late.start()
        for handle in handles:
            _kernel32().ConnectNamedPipe(handle, None)
        late.cancel()
        reading, writing = handles
        return (
            msvcrt.open_osfhandle(reading, os.O_RDONLY | os.O_BINARY),
            msvcrt.open_osfhandle(writing, os.O_WRONLY | os.O_BINARY),
        )


# On Linux: where the desktop is -----------------------------------------------------------------------------
_OF_A_DESKTOP = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE")


def desktop_environment() -> Dict[str, str]:
    """What a program needs to reach the desktop of its user. Whoever comes over ssh, or was started by the system, does
    not have it: then it is known to the user's systemd, or to the programs that run on that desktop."""

    def chosen(found: Dict[str, str]) -> Dict[str, str]:
        return {name: found[name] for name in _OF_A_DESKTOP if found.get(name)}

    def usable(found: Dict[str, str]) -> bool:
        return bool(found.get("DISPLAY", "").startswith(":") or found.get("WAYLAND_DISPLAY"))

    own = dict(os.environ)
    if usable(own):
        return chosen(own)
    code, words = _call("systemctl", "--user", "show-environment")
    known = dict(line.split("=", 1) for line in words.splitlines() if "=" in line) if not code else {}
    if usable(known):
        return chosen(known)
    try:
        numbers = [name for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        return {}
    for number in numbers:  # only those of this user can be read
        try:
            entries = Path("/proc", number, "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        found = dict(entry.decode("utf-8", "replace").split("=", 1) for entry in entries if b"=" in entry)
        if usable(found):
            return chosen(found)
    return {}


def session_is_locked() -> bool:
    """As logind knows it, which most desktops tell."""
    user = str(getattr(os, "getuid", int)())
    code, session = _call("loginctl", "show-user", user, "--property=Display", "--value")
    if code or not session:
        return False
    return _call("loginctl", "show-session", session, "--property=LockedHint", "--value") == (0, "yes")


# On X11 ----------------------------------------------------------------------------------------------------
# Keys by the numbers that X has for their symbols. A character has its own number in Latin-1, and beyond that the one
# of Unicode with 0x01000000 added.
_SYMBOLS = {
    "ctrl": 0xFFE3, "shift": 0xFFE1, "alt": 0xFFE9, "altgr": 0xFE03, "win": 0xFFEB, "enter": 0xFF0D, "esc": 0xFF1B,
    "tab": 0xFF09, "space": 0x20, "backspace": 0xFF08, "delete": 0xFFFF, "insert": 0xFF63, "home": 0xFF50,
    "end": 0xFF57, "pageup": 0xFF55, "pagedown": 0xFF56, "left": 0xFF51, "up": 0xFF52, "right": 0xFF53, "down": 0xFF54,
    "capslock": 0xFFE5, "numlock": 0xFF7F, "scrolllock": 0xFF14, "printscreen": 0xFF61, "pause": 0xFF13,
    "menu": 0xFF67, "numpadenter": 0xFF8D, "multiply": 0xFFAA, "add": 0xFFAB, "subtract": 0xFFAD, "decimal": 0xFFAE,
    "divide": 0xFFAF,
    "volumeup": 0x1008FF13, "volumedown": 0x1008FF11, "volumemute": 0x1008FF12, "playpause": 0x1008FF14,
    "prevtrack": 0x1008FF16, "nexttrack": 0x1008FF17,
}  # fmt: skip
_SYMBOLS.update({"f%d" % number: 0xFFBD + number for number in range(1, 25)})
_SYMBOLS.update({"numpad%d" % number: 0xFFB0 + number for number in range(10)})
_SYMBOLS.update({char: ord(char) for char in "abcdefghijklmnopqrstuvwxyz0123456789`-=[]\\;',./"})


def resized(raw: bytes, line: int, size: Tuple[int, int], wanted: Tuple[int, int]) -> bytes:
    """A picture in another size, for systems that only give the screen as it is. line: how many bytes a row has. Each
    pixel of a smaller one is the average of four that lie in its quarters: else thin lines and small letters would
    lose parts. A larger one repeats pixels."""
    (wide, high), (width, height) = size, wanted
    rows = [memoryview(raw)[line * number : line * number + 4 * wide].cast("I") for number in range(high)]

    def picked(count: int, whole: int, part: float) -> List[int]:
        return [min(whole - 1, int((number + part) * whole / count)) for number in range(count)]

    def packed(row: Any, choose: Callable[[Any], Any]) -> int:
        chosen = choose(row)
        return int.from_bytes(array.array("I", chosen if width > 1 else (chosen,)).tobytes(), "little")

    if width >= wide and height >= high:
        choose = operator.itemgetter(*picked(width, wide, 0.5))
        made = [packed(row, choose).to_bytes(4 * width, "little") for row in rows]
        return b"".join(made[number] for number in picked(height, high, 0.5))
    halves = int.from_bytes(b"\x7f" * (4 * width), "little")

    def average(one: int, other: int) -> int:  # of each byte in the two rows, all of them at once
        return (one & other) + ((one ^ other) >> 1 & halves)

    chooses = [operator.itemgetter(*picked(width, wide, part)) for part in (0.25, 0.75)]
    result = []
    for upper, lower in zip(picked(height, high, 0.25), picked(height, high, 0.75)):
        above, below = (average(*(packed(rows[number], choose) for choose in chooses)) for number in (upper, lower))
        result.append(average(above, below).to_bytes(4 * width, "little"))
    return b"".join(result)


class XServer:
    """A connection to an X server through the library that programs on X11 use for it. One thread for each."""

    def __init__(self) -> None:
        import ctypes as c

        self.c = c
        window, number, pointer, whole = c.c_ulong, c.c_int, c.c_void_p, c.c_long
        numbers, windows = c.POINTER(c.c_int), c.POINTER(c.c_ulong)

        class Image(c.Structure):
            _fields_ = [
                ("sizes", c.c_int * 4),
                ("data", c.c_void_p),
                ("orders", c.c_int * 5),
                ("bytes_per_line", c.c_int),
                ("bits_per_pixel", c.c_int),
            ]

        class Keyboard(c.Structure):
            _fields_ = [("groups", c.c_ubyte * 2), ("more", c.c_ushort * 2), ("modifiers", c.c_ubyte * 12)]

        self.Image, self.Keyboard = Image, Keyboard
        self.library = self._load("libX11.so.6")
        types: Dict[str, Tuple[Any, ...]] = {
            "XInitThreads": (number,),
            "XOpenDisplay": (pointer, c.c_char_p),
            "XCloseDisplay": (number, pointer),
            "XConnectionNumber": (number, pointer),
            "XDefaultScreen": (number, pointer),
            "XDefaultRootWindow": (window, pointer),
            "XDefaultVisual": (pointer, pointer, number),
            "XDefaultColormap": (window, pointer, number),
            "XSync": (number, pointer, number),
            "XFree": (number, pointer),
            "XGetImage": (c.POINTER(Image), pointer, window) + (number,) * 2 + (c.c_uint,) * 2 + (window, number),
            "XDestroyImage": (number, c.POINTER(Image)),
            "XQueryPointer": (number, pointer, window, windows, windows) + (numbers,) * 4 + (c.POINTER(c.c_uint),),
            "XQueryKeymap": (number, pointer, c.c_char_p),
            "XQueryTree": (number, pointer, window, windows, windows, c.POINTER(windows), c.POINTER(c.c_uint)),
            "XGetGeometry": (number, pointer, window, windows) + (numbers,) * 6,
            "XTranslateCoordinates": (number, pointer, window, window, number, number, numbers, numbers, windows),
            "XGetWindowAttributes": (number, pointer, window, pointer),
            "XChangeWindowAttributes": (number, pointer, window, window, pointer),
            "XInternAtom": (window, pointer, c.c_char_p, number),
            "XGetWindowProperty": (
                *(number, pointer, window, window, whole, whole, number, window),
                *(windows, numbers, windows, windows, c.POINTER(pointer)),
            ),
            "XGetInputFocus": (number, pointer, windows, numbers),
            "XSetInputFocus": (number, pointer, window, number, window),
            "XRaiseWindow": (number, pointer, window),
            "XMapWindow": (number, pointer, window),
            "XUnmapWindow": (number, pointer, window),
            "XIconifyWindow": (number, pointer, window, number),
            "XSendEvent": (number, pointer, window, number, whole, pointer),
            "XKeysymToKeycode": (c.c_ubyte, pointer, window),
            "XDisplayKeycodes": (number, pointer, numbers, numbers),
            "XGetKeyboardMapping": (windows, pointer, c.c_ubyte, number, numbers),
            "XChangeKeyboardMapping": (number, pointer, number, number, windows, number),
            "XkbGetState": (number, pointer, c.c_uint, c.POINTER(Keyboard)),
            "XCreateSimpleWindow": (window, pointer, window) + (number,) * 5 + (window, window),
            "XMoveResizeWindow": (number, pointer, window) + (number,) * 4,
            "XSelectInput": (number, pointer, window, whole),
            "XPending": (number, pointer),
            "XNextEvent": (number, pointer, pointer),
            "XCreateGC": (pointer, pointer, window, window, pointer),
            "XSetForeground": (number, pointer, pointer, window),
            "XSetFont": (number, pointer, pointer, window),
            "XLoadQueryFont": (pointer, pointer, c.c_char_p),
            "XFillRectangle": (number, pointer, window, pointer) + (number,) * 4,
            "XFillArc": (number, pointer, window, pointer) + (number,) * 6,
            "XDrawString": (number, pointer, window, pointer, number, number, c.c_char_p, number),
            "XTextWidth": (number, pointer, c.c_char_p, number),
        }
        self._types(self.library, types)
        self.library.XInitThreads()
        # What is gone in the moment it is asked about, as windows are, would end the program without this.
        self._heed = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(lambda *_: 0)
        self.library.XSetErrorHandler(self._heed)
        self.display = self.library.XOpenDisplay(None)
        if not self.display:
            raise no_screen("none", "the X server does not let this program in")
        self.root = self.library.XDefaultRootWindow(self.display)
        self.screen = self.library.XDefaultScreen(self.display)
        self._atoms: Dict[str, int] = {}

    def _load(self, file: str) -> Any:
        try:
            return self.c.CDLL(file)
        except OSError:
            raise no_screen("tools", "%s is missing, which programs on X11 use" % file) from None

    @staticmethod
    def _types(library: Any, types: Dict[str, Tuple[Any, ...]]) -> None:
        for name, (gives, *takes) in types.items():
            function = getattr(library, name)
            function.restype, function.argtypes = gives, takes

    def call(self, name: str, *arguments: Any) -> Any:
        return getattr(self.library, name)(self.display, *arguments)

    def number(self) -> Any:
        return self.c.c_int()

    def atom(self, name: str) -> int:
        if name not in self._atoms:
            self._atoms[name] = self.call("XInternAtom", name.encode("ascii"), 0)
        return self._atoms[name]

    def about(self, window: int, name: str) -> Any:
        """What a window has under a name: a list of numbers, or bytes; nothing when it has none."""
        c = self.c
        kind, form, count, left, data = c.c_ulong(), c.c_int(), c.c_ulong(), c.c_ulong(), c.c_void_p()
        more = (c.byref(kind), c.byref(form), c.byref(count), c.byref(left), c.byref(data))
        if self.call("XGetWindowProperty", window, self.atom(name), 0, 65536, 0, 0, *more) or not data.value:
            return None
        try:
            if form.value == 32:  # which Xlib gives as numbers of the size of an address
                return list((c.c_ulong * count.value).from_address(data.value))
            return c.string_at(data, count.value * form.value // 8)
        finally:
            self.library.XFree(data)

    def place(self, window: int) -> Optional[Area]:
        """Where a window is on the screen; nothing when it has gone."""
        c, root = self.c, self.c.c_ulong()
        x, y, width, height, border, depth = (c.c_int() for _ in range(6))
        if not self.call("XGetGeometry", window, *map(c.byref, (root, x, y, width, height, border, depth))):
            return None
        self.call("XTranslateCoordinates", window, self.root, 0, 0, c.byref(x), c.byref(y), c.byref(root))
        return x.value, y.value, width.value, height.value

    def children(self, window: int) -> Tuple[int, List[int]]:
        """The window that one lies in, and those that lie in it, the lowest first."""
        c, root, parent, found = self.c, self.c.c_ulong(), self.c.c_ulong(), self.c.POINTER(self.c.c_ulong)()
        count = c.c_uint()
        more = (c.byref(root), c.byref(parent), c.byref(found), c.byref(count))
        if not self.call("XQueryTree", window, *more):
            return 0, []
        inside = [int(found[index]) for index in range(count.value)]
        if found:
            self.library.XFree(found)
        return parent.value, inside

    def shown(self, window: int) -> Tuple[bool, bool]:
        """Whether a window can be seen, and whether it is one that no window manager cares for, such as a menu."""
        attributes = (self.c.c_long * 32)()  # longer than what is written there
        if not self.call("XGetWindowAttributes", window, attributes):
            return False, False
        places = self.c.cast(attributes, self.c.POINTER(self.c.c_int))
        wide = self.c.sizeof(self.c.c_long) == 8
        return places[23 if wide else 17] == 2, bool(places[30 if wide else 21])


class X11Desktop(Desktop):
    def __init__(self) -> None:
        self.x = XServer()
        self.own: Set[int] = set()
        self._screens = self._library("libXinerama.so.1")
        self._tests = self._library("libXtst.so.6")
        c, events = self.x.c, [self.x.number() for _ in range(4)]
        if self._tests is None:
            self.missing = "libXtst.so.6 is missing, with which programs on X11 use the mouse and the keyboard"
        elif not self._tests.XTestQueryExtension(c.c_void_p(self.x.display), *map(c.byref, events)):
            self.missing = "the X server there has no XTEST, with which programs use the mouse and the keyboard"
        self._more = self._library("libXext.so.6")
        self._idling = self._idle_counter()
        self._put: Optional[Point] = None
        self._used = self._sent = 0.0  # when the person did something last, and when something last came from here
        self._held: Set[int] = set()  # the numbers of keys that we hold
        self._pressed = 0  # buttons
        self._written: Dict[int, int] = {}  # symbols that no key has, and the unused key that got each of them
        self._free: List[int] = []
        self._locked: Tuple[float, bool] = 0.0, False

    def _library(self, file: str) -> Any:
        try:
            return self.x.c.CDLL(file)
        except OSError:
            return None

    def trouble(self) -> Optional[RpcError]:
        at, locked = self._locked
        if time.monotonic() - at > 1.0:
            locked = session_is_locked()
            self._locked = time.monotonic(), locked
        return no_screen("locked", "the screen is locked") if locked else None

    # Seeing ---------------------------------------------------------------------------------------------
    def monitors(self) -> List[Area]:
        c, count = self.x.c, self.x.number()
        if self._screens is not None:
            self._screens.XineramaQueryScreens.restype = c.c_void_p
            found = self._screens.XineramaQueryScreens(c.c_void_p(self.x.display), c.byref(count))
            if found:
                rows = struct.iter_unpack("ihhhh", c.string_at(found, 12 * count.value))
                areas = [(left, top, width, height) for _, left, top, width, height in rows]
                self.x.library.XFree(found)
                return areas
        whole = self.x.place(self.x.root)
        if whole is None:
            raise no_screen("failed", "the X server does not say how large the screen is")
        return [whole]

    def _described(self, window: int, front: int, menu: bool = False) -> Optional[Window]:
        area = self.x.place(window)
        if area is None or area[2] <= 2 or area[3] <= 2:
            return None
        title = self.x.about(window, "_NET_WM_NAME") or self.x.about(window, "WM_NAME") or b""
        process = (self.x.about(window, "_NET_WM_PID") or [0])[0]
        edges = self.x.about(window, "_NET_FRAME_EXTENTS") if not menu else None  # left, right, top, bottom
        if isinstance(edges, list) and len(edges) == 4:
            left, right, top, bottom = edges
            area = area[0] - left, area[1] - top, area[2] + left + right, area[3] + top + bottom
        try:
            program = Path("/proc/%d/comm" % process).read_text(encoding="utf-8").strip() if process else ""
        except (OSError, ValueError):
            program = ""
        if not program:
            names = self.x.about(window, "WM_CLASS") or b""
            program = names.strip(b"\0").rpartition(b"\0")[2].decode("latin-1") if isinstance(names, bytes) else ""
        kinds = self.x.about(window, "_NET_WM_WINDOW_TYPE") or []
        part = ""
        for kind, called in (("DESKTOP", "desktop"), ("DOCK", "panel")):
            if isinstance(kinds, list) and self.x.atom("_NET_WM_WINDOW_TYPE_" + kind) in kinds:
                part = called
        name = title.decode("utf-8", "replace") if isinstance(title, bytes) else ""
        return Window("x11:%#x" % window, name, program, area, process, window == front, part)

    def _in_front(self) -> int:
        active = self.x.about(self.x.root, "_NET_ACTIVE_WINDOW")
        if active:
            return int(active[0])
        focus, how = self.x.c.c_ulong(), self.x.number()  # without a window manager
        self.x.call("XGetInputFocus", self.x.c.byref(focus), self.x.c.byref(how))
        return int(focus.value)

    def _top(self, window: int) -> int:
        """What a window manager has put around a window, or the window."""
        for _ in range(16):
            parent, _ = self.x.children(window)
            if parent in (0, self.x.root):
                break
            window = parent
        return window

    def _visible(self, window: int) -> bool:
        """Not minimized, and not on another of several desktops."""
        states = self.x.about(window, "_NET_WM_STATE") or []
        here, now = self.x.about(window, "_NET_WM_DESKTOP"), self.x.about(self.x.root, "_NET_CURRENT_DESKTOP")
        elsewhere = bool(here and now) and here[0] not in (now[0], 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF)
        return self.x.atom("_NET_WM_STATE_HIDDEN") not in states and not elsewhere

    def windows(self) -> List[Window]:
        managed = self.x.about(self.x.root, "_NET_CLIENT_LIST")
        frames = {self._top(window): window for window in managed or []}
        front, found = self._in_front(), []
        for top in reversed(self.x.children(self.x.root)[1]):
            seen, alone = self.x.shown(top)
            if top in self.own or not seen or (managed is not None and top not in frames and not alone):
                continue
            window = frames.get(top, top)
            described = self._described(window, front, alone) if top not in frames or self._visible(window) else None
            if described is not None:
                found.append(described)
        return found

    def front(self) -> Optional[Window]:
        window = self._in_front()
        return self._described(window, window) if window > 1 else None

    def grab(self, area: Area, width: int, height: int) -> bytes:
        image = self.x.call("XGetImage", self.x.root, *area, 0xFFFFFFFFFFFFFFFF, 2)  # ZPixmap
        if not image:
            raise self.trouble() or no_screen("failed", "the X server gave no picture")
        try:
            line, bits = image.contents.bytes_per_line, image.contents.bits_per_pixel
            if bits != 32:
                raise no_screen("failed", "a screen with %d bits for a pixel is not known here" % bits)
            raw = self.x.c.string_at(image.contents.data, line * area[3])
        finally:
            self.x.library.XDestroyImage(image)
        if line == 4 * width and area[3] == height:
            return bytes(raw)
        return resized(raw, line, (area[2], area[3]), (width, height))

    # The person -----------------------------------------------------------------------------------------
    def _pointer(self) -> Tuple[Point, int]:
        c, values = self.x.c, [self.x.number() for _ in range(4)]
        root, child, mask = c.c_ulong(), c.c_ulong(), c.c_uint()
        self.x.call("XQueryPointer", self.x.root, *map(c.byref, (root, child, *values, mask)))
        return (values[0].value, values[1].value), mask.value >> 8 & 0x7  # the first three buttons

    def pointer(self) -> Optional[Point]:
        return self._pointer()[0]

    def begin(self) -> None:
        self._put = self.pointer()

    def _idle_counter(self) -> Optional[int]:
        """The number of the counter by which an X server says for how long nobody has used anything, us included."""
        c, display = self.x.c, self.x.c.c_void_p(self.x.display)
        one, other = self.x.number(), self.x.number()
        if self._more is None or not self._more.XSyncQueryExtension(display, c.byref(one), c.byref(other)):
            return None
        self._more.XSyncInitialize(display, c.byref(one), c.byref(other))  # says which version it speaks
        self._more.XSyncListSystemCounters.restype = c.POINTER(
            c.c_long * 3 if c.sizeof(c.c_long) == 8 else c.c_long * 4
        )
        listed = self._more.XSyncListSystemCounters(display, c.byref(one))
        found = [row[1] for row in listed[: one.value] if c.string_at(row[0]) == b"IDLETIME"] if listed else []
        if listed:
            self._more.XSyncFreeSystemCounterList(listed)
        return found[0] if found else None

    def used(self) -> float:
        c, now, count = self.x.c, time.monotonic(), (self.x.c.c_uint * 2)()  # the upper half of the number, the lower
        if self._idling is not None and self._more.XSyncQueryCounter(
            c.c_void_p(self.x.display), c.c_ulong(self._idling), c.byref(count)
        ):
            last = now - (count[0] * 2.0**32 + count[1]) / 1000.0
            if last > self._sent + 0.06:
                self._used = max(self._used, last)
        elif self._put is None:  # it is seen by what moves, or is held down
            self._put = self.pointer()
            time.sleep(0.1)
        at, buttons = self._pointer()
        self._put = self._put or at
        keys = self.x.c.create_string_buffer(32)
        self.x.call("XQueryKeymap", keys)
        down = {8 * index + bit for index, byte in enumerate(keys.raw) for bit in range(8) if byte >> bit & 1}
        if at != self._put or buttons & ~self._pressed or down - self._held:
            self._used, self._put = time.monotonic(), at
        return self._used

    # Moves and keys -------------------------------------------------------------------------------------
    def _send(self) -> None:
        self.x.call("XSync", 0)
        self._sent = time.monotonic()

    def _fake(self, name: str, *arguments: int) -> None:
        c = self.x.c
        getattr(self._tests, name)(c.c_void_p(self.x.display), *map(c.c_int, arguments), c.c_ulong(0))

    def move(self, x: int, y: int) -> None:
        self._fake("XTestFakeMotionEvent", -1, x, y)
        self._send()
        self._put = self.pointer()

    def button(self, name: str, down: bool) -> None:
        number = {"left": 1, "middle": 2, "right": 3}[name]
        self._pressed = self._pressed | 1 << number - 1 if down else self._pressed & ~(1 << number - 1)
        self._fake("XTestFakeButtonEvent", number, int(down))
        self._send()

    def wheel(self, across: int, down: int) -> None:
        for turn, buttons in ((down, (4, 5)), (across, (6, 7))):
            if turn:
                for state in (1, 0):
                    self._fake("XTestFakeButtonEvent", buttons[turn > 0], state)
        self._send()

    def _key(self, number: int, down: bool) -> None:
        self._held = self._held | {number} if down else self._held - {number}
        self._fake("XTestFakeKeyEvent", number, int(down))

    def keys(self, names: List[str], down: bool) -> None:
        for name in names:
            symbol = _SYMBOLS[name]
            other = 0xFFEA if name == "altgr" else symbol  # what it is on a keyboard where it does nothing else
            number = self.x.call("XKeysymToKeycode", symbol) or self.x.call("XKeysymToKeycode", other)
            self._key(number or self._given([symbol])[symbol], down)
        self._send()

    def _given(self, symbols: List[int]) -> Dict[int, int]:
        """Symbols that no key has get unused keys, so that any text can be typed. The programs hear of it, and need a
        moment for that."""
        new = [symbol for symbol in dict.fromkeys(symbols) if symbol not in self._written]
        if new:
            if not self._free and not self._written:
                self._free = [number for number, row in self._map().items() if not any(row)]
            while len(self._free) < len(new) and self._written:
                self._free.append(self._written.pop(next(iter(self._written))))
            if len(self._free) < len(new):
                raise no_screen("failed", "the keyboard there has no unused key for a letter")
            for symbol in new:
                number = self._written[symbol] = self._free.pop()
                row = (self.x.c.c_ulong * 4)(*[symbol] * 4)
                self.x.call("XChangeKeyboardMapping", number, 4, row, 1)
            self.x.call("XSync", 0)
            time.sleep(0.06)
        return self._written

    def _map(self) -> Dict[int, List[int]]:
        """What each key gives: plain and with Shift, for the first layout, then for the second."""
        c, first, last, each = self.x.c, self.x.number(), self.x.number(), self.x.number()
        self.x.call("XDisplayKeycodes", c.byref(first), c.byref(last))
        count = last.value - first.value + 1
        found = self.x.call("XGetKeyboardMapping", first.value, count, c.byref(each))
        wide = each.value
        rows = {
            first.value + index: [int(symbol) for symbol in found[index * wide : (index + 1) * wide]]
            for index in range(count)
        }
        self.x.library.XFree(found)
        return rows

    def write(self, text: str) -> None:
        state = self.x.Keyboard()
        self.x.call("XkbGetState", 0x0100, self.x.c.byref(state))
        layout, capitals = state.groups[0], state.modifiers[3] & 2
        places: Dict[int, Tuple[int, bool]] = {}
        if layout < 2:
            for number, row in self._map().items():
                for shift, symbol in enumerate(row[2 * layout : 2 * layout + 2]):
                    if symbol and number not in self._written.values():
                        places.setdefault(symbol, (number, bool(shift)))
        symbols = [ord(char) if ord(char) < 0x100 else 0x01000000 | ord(char) for char in text]
        given = self._given([symbol for symbol in symbols if symbol not in places])
        shift, lock = (self.x.call("XKeysymToKeycode", _SYMBOLS[name]) for name in ("shift", "capslock"))
        locks = [(lock, down) for down in (True, False) if capitals]  # programs make capitals of all letters then
        for key, down in locks:
            self._key(key, down)
        for symbol in symbols:
            number, shifted = places.get(symbol) or (given[symbol], False)
            for key, down in ((shift, True), (number, True), (number, False), (shift, False)):
                if key != shift or shifted:
                    self._key(key, down)
        for key, down in locks:
            self._key(key, down)
        self._send()

    def leave(self) -> None:
        for number in self._written.values():
            self.x.call("XChangeKeyboardMapping", number, 4, (self.x.c.c_ulong * 4)(), 1)
        self._written.clear()
        self.x.call("XSync", 0)

    # Windows --------------------------------------------------------------------------------------------
    def _tell(self, window: int, what: str, *values: int) -> None:
        """Ask the window manager for something."""
        c = self.x.c
        event = (c.c_long * 24)()
        c.cast(event, c.POINTER(c.c_int))[0] = 33  # ClientMessage
        event[4], event[5] = window, self.x.atom(what)
        c.cast(c.byref(event, 6 * c.sizeof(c.c_long)), c.POINTER(c.c_int))[0] = 32
        for index, value in enumerate(values):
            event[7 + index] = value
        self.x.call("XSendEvent", self.x.root, 0, 0x00180000, event)  # to whoever manages the windows
        self.x.call("XSync", 0)

    def arrange(self, window: Window, action: str) -> bool:
        number = int(window.id[4:], 16)
        if action == "minimize":
            self.x.call("XIconifyWindow", number, self.x.screen)
        if action in ("maximize", "restore"):
            both = [self.x.atom("_NET_WM_STATE_MAXIMIZED_" + way) for way in ("VERT", "HORZ")]
            self._tell(number, "_NET_WM_STATE", int(action == "maximize"), *both, 2)
        if action == "activate":
            if self.x.about(self.x.root, "_NET_SUPPORTED"):
                self._tell(number, "_NET_ACTIVE_WINDOW", 2, 0, 0)
            else:  # nobody manages the windows here
                self.x.call("XRaiseWindow", number)
                self.x.call("XSetInputFocus", number, 2, 0)
        until = time.monotonic() + 1.0
        while action == "activate" and self._in_front() != number:
            if time.monotonic() > until:
                return False
            time.sleep(0.02)
        self.x.call("XSync", 0)
        return True


class X11Sign(Sign):
    """A small window that no window manager moves. X has no way to leave it out of the pictures."""

    def __init__(self, desktop: "Union[X11Desktop, WaylandDesktop]"):
        super().__init__()
        self.desktop = desktop
        self._wanted: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._up = threading.Event()
        self._area: Area = (0, 0, 0, 0)

    def show(self, who: str, right: str) -> bool:
        does = "uses the mouse and the keyboard" if right == "control" else "sees this screen"
        return self._say("%s %s" % (who, does), 0xE83C3C if right == "control" else 0xFFB000, SIGN_STAYS)

    def ended(self, who: str) -> None:
        self._say("Stopped: %s sees and does nothing here any more" % who, 0x60C060, 4.0)

    def hide(self) -> None:
        self._wanted.put(("hide", None))

    def make_way(self, places: List[Point]) -> None:
        left, top, width, height = self._area
        if self._up.is_set() and any(_within((left - 8, top - 8, width + 16, height + 16), *one) for one in places):
            self._up.clear()
            self._wanted.put(("move", None))
            self._up.wait(2.0)

    def _say(self, *says: Any) -> bool:
        self._up.clear()
        self._wanted.put(("say", says))
        return self._up.wait(3.0)

    def run(self) -> None:
        x = XServer()  # of its own, as this is another thread
        c, events = x.c, (x.c.c_long * 24)()
        window = x.call("XCreateSimpleWindow", x.root, 0, 0, 10, 10, 0, 0, 0x242428)
        self.desktop.own.add(window)
        attributes = (c.c_long * 16)()
        # The place of override_redirect among them: no window manager is to put a frame around it.
        c.cast(attributes, c.POINTER(c.c_int))[22 if c.sizeof(c.c_long) == 8 else 12] = 1
        x.call("XChangeWindowAttributes", window, 1 << 9, attributes)
        x.call(
            "XSelectInput", window, 1 << 2 | 1 << 15 | 1 << 16
        )  # pressed buttons, what has to be painted, what covers
        pen = x.call("XCreateGC", window, 0, None)
        font = x.call("XLoadQueryFont", b"9x15") or x.call("XLoadQueryFont", b"fixed")
        if font:
            x.call("XSetFont", pen, c.cast(font, c.POINTER(c.c_ulong))[1])
        says, until, low, shown = ("", 0, 0.0), 0.0, False, False

        def wide(text: bytes) -> int:
            return int(x.library.XTextWidth(font, text, len(text))) if font else 9 * len(text)

        def paint() -> None:
            text = self._letters(says[0])
            width, height = self._area[2:]
            for colour, name, *more in (
                (0x242428, "XFillRectangle", 0, 0, width, height),
                (says[1], "XFillArc", 12, height // 2 - 5, 11, 11, 0, 360 * 64),
                (0xF0F0F0, "XFillRectangle", width - 66, 5, 60, height - 10),
            ):
                x.call("XSetForeground", pen, colour)
                x.call(name, window, pen, *more)
            x.call("XSetForeground", pen, 0xFFFFFF)
            x.call("XDrawString", window, pen, 32, height // 2 + 5, text, len(text))
            x.call("XSetForeground", pen, 0x202020)
            x.call("XDrawString", window, pen, width - 36 - wide(b"Stop") // 2, height // 2 + 5, b"Stop", 4)

        while not self._closed.is_set():
            try:
                what, value = self._wanted.get(timeout=0.05)
            except queue.Empty:
                what, value = "", None
            if what == "say":
                says, until = value, time.monotonic() + value[2]
            low = not low if what == "move" else low
            if what in ("say", "move"):
                monitor, text = self.desktop_area(x), self._letters(says[0])
                width = min(wide(text) + 112, monitor[2])
                left, top = monitor[0] + (monitor[2] - width) // 2, monitor[1] + (monitor[3] - 90 if low else 8)
                self._area = (left, top, width, 32)
                x.call("XMoveResizeWindow", window, *self._area)
                x.call("XMapWindow", window)
                x.call("XRaiseWindow", window)
                paint()
                x.call("XSync", 0)
                shown = True
                self._up.set()
            if shown and (what == "hide" or time.monotonic() > until):
                x.call("XUnmapWindow", window)
                x.call("XSync", 0)
                shown = False
            while x.call("XPending"):
                x.call("XNextEvent", events)
                kind = c.cast(events, c.POINTER(c.c_int))[0]
                if kind == 12:  # Expose
                    paint()
                elif kind == 15 and shown:  # VisibilityNotify: something is on top of it now
                    x.call("XRaiseWindow", window)
                elif kind == 4 and c.c_int.from_buffer(events, 8 * c.sizeof(c.c_long)).value > self._area[2] - 70:
                    self.pressed()  # ButtonPress; its place in the window comes after eight long words
        x.call("XCloseDisplay")

    @staticmethod
    def desktop_area(x: XServer) -> Area:
        return x.place(x.root) or (0, 0, 800, 600)

    @staticmethod
    def _letters(text: str) -> bytes:
        """The fonts of the X server itself have only the letters of Latin-1."""
        return text.encode("latin-1", "replace")


# On Wayland --------------------------------------------------------------------------------------------------
class WaylandDesktop(Desktop):
    """Wayland gives no program the screen, the windows, the mouse or the keys of others. Some desktops, such as Sway
    and Hyprland, let the program `grim` make pictures, and that is all there is."""

    missing = "Wayland lets no program use the mouse and the keyboard for others: that needs a session on X11"
    no_pictures = (
        "this desktop runs on Wayland, which shows the screen to no program by itself. With the program grim it can be "
        "seen on Sway, Hyprland and their like. GNOME and KDE need a session on X11, where they still have one"
    )

    def __init__(self) -> None:
        self.own: Set[int] = set()
        self._whole: Tuple[float, Area] = -1e9, (0, 0, 0, 0)

    def trouble(self) -> Optional[RpcError]:
        return no_screen("locked", "the screen is locked") if session_is_locked() else None

    def monitors(self) -> List[Area]:
        if time.monotonic() - self._whole[0] > 10.0:  # all of them in one picture, and how large that is
            width, height, _ = self._picture("-s", "1")
            self._whole = time.monotonic(), (0, 0, width, height)
        return [self._whole[1]]

    def grab(self, area: Area, width: int, height: int) -> bytes:
        scale = max(width / area[2], height / area[3])
        wide, high, rgb = self._picture("-g", "%d,%d %dx%d" % area, "-s", "%.6f" % scale)
        raw = bytearray(4 * wide * high)
        raw[0::4], raw[1::4], raw[2::4] = rgb[2::3], rgb[1::3], rgb[0::3]
        return resized(bytes(raw), 4 * wide, (wide, high), (width, height))

    @staticmethod
    def _picture(*arguments: str) -> Tuple[int, int, bytes]:
        """Width, height, and red, green and blue of each pixel."""
        out = subprocess.PIPE
        try:
            done = subprocess.run(
                ["grim", "-t", "ppm", *arguments, "-"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, timeout=15
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise no_screen("failed", "grim: %s" % exc) from None
        head = re.match(rb"P6\s+(\d+)\s+(\d+)\s+255\s", done.stdout)
        if not head or len(done.stdout) - head.end() != 3 * int(head.group(1)) * int(head.group(2)):
            raise no_screen("failed", "grim: %s" % clean(done.stderr.decode("utf-8", "replace"), 200))
        return int(head.group(1)), int(head.group(2)), done.stdout[head.end() :]


# On macOS --------------------------------------------------------------------------------------------------
_MAC_KEYS = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14,
    "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27,
    "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "enter": 36, "l": 37, "j": 38, "'": 39,
    "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50,
    "backspace": 51, "esc": 53, "win": 55, "shift": 56, "capslock": 57, "alt": 58, "ctrl": 59, "altgr": 61,
    "decimal": 65, "multiply": 67, "add": 69, "divide": 75, "numpadenter": 76, "subtract": 78, "f5": 96, "f6": 97,
    "f7": 98, "f3": 99, "f8": 100, "f9": 101, "f11": 103, "f10": 109, "f12": 111, "insert": 114, "home": 115,
    "pageup": 116, "delete": 117, "f4": 118, "end": 119, "f2": 120, "pagedown": 121, "f1": 122, "left": 123,
    "right": 124, "down": 125, "up": 126, "volumeup": 72, "volumedown": 73, "volumemute": 74,
}  # fmt: skip
_MAC_KEYS.update({"numpad%d" % number: 82 + number + (number > 7) for number in range(10)})
_MAC_HELD = {
    "shift": 1 << 17,
    "ctrl": 1 << 18,
    "alt": 1 << 19,
    "altgr": 1 << 19,
    "win": 1 << 20,
}  # as events tell of them


def mac_console() -> Optional[RpcError]:
    """Why the user of this program does not see a screen of this Mac now, if that is so."""
    code, words = _call("ioreg", "-n", "Root", "-d1", "-a")
    try:
        users = plistlib.loads(words.encode("utf-8")).get("IOConsoleUsers", []) if not code else []
    except Exception:  # of a parser, whatever it is
        users = []
    at_screen = [user for user in users if user.get("kCGSSessionOnConsoleKey")]
    if not at_screen or not at_screen[0].get("kCGSessionLoginDoneKey", True):
        return no_screen("nobody", "nobody is signed in at the screen")
    if at_screen[0].get("kCGSSessionUserNameKey") != _user():
        return no_screen("other", "another user is signed in at the screen")
    return no_screen("locked", "the screen is locked") if at_screen[0].get("CGSSessionScreenIsLocked") else None


def read_bmp(data: bytes) -> Tuple[int, int, bytes]:
    """Width, height, and four bytes for each pixel, the upper left one first."""
    begin, _, width, height, _, bits = struct.unpack_from("<IIiiHH", data, 10)
    size, line = bits // 8, (bits * width + 31) // 32 * 4
    if data[:2] != b"BM" or size not in (3, 4):
        raise no_screen("failed", "the picture came in a form that is not known here")
    rows = [data[begin + line * number : begin + line * number + size * width] for number in range(abs(height))]
    whole, made = b"".join(rows[::-1] if height > 0 else rows), bytearray(4 * width * abs(height))
    made[0::4], made[1::4], made[2::4] = whole[0::size], whole[1::size], whole[2::size]
    return width, abs(height), bytes(made)


class MacDesktop(Desktop):
    """By what comes with macOS: its programs screencapture and sips, and CoreGraphics. Places are points, as macOS
    counts them, so one of a Retina screen has four pixels."""

    settings = "System Settings > Privacy & Security > %s, for the program in which this one was started"

    def __init__(self) -> None:
        import ctypes as c

        self.c = c

        class Place(c.Structure):
            _fields_ = [("x", c.c_double), ("y", c.c_double)]

        class Box(c.Structure):
            _fields_ = [("x", c.c_double), ("y", c.c_double), ("width", c.c_double), ("height", c.c_double)]

        self.Place, self.Box = Place, Box
        self.system = c.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        thing, small, size = c.c_void_p, c.c_uint32, c.c_long
        types: Dict[str, Tuple[Any, ...]] = {
            "CGGetActiveDisplayList": (c.c_int32, small, c.POINTER(small), c.POINTER(small)),
            "CGDisplayBounds": (Box, small),
            "CGMainDisplayID": (small,),
            "CGEventCreate": (thing, thing),
            "CGEventGetLocation": (Place, thing),
            "CGEventCreateMouseEvent": (thing, thing, small, Place, small),
            "CGEventSetIntegerValueField": (None, thing, small, c.c_int64),
            "CGEventSetFlags": (None, thing, c.c_uint64),
            "CGEventCreateKeyboardEvent": (thing, thing, c.c_uint16, c.c_bool),
            "CGEventKeyboardSetUnicodeString": (None, thing, c.c_ulong, thing),
            "CGEventCreateScrollWheelEvent2": (thing, thing, small, small, c.c_int32, c.c_int32, c.c_int32),
            "CGEventPost": (None, small, thing),
            "CGEventSourceSecondsSinceLastEventType": (c.c_double, c.c_int32, small),
            "CGPreflightScreenCaptureAccess": (c.c_bool,),
            "CGRequestScreenCaptureAccess": (c.c_bool,),
            "AXIsProcessTrusted": (c.c_ubyte,),
            "CGWindowListCopyWindowInfo": (thing, small, small),
            "CGRectMakeWithDictionaryRepresentation": (c.c_bool, thing, c.POINTER(Box)),
            "CFArrayGetCount": (size, thing),
            "CFArrayGetValueAtIndex": (thing, thing, size),
            "CFDictionaryGetValue": (thing, thing, thing),
            "CFStringGetCString": (c.c_bool, thing, c.c_char_p, size, small),
            "CFNumberGetValue": (c.c_bool, thing, size, thing),
            "CFRelease": (None, thing),
        }
        XServer._types(self.system, types)
        if not self.system.AXIsProcessTrusted():
            self.missing, self.lacks = self.settings % "Accessibility", "permission"
        self._sent, self._used = 0.0, 0.0
        self._put: Optional[Point] = None
        self._flags = 0  # of the keys that are held
        self._button = ""
        self._last: Tuple[float, Point, int] = 0.0, (0, 0), 0  # the last press: when, where, and which of a row

    def trouble(self) -> Optional[RpcError]:
        trouble = mac_console()
        if trouble is None and not self.system.CGPreflightScreenCaptureAccess():
            self.system.CGRequestScreenCaptureAccess()  # so that the settings have this program in their list
            return no_screen("permission", self.settings % "Screen & System Audio Recording")
        return trouble

    # Seeing ---------------------------------------------------------------------------------------------
    def monitors(self) -> List[Area]:
        numbers, count = (self.c.c_uint32 * 16)(), self.c.c_uint32()
        self.system.CGGetActiveDisplayList(16, numbers, self.c.byref(count))
        main = self.system.CGMainDisplayID()
        found = sorted(numbers[: count.value], key=lambda number: number != main)
        if not found:
            raise no_screen("none", "this Mac has no screen now")
        return [self._area(self.system.CGDisplayBounds(number)) for number in found]

    @staticmethod
    def _area(box: Any) -> Area:
        return int(box.x), int(box.y), int(box.width), int(box.height)

    def windows(self) -> List[Window]:
        c, system, found = self.c, self.system, []
        listed = system.CGWindowListCopyWindowInfo(1 | 16, 0)  # those on the screen, without the desktop itself
        if not listed:
            return []

        def value(row: Any, name: str) -> Any:
            return system.CFDictionaryGetValue(row, c.c_void_p.in_dll(system, name))

        def text(row: Any, name: str) -> str:
            there, buffer = value(row, name), c.create_string_buffer(1024)
            good = there and system.CFStringGetCString(there, buffer, 1024, 0x08000100)  # UTF-8
            return buffer.value.decode("utf-8", "replace") if good else ""

        def number(row: Any, name: str) -> int:
            there, whole = value(row, name), c.c_int64()
            return whole.value if there and system.CFNumberGetValue(there, 4, c.byref(whole)) else 0

        front = 0
        for index in range(system.CFArrayGetCount(listed)):
            row, box = system.CFArrayGetValueAtIndex(listed, index), self.Box()
            place = value(row, "kCGWindowBounds")
            if not place or not system.CGRectMakeWithDictionaryRepresentation(place, c.byref(box)):
                continue
            name, layer = "mac:%d" % number(row, "kCGWindowNumber"), number(row, "kCGWindowLayer")
            process, program = number(row, "kCGWindowOwnerPID"), text(row, "kCGWindowOwnerName")
            front += not layer
            first = not layer and front == 1  # they come from the front to the back
            part = "panel" if 0 < layer < 100 else ""  # the Dock and the menu bar; menus are higher
            if process != os.getpid():
                found.append(Window(name, text(row, "kCGWindowName"), program, self._area(box), process, first, part))
        system.CFRelease(listed)
        return found

    def grab(self, area: Area, width: int, height: int) -> bytes:
        with tempfile.TemporaryDirectory() as folder:  # and with it the picture goes at once
            seen, small = os.path.join(folder, "seen.png"), os.path.join(folder, "small.bmp")
            code, words = _call("screencapture", "-x", "-t", "png", "-R", "%d,%d,%d,%d" % area, seen)
            if not code and os.path.exists(seen):
                size = ("-z", str(height), str(width))
                code, words = _call("sips", *size, "-s", "format", "bmp", seen, "--out", small)
            if code or not os.path.exists(small):
                raise self.trouble() or no_screen("failed", clean(words, 200))
            wide, high, raw = read_bmp(Path(small).read_bytes())
        return resized(raw, 4 * wide, (wide, high), (width, height))

    # The person -----------------------------------------------------------------------------------------
    def pointer(self) -> Optional[Point]:
        event = self.system.CGEventCreate(None)
        place = self.system.CGEventGetLocation(event)
        self.system.CFRelease(event)
        return int(place.x), int(place.y)

    def begin(self) -> None:
        self._put = self.pointer()

    def used(self) -> float:
        now = time.monotonic()
        last = now - self.system.CGEventSourceSecondsSinceLastEventType(1, 0xFFFFFFFF)  # any event of the hardware
        if last > self._sent + 0.06:
            self._used, self._put = max(self._used, last), None
        elif self._put is not None and self.pointer() != self._put:
            self._used, self._put = now, None
        return self._used

    # Moves and keys -------------------------------------------------------------------------------------
    def _post(self, event: Any, flags: Optional[int] = None) -> None:
        self.system.CGEventSetFlags(event, self._flags if flags is None else flags)
        self.system.CGEventPost(0, event)
        self.system.CFRelease(event)
        self._sent = time.monotonic()

    def _mouse(self, kind: int, place: Point, button: int = 0, count: int = 0) -> None:
        event = self.system.CGEventCreateMouseEvent(None, kind, self.Place(*place), button)
        self.system.CGEventSetIntegerValueField(event, 1, count)  # the which click of a row it is
        self._post(event)

    def move(self, x: int, y: int) -> None:
        kind, button = {"left": (6, 0), "right": (7, 1), "middle": (27, 2)}.get(self._button, (5, 0))
        self._mouse(kind, (x, y), button)
        time.sleep(0.005)
        self._put = self.pointer()

    def button(self, name: str, down: bool) -> None:
        at, place, count = self._last
        here = self.pointer() or (0, 0)
        if down:
            row = time.monotonic() - at < self.twice() and abs(here[0] - place[0]) + abs(here[1] - place[1]) < 8
            count = count % 3 + 1 if row else 1
            self._last = time.monotonic(), here, count
        kinds, number = {"left": ((1, 2), 0), "right": ((3, 4), 1), "middle": ((25, 26), 2)}[name]
        self._button = name if down else ""
        self._mouse(kinds[0 if down else 1], here, number, count)

    def wheel(self, across: int, down: int) -> None:
        self._post(self.system.CGEventCreateScrollWheelEvent2(None, 1, 2, -3 * down, -3 * across, 0))  # in lines

    def keys(self, names: List[str], down: bool) -> None:
        for name in names:
            if name not in _MAC_KEYS:
                raise no_screen("failed", "a keyboard of a Mac has no key %s" % name)
            held = _MAC_HELD.get(name, 0)
            self._flags = self._flags | held if down else self._flags & ~held
            self._post(self.system.CGEventCreateKeyboardEvent(None, _MAC_KEYS[name], down))

    def write(self, text: str) -> None:
        units = text.encode("utf-16-le", "replace")
        for down in (True, False):
            event = self.system.CGEventCreateKeyboardEvent(None, 0, down)
            self.system.CGEventKeyboardSetUnicodeString(event, len(units) // 2, units)
            self._post(event, 0)

    def arrange(self, window: Window, action: str) -> bool:
        if action != "activate":
            raise no_screen("failed", "on macOS a window can only be brought to the front")
        code, _ = _call("osascript", "-e", 'tell application "%s" to activate' % re.sub(r'["\\]', "", window.program))
        time.sleep(0.3)
        front = self.front()
        return not code and front is not None and front.process == window.process


class TkSign(Sign):
    """By tkinter, which most Pythons have. It is in the pictures."""

    def __init__(self) -> None:
        super().__init__()
        self._wanted: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._up = threading.Event()
        self._area: Area = (0, 0, 0, 0)

    def show(self, who: str, right: str) -> bool:
        does = "uses the mouse and the keyboard" if right == "control" else "sees this screen"
        return self._say("%s %s" % (who, does), "#e83c3c" if right == "control" else "#ffb000", SIGN_STAYS)

    def ended(self, who: str) -> None:
        self._say("Stopped: %s sees and does nothing here any more" % who, "#60c060", 4.0)

    def hide(self) -> None:
        self._wanted.put(("hide", None))

    def make_way(self, places: List[Point]) -> None:
        left, top, width, height = self._area
        if self._up.is_set() and any(_within((left - 8, top - 8, width + 16, height + 16), *one) for one in places):
            self._up.clear()
            self._wanted.put(("move", None))
            self._up.wait(2.0)

    def _say(self, *says: Any) -> bool:
        self._up.clear()
        self._wanted.put(("say", says))
        return self._up.wait(5.0)

    def run(self) -> None:
        import tkinter

        root = tkinter.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        row = tkinter.Frame(root, background="#242428", padx=12, pady=6)
        row.pack()
        dot = tkinter.Label(row, text="\u25cf", background="#242428")
        words = tkinter.Label(row, background="#242428", foreground="white", padx=8)
        stop = tkinter.Label(row, text="Stop", background="#f0f0f0", foreground="#202020", padx=12, pady=2)
        for one in (dot, words, stop):
            one.pack(side="left")
        stop.bind("<Button-1>", lambda _: self.pressed())
        until, low = [0.0], [False]

        def place() -> None:
            root.update_idletasks()
            width, height = root.winfo_reqwidth(), root.winfo_reqheight()
            left = (root.winfo_screenwidth() - width) // 2
            top = root.winfo_screenheight() - height - 120 if low[0] else 36
            self._area = (left, top, width, height)
            root.geometry("+%d+%d" % (left, top))
            root.deiconify()
            root.lift()
            root.update()
            self._up.set()

        def look() -> None:
            while not self._wanted.empty():
                what, value = self._wanted.get()
                if what == "say":
                    words.configure(text=value[0])
                    dot.configure(foreground=value[1])
                    until[0] = time.monotonic() + value[2]
                low[0] = not low[0] if what == "move" else low[0]
                until[0] = 0.0 if what == "hide" else until[0]
                if what != "hide":
                    place()
            if time.monotonic() > until[0]:
                root.withdraw()
            if self._closed.is_set():
                root.destroy()
            else:
                root.after(50, look)

        look()
        root.mainloop()


# In the session of the person ------------------------------------------------------------------------------
def this_desktop() -> Tuple[Desktop, Sign]:
    """What this system has for all that. RpcError when it has nothing."""
    if sys.platform == "win32":
        windows = WindowsDesktop()
        return windows, WindowsSign(windows)
    system = _system()[0]
    if system == "macOS":
        try:
            import tkinter  # noqa: F401
        except ImportError:
            raise no_screen("sign", "tkinter is missing in this Python, which shows the sign") from None
        return MacDesktop(), TkSign()
    if system != "Linux":
        raise no_screen("none", "this program does not know how to reach the screen of this system")
    if os.environ.get("WAYLAND_DISPLAY"):
        wayland = WaylandDesktop()
        try:
            XServer().call("XCloseDisplay")  # programs for X11 are shown there, too, and the sign is one
        except RpcError as exc:
            raise no_screen("sign", "the sign needs Xwayland: %s" % exc.message) from None
        return wayland, X11Sign(wayland)
    desktop = X11Desktop()
    return desktop, X11Sign(desktop)


class Operator:
    """The helper: a process in the session of the person here that looks and acts for the program that has started it.
    It does one request after the other and keeps the sign up. It ends with that program, when nobody has needed it for
    a while, or when the person says stop."""

    def __init__(self, link: "Wire", desktop: Desktop, sign: Sign, folder: Path):
        self.link, self.desktop, self.sign, self.folder = link, desktop, sign, folder
        self._asked: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self._stopped, self._hushed, self._over = threading.Event(), threading.Event(), threading.Event()
        self._who, self._grants = "", set()  # type: str, Set[str]
        self._since = self._until = 0.0  # when the steps of a request began, and when they have to be done
        sign.pressed = self.stop

    def run(self) -> None:
        working = threading.Thread(target=self._work, daemon=True)
        working.start()
        threading.Thread(target=self._listen, daemon=True).start()
        self.sign.run()
        self._leave()
        working.join(3.0)  # it lets go of what it holds down
        self.desktop.leave()

    def _leave(self) -> None:
        self._over.set()
        self._asked.put(None)

    def _listen(self) -> None:
        try:
            while True:
                message = self.link.receive(HELPER_IDLE)
                if message.get("method") == "screen/end":
                    self._hushed.set()
                    self.sign.hide()
                else:
                    self._asked.put(message)
        except ConnectionError:
            self._leave()
            self.sign.close()

    def _work(self) -> None:
        calls = {"ping": lambda params: {}, "screen/look": self.look, "screen/act": self.act}
        while True:
            message = self._asked.get()
            if message is None:
                return
            self._hushed.clear()
            call = functools.partial(calls[str(message["method"])], message["params"])
            try:
                self.link.send(reply_to(message["id"], call))
            except (OSError, ValueError):
                return

    def stop(self) -> None:
        """The person here has said so. It holds for whoever was let look until now, also after a new start."""
        if self._stopped.is_set():
            return
        self._stopped.set()
        self.sign.ended(self._who)
        closing = threading.Timer(4.0, self.sign.close)
        closing.daemon = True
        closing.start()
        try:
            self.link.notify("stopped", grants=sorted(self._grants))
        except OSError:
            pass  # the program has gone: then the file is what is left
        keep_stopped(self.folder, sorted(self._grants))
        note(self.folder, "stop", "%s was stopped at the screen by the person here" % self._who)

    def _begin(self, params: Dict[str, Any], right: str) -> None:
        """Before anything is seen or done: may it be, can it be, and does the person see that it is."""
        grant = str(params.get("grant"))
        if self._stopped.is_set() and grant not in self._grants:
            raise RpcError(SCREEN_STOPPED, "another one was stopped here a moment ago", "anew")
        self._check()
        self._who = clean(params.get("by"), 80) or "Somebody"
        self._grants.add(grant)
        if not self.sign.show(self._who, right):
            raise no_screen("sign", "the sign that tells the person here cannot be shown")

    def _check(self) -> None:
        if self._stopped.is_set():
            raise RpcError(SCREEN_STOPPED, "the person at this machine has stopped this")
        trouble = self.desktop.trouble()
        if trouble is not None:
            raise trouble

    # Looking ---------------------------------------------------------------------------------------------
    def look(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._begin(params, "look")
        return self._picture(params)

    def _picture(self, params: Dict[str, Any]) -> Dict[str, Any]:
        monitors, windows = self.desktop.monitors(), self.desktop.windows()
        area, part = self._area(params, monitors, windows)
        scale = _number(params, "scale", 0.0, 0, 1)
        width, height = picture_size(area[2], area[3], scale, part)
        while True:
            raw = self.desktop.grab(area, width, height)
            self._check()  # it may have been locked in just this moment, and is black then
            kind, data = self._packed(width, height, raw)
            if len(data) <= PICTURE_BYTES:
                break
            less = min(0.9, (PICTURE_BYTES / len(data)) ** 0.5)  # its bytes go about with its pixels
            width, height = max(1, int(width * less)), max(1, int(height * less))
        return {
            "type": kind,
            "data": base64.b64encode(data).decode("ascii"),
            "width": width,
            "height": height,
            "area": list(area),
            "monitors": [list(monitor) for monitor in monitors],
            "pointer": list(self.desktop.pointer() or []),
            "windows": [asdict(window) for window in windows[:60]],
            "blank": raw == raw[:4] * (width * height),
            "at": time.time(),
        }

    def _packed(self, width: int, height: int, raw: bytes) -> Tuple[str, bytes]:
        """As PNG or as JPEG, whichever is shorter for this screen."""
        best = "image/png", png(width, height, _rgb(raw))
        for quality in (88, 70, 50):
            jpeg = self.desktop.jpeg(width, height, raw, quality)
            if jpeg and len(jpeg) < len(best[1]):
                best = "image/jpeg", jpeg
            if not jpeg or len(best[1]) <= PICTURE_BYTES:
                break
        return best

    @staticmethod
    def _area(params: Dict[str, Any], monitors: List[Area], windows: List[Window]) -> Tuple[Area, bool]:
        """What is asked for, as far as it is on the screen, and whether it is a part that somebody has chosen."""
        everything = _around(monitors)
        given, wanted, number = params.get("area"), params.get("window_id"), params.get("monitor")
        if given is not None:
            if not isinstance(given, list) or len(given) != 4 or not all(type(value) is int for value in given):
                raise RpcError(INVALID_PARAMS, "area is a list of four numbers: left, top, width and height")
            shown = _shared((given[0], given[1], given[2], given[3]), everything)
            if shown is None:
                raise RpcError(INVALID_PARAMS, "this place is not on the screen")
            return shown, True
        if wanted:
            window = next((one for one in windows if one.id == wanted), None)
            shown = _shared(window.area, everything) if window else None
            if shown is None:
                raise no_screen("window", "there is no such window now, or it is minimized")
            return shown, False
        if number == "all":
            return everything, False
        if number is not None:
            if type(number) is not int or not 0 <= number < len(monitors):
                raise RpcError(INVALID_PARAMS, 'monitor is a number from 0 to %d, or "all"' % (len(monitors) - 1))
            return monitors[number], False
        at = params.get("at")
        front = next((one.area for one in windows if one.front), monitors[0])
        return monitors[_monitor_of((at[0], at[1], 1, 1) if at else front, monitors)], False

    # Acting ----------------------------------------------------------------------------------------------
    def act(self, params: Dict[str, Any]) -> Dict[str, Any]:
        steps = read_steps(params.get("steps"))
        if self.desktop.missing:
            raise no_screen(self.desktop.lacks, self.desktop.missing)
        self._begin(params, "control")
        hands = Hands(self.desktop, self.sign, self._go_on)
        done, why, words, reason = 0, "", "", ""
        try:
            self._wait_for_quiet()
            self.desktop.begin()
            self._since = time.monotonic()
            self._until = self._since + STEPS_SECONDS
            for step in steps:
                hands.do(step, first=not done)
                done += 1
                hands.pause(0.05)
        except BrokenOff as exc:
            why, words = exc.why, exc.words
        except RpcError as exc:  # such as a screen that was locked meanwhile
            why, words, reason = "screen", exc.message, exc.reason
        finally:
            hands.let_go()
        result: Dict[str, Any] = {"done": done, "why": why, "words": words, "reason": reason, "typed": hands.typed}
        if params.get("look") is True and why not in ("stopped", "ended"):
            try:
                self._settle()
                result["picture"] = self._picture({"at": hands.last})
            except RpcError as exc:
                result.update(reason=exc.reason, words=words or exc.message)
                if exc.code == SCREEN_STOPPED:  # whoever goes for the button moves the mouse first
                    result["why"] = "stopped"
        return result

    def _go_on(self) -> None:
        if self._stopped.is_set():
            raise BrokenOff("stopped")
        if self._hushed.is_set() or self._over.is_set():
            raise BrokenOff("ended")
        if self.desktop.used() > self._since:
            raise BrokenOff("person")
        if time.monotonic() > self._until:
            raise BrokenOff("time")

    def _wait_for_quiet(self) -> None:
        """The person here comes first. While they use the mouse or the keyboard, nobody else does."""
        until = time.monotonic() + QUIET_WAIT
        while time.monotonic() - self.desktop.used() < QUIET:
            time.sleep(0.05)
            if self._stopped.is_set() or self._hushed.is_set() or self._over.is_set():
                raise BrokenOff("stopped" if self._stopped.is_set() else "ended")
            if time.monotonic() > until:
                raise BrokenOff("person")

    def _settle(self) -> None:
        """Until what the steps have set going is over, such as a window that opens: two looks in a row that see the
        same. A film never does, so not for long."""
        area = _around(self.desktop.monitors())
        size = max(1, area[2] // 6), max(1, area[3] // 6)
        before, until = b"", time.monotonic() + 1.5
        self._hushed.wait(0.12)
        while time.monotonic() < until:
            now = self.desktop.grab(area, *size)
            if now == before:
                return
            before = now
            self._hushed.wait(0.1)


def stopped_grants(folder: Path) -> List[str]:
    """Those whose use of the screen the person here has stopped. A hub that is let look again gets a new one."""
    found = read_json(folder / "screen.json").get("stopped")
    return [str(grant) for grant in found] if isinstance(found, list) else []


def keep_stopped(folder: Path, grants: List[str]) -> None:
    """The helper and the program both do this: one of them may have gone, or lack the right to write there."""
    kept = stopped_grants(folder)
    new = [grant for grant in grants if grant not in kept]
    if new:
        try:
            write_private(folder / "screen.json", json.dumps({"stopped": [*kept, *new][-50:]}))
        except OSError:
            pass


class _Remarks(io.TextIOBase):
    """What Python says of a mistake in the helper goes into a file: nobody sees its error output."""

    def __init__(self, path: Path):
        super().__init__()
        self._path = path

    def write(self, text: str) -> int:
        if text.strip():
            append(self._path, text.rstrip())
        return len(text)


def serve_screen(folder: Path, name: str = "") -> int:
    """`_screen FOLDER [NAME]`: the helper. It speaks through its standard input and output, or through pipes with this
    name when whoever has started it is in another session."""
    sys.stderr = _Remarks(folder / "helper.log")
    if sys.platform == "win32" and name:
        reading, writing = make_pipes(name)
    else:
        reading, writing = own_pipes()
    link = Pipes(reading, writing, "the program")
    try:
        desktop, sign = this_desktop()
    except RpcError as exc:
        link.notify("ready", pid=os.getpid(), reason=exc.reason, message=exc.message)
        return 1
    link.notify("ready", pid=os.getpid())
    Operator(link, desktop, sign, folder).run()
    return 0


# From the program ------------------------------------------------------------------------------------------
class Helper(Pipes):
    """The program's end of the pipes to the helper."""

    def __init__(self, reading: int, writing: int, process: "Optional[subprocess.Popen[bytes]]" = None):
        super().__init__(reading, writing, "the helper at the screen")
        self._pid, self._process = 0, process
        self._answers: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()

    def meet(self, stopped: Callable[[List[str]], None]) -> "Helper":
        """It says that it is there, or why it cannot do anything. stopped: called when the person here says stop, with
        the grants for which that holds."""
        ready = self.receive(HELPER_WAIT).get("params") or {}
        self._pid = int(ready.get("pid") or 0)
        if ready.get("reason"):
            self.close()
            raise no_screen(str(ready["reason"]), str(ready.get("message")))
        threading.Thread(target=self._listen, args=(stopped,), daemon=True).start()
        return self

    def _listen(self, stopped: Callable[[List[str]], None]) -> None:
        try:
            while True:
                message = self.receive(threading.TIMEOUT_MAX)
                if message.get("method") == "stopped":
                    stopped([str(grant) for grant in message["params"]["grants"]])
                else:
                    self._answers.put(message)
        except ConnectionError:
            self._answers.put(None)

    def ask(self, method: str, wait: float = ANSWER_SECONDS, **params: Any) -> Dict[str, Any]:
        number = self.request(method, **params)
        try:
            message = self._answers.get(timeout=wait)
        except queue.Empty:
            raise ConnectionError("%s was silent for %d s" % (self.place, wait)) from None
        if message is None:
            raise ConnectionError("%s has ended" % self.place)
        return self.result(message, number)

    def close(self) -> None:
        """It ends when there is nobody to ask it any more; one that hangs is ended."""
        if self._writes.acquire(timeout=1.0):
            writing, self._writing = self._writing, -1  # closed once: the number may soon be another file's
            try:
                if writing >= 0:
                    os.close(writing)
            finally:
                self._writes.release()
        if not self.over.wait(5.0) and self._pid:
            try:
                os.kill(self._pid, signal.SIGTERM)
            except OSError:
                pass
        if self._process is not None:
            try:
                self._process.wait(2.0)
            except subprocess.TimeoutExpired:
                pass


class Screen:
    """The way from this program to the screen. The helper is started when it is needed. Requests go to it one after
    the other: there is one mouse."""

    def __init__(self, folder: Path, program: Callable[[], str]):
        self.folder, self._program = folder, program
        self._turn, self._helper = threading.Lock(), None  # type: threading.Lock, Optional[Helper]
        self._stopped: Set[str] = set()  # grants. They are in a file as well, where it can be written
        self.tell: Callable[[List[str]], None] = lambda grants: None  # the hub, when the person here says stop

    def _is_stopped(self, grant: str) -> bool:
        return grant in self._stopped or grant in stopped_grants(self.folder)

    def _stop(self, grants: List[str]) -> None:
        self._stopped.update(grants)
        keep_stopped(self.folder, grants)
        self.tell(grants)

    def state(self) -> Dict[str, str]:
        """What can be done with the screen now: control, look or nothing, and why not more."""
        try:
            missing = self._look_for_it()
            return {"can": "look" if missing else "control", "reason": "tools" if missing else "", "words": missing}
        except RpcError as exc:
            return {"can": "", "reason": exc.reason, "words": exc.message}

    @staticmethod
    def _look_for_it() -> str:
        """RpcError when no picture could be had now. Gives what is missing to use the mouse and the keyboard."""
        if sys.platform == "win32":
            persons_session()
            return ""
        system = _system()[0]
        if system == "macOS":
            trouble = mac_console()
            if trouble is not None:
                raise trouble
            return ""
        if system == "Linux":
            found = desktop_environment()
            if not found:
                raise no_screen("none", "there is no desktop, or nobody is signed in to it")
            if session_is_locked():
                raise no_screen("locked", "the screen is locked")
            if found.get("WAYLAND_DISPLAY"):
                if not shutil.which("grim"):
                    raise no_screen("tools", WaylandDesktop.no_pictures)
                return WaylandDesktop.missing
            return ""
        raise no_screen("none", "this program does not know how to reach the screen of this system")

    def ask(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        grant = params.get("grant")
        if not isinstance(grant, str) or not re.fullmatch("[0-9a-zA-Z_-]{8,64}", grant):
            raise RpcError(INVALID_PARAMS, "grant is what the hub has made when its user allowed this")
        if not self._turn.acquire(timeout=20.0):
            raise RpcError(BUSY, "somebody else is at this screen")
        try:
            if self._is_stopped(grant):
                raise RpcError(SCREEN_STOPPED, "the person at this machine has stopped this")
            helper = self._ready()
            try:
                try:
                    return helper.ask(method, 2 * STEPS_SECONDS, **params)
                except RpcError as exc:
                    if exc.reason != "anew":
                        raise
                    # It was allowed once more before the helper that was stopped had gone.
                    self._drop()
                    return self._ready().ask(method, 2 * STEPS_SECONDS, **params)
            except ConnectionError as exc:
                self._drop()
                if self._is_stopped(grant):
                    raise RpcError(SCREEN_STOPPED, "the person at this machine has stopped this") from None
                raise RpcError(INTERNAL_ERROR, "the helper at the screen has ended: %s" % exc) from None
        except ConnectionError as exc:
            raise no_screen("start", "the helper at the screen did not start: %s" % exc) from None
        finally:
            self._turn.release()

    def _ready(self) -> Helper:
        """A helper that is there. One that nobody has needed for long may be leaving in this very moment, and steps are
        not to be sent twice: so it is asked first."""
        if self._helper is not None:
            try:
                self._helper.ask("ping", 5.0)
                return self._helper
            except (OSError, RpcError):
                self._drop()
        self._helper = self._start().meet(self._stop)
        return self._helper

    def _start(self) -> Helper:
        command = [sys.executable, "-I", self._program(), "_screen", str(self.folder)]
        options: Dict[str, Any] = {"cwd": str(self.folder)}
        if sys.platform == "win32":
            silent = Path(command[0]).with_name(Path(command[0]).name.replace("python.", "pythonw."))
            command[0] = str(silent) if silent.exists() else command[0]  # the one without a window
            if persons_session() != _own_session():
                return start_by_task(command, self.folder)
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            self._look_for_it()
            options["env"] = dict(os.environ, **desktop_environment())
        quiet = subprocess.DEVNULL
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=quiet, **options)
        assert process.stdin is not None and process.stdout is not None
        reading, writing = os.dup(process.stdout.fileno()), os.dup(process.stdin.fileno())
        process.stdout.close()
        process.stdin.close()
        return Helper(reading, writing, process)

    def _drop(self) -> None:
        helper, self._helper = self._helper, None
        if helper is not None:
            helper.close()

    def hush(self) -> None:
        """Break off what goes on, and take the sign away."""
        helper = self._helper
        if helper is not None and not helper.over.is_set():
            try:
                helper.notify("screen/end")
            except OSError:
                pass

    def close(self) -> None:
        self.hush()
        self._drop()


# ==========================================================================================================
# Answering a hub
# ==========================================================================================================
def reply_to(number: Any, call: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """The answer to a request: what the call gives, or why it gives nothing."""
    reply: Dict[str, Any] = {"jsonrpc": "2.0", "id": number}
    try:
        reply["result"] = call()
    except RpcError as exc:
        reply["error"] = {"code": exc.code, "message": exc.message}
        if exc.reason:
            reply["error"]["data"] = {"reason": exc.reason}
    except Exception as exc:  # one bad request must not end the others
        reply["error"] = {"code": INTERNAL_ERROR, "message": "%s: %s" % (type(exc).__name__, exc)}
    return reply


def serve_hub(link: Wire, machine: Machine, still_paired: Callable[[], bool] = lambda: True) -> str:
    """Answer the requests of a hub until it says goodbye: "revoked" or "replaced". ConnectionError when the
    connection breaks before."""
    gone, slots = threading.Event(), threading.BoundedSemaphore(MAX_REQUESTS)

    def call(method: str, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            raise RpcError(INVALID_REQUEST, "params is an object")
        if method != "ping" and not still_paired():
            raise RpcError(REVOKED, "the pairing was ended on that machine")
        return machine.answer(method, params, gone)

    def answer(number: Any, method: str, params: Any) -> None:
        reply = reply_to(number, functools.partial(call, method, params))
        try:
            link.send(reply)
        except (OSError, ValueError):
            pass  # the connection went first: the hub asks again when this machine is back

    def answer_and_free(number: Any, method: str, params: Any) -> None:
        try:
            answer(number, method, params)
        finally:
            slots.release()

    def stopped(grants: List[str]) -> None:
        try:
            link.notify("screen/stopped", grants=grants)
        except OSError:
            pass  # it hears of it when it asks again

    machine.screen.tell = stopped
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
        machine.screen.close()  # nobody looks any more


def own_pipes() -> Tuple[int, int]:
    """Our own copies of standard input and output. What else may print or read in this process gets nothing of the
    protocol."""
    reading, writing = os.dup(0), os.dup(1)
    nothing = os.open(os.devnull, os.O_RDWR)
    os.dup2(nothing, 0)
    os.dup2(nothing, 1)
    if sys.platform == "win32":
        for handle in (reading, writing):
            msvcrt.setmode(handle, os.O_BINARY)
    return reading, writing


def serve_pipes(mark: str) -> int:
    """`_pipes MARK`: what a hub starts here over ssh, after it has sent this file. There is nobody to pair with:
    whoever can log in may run commands anyway."""
    reading, writing = own_pipes()
    complete_path()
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
            link.hang_up()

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
                "with what it shows" % HUB_COMMAND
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
                number = link.request("pair/confirm")
                if not ear.hears(AT_ONCE):
                    self.person.say("Waiting for the yes on %s." % name)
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
        say("Looking for a computer that adds machines. On that computer run:  %s pair" % HUB_COMMAND)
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
                        "the computer could not be reached (%s). Run `%s pair` on it" % (said, HUB_COMMAND)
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
                "with --hub and its address" % HUB_COMMAND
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
            "there a screenshot of it:" % HUB_COMMAND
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
    screen = {
        "off": "Its agents do not see this screen.",
        "look": "Its agents may look at this screen when its user lets them (--screen).",
        "control": "Its agents may look at this screen, and use the mouse and the keyboard, when its user lets them.",
    }
    lines.append(screen[limits.at_the_screen])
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
    limits.add_argument(
        "--screen",
        choices=SCREEN_RIGHTS,
        help="what agents may do with the screen here, when their own user lets them: nothing, look at it, or also use "
        "the mouse and the keyboard",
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
    if arguments[:1] == ["_screen"] and len(arguments) in (2, 3):
        return serve_screen(Path(arguments[1]), *arguments[2:])
    args = _parser().parse_args(arguments)
    device = Device(hub=args.hub or "", name=args.name, bluetooth=args.bluetooth or "")
    running = device.folder / "running.lock"
    if args.read_only is not None or args.max_timeout is not None or args.screen is not None:
        limits = device.machine.limits
        if args.read_only is not None:
            limits.read_only = args.read_only
        if args.max_timeout is not None:
            limits.max_timeout = args.max_timeout
        if args.screen is not None:
            limits.screen = args.screen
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
