#!/usr/bin/env python3
"""machine-pilot-device: lets machine-pilot-mcp on another computer work on this machine.

    machine-pilot-device                  connect to the computer this machine is paired with; when it is
                                          not paired yet, find one on this network and pair by six digits
    machine-pilot-device pair mp1:...     pair with the line that computer shows (over a VPN, on a server)
    machine-pilot-device code             show a code to pair by: type it there, or give the agent there
                                          a screenshot of it
    machine-pilot-device status           what this machine is paired with and what it allows
    machine-pilot-device forget           erase the pairing

Started from the file it is `python3 machine_pilot_device.py ...`. It needs Python 3.8 or newer and
nothing else: Windows, macOS, Linux, Android in Termux, iPhone and iPad in iSH.

What pairing gives away: the paired computer can run any command here as the user who started this
program, as with an SSH key of its owner in ~/.ssh/authorized_keys. The owner of this machine can narrow
that with --no-run and --max-timeout; the other side cannot change them.

How it is kept safe:
  * This program only dials out and opens no port. The connection is TLS, and the certificate of the paired
    computer is pinned: another program in its place is refused.
  * Nobody becomes "the paired computer" without a yes given here. The six digits are confirmed on both
    machines; a pairing line and a code carry a one-time key that proves the same thing.
  * Every request is printed and written to ~/.machine-pilot/device/journal.log.

The protocol is described in docs/PROTOCOL.md of https://github.com/NjProVk/machine-pilot-mcp
"""
from __future__ import annotations

import sys

if __name__ == "__main__" and sys.path:
    # Started as a file, often from a downloads folder: a json.py lying next to it must not be imported.
    import os.path
    if os.path.abspath(sys.path[0] or ".") == os.path.dirname(os.path.abspath(__file__)):
        del sys.path[0]

import hashlib
import hmac
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import traceback
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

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

DEFAULT_PORT = 47900
MAX_LINE = 4 * 1024 * 1024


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
        (PORT, line.port.to_bytes(2, "big")), (FINGERPRINT, line.fingerprint), (KEY, line.key),
        (UNTIL, line.until.to_bytes(4, "big"))]


def pack_line(records: List[Record]) -> str:
    body = b"".join(bytes([kind, len(value)]) + value for kind, value in records)
    return LINE_PREFIX + b32encode(body + hashlib.sha256(body).digest()[:4])


def make_line(line: PairingLine) -> str:
    return pack_line(line_records(line))


def _unpack(text: str) -> List[Record]:
    if text[:len(LINE_PREFIX)].lower() != LINE_PREFIX:
        raise ValueError("no prefix")
    data = b32decode(text[len(LINE_PREFIX):])
    body, check = data[:-4], data[-4:]
    if len(check) != 4 or hashlib.sha256(body).digest()[:4] != check:
        raise ValueError("the check does not match")
    records, place = [], 0
    while place < len(body):
        kind, size = body[place], body[place + 1]
        value = body[place + 2:place + 2 + size]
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
        if (not found.addresses or not 0 < found.port < 65536 or len(found.fingerprint) != 32
                or len(found.key) != 16 or not found.until):
            raise ValueError("a record is missing")
    except (ValueError, IndexError) as exc:
        raise ValueError("this is not a whole pairing line. It starts with %s and is copied as one piece (%s)"
                         % (LINE_PREFIX, exc)) from exc
    return found


def _check_character(data: str) -> str:
    return ALPHABET[hashlib.sha256(data.encode("ascii")).digest()[0] & 31]


def make_code(key: bytes) -> str:
    """A 16-byte key as a person or a camera reads it: 26 characters and one that checks them."""
    data = b32encode(key)
    whole = data + _check_character(data)
    return CODE_PREFIX + "-".join(whole[index:index + 5] for index in range(0, len(whole), 5))


