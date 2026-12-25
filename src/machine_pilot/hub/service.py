"""The hub as a whole: its parts joined, and the port opened and closed as they need it."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from .. import guide
from ..selection import SelectionError, check_labels, check_name
from .bluetooth import Bluetooth
from .calls import Calls
from .files import Files
from .links import Link, LinkLost, NotConnected, Stream, WrongSecret
from .machines import Machines
from .network import Network
from .pairing import NEXT_WORD, REQUEST_SECONDS, WINDOW_SECONDS, Pairing, Request
from .screens import Screens
from .ssh import Ssh, Target
from .store import Config, Identity, Journal, Machine, clean_info

FAILURES, FAILURES_FOR = 8, 60.0
MAX_STRANGERS = 64  # connections that have not said yet who they are
STRANGERS_MESSAGE = 64 * 1024


log = logging.getLogger("machine_pilot")


class PortError(OSError):
    """The port for machines cannot be opened. The text says what to do."""


class Guard:
    """Addresses that came with wrong secrets. After a few in a minute they are not listened to."""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}

    def blocks(self, address: str) -> bool:
        now = time.monotonic()
        recent = [moment for moment in self._failures.get(address, []) if now - moment < FAILURES_FOR]
        if recent:
            self._failures[address] = recent
        else:
            self._failures.pop(address, None)
        return len(recent) >= FAILURES

    def failed(self, address: str) -> None:
        self._failures.setdefault(address, []).append(time.monotonic())


class Hub:
    def __init__(self, folder: Path | None = None):
        self.folder = device.make_private(folder or device.state_folder() / "hub")
        self.config = Config.load(self.folder / "config.json")
        self.journal = Journal(self.folder / "journal.jsonl")
        self.identity = Identity(self.folder)
        self.ssh = Ssh(self.config, self.folder)
        mark = self.identity.fingerprint.hex()[:8]
        self.machines = Machines(self.folder / "machines.json", self.journal, self.ssh, self.changed, mark)
        self.pairing = Pairing(
            self.identity, lambda: self.config.hub_name, lambda: self.config.port, self.machines, self.changed
        )
        self.network = Network(self.identity, self.config, self._caller, self.pairing.question)
        self.bluetooth = Bluetooth(self.identity, self.config, self._caller)
        self.calls = Calls(self.folder / "calls", self.machines, self.journal, self.changed)
        self.files = Files(self.machines, self.journal)
        self.screens = Screens(self.machines, self.journal, lambda: self.config.hub_name)
        self.port_error = ""
        self.watchers: list[Callable[[str], None]] = []
        self.strangers = 0
        self._guard = Guard()
        self._wake = asyncio.Event()
        self._port = asyncio.Lock()
        self._keeper: asyncio.Task[None] | None = None
        self._asked: set[asyncio.Task[None]] = set()

    @property
    def busy(self) -> bool:
        """There is work that would stop in the middle without this process."""
        return self.calls.busy or self.files.writing > 0

    def changed(self, what: str) -> None:
        """Something a client may be showing is different now: machines, a request, the window, a job."""
        self._wake.set()
        for watcher in list(self.watchers):
            watcher(what)

    async def start(self) -> None:
        self._keeper = asyncio.create_task(self._keep_port())
        self.calls.resume()

    async def close(self) -> None:
        if self._keeper is not None:
            self._keeper.cancel()
        for task in self._asked:
            task.cancel()
        await self.calls.close()
        await self.screens.close()
        await self.network.close()
        self.bluetooth.close()
        await self.machines.close()
        await self.ssh.close()

    # The port --------------------------------------------------------------------------------------------
    async def _set_port(self) -> None:
        """Open while a machine may call, closed otherwise: whoever has none is asked nothing by a firewall."""
        adding = self.pairing.needed_until() > 0
        ways = {row.via for row in self.machines.rows if row.kind == "device"}
        if self.config.bluetooth and (adding or "bluetooth" in ways):
            self.bluetooth.open()
        else:
            self.bluetooth.close()
        async with self._port:
            if adding or "network" in ways:
                try:
                    await self.network.open()
                    self.port_error = ""
                except OSError as exc:
                    self.port_error = (
                        f"port {self.config.port} cannot be opened ({exc.strerror or exc}). If another program has it, "
                        f"choose another one: `{guide.called()} config port NUMBER`"
                    )
                    raise PortError(self.port_error) from None
            else:
                await self.network.close()

    async def _keep_port(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self._set_port()
            except PortError:
                pass  # shown by status(); tried again below
            until = self.pairing.needed_until()
            wait = 10.0 if self.port_error else until - time.time() + 0.05 if until else None
            try:
                async with asyncio.timeout(wait):
                    await self._wake.wait()
            except TimeoutError:
                continue

    async def configure(self, changes: dict[str, Any]) -> None:
        """Change settings, all of them or none, and use them at once."""
        wanted = replace(self.config)
        for key, value in changes.items():
            wanted.change(key, value)
        if wanted.bluetooth and not device.bluetooth_available():
            raise ValueError("Bluetooth cannot be used here: Python has it on Linux and Windows only")
        moved = (wanted.port, wanted.listen) != (self.config.port, self.config.listen)
        radio = (self.config.bluetooth, self.config.bluetooth_channel)
        switched = (wanted.bluetooth, wanted.bluetooth_channel) != radio
        for item in fields(Config):
            setattr(self.config, item.name, getattr(wanted, item.name))
        self.config.save(self.folder / "config.json")
        if moved:
            await self.network.close()
        if switched:
            self.bluetooth.close()
            self.machines.drop("bluetooth", "Bluetooth was switched off")
        self.changed("config")
        await self._set_port()

    # Adding and removing machines ------------------------------------------------------------------------
    async def open_window(self, seconds: float = WINDOW_SECONDS) -> float:
        until = self.pairing.open_window(seconds)
        try:
            await self._set_port()
        except PortError:
            self.pairing.close_window()
            raise
        return until

    async def close_window(self) -> None:
        self.pairing.close_window()
        await self._set_port()

    async def new_line(self, by: str = "", name: str = "", labels: list[str] | None = None) -> dict[str, Any]:
        addresses = self.network.addresses()
        if not addresses:
            raise PortError("this computer has no address on any network")
        line, until = self.pairing.new_line(addresses, by, name, labels)
        await self._set_port()
        return {"line": line, "until": until, "addresses": addresses, "port": self.config.port}

    async def find_code(self, code: str, by: str, name: str = "", labels: list[str] | None = None) -> Request:
        search = asyncio.create_task(self.pairing.find_code(code, by, name, labels))
        try:
            await asyncio.sleep(0)  # it has begun: the port is needed now
            await self._set_port()
            return await search
        finally:
            search.cancel()

    async def add_server(self, text: str, name: str = "", labels: list[str] | None = None, by: str = "") -> Machine:
        """Add a server that the user can reach with `ssh`. It has to be there now."""
        target = Target.read(text)
        name, labels = self._check_server(target, name, labels or [])
        session = await self.ssh.open(target)
        try:
            self._check_server(target, name, labels)  # it may have been added meanwhile
        except SelectionError:
            session.close()
            raise
        info = clean_info(session.hello.get("machine"))
        # A name says more than an address, and what the user typed more than what a server calls itself.
        shown = info["hostname"] if re.fullmatch(r"[0-9.]+|.*:.*", target.host) else target.host
        machine, _ = self.machines.make({"name": shown, **info}, name, labels, session.hello)
        machine.kind, machine.how, machine.via, machine.secret_hash = "ssh", "ssh", "ssh", ""
        machine.ssh = machine.address = str(target)
        self.machines.add(machine, by)
        self.machines.take(machine, session)
        return machine

    def _check_server(self, target: Target, name: str, labels: list[str]) -> tuple[str, list[str]]:
        for row in self.machines.rows:
            if row.ssh == str(target):
                raise SelectionError(f"{target} is in the list already, as {row.name}")
        return check_name(name, self.machines.names()) if name else "", check_labels(labels)

    def ask_for_server(self, text: str, by: str, name: str = "", labels: list[str] | None = None) -> Request:
        """A model wants a server. Nothing is sent there, not even a question to DNS, before a person says yes."""
        target = Target.read(text)
        for request in self.pairing.waiting.values():
            if request.how == "ssh" and request.address == str(target):
                return request
        name, labels = self._check_server(target, name, labels or [])
        request = self.pairing.expect("ssh", {"name": target.host}, str(target), "ssh", name=name, labels=labels, by=by)
        task = asyncio.create_task(self._add_when_agreed(request))
        self._asked.add(task)
        task.add_done_callback(self._asked.discard)
        return request

    async def _add_when_agreed(self, request: Request) -> None:
        machine, why, words = None, "nobody answered in time", ""
        try:
            async with asyncio.timeout(REQUEST_SECONDS):
                yes = await asyncio.shield(request.answer)
            why = "the answer was no"
            if yes:
                machine = await self.add_server(request.address, request.name, request.labels, request.by)
                why = f"it was added as {machine.name}"
        except TimeoutError:
            pass
        except NotConnected as exc:
            why, words = str(exc), exc.words
        except ValueError as exc:
            why = str(exc)
        finally:
            self.pairing.finish(request, why, machine, words)

    async def remove(self, machine_id: str, by: str = "", clean: bool = False) -> Machine:
        return await self.machines.remove(machine_id, by, clean)

    # A machine calls -------------------------------------------------------------------------------------
    async def _caller(self, stream: Stream) -> None:
        if self._guard.blocks(stream.address) or self.strangers >= MAX_STRANGERS:
            stream.close()
            return
        try:
            self.strangers += 1
            try:
                known = await self._meet(stream)
            finally:
                self.strangers -= 1
            if known is not None:
                await self.machines.stay(*known)
        except Exception:
            log.exception("a call from %s ended in a mistake of the hub", stream.address)
        finally:
            stream.close()

    async def _meet(self, stream: Stream) -> tuple[Machine, Link, Any] | None:
        """The first words of whoever calls. Gives the machine if it is one of ours, and the number of its hello."""
        number = None
        try:
            message = await stream.read(NEXT_WORD, STRANGERS_MESSAGE)
            number, method, params = message.get("id"), message.get("method"), message.get("params", {})
            if not isinstance(method, str) or not isinstance(params, dict) or number is None:
                raise RpcError(device.INVALID_REQUEST, "this is not a request")
            if method == "hello":
                return *self.machines.welcome(stream, params), number
            await self.pairing.handle(stream, number, method, params)
        except RpcError as exc:
            if isinstance(exc, WrongSecret):
                self._guard.failed(stream.address)
            try:
                await stream.refuse(number, exc)
            except LinkLost:
                pass
        except LinkLost:
            pass
        return None
