"""The user's machines and the connections to those that are here now."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from .. import selection
from ..render import ago
from .links import Link, LinkLost, Stream, WrongSecret
from .store import Journal, Machine, clean_info, load_machines, save_machines

SETTLING = 20.0  # machines call again at least every 15 s: for so long one that is away may be on its way back


class NotConnected(ConnectionError):
    """The machine is not here. The text says since when."""


class Machines:
    def __init__(self, path: Path, journal: Journal, changed: Callable[[str], None]):
        self.path, self.journal, self.changed = path, journal, changed
        self.rows = load_machines(path)
        self.links: dict[str, Link] = {}
        self.began = time.monotonic()
        self._lost: dict[str, float] = {}  # when a connection ended
        self._removed: set[str] = set()
        self._arrivals = asyncio.Event()

    # The list --------------------------------------------------------------------------------------------
    def names(self) -> list[str]:
        return [row.name for row in self.rows]

    def get(self, machine_id: str) -> Machine | None:
        return next((row for row in self.rows if row.id == machine_id), None)

    def seen_by(self, only: str) -> list[Machine]:
        """The machines a client may know of: all, or those with the label it was started for."""
        return [row for row in self.rows if not only or only in row.labels]

    def select(self, on: Sequence[str], only: str = "") -> list[Machine]:
        return selection.select(self.seen_by(only), on)

    def link(self, machine_id: str) -> Link | None:
        link = self.links.get(machine_id)
        return link if link is not None and not link.why else None  # a broken one stays there for a moment

    def online(self, machine_id: str) -> bool:
        return self.link(machine_id) is not None

    def back_by(self, machine_id: str) -> float:
        """Until then (of time.monotonic) a machine that is away may just be on its way: the hub has only started,
        or the network blinked."""
        return max(self.began, self._lost.get(machine_id, self.began)) + SETTLING

    def expected(self, machine_id: str) -> bool:
        return not self.online(machine_id) and time.monotonic() < self.back_by(machine_id)

    async def settle(self, wait: float) -> None:
        """Give machines that are on their way back a moment to arrive."""
        until = time.monotonic() + wait
        while any(self.expected(row.id) for row in self.rows) and time.monotonic() < until:
            try:
                async with asyncio.timeout(min(1.0, until - time.monotonic())):
                    await self._arrivals.wait()
            except TimeoutError:
                continue

    def public(self, only: str = "") -> list[dict[str, Any]]:
        return [
            dict(row.public(), online=self.online(row.id), expected=self.expected(row.id)) for row in self.seen_by(only)
        ]

    def save(self) -> None:
        save_machines(self.path, self.rows)
        self.changed("machines")

    def make(self, info: dict[str, str], name: str, labels: list[str], params: dict[str, Any]) -> tuple[Machine, str]:
        """A machine that is about to be added, and its secret, which is not kept here."""
        wanted = name or selection.tidy_name(info.get("name") or info.get("hostname") or "")
        secret = secrets.token_urlsafe(32)
        machine = Machine(
            id=f"m-{secrets.token_hex(4)}",
            name=selection.unique_name(wanted, self.names()),
            labels=list(labels),
            info={key: value for key, value in info.items() if key != "name"},
            allows=_allowed(params),
            added=time.time(),
            seen=time.time(),
            secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        )
        return machine, secret

    def add(self, machine: Machine, by: str) -> None:
        self.rows.append(machine)
        self.save()
        self.journal.write("add", machine=machine.name, id=machine.id, how=machine.how, address=machine.address, by=by)

    def rename(self, machine_id: str, name: str, by: str) -> Machine:
        row = self._row(machine_id)
        new = selection.check_name(name, [other.name for other in self.rows if other is not row])
        self.journal.write("rename", machine=row.name, id=row.id, to=new, by=by)
        row.name = new
        self.save()
        return row

    def relabel(self, rows: Sequence[Machine], add: Sequence[str], remove: Sequence[str], by: str) -> None:
        gone = {label.strip().lower() for label in remove}
        wanted = [
            selection.check_labels([label for label in row.labels if label not in gone] + list(add)) for row in rows
        ]
        for row, labels in zip(rows, wanted, strict=True):
            row.labels = labels
            self.journal.write("label", machine=row.name, id=row.id, labels=labels, by=by)
        self.save()

    async def remove(self, machine_id: str, by: str) -> Machine:
        """Take a machine off the list. It is told so now, or when it calls next, and erases its half."""
        row = self._row(machine_id)
        self.rows.remove(row)
        self._removed.add(row.id)
        self.save()
        self.journal.write("remove", machine=row.name, id=row.id, by=by)
        link = self.links.pop(row.id, None)
        if link is not None:
            try:
                await link.stream.tell("revoked")
            except LinkLost:
                pass
            link.close("the machine was removed")
        return row

    def _row(self, machine_id: str) -> Machine:
        row = self.get(machine_id)
        if row is None:
            raise selection.SelectionError("this machine is not in the list any more")
        return row

    # The connections -------------------------------------------------------------------------------------
    def welcome(self, stream: Stream, params: dict[str, Any]) -> tuple[Machine, Link]:
        """Who says hello, if it is one of ours. RpcError otherwise."""
        machine_id, secret = params.get("id"), params.get("secret")
        row = self.get(machine_id) if isinstance(machine_id, str) else None
        given = hashlib.sha256(secret.encode() if isinstance(secret, str) else b"").hexdigest()
        if row is None or not hmac.compare_digest(row.secret_hash, given):
            if machine_id in self._removed:
                raise RpcError(device.REVOKED, "this machine was removed from the list")
            raise WrongSecret(device.UNKNOWN_DEVICE, "this is not one of the machines here")
        check_protocol(params)
        row.info, row.allows = clean_info(params.get("machine")), _allowed(params)
        row.address, row.via, row.seen = stream.address, stream.via, time.time()
        return row, Link(stream)

    async def stay(self, row: Machine, link: Link, number: Any) -> None:
        """Keep a machine that said hello, until its connection ends."""
        old = self.links.get(row.id)
        self.links[row.id] = link  # before the answer: a machine that is removed right now must hear of it
        try:
            await link.stream.answer(number, protocol=device.PROTOCOLS[-1])
            if old is not None:
                await _replace(old)
            self.save()
            self._arrivals.set()
            self._arrivals = asyncio.Event()
            await link.serve()
        except LinkLost as exc:
            link.close(str(exc))
        finally:
            if self.links.get(row.id) is link:
                del self.links[row.id]
                self._lost[row.id], row.seen = time.monotonic(), time.time()
                self.save()

    async def reach(self, row: Machine, until: float) -> Link:
        """The connection to a machine. One that is away may come back until this time (of time.monotonic)."""
        while (link := self.link(row.id)) is None:
            if self.get(row.id) is None:
                raise NotConnected("it was removed from the list")
            left = until - time.monotonic()
            if left <= 0:
                hint = ". It comes over Bluetooth: is it in range, and awake?" if row.via == "bluetooth" else ""
                raise NotConnected(f"it is not connected (last seen {ago(time.time() - row.seen)}){hint}")
            try:
                async with asyncio.timeout(left):
                    await self._arrivals.wait()
            except TimeoutError:
                continue
        return link

    def drop(self, via: str, why: str) -> None:
        """End the connections that come this way. The machines call again as long as they can."""
        for link in list(self.links.values()):
            if link.stream.via == via:
                link.close(why)

    async def close(self) -> None:
        for link in list(self.links.values()):
            link.close("the hub ended")


async def _replace(old: Link) -> None:
    try:
        await old.stream.tell("replaced")
    except LinkLost:
        pass  # usual: the machine came back before the hub noticed that it was gone
    old.close("the machine connected again")


def _allowed(params: dict[str, Any]) -> list[str]:
    given = params.get("allows")
    return [word for word in ("run",) if isinstance(given, list) and word in given]


def check_protocol(params: dict[str, Any]) -> None:
    given = params.get("protocols")
    if not isinstance(given, list) or not any(version in given for version in device.PROTOCOLS):
        spoken = " and ".join(str(version) for version in device.PROTOCOLS)
        raise RpcError(device.NO_COMMON_PROTOCOL, f"this hub speaks version {spoken} of the protocol")
