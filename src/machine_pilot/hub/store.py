"""What the hub keeps on the disk. Only the one hub process of a user writes here."""

from __future__ import annotations

import datetime
import hashlib
import ipaddress
import json
import re
import shutil
import socket
import ssl
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import machine_pilot_device as device
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from machine_pilot_device import clean, write_private


class StoreError(Exception):
    """A file of the hub cannot be read. The text says which and what to do."""


# Settings -----------------------------------------------------------------------------------------------
@dataclass
class Config:
    """config.json: what a user may change. What the file leaves out has its default."""

    port: int = device.DEFAULT_PORT
    listen: str = ""  # one address of this computer, such as a VPN's; empty for all of them
    name: str = ""  # what this computer calls itself towards machines; its host name when empty
    ssh: str = ""  # the ssh program; the system's own when empty
    bluetooth: bool = False
    bluetooth_channel: int = device.BLUETOOTH_CHANNEL

    @classmethod
    def load(cls, path: Path) -> Config:
        config = cls()
        for key, value in _read(path).items():
            if key in {item.name for item in fields(cls)}:
                try:
                    config.change(key, value)
                except ValueError as exc:
                    raise StoreError(f"{path}: {exc}") from None
        return config

    def change(self, key: str, value: Any) -> None:
        """Set one of them, from a file or from the words of a person."""
        text = str(value).strip()
        if key == "port":
            self.port = _whole(key, text, 1, 65535)
        elif key == "bluetooth_channel":
            self.bluetooth_channel = _whole(key, text, 1, 30)
        elif key == "bluetooth":
            if text.lower() not in ("true", "false", "on", "off"):
                raise ValueError(f"bluetooth is on or off, not {text!r}")
            self.bluetooth = text.lower() in ("true", "on")
        elif key == "listen":
            try:
                self.listen = str(ipaddress.ip_address(text)) if text else ""
            except ValueError:
                raise ValueError(f"listen is an address of this computer, or empty for all: not {text!r}") from None
        elif key == "name":
            self.name = clean(text, 40)
        elif key == "ssh":
            if text and not shutil.which(text):
                raise ValueError(f"ssh is the path of a program, or empty for the system's own: there is no {text!r}")
            self.ssh = text
        else:
            raise ValueError(f"there is no setting {key!r}. There are: {', '.join(item.name for item in fields(self))}")

    def save(self, path: Path) -> None:
        write_private(path, json.dumps(asdict(self), indent=2, ensure_ascii=False))

    @property
    def hub_name(self) -> str:
        return self.name or clean(socket.gethostname(), 40)


def _whole(key: str, text: str, least: int, most: int) -> int:
    if not text.isdigit() or not least <= int(text) <= most:
        raise ValueError(f"{key} is a number from {least} to {most}, not {text!r}")
    return int(text)


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    value = device.read_json(path)
    if not value:
        # Never quietly start with an empty list: the next save would erase what the file still holds.
        raise StoreError(f"{path} cannot be read. Repair it, or move it away to start without it")
    return value


# Machines -----------------------------------------------------------------------------------------------
# What a machine says of itself, and how much of it is kept.
_INFO = {
    "hostname": 64,
    "os": 16,
    "system": 48,
    "user": 64,
    "home": 200,
    "shell": 16,
    "encoding": 16,
    "file_encoding": 16,
    "program": 16,
    "python": 16,
}
_ODD = re.compile(r"[^\w .@+\\-]")


def clean_info(given: Any) -> dict[str, str]:
    given = given if isinstance(given, dict) else {}
    info = {
        key: device.clean(given.get(key) if isinstance(given.get(key), str) else "", most)
        for key, most in _INFO.items()
    }
    # A person reads these before saying yes to a stranger: without quotes, colons and brackets they cannot be
    # made to look like words of this program.
    for key in ("hostname", "system", "user"):
        info[key] = " ".join(_ODD.sub("", info[key]).split())
    if not re.fullmatch(r"[a-z]+", info["shell"]):
        info["shell"] = "sh"
    for key in ("encoding", "file_encoding"):
        try:
            if not re.fullmatch(
                r"utf-8|cp[0-9]{3,5}", info[key]
            ):  # Python knows others, which are no encodings of text
                raise LookupError
            "".encode(info[key])
        except LookupError:
            info[key] = "utf-8"
    return info