def read_code(text: str) -> bytes:
    """The key of a code in any case, with I and L read as 1 and O as 0."""
    chars = "".join(char for char in str(text or "").upper() if char not in _SPACES)
    prefix = CODE_PREFIX.strip("-")
    if chars.startswith(prefix) and len(chars) == 27 + len(prefix):
        chars = chars[len(prefix):]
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
    return (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def decode(line: bytes) -> Dict[str, Any]:
    if len(line) > MAX_LINE:
        raise ValueError("a message longer than %d bytes" % MAX_LINE)
    value = json.loads(line.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("a message is a JSON object")
    return value


def clean(text: Any, limit: int) -> str:
    """Text another machine sent, for a screen: one line, nothing that moves the cursor or turns the text
    around, and no longer than the limit."""
    kept = "".join(" " if char.isspace() else char for char in str(text if text is not None else "")
                   if char.isspace() or unicodedata.category(char)[0] != "C")
    return " ".join(kept.split())[:limit].strip()


# The errors of the protocol: JSON-RPC's own, and what a hub or a device can refuse.
INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32600, -32601, -32602, -32603
UNKNOWN_DEVICE, REVOKED, NO_COMMON_PROTOCOL, PAIRING_REFUSED, PAIRING_EXPIRED = 1001, 1002, 1003, 1004, 1005
NOT_ALLOWED, NO_SUCH_JOB, BUSY = 2001, 2002, 2003


class RpcError(Exception):
    """A refusal that travels to the other side as a JSON-RPC error."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ==========================================================================================================
# Files
# ==========================================================================================================
def state_folder() -> Path:
    """Not under AppData: programs started from a packaged (MSIX) client see a private copy of that."""
    return Path(os.environ.get(HOME_VARIABLE) or Path.home() / HOME_FOLDER).expanduser()


def make_private(folder: Path) -> Path:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def write_private(path: Path, text: str) -> None:
    """The whole file or nothing of it, for this user only."""
    temporary = path.with_name("%s.%d-%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
    handle = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
    os.replace(str(temporary), str(path))


def read_json(path: Path) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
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
STOP_AFTER = 3600
START_WAIT = 30.0
STOP_GRACE = 3.0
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
    "exit 0\n")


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
    return [shell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-OutputFormat", "Text",
            "-Command", _POWERSHELL % str(path).replace("'", "''")]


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
    env.update({"GIT_TERMINAL_PROMPT": "0", "PIP_NO_INPUT": "1", "DEBIAN_FRONTEND": "noninteractive",
                "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})
    return env


class JobStore:
    """The jobs of this machine, each a folder:

        job.json        the command and when it was asked for; written once, by whoever claimed the folder
        started.json    the process numbers; written once, by the supervisor
        output.N        the output from byte N on
        stop            asks the supervisor to end the command
        ended.json      how it ended; written once, by the supervisor
        lock            held by the supervisor while it lives

    The supervisor is this same program in a process of its own, so a job does not notice when the connection
    breaks or the program that started it ends."""

    def __init__(self, folder: Path, max_timeout: int = 0):
        self.folder, self.max_timeout = folder, max_timeout
        self._children: List["subprocess.Popen[bytes]"] = []

    def _place(self, job_id: Any) -> Path:
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            raise RpcError(INVALID_PARAMS, "a job id is 8 to 64 lower-case letters, digits and hyphens")
        return self.folder / job_id

    def _known(self, job_id: Any) -> Path:
        folder = self._place(job_id)
        if not folder.is_dir():
            raise RpcError(NO_SUCH_JOB, "there is no job %s on this machine" % job_id)
        return folder

    def start(self, job_id: Any, command: Any, cwd: str = "", stop_after: float = STOP_AFTER) -> Dict[str, Any]:
        """Start a command under an id. An id that is known already starts nothing: whoever lost the answer
        to a start can ask again and learns what became of it."""
        folder = self._place(job_id)
        if not isinstance(command, str) or not command.strip():
            raise RpcError(INVALID_PARAMS, "the command is empty")
        if len(command.encode("utf-8", "replace")) > MAX_COMMAND:
            raise RpcError(INVALID_PARAMS, "the command is longer than %d bytes: put it into a file and run that"
                           % MAX_COMMAND)
        make_private(self.folder)
        try:
            folder.mkdir(mode=0o700)  # the claim: of all who ask, one gets past this line, once
        except FileExistsError:
            return dict(self.status(job_id), new=False)
        self._prune()
        limits = [seconds for seconds in (stop_after, self.max_timeout) if seconds > 0]
        write_private(folder / "job.json", json.dumps({
            "command": command, "cwd": cwd, "stop_after": min(limits) if limits else 0, "created": time.time()}))
        child = self._supervisor(folder)
        self._children = [other for other in self._children if other.poll() is None] + [child]
        deadline = time.monotonic() + START_WAIT
        while not (folder / "started.json").exists() and not (folder / "ended.json").exists():
            if child.poll() is not None or time.monotonic() > deadline:
                if not (folder / "ended.json").exists():
                    _write_end(folder, "failed", None, "the supervising process did not start (code %s)" % child.poll())
                break
            time.sleep(0.01)
        return dict(self.status(job_id), new=True)

    def _supervisor(self, folder: Path) -> "subprocess.Popen[bytes]":
        argv = [sys.executable, "-I", os.path.abspath(__file__), "_job", str(folder)]
        quiet: Dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                                 "stderr": subprocess.DEVNULL, "cwd": str(self.folder)}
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
                ended = {"reason": "lost", "error": "the machine restarted or the supervising process was killed: "
                                                    "how the command ended is not known"}
        size = _output_size(_segments(folder))
        now = time.time()
        return {"id": job_id, "state": "ended" if ended else "running", "reason": ended.get("reason", ""),
                "exit_code": ended.get("exit_code"), "error": ended.get("error", ""), "size": size,
                "sha256": ended.get("sha256", "") if ended.get("size") == size else "",
                "seconds": ended.get("seconds", 0) if ended else max(0.0, round(now - started.get("at", now), 3)),
                "left_running": bool(ended and alive)}

    def read(self, job_id: Any, offset: int = 0, limit: int = 65536, wait: float = 0.0, until: str = "output",
             gone: Optional[threading.Event] = None) -> Dict[str, Any]:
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

    def stop_all(self) -> None:
        for job in self.list():
            if job["state"] == "running" or job["left_running"]:
                (self.folder / job["id"] / "stop").touch()

    def _folders(self) -> List[Tuple[float, Path]]:
        """The newest first."""
        found = []
        try:
            for folder in self.folder.iterdir():
                if folder.is_dir() and _JOB_ID.fullmatch(folder.name):
                    found.append((float(read_json(folder / "job.json").get("created") or _modified(folder)), folder))
        except OSError:
            pass
        return sorted(found, key=lambda item: item[0], reverse=True)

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
        finished = [(created, folder) for created, folder in self._folders()
                    if (folder / "ended.json").exists() or time.time() - created > KEEP_SECONDS]
        for index, (created, folder) in enumerate(finished):
            if ((index >= KEEP_JOBS or time.time() - created > KEEP_SECONDS)
                    and not FileLock.held(folder / "lock")):
                shutil.rmtree(str(folder), ignore_errors=True)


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
        return {"offset": begin, "data": data, "next": begin + len(data), "size": max(size, begin + len(data)),
                "skipped": begin - asked}


# The supervisor ------------------------------------------------------------------------------------------
class _Output:
    """Writes a command's output into the job's folder, dropping the middle of a long one."""

    def __init__(self, folder: Path):
        self.folder, self.size, self.busy, self.error = folder, 0, False, ""
        self._digest = hashlib.sha256()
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
            room = SEGMENT - (self.size - self._begins[-1])
            if not room:
                self._rotate()
                continue
            written = os.write(self._handle, data[:room])
            self.size += written
            data = data[written:]

    def _rotate(self) -> None:
        os.close(self._handle)
        self._handle = self._open(self.size)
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
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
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


def _write_end(folder: Path, reason: str, exit_code: Optional[int], error: str = "", seconds: float = 0.0,
               output: Optional[_Output] = None) -> None:
    write_private(folder / "ended.json", json.dumps({
        "reason": reason, "exit_code": exit_code, "error": error, "seconds": round(seconds, 3), "at": time.time(),
        "size": output.size if output else 0, "sha256": output.digest() if output else hashlib.sha256().hexdigest()}))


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
        process = subprocess.Popen(command_line(str(job["command"]), folder), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=cwd,
                                   env=command_environment(), start_new_session=sys.platform != "win32")
    except (OSError, ValueError) as exc:
        _write_end(folder, "failed", None, "the command could not start: %s" % exc)
        return
    write_private(folder / "started.json", json.dumps({"pid": process.pid, "supervisor": os.getpid(), "at": time.time()}))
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
    _write_end(folder, reason, code, output.error, seconds, output)
    while pump.is_alive():
        pump.join(0.5)
        if stop.exists() or asked_to_stop.is_set():
            tree.end(process)
            pump.join(STOP_GRACE)
            break


# ==========================================================================================================
# The command line
# ==========================================================================================================
def main(argv: Optional[List[str]] = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["_job"] and len(arguments) == 2:
        return supervise(Path(arguments[1]))
    return 2


if __name__ == "__main__":
    sys.exit(main())
