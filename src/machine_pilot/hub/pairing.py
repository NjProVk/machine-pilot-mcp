"""How a machine becomes one of the user's, on the hub's side. The other half and the reasons for each step are in
docs/PROTOCOL.md, "Pairing"."""

from __future__ import annotations

import asyncio
import hmac
import itertools
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from .. import guide
from ..selection import check_labels, check_name, tidy_name
from .links import LinkLost, Stream, Told, WrongSecret
from .machines import Machines, check_protocol
from .store import Identity, Machine, clean_info

WINDOW_SECONDS = 300.0
REQUEST_SECONDS = 300.0  # how long a machine waits for a person here
LINE_SECONDS, LINE_TRIES = 600, 5
CODE_SECONDS = 20.0  # how long a code is looked for
NEXT_WORD, NEXT_MESSAGE = 30.0, 1024  # a machine that is not known yet gets this much time and room

# A program in the middle sees one number of the hub in every attempt and wants the one that gives the digits it
# needs. One in a million: it must not get many attempts, from however many addresses it comes.
REFUSAL_PAUSE = 60.0
MAX_ATTEMPTS = 20
MAX_WAITING = 5


class NoRequest(Told, LookupError):
    """There is nobody to answer. The text says why and what to do."""


@dataclass
class Request:
    """A machine that asks to be added and waits for a person here."""

    id: str
    how: str  # digits, code; ssh for a server that a model asked for
    machine: dict[str, str]
    address: str
    via: str
    until: float
    digits: str = ""
    tag: str = ""
    name: str = ""
    labels: list[str] = field(default_factory=list)
    by: str = ""
    answer: asyncio.Future[bool] = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    outcome: asyncio.Future[Machine | None] = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "how": self.how,
            "machine": self.machine,
            "address": self.address,
            "via": self.via,
            "until": self.until,
            "digits": self.digits,
            "name": self.name,
            "labels": self.labels,
            "by": self.by,
        }


@dataclass
class _Line:
    key: bytes
    until: int
    by: str
    name: str
    labels: list[str]
    tries: int = 0


@dataclass
class _Search:
    key: bytes
    by: str
    name: str
    labels: list[str]
    found: asyncio.Future[Request]
    heard: bool = False


