"""The user's machines and the connections to those that are here now."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from .. import selection
from ..render import ago
from .links import FLUSH, Link, LinkLost, NoAnswer, NotConnected, Stream, WrongSecret
from .ssh import Session, Ssh, Target
from .store import Journal, Machine, clean_info, load_machines, save_machines

SETTLING = 20.0  # machines call again at least every 15 s: for so long one that is away may be on its way back
IDLE = 600.0  # a connection to a server is closed when nobody has needed it for this long
RETRY_FIRST, RETRY_MAX = 5.0, 60.0  # between two attempts to reach a server that nobody is waiting for
ATTEMPTS = 5  # to get the answer to one request over a connection that breaks each time
BUSY_PAUSE, BUSY_FOR = 2.0, 120.0


@dataclass
class _Failure:
    """The last attempt to reach a server."""

    why: str
    words: str
    reason: str
    count: int
    until: float  # of time.monotonic: when to try again


@dataclass(frozen=True)
class Away:
    """A machine that cannot be reached."""

    name: str
    why: str
    words: str


def tell(away: Sequence[Away]) -> tuple[str, str]:
    """All of them in a sentence, and what was said about them."""
    said = [f"{one.name}: {one.words}" for one in away if one.words]
    return "; ".join(f"{one.name}: {one.why}" for one in away), "\n".join(said)


class Machines:
    def __init__(self, path: Path, journal: Journal, ssh: Ssh, changed: Callable[[str], None], mark: str):
        self.path, self.journal, self.ssh, self.changed = path, journal, ssh, changed
        self.mark = mark  # in the ids of all that this hub begins on a machine, where another hub may work too
        self.rows = load_machines(path)
        self.links: dict[str, Link] = {}
        self.began = time.monotonic()
        self._lost: dict[str, float] = {}  # since when a machine has no connection: it ended, or none came yet
        self._dialling: dict[str, asyncio.Task[Link]] = {}  # to servers; one attempt for all who wait
        self._failures: dict[str, _Failure] = {}
        self._stays: set[asyncio.Task[None]] = set()
        self._removed: set[str] = set()
        self._arrivals = asyncio.Event()
        self.arrived: Callable[[Machine], None] = lambda _: None  # called when a machine has connected
        self.about: Callable[[Machine], dict[str, Any]] = lambda _: {}  # what else the list says of one

    # The list --------------------------------------------------------------------------------------------
    def names(self) -> list[str]:
        return [row.name for row in self.rows]

    def get(self, machine_id: str) -> Machine | None:
        return next((row for row in self.rows if row.id == machine_id), None)

    def seen_by(self, only: str) -> list[Machine]:
        """The machines a client may know of: all, or those with the label it was started for."""
        return [row for row in self.rows if not only or only in row.labels]

    def select(self, on: Sequence[str], only: str = "", off: bool = False) -> list[Machine]:
        """off: also those that are switched off, for a change of the list."""
        return selection.select(self.seen_by(only), on, off)

    def link(self, machine_id: str) -> Link | None:
        link = self.links.get(machine_id)
        return link if link is not None and not link.why else None  # a broken one stays there for a moment

    def online(self, machine_id: str) -> bool:
        return self.link(machine_id) is not None

    def back_by(self, machine_id: str) -> float:
        """Until then (of time.monotonic) a machine that is away may just be on its way: the hub has only started, the
        network blinked, or the machine was added a moment ago."""
        return max(self.began, self._lost.get(machine_id, self.began)) + SETTLING

    def expected(self, row: Machine) -> bool:
        return row.kind == "device" and not self.online(row.id) and time.monotonic() < self.back_by(row.id)

    async def settle(self, wait: float) -> None:
        """Give machines that are on their way back a moment to arrive."""
        until = time.monotonic() + wait
        while any(self.expected(row) for row in self.rows) and time.monotonic() < until:
            try:
                async with asyncio.timeout(min(1.0, until - time.monotonic())):
                    await self._arrivals.wait()
            except TimeoutError:
                continue

    def public(self, only: str = "") -> list[dict[str, Any]]:
        return [
            {
                **row.public(),
                "online": self.online(row.id),
                "expected": self.expected(row),
                "problem": self._failures[row.id].why if row.id in self._failures else "",
                "words": self._failures[row.id].words if row.id in self._failures else "",
                "reason": self._failures[row.id].reason if row.id in self._failures else "",
                **self.about(row),
            }
            for row in self.seen_by(only)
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
            screen_there=_screen(params),
            added=time.time(),
            seen=time.time(),
            secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        )
        return machine, secret

    def add(self, machine: Machine, by: str) -> None:
        self.rows.append(machine)
        self._lost[machine.id] = time.monotonic()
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

    def switch(self, rows: Sequence[Machine], off: bool, by: str) -> None:
        """Off: nothing is done on a machine, and a server is not called. A paired one stays connected, to be there at
        once when it is on again. What runs there goes on."""
        for row in rows:
            if row.off is not off:
                row.off = off
                self.journal.write("off" if off else "on", machine=row.name, id=row.id, by=by)
                if off and row.kind == "ssh" and (link := self.link(row.id)) is not None:
                    link.close("it was switched off")
        self.save()
        self._arrivals.set()  # whoever waits for one looks again
        self._arrivals = asyncio.Event()

    async def remove(self, machine_id: str, by: str, clean: bool = False) -> Machine:
        """Take a machine off the list. A paired one is told so now, or when it calls next, and erases its half.
        clean: first remove what was left on it, or fail if that cannot be done."""
        row = self._row(machine_id)
        if clean:
            try:
                await self.ask(row, "clean", hub=self.mark)
            except RpcError as exc:
                raise NotConnected("it refused to be cleaned", exc.message) from None
        self.rows.remove(row)
        self._removed.add(row.id)
        self._failures.pop(row.id, None)
        self.save()
        self.journal.write("remove", machine=row.name, id=row.id, by=by, clean=clean)
        link_now = self.links.pop(row.id, None)
        if link_now is not None:
            await _say_last(link_now, "revoked", "the machine was removed")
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
        row.info, row.allows, row.screen_there = clean_info(params.get("machine")), _allowed(params), _screen(params)
        row.address, row.via, row.seen = stream.address, stream.via, time.time()
        return row, Link(stream)

    def take(self, row: Machine, session: Session) -> Link:
        """A server that has been reached is a machine like the others."""
        link = self.links[row.id] = Link(session, idle=IDLE)
        row.info, row.allows = clean_info(session.hello.get("machine")), _allowed(session.hello)
        row.screen_there = _screen(session.hello)
        row.start, row.seen = session.start, time.time()
        self._failures.pop(row.id, None)
        self._keep_task(self.stay(row, link))
        return link

    def _keep_task(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._stays.add(task)
        task.add_done_callback(self._stays.discard)

    async def stay(self, row: Machine, link: Link, hello: Any = None) -> None:
        """Keep a machine until its connection ends. hello: the number of the hello that waits for its answer."""
        old = self.links.get(row.id)
        self.links[row.id] = link  # before the answer: a machine that is removed right now must hear of it
        try:
            if hello is not None:
                await link.stream.answer(hello, protocol=device.PROTOCOLS[-1])
            if old is not None and old is not link:
                self._keep_task(_replace(old))  # which may take a while, when it is frozen
            self.save()
            self._arrivals.set()
            self._arrivals = asyncio.Event()
            self.arrived(row)
            await link.serve()
        except LinkLost as exc:
            link.close(str(exc))
        finally:
            if self.links.get(row.id) is link:
                del self.links[row.id]
                self._lost[row.id], row.seen = time.monotonic(), time.time()
                self.save()

    async def reach(self, row: Machine, until: float, patient: bool = True) -> Link:
        """The connection to a machine. A paired one calls by itself, and may come back until this time (of
        time.monotonic). A server is called: again and again until then when patient, else once and at once. One that is
        switched off is as good as away."""
        while row.off:
            if (left := until - time.monotonic()) <= 0:
                raise NotConnected("it is switched off", reason="off")
            try:
                async with asyncio.timeout(left):
                    await self._arrivals.wait()
            except TimeoutError:
                continue
        if row.kind == "ssh":
            return await self._call(row, until, patient)
        while (link := self.link(row.id)) is None:
            if self.get(row.id) is None:
                raise NotConnected("it was removed from the list")
            left = until - time.monotonic()
            if left <= 0:
                hint = ". It comes over Bluetooth: is it in range, and awake?" if row.via == "bluetooth" else ""
                raise NotConnected(
                    f"it is not connected (last seen {ago(time.time() - row.seen)}){hint}", reason="away"
                )
            try:
                async with asyncio.timeout(left):
                    await self._arrivals.wait()
            except TimeoutError:
                continue
        return link

    async def missing(self, rows: Sequence[Machine]) -> list[Away]:
        """Which of the machines cannot be reached, and why. Those that may be on their way back get their time."""
        found = await asyncio.gather(
            *(self.reach(row, self.back_by(row.id), patient=False) for row in rows), return_exceptions=True
        )
        return [
            Away(row.name, str(one), one.words)
            for row, one in zip(rows, found, strict=True)
            if isinstance(one, NotConnected)
        ]

    async def ask(
        self, row: Machine, method: str, until: float = 0.0, patience: float = 60.0, **params: Any
    ) -> dict[str, Any]:
        """The answer to a request that may be repeated: when the connection breaks, the machine is asked again over
        the next one. A machine that is away may come back until then (of time.monotonic)."""
        broken, began = 0, time.monotonic()
        while True:
            link = await self.reach(row, until or self.back_by(row.id), patient=bool(until))
            try:
                return await link.ask(method, patience, **params)
            except NoAnswer as exc:  # to ask again would only make a second one wait there
                raise NotConnected(f"it is connected, but {exc}", reason="silent") from None
            except LinkLost as exc:
                broken += 1
                if broken == ATTEMPTS:
                    raise NotConnected(f"the connection broke {broken} times during this request: {exc}") from None
            except RpcError as exc:
                if exc.code != device.BUSY:
                    raise
                if time.monotonic() - began > BUSY_FOR:
                    raise NotConnected("it is busy with other requests") from None
                await asyncio.sleep(BUSY_PAUSE)

    async def fetch(self, row: Machine | None) -> Link | None:
        """The connection to a machine for somebody who waits for an answer now, if there is one or one can be made."""
        try:
            return await self.reach(row, time.monotonic(), patient=False) if row is not None else None
        except NotConnected:
            return None

    async def _call(self, row: Machine, until: float, patient: bool) -> Link:
        joined = False
        while (link := self.link(row.id)) is None:
            if self.get(row.id) is None:
                raise NotConnected("it was removed from the list")
            failure = self._failures.get(row.id)
            if patient and failure is not None and failure.until > time.monotonic():
                await asyncio.sleep(max(0.0, min(failure.until, until) - time.monotonic()))
                if time.monotonic() >= until:
                    raise NotConnected(failure.why, failure.words, failure.reason)
                continue
            dialling, earlier = self._dialling.get(row.id), joined
            joined = dialling is not None
            if dialling is None:
                dialling = self._dialling[row.id] = asyncio.create_task(self._dial(row))
            try:
                return await asyncio.shield(dialling)
            except NotConnected:
                if patient and time.monotonic() < until:
                    continue
                if patient or not joined or earlier:
                    raise
                # This attempt had begun before the question and may have met what is over by now: one more is made.
        return link

    async def _dial(self, row: Machine) -> Link:
        try:
            session = await self.ssh.open(Target.read(row.ssh), row.start)
        except NotConnected as exc:
            count = self._failures[row.id].count + 1 if row.id in self._failures else 1
            pause = min(RETRY_MAX, RETRY_FIRST * 2 ** (count - 1))
            self._failures[row.id] = _Failure(str(exc), exc.words, exc.reason, count, time.monotonic() + pause)
            self.changed("machines")
            raise
        finally:
            del self._dialling[row.id]
        if self.get(row.id) is None or row.off:
            session.close()
            raise NotConnected("it was removed from the list" if not row.off else "it is switched off")
        return self.take(row, session)

    def drop(self, via: str, why: str) -> None:
        """End the connections that come this way. The machines call again as long as they can."""
        for link in list(self.links.values()):
            if link.stream.via == via:
                link.close(why)

    async def close(self) -> None:
        for dialling in list(self._dialling.values()):
            dialling.cancel()
        for link in list(self.links.values()):
            link.close("the hub ended")
        await asyncio.gather(*self._stays, *self._dialling.values(), return_exceptions=True)


async def _say_last(link: Link, word: str, why: str) -> None:
    """End a link with a word to the machine, if it still takes one."""
    try:
        async with asyncio.timeout(FLUSH):
            await link.stream.tell(word)
    except (LinkLost, TimeoutError):
        pass
    link.close(why)


async def _replace(old: Link) -> None:
    # Usual: the machine came back before the hub noticed that it was gone.
    await _say_last(old, "replaced", "the machine connected again")


def _allowed(params: dict[str, Any]) -> list[str]:
    given = params.get("allows")
    return [word for word in ("read", "write", "run") if isinstance(given, list) and word in given]


def _screen(params: dict[str, Any]) -> str:
    """What the owner of a machine permits with its screen."""
    if "screen" not in params:
        return "old"
    return params["screen"] if params["screen"] in device.SCREEN_RIGHTS else "off"


def check_protocol(params: dict[str, Any]) -> None:
    given = params.get("protocols")
    if not isinstance(given, list) or not any(version in given for version in device.PROTOCOLS):
        spoken = " and ".join(str(version) for version in device.PROTOCOLS)
        raise RpcError(device.NO_COMMON_PROTOCOL, f"this hub speaks version {spoken} of the protocol")