@dataclass
class Machine:
    id: str
    name: str
    kind: str = "device"  # it runs the device program and calls in. "ssh": a server that the hub calls
    ssh: str = ""  # whom to call
    start: str = ""  # the way to start a program there that worked last
    labels: list[str] = field(default_factory=list)
    info: dict[str, str] = field(default_factory=dict)
    allows: list[str] = field(default_factory=list)
    how: str = ""  # how it was added: digits, line, code
    address: str = ""
    via: str = "network"  # or bluetooth, ssh
    added: float = 0.0
    seen: float = 0.0
    off: bool = False  # switched off by the user: it stays in the list, and nothing is done on it
    screen: str = "off"  # what the user lets agents do with its screen: off, look or control
    screen_there: str = ""  # what its owner permits; "old" for a program that does not know the screen
    screen_stopped: bool = False  # off because the person there pressed Stop, and the user has said nothing since
    grant: str = ""  # made anew each time the user allows the screen. The machine keeps those that were stopped there
    secret_hash: str = ""

    def __post_init__(self) -> None:
        if (
            self.screen not in device.SCREEN_RIGHTS or not self.grant
        ):  # a file may hold anything, and this opens nothing
            self.screen, self.grant = "off", ""

    def public(self) -> dict[str, Any]:
        row = asdict(self)
        for key in ("secret_hash", "grant", "screen_there"):
            del row[key]
        return row


def load_machines(path: Path) -> list[Machine]:
    known = {item.name for item in fields(Machine)}
    try:
        rows = _read(path).get("machines", [])
        return [Machine(**{key: value for key, value in row.items() if key in known}) for row in rows]
    except (AttributeError, TypeError) as exc:
        raise StoreError(
            f"{path} is not a list of machines ({exc}). Repair it, or move it away to start without it"
        ) from None


def save_machines(path: Path, machines: list[Machine]) -> None:
    write_private(path, json.dumps({"machines": [asdict(row) for row in machines]}, indent=2, ensure_ascii=False))


# The certificate ----------------------------------------------------------------------------------------
class Identity:
    """The hub's own certificate. Every paired machine has pinned it: with a new one, all of them are lost."""

    def __init__(self, folder: Path):
        cert_path, key_path = folder / "cert.pem", folder / "key.pem"
        if not cert_path.exists() and not key_path.exists():
            cert, key = self._make()
            write_private(key_path, key)
            write_private(cert_path, cert)
        try:
            der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="ascii"))
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.context.load_cert_chain(cert_path, key_path)
        except (OSError, ValueError) as exc:
            raise StoreError(
                f"the hub's certificate in {folder} cannot be read ({exc}). Put cert.pem and key.pem back from a copy, "
                "or remove both: the hub then makes new ones, and every machine has to be paired again"
            ) from None
        self.fingerprint = hashlib.sha256(der).digest()

    @staticmethod
    def _make() -> tuple[str, str]:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "machine-pilot")])
        now = datetime.datetime.now(datetime.UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=36500))  # nobody checks the date: the pin is the check
            .sign(key, hashes.SHA256())
        )
        pem, pkcs8 = serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8
        return (
            certificate.public_bytes(pem).decode("ascii"),
            key.private_bytes(pem, pkcs8, serialization.NoEncryption()).decode("ascii"),
        )


# The journal --------------------------------------------------------------------------------------------
class Journal:
    """journal.jsonl: one line for everything that was done on a machine or to the list of machines."""

    LIMIT, FILES = 5 * 1024 * 1024, 3

    def __init__(self, path: Path):
        self.path = path

    def _file(self, number: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{number}") if number else self.path

    def write(self, action: str, **details: Any) -> None:
        line = json.dumps({"at": round(time.time(), 3), "action": action, **details}, ensure_ascii=False) + "\n"
        try:
            if self.path.exists() and self.path.stat().st_size + len(line) > self.LIMIT:
                for number in range(self.FILES - 1, 0, -1):
                    if self._file(number - 1).exists():
                        self._file(number - 1).replace(self._file(number))
            if not self.path.exists():
                write_private(self.path, "")
            with self.path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(line)
        except OSError:
            pass  # a full disk must not stop the work; the machines keep journals of their own

    def tail(self, count: int) -> list[dict[str, Any]]:
        """The last entries, the oldest of them first."""
        lines: list[str] = []
        for number in range(self.FILES):
            if len(lines) >= count or not self._file(number).exists():
                break
            lines = self._file(number).read_text(encoding="utf-8", errors="replace").splitlines() + lines
        entries = []
        for line in lines[-count:] if count > 0 else []:
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
        return entries