class Pairing:
    def __init__(
        self,
        identity: Identity,
        hub_name: Callable[[], str],
        port: Callable[[], int],
        machines: Machines,
        changed: Callable[[str], None],
    ):
        self.identity, self.machines, self.changed = identity, machines, changed
        self.hub_name, self.port = hub_name, port
        self.waiting: dict[str, Request] = {}
        self.ended: dict[str, tuple[str, str]] = {}  # the latest requests that wait no more: why, and what was said
        self.window_until = 0.0
        self.closed = ""  # why the window was closed early, if it was not a person who did it
        self._numbers = itertools.count(1)
        self._attempts = 0
        self._busy: set[str] = set()
        self._paused: dict[str, float] = {}
        self._line: _Line | None = None
        self._searches: dict[str, _Search] = {}

    # What opens the port ---------------------------------------------------------------------------------
    @property
    def window_open(self) -> bool:
        return self.window_until > time.time()

    def needed_until(self) -> float:
        """Until when somebody unknown may call; 0 for not at all."""
        ends = [self.window_until, self._line.until if self._line else 0.0]
        ends += [time.time() + 1.0] if self._searches else []
        ends += [request.until for request in self.waiting.values() if request.how != "ssh"]
        return max(end if end > time.time() else 0.0 for end in ends)

    def open_window(self, seconds: float = WINDOW_SECONDS) -> float:
        """Add machines: for this long the hub answers those that look for one and takes their requests."""
        self.window_until = time.time() + seconds
        self.closed, self._attempts = "", 0
        self.changed("window")
        return self.window_until

    def close_window(self) -> None:
        self.window_until = 0.0
        self.changed("window")

    def new_line(
        self, addresses: list[str], by: str, name: str = "", labels: list[str] | None = None
    ) -> tuple[str, int]:
        """A line for one machine, which gets this name and these labels. The one before it stops working."""
        wanted = check_name(name, self.machines.names()) if name else ""
        until = int(time.time() + LINE_SECONDS)
        self._line = _Line(secrets.token_bytes(16), until, by, wanted, check_labels(labels or []))
        text = device.make_line(
            device.PairingLine(addresses, self.port(), self.identity.fingerprint, self._line.key, self._line.until)
        )
        return text, self._line.until

    # The person here -------------------------------------------------------------------------------------
    async def find_code(self, code: str, by: str, name: str = "", labels: list[str] | None = None) -> Request:
        """The machine that shows this code, once it has proved it. It is added when a person says yes."""
        key = device.read_code(code)
        tag = device.code_tag(key)
        for request in self.waiting.values():
            if request.tag == tag:
                return request
        wanted = check_name(name, self.machines.names()) if name else ""
        search = self._searches.get(tag)
        if search is None:
            found: asyncio.Future[Request] = asyncio.get_running_loop().create_future()
            search = self._searches[tag] = _Search(key, by, wanted, check_labels(labels or []), found)
            self.changed("window")
        try:
            async with asyncio.timeout(CODE_SECONDS):
                return await asyncio.shield(search.found)
        except TimeoutError:
            if search.heard:
                raise NoRequest(
                    "the machine was heard but did not reach this computer: a firewall may stop it"
                ) from None
            raise NoRequest(
                "the machine was not heard. Does it show this code now, and is it on the same network? Over a VPN, "
                f"start it with --hub and this computer's address, or use `{guide.called()} pair --line`"
            ) from None
        finally:
            if self._searches.get(tag) is search:
                del self._searches[tag]
            self.changed("window")

    async def answer(
        self, request_id: str, yes: bool, by: str, name: str = "", labels: list[str] | None = None
    ) -> Machine | None:
        """A person's answer. Gives the machine once it is added; None after a no. NoRequest when the machine does
        not wait any more, or when its own user says no. The same answer may come twice."""
        request = self.waiting.get(request_id)
        if request is None:
            if request_id not in self.ended:
                raise NoRequest(f"no machine waits as {request_id}")
            why, words = self.ended[request_id]
            raise NoRequest(f"it does not wait any more: {why}", words)
        if request.answer.done():
            if request.answer.result() != yes:
                raise NoRequest("this machine has had its answer already")
            return await asyncio.shield(request.outcome)
        if yes and name:
            request.name = check_name(name, self.machines.names())
        if yes and labels:
            request.labels = check_labels(labels)
        request.by = by
        request.answer.set_result(yes)
        return await asyncio.shield(request.outcome)

    # The machine -----------------------------------------------------------------------------------------
    def question(self, message: dict[str, Any], _address: str) -> dict[str, Any] | None:
        """The answer to a question over UDP, if it is for this hub now."""
        kind, tag, nonce = message.get("type"), message.get("tag"), message.get("nonce")
        fingerprint, port = self.identity.fingerprint, self.port()
        if kind == "find" and self.window_open:
            return {"type": "hub", "name": self.hub_name(), "port": port, "tag": device.hub_tag(fingerprint)}
        if kind == "announce" and isinstance(tag, str) and tag in self._searches:
            search = self._searches[tag]
            search.heard = True
            proof = device.proof(search.key, "invite", fingerprint, port.to_bytes(2, "big")).hex()
            return {"type": "invite", "tag": tag, "port": port, "fingerprint": fingerprint.hex(), "proof": proof}
        if kind == "seek" and isinstance(tag, str) and isinstance(nonce, str) and len(nonce) == 32:
            try:
                mine = device.seek_tag(fingerprint, bytes.fromhex(nonce))
            except ValueError:
                return None
            return {"type": "here", "port": port} if hmac.compare_digest(mine.encode(), tag.encode()) else None
        return None

    async def handle(self, stream: Stream, number: Any, method: str, params: dict[str, Any]) -> None:
        """The first message of a machine that is not paired. RpcError goes to the machine as the answer."""
        check_protocol(params)
        if method == "pair/request":
            await self._by_digits(stream, number, params)
        elif method == "pair/line":
            await self._by_line(stream, number, params)
        elif method == "pair/code":
            await self._by_code(stream, number, params)
        else:
            raise RpcError(device.METHOD_NOT_FOUND, f"{method} is not a way to begin")

    def _proved(self, key: bytes, params: dict[str, Any]) -> bool:
        try:
            nonce, given = bytes.fromhex(params["nonce"]), bytes.fromhex(params["proof"])
        except (KeyError, TypeError, ValueError):
            return False
        expected = device.proof(key, "device", self.identity.fingerprint, nonce)
        return len(nonce) == 16 and hmac.compare_digest(given, expected)

    async def _by_line(self, stream: Stream, number: Any, params: dict[str, Any]) -> None:
        line = self._line
        if line is None or line.until < time.time() or line.tries >= LINE_TRIES:
            raise RpcError(device.PAIRING_EXPIRED, "this line was used already or is too old: show a new one")
        if not self._proved(line.key, params):
            line.tries += 1
            raise WrongSecret(device.PAIRING_REFUSED, "this line does not match")
        self._line = None  # one line, one machine
        self.changed("window")
        who, address, via = _described(params), stream.address, stream.via
        request = Request("", "line", who, address, via, 0, name=line.name, labels=line.labels, by=line.by)
        await self._admit(stream, number, request, params)

    async def _by_code(self, stream: Stream, number: Any, params: dict[str, Any]) -> None:
        tag = params.get("tag")
        search = self._searches.get(tag) if isinstance(tag, str) else None
        if search is None or search.found.done() or not self._proved(search.key, params):
            raise WrongSecret(device.PAIRING_REFUSED, "nobody here looks for this code")
        request = self._wait("code", stream, params, tag=str(tag), name=search.name, labels=search.labels, by=search.by)
        search.found.set_result(request)
        # Showing the code was the yes of the machine's user: only the yes here is missing.
        await self._agree(stream, request, params, confirm=number)

    async def _by_digits(self, stream: Stream, number: Any, params: dict[str, Any]) -> None:
        commit, address = params.get("commit"), stream.address
        if not self.window_open:
            raise RpcError(
                device.NOT_PAIRING,
                f"{self.hub_name()} is not adding machines now. Run `{guide.called()} pair` on it",
            )
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{64}", commit):
            raise RpcError(device.INVALID_PARAMS, "commit is a SHA-256 in hexadecimal")
        if (
            address in self._busy
            or self._paused.get(address, 0.0) > time.monotonic()
            or len(self.waiting) >= MAX_WAITING
        ):
            raise RpcError(
                device.PAIRING_REFUSED,
                "a request from this address is waiting or has just ended. Try again in a minute",
            )
        self._attempts += 1
        if self._attempts > MAX_ATTEMPTS:
            self.close_window()
            self.closed = "too many requests came from the network"
            raise RpcError(device.NOT_PAIRING, f"{self.closed}: pairing by digits is closed")
        self._busy.add(address)
        added = False
        try:
            mine = secrets.token_bytes(16)
            await stream.answer(number, protocol=device.PROTOCOLS[-1], nonce=mine.hex(), hub={"name": self.hub_name()})
            reveal = await stream.read(NEXT_WORD, NEXT_MESSAGE)
            given = reveal.get("params")
            try:
                theirs = bytes.fromhex(given["nonce"]) if isinstance(given, dict) else b""
            except (KeyError, TypeError, ValueError):
                theirs = b""
            if reveal.get("method") != "pair/reveal" or not hmac.compare_digest(device.commitment(theirs), commit):
                raise LinkLost("the number is not the one that was promised")
            await stream.answer(reveal.get("id"))
            digits = device.check_digits(self.identity.fingerprint, theirs, mine)
            added = await self._agree(stream, self._wait("digits", stream, params, digits=digits), params)
        finally:
            self._busy.discard(address)
            if not added:
                self._paused[address] = time.monotonic() + REFUSAL_PAUSE

    def _wait(self, how: str, stream: Stream, params: dict[str, Any], **more: Any) -> Request:
        return self.expect(how, _described(params), stream.address, stream.via, **more)

    def expect(self, how: str, machine: dict[str, str], address: str, via: str, **more: Any) -> Request:
        """Put a machine before the person here. Whoever does it calls finish() in the end."""
        until = time.time() + REQUEST_SECONDS
        request = Request(f"r{next(self._numbers)}", how, machine, address, via, until, **more)
        self.waiting[request.id] = request
        self.changed("request")
        return request

    def finish(
        self, request: Request, why: str, machine: Machine | None = None, words: str = "", reason: str = ""
    ) -> None:
        """A request waits no more. Whoever answered it hears how it ended."""
        self.waiting.pop(request.id, None)
        self.ended[request.id] = why, words
        for old in list(self.ended)[:-MAX_ATTEMPTS]:
            del self.ended[old]
        if machine is not None:
            request.outcome.set_result(machine)
        elif not request.answer.done():
            request.outcome.cancel()
        elif request.answer.result():
            request.outcome.set_exception(NoRequest(f"the machine was not added: {why}", words, reason))
        else:
            request.outcome.set_result(None)
        self.changed("request")

    async def _agree(self, stream: Stream, request: Request, params: dict[str, Any], confirm: Any = None) -> bool:
        """Wait for two yeses, in any order: a person's here, and `pair/confirm` from the machine, which is sent
        after a yes there. The machine gets its credentials after both and nothing before."""
        who, machine = request.machine["name"] or request.address, None
        why, reason = f"nobody on {self.hub_name()} answered in time", "late"
        word = asyncio.create_task(stream.read(None, NEXT_MESSAGE))
        try:
            while True:
                if word.done():
                    if word.exception() is not None:
                        why, reason = f"{who} closed the connection", "left"
                        break
                    message = word.result()
                    if message.get("method") != "pair/confirm" or confirm is not None:
                        why, reason = f"the answer on {who} was no", "refused_there"
                        break
                    confirm = message.get("id")
                    word = asyncio.create_task(stream.read(None, NEXT_MESSAGE))
                if request.answer.done():
                    if not request.answer.result():
                        why, reason = f"the answer on {self.hub_name()} was no", "refused_here"
                        break
                    if confirm is not None:
                        machine = await self._admit(stream, confirm, request, params)
                        why = f"it was added as {machine.name}"
                        return True
                pending = {item for item in (word, request.answer) if not item.done()}
                left = request.until - time.time()
                if left <= 0:
                    break
                await asyncio.wait(pending, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            await self._turn_away(stream, confirm, why)
            return False
        except LinkLost:
            why, reason = f"{who} left before it had its credentials", "left"
            return False
        finally:
            word.cancel()
            self.finish(request, why, machine, reason=reason)

    @staticmethod
    async def _turn_away(stream: Stream, confirm: Any, why: str) -> None:
        try:
            if confirm is None:
                await stream.tell("pair/refused", message=why)
            else:
                await stream.refuse(confirm, RpcError(device.PAIRING_REFUSED, why))
        except LinkLost:
            pass

    async def _admit(self, stream: Stream, number: Any, request: Request, params: dict[str, Any]) -> Machine:
        machine, secret = self.machines.make(request.machine, request.name, request.labels, params)
        machine.how, machine.address, machine.via = request.how, request.address, request.via
        # First the machine, then the list: one that never got its credentials would stay in the list for ever.
        await stream.answer(number, id=machine.id, secret=secret, hub={"name": self.hub_name()})
        self.machines.add(machine, by=request.by)
        return machine


def _described(params: dict[str, Any]) -> dict[str, str]:
    given = params.get("machine")
    name = given.get("name") if isinstance(given, dict) else ""
    return {"name": tidy_name(name) if isinstance(name, str) and name.strip() else "", **clean_info(given)}
