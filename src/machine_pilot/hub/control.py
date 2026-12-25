"""How programs of this user talk to the hub: on 127.0.0.1, at a port the system picks, with a key from hub.json.

Another user of the computer can reach the port but cannot read the file. Neither side sends the key: each proves
with it that it has read the file, so a program that got the port of a dead hub learns nothing. After that it is
JSON-RPC as with machines (docs/PROTOCOL.md, "Messages"). A request can be repeated safely, except for edits of files.
"""

from __future__ import annotations

import asyncio
import ctypes
import hmac
import json
import logging
import os
import secrets
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from .. import __version__
from ..selection import SelectionError
from . import API
from .calls import CallError
from .files import BUDGET as FILES_BUDGET
from .links import LinkLost, NotConnected, Progress, Refusal, Stream, Told
from .output import BUDGET
from .pairing import WINDOW_SECONDS
from .service import Hub, PortError
from .ssh import Target
from .store import Machine

REFUSED = 3001
HANDSHAKE_SECONDS = 10.0
MOST_WAIT = 3600.0
JOURNAL_AT_ONCE = 2 * 1024 * 1024

log = logging.getLogger("machine_pilot")


@dataclass(eq=False)
class Client:
    stream: Stream
    name: str = ""
    version: str = ""
    pid: int = 0
    only: str = ""  # the label of the machines it may see; empty for all
    local_files: str = ""  # the folder of this computer that its user opened for copies; empty for none
    tasks: set[asyncio.Task[None]] = field(default_factory=set)

    def spawn(self, work: Any) -> None:
        """Work that ends together with this client."""
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def tell(self, method: str, **params: Any) -> None:
        try:
            await self.stream.tell(method, **params)
        except LinkLost:
            pass


class Params:
    """The parameters of a request, each checked when it is taken."""

    def __init__(self, given: Any):
        if not isinstance(given, dict):
            raise RpcError(device.INVALID_REQUEST, "params is an object")
        self._given = given

    def has(self, name: str) -> bool:
        return self._given.get(name) is not None

    def text(self, name: str, default: str | None = None) -> str:
        value = self._given.get(name, default)
        if not isinstance(value, str):
            raise RpcError(device.INVALID_PARAMS, f"{name} is a text")
        return value

    def texts(self, name: str, default: Sequence[str] | None = None) -> list[str]:
        value = self._given.get(name, default)
        if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
            raise RpcError(device.INVALID_PARAMS, f"{name} is a list of texts")
        return list(value)

    def number(self, name: str, default: float, most: float) -> float:
        value = self._given.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not value >= 0:
            raise RpcError(device.INVALID_PARAMS, f"{name} is a number, 0 or more")
        return min(value, most)

    def whole(self, name: str, default: int) -> int:
        value = self._given.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or abs(value) > 1 << 50:
            raise RpcError(device.INVALID_PARAMS, f"{name} is a whole number")
        return value

    def objects(self, name: str) -> list[Params]:
        value = self._given.get(name) or []
        if not isinstance(value, (list, tuple)):
            raise RpcError(device.INVALID_PARAMS, f"{name} is a list of objects")
        return [Params(item) for item in value]

    def flag(self, name: str) -> bool:
        value = self._given.get(name, False)
        if not isinstance(value, bool):
            raise RpcError(device.INVALID_PARAMS, f"{name} is true or false")
        return value

    def any(self, name: str) -> Any:
        """For whoever checks it."""
        return self._given.get(name)

    def numbers(self, name: str) -> list[float]:
        value = self._given.get(name) or []
        if not isinstance(value, (list, tuple)) or not all(type(item) in (int, float) for item in value):
            raise RpcError(device.INVALID_PARAMS, f"{name} is a list of numbers")
        return list(value)

    def monitor(self, name: str) -> int | str | None:
        value = self._given.get(name)
        if value is not None and value != "all" and type(value) is not int:
            raise RpcError(device.INVALID_PARAMS, f'{name} is a number, or "all"')
        return value

    def pairs(self, name: str) -> dict[str, Any]:
        value = self._given.get(name, {})
        if not isinstance(value, dict):
            raise RpcError(device.INVALID_PARAMS, f"{name} is an object")
        return value


def _image() -> str:
    """The program that a firewall knows this process by. In a virtual environment of Windows sys.executable is only
    what has started it."""
    if sys.platform == "win32":
        name = ctypes.create_unicode_buffer(32768)
        ctypes.windll.kernel32.GetModuleFileNameW(None, name, len(name))
        return name.value
    return sys.executable


def _readable_by_others(folder: Path) -> bool:
    if sys.platform == "win32":
        return False  # the home folder of a user is closed to others there
    return bool(folder.stat().st_mode & 0o077 and folder.parent.stat().st_mode & 0o077)


Method = Callable[[Client, Params], Awaitable[dict[str, Any]]]


class Control:
    def __init__(self, hub: Hub):
        self.hub = hub
        self.clients: set[Client] = set()
        self._key = secrets.token_bytes(32)
        self._server: asyncio.Server | None = None
        self._done = asyncio.Event()
        # What a client may ask that was started with --only: nothing that widens what it sees.
        self._for_all: dict[str, Method] = {
            "status": self._status,
            "machines": self._machines,
            "run": self._run,
            "job/read": self._read,
            "job/stop": self._stop_job,
            "job/cancel": self._cancel,
            "jobs": self._jobs,
            "file/read": self._read_file,
            "file/write": self._write_file,
            "copy": self._copy,
            "screen/look": self._look,
            "screen/act": self._act,
            "screen/cancel": self._cancel_screen,
            "watch": self._watch,
            "retire": self._retire,
            "introduce": self._introduce,
        }
        self._for_whole: dict[str, Method] = {
            "machine/rename": self._rename,
            "machine/switch": self._switch,
            "machine/label": self._label,
            "machine/screen": self._allow_screen,
            "screen/stop": self._stop_screen,
            "screen/state": self._screen_state,
            "machine/remove": self._remove,
            "server/add": self._add_server,
            "server/ask": self._ask_for_server,
            "pair/open": self._open,
            "pair/close": self._close,
            "pair/line": self._line,
            "pair/code": self._code,
            "pair/answer": self._answer,
            "requests": self._requests,
            "journal": self._journal,
            "examine": self._examine,
            "machine/try": self._try,
            "config": self._config,
            "stop": self._stop,
        }

    # Its life --------------------------------------------------------------------------------------------
    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        told = {
            "port": self.addresses()[0][1],
            "key": self._key.hex(),
            "pid": os.getpid(),
            "version": __version__,
            "api": API,
        }
        device.write_private(self.hub.folder / "hub.json", json.dumps(told))
        log.info("hub %s started, process %d", __version__, os.getpid())

    def addresses(self) -> list[tuple[str, int]]:
        return [listening.getsockname()[:2] for listening in self._server.sockets] if self._server else []

    async def until_done(self, idle: float) -> None:
        """Until it is told to end, or nobody has been here for a while and nothing is left to do."""
        free_since = time.monotonic()
        while not self._done.is_set():
            if self.clients or self.hub.busy or self.hub.pairing.needed_until():
                free_since = time.monotonic()
            left = free_since + idle - time.monotonic()
            if left <= 0:
                break
            try:
                async with asyncio.timeout(min(left, 5.0)):
                    await self._done.wait()
            except TimeoutError:
                continue

    def finish(self) -> None:
        self._done.set()

    def _finish_soon(self) -> None:
        asyncio.get_running_loop().call_later(0.05, self.finish)  # after the answer to whoever asked for it

    async def close(self) -> None:
        if self._server is None:
            return
        # First the file: from here on, a client that looks for a hub starts the next one.
        (self.hub.folder / "hub.json").unlink(missing_ok=True)
        self._server.close()
        for client in list(self.clients):
            client.stream.close()
        log.info("hub ended")

    # A client --------------------------------------------------------------------------------------------
    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        stream = Stream(reader, writer, "127.0.0.1", "control")
        client: Client | None = None
        try:
            client = await self._handshake(stream)
            self.clients.add(client)
            while True:
                client.spawn(self._handle(client, await stream.read(None)))
        except LinkLost:
            pass
        finally:
            stream.close()
            if client is not None:
                self.clients.discard(client)
                for task in list(client.tasks):
                    task.cancel()  # nobody waits for these answers. The commands on machines go on

    def _proof(self, label: str, *nonces: bytes) -> str:
        return device.proof(self._key, label, *nonces).hex()

    async def _handshake(self, stream: Stream) -> Client:
        try:
            hello = await stream.read(HANDSHAKE_SECONDS)
            params = Params(hello.get("params"))
            theirs, about = bytes.fromhex(params.text("nonce")), Params(params.pairs("client"))
            if hello.get("method") != "hello" or len(theirs) != 16:
                raise ValueError("not a hello")
            mine = secrets.token_bytes(16)
            answer = {
                "api": API,
                "version": __version__,
                "nonce": mine.hex(),
                "proof": self._proof("hub", theirs, mine),
            }
            await stream.answer(hello.get("id"), **answer)
            enter = await stream.read(HANDSHAKE_SECONDS)
            params = Params(enter.get("params"))
            expected = self._proof("client", mine, theirs)
            if enter.get("method") != "enter" or not hmac.compare_digest(
                params.text("proof").encode(), expected.encode()
            ):
                await stream.refuse(enter.get("id"), RpcError(REFUSED, "the proof does not fit"))
                raise ValueError("no proof")
            await stream.answer(enter.get("id"))
            self.hub.ssh.hear_of_agent(params.text("agent", ""))
        except (RpcError, ValueError):
            raise LinkLost("this is not a client of the hub") from None
        name, version = device.clean(about.text("name", ""), 60), device.clean(about.text("version", ""), 20)
        only, local_files = params.text("only", "").strip().lower(), params.text("local_files", "")
        return Client(stream, name, version, int(about.number("pid", 0, 1 << 32)), only, local_files)

    async def _handle(self, client: Client, message: dict[str, Any]) -> None:
        number, name = message.get("id"), message.get("method")
        try:
            result = await self._method(client, name)(client, Params(message.get("params", {})))
        except RpcError as exc:
            refusal = exc
        except Told as exc:
            refusal = Refusal(REFUSED, str(exc), exc.words, exc.reason)
        except (SelectionError, LinkLost, PortError, ValueError) as exc:  # LinkLost: the one to a machine
            refusal = RpcError(REFUSED, str(exc))
        except Exception:
            log.exception("%s failed", name)
            refusal = RpcError(device.INTERNAL_ERROR, "the hub made a mistake. What happened is in hub.log")
        else:
            try:
                await client.stream.answer(number, **result)
                return
            except LinkLost:
                return
            except Exception:  # it cannot be written down
                log.exception("the answer to %s", name)
                refusal = RpcError(device.INTERNAL_ERROR, "the hub made a mistake. What happened is in hub.log")
        try:
            await client.stream.refuse(number, refusal)
        except LinkLost:
            pass

    def _method(self, client: Client, name: Any) -> Method:
        if name in self._for_all:
            return self._for_all[name]
        if name not in self._for_whole:
            raise RpcError(device.METHOD_NOT_FOUND, f"this hub does not know {name}")
        if client.only:
            raise RpcError(
                REFUSED,
                f"this program was started for the machines labelled {client.only!r} (--only) and cannot do that",
            )
        return self._for_whole[name]

    # The hub itself --------------------------------------------------------------------------------------
    async def _status(self, client: Client, _: Params) -> dict[str, Any]:
        hub = self.hub
        return {
            "version": __version__,
            "pid": os.getpid(),
            "folder": str(hub.folder),
            "name": hub.config.hub_name,
            "port": hub.config.port,
            "listening": hub.network.addresses() if hub.network.is_open else [],
            "port_error": hub.port_error,
            "bluetooth": {
                "on": hub.config.bluetooth,
                "available": device.bluetooth_available(),
                "address": hub.bluetooth.address,
                "channel": hub.config.bluetooth_channel,
                "error": hub.bluetooth.error,
            },
            "window_until": hub.pairing.window_until if hub.pairing.window_open else 0,
            "clients": [{"name": one.name, "version": one.version, "pid": one.pid} for one in self.clients],
        }

    async def _examine(self, client: Client, _: Params) -> dict[str, Any]:
        """What only the hub can see, for `doctor`."""
        servers = {row.name: Target.read(row.ssh) for row in self.hub.machines.rows if row.kind == "ssh"}
        return {
            "ssh": await self.hub.ssh.look(servers),
            "image": _image(),
            "readable_by_others": _readable_by_others(self.hub.folder),
        }

    async def _try(self, client: Client, params: Params) -> dict[str, Any]:
        """Reach a machine now, or say why that does not work."""
        began, problem, words, reason = time.monotonic(), "", "", ""
        try:
            await self.hub.machines.reach(self._one(client, params), began, patient=False)
        except NotConnected as exc:
            problem, words, reason = str(exc), exc.words, exc.reason
        seconds = round(time.monotonic() - began, 2)
        return {"problem": problem, "words": words, "reason": reason, "seconds": seconds}

    async def _introduce(self, client: Client, params: Params) -> dict[str, Any]:
        client.name = device.clean(params.text("name"), 60)
        return {}

    async def _watch(self, client: Client, _: Params) -> dict[str, Any]:
        """Tell this client of every change with an `event`, until it leaves."""
        pending: set[str] = set()

        async def tell(what: str) -> None:
            await asyncio.sleep(0.05)  # many changes at once make one event
            pending.discard(what)
            await client.tell("event", what=what)

        def watcher(what: str) -> None:
            if client not in self.clients:
                self.hub.watchers.remove(watcher)
            elif what not in pending:
                pending.add(what)
                client.spawn(tell(what))

        self.hub.watchers.append(watcher)
        return {}

    async def _retire(self, client: Client, _: Params) -> dict[str, Any]:
        """A newer client starts a newer hub in place of this one, unless there is work that cannot be handed over."""
        if self.hub.busy:
            return {"retiring": False}
        log.info("%s %s starts a newer hub", client.name, client.version)
        self._finish_soon()
        return {"retiring": True}

    async def _stop(self, client: Client, _: Params) -> dict[str, Any]:
        self._finish_soon()
        return {}

    async def _config(self, client: Client, params: Params) -> dict[str, Any]:
        changes = params.pairs("set")
        if changes:
            await self.hub.configure(changes)
        return asdict(self.hub.config)

    async def _journal(self, client: Client, params: Params) -> dict[str, Any]:
        entries = self.hub.journal.tail(int(params.number("count", 50, 10000)))
        room, first = JOURNAL_AT_ONCE, len(entries)
        while first and room > 0:  # the latest, as far as one message takes them
            first -= 1
            room -= len(json.dumps(entries[first], ensure_ascii=False).encode())
        return {"entries": entries[first:]}

    # Machines --------------------------------------------------------------------------------------------
    async def _machines(self, client: Client, params: Params) -> dict[str, Any]:
        await self.hub.machines.settle(params.number("wait", 0, 60))
        return {"machines": self.hub.machines.public(client.only)}

    def _one(self, client: Client, params: Params) -> Machine:
        found = self.hub.machines.select([params.text("machine")], client.only, off=True)
        if len(found) != 1:
            raise SelectionError("name one machine")
        return found[0]

    async def _rename(self, client: Client, params: Params) -> dict[str, Any]:
        row = self.hub.machines.rename(self._one(client, params).id, params.text("name"), by=client.name)
        return {"machine": row.public()}

    async def _label(self, client: Client, params: Params) -> dict[str, Any]:
        rows = self.hub.machines.select(params.texts("on"), client.only, off=True)
        self.hub.machines.relabel(rows, params.texts("add", []), params.texts("remove", []), by=client.name)
        return {"machines": [row.public() for row in rows]}

    async def _switch(self, client: Client, params: Params) -> dict[str, Any]:
        rows = self.hub.machines.select(params.texts("on"), client.only, off=True)
        self.hub.machines.switch(rows, off=params.flag("off"), by=client.name)
        if params.flag("off"):
            self.hub.screens.leave(rows)
        return {"machines": [row.public() for row in rows]}

    async def _allow_screen(self, client: Client, params: Params) -> dict[str, Any]:
        """The user lets agents look at the screens of machines, or use their mouse and keyboard, or neither."""
        rows = self.hub.machines.select(params.texts("on"), client.only, off=True)
        self.hub.screens.allow(rows, params.text("screen"), by=client.name)
        await self.hub.screens.refresh(rows)
        return {"machines": self._rows(rows)}

    async def _stop_screen(self, client: Client, params: Params) -> dict[str, Any]:
        rows = self.hub.machines.select(params.texts("on"), client.only, off=True)
        self.hub.screens.stop(rows, by=client.name)
        return {"machines": self._rows(rows)}

    async def _screen_state(self, client: Client, params: Params) -> dict[str, Any]:
        """Ask machines anew whether their screens can be seen now: one that was locked may be open again."""
        named = params.texts("on", [])  # without it all, and none is no mistake then
        rows = self.hub.machines.select(named, client.only, off=True) if named else list(self.hub.machines.rows)
        await self.hub.screens.refresh(rows)
        return {"machines": self._rows(rows)}

    def _rows(self, rows: Sequence[Machine]) -> list[dict[str, Any]]:
        """These machines as the list has them."""
        ids = {row.id for row in rows}
        return [row for row in self.hub.machines.public() if row["id"] in ids]

    async def _remove(self, client: Client, params: Params) -> dict[str, Any]:
        row = await self.hub.remove(self._one(client, params).id, by=client.name, clean=params.flag("clean"))
        return {"machine": row.public()}

    async def _add_server(self, client: Client, params: Params) -> dict[str, Any]:
        name, labels = params.text("name", ""), params.texts("labels", [])
        row = await self.hub.add_server(params.text("target"), name, labels, by=client.name)
        return {"machine": row.public()}

    async def _ask_for_server(self, client: Client, params: Params) -> dict[str, Any]:
        name, labels = params.text("name", ""), params.texts("labels", [])
        return {"request": self.hub.ask_for_server(params.text("target"), client.name, name, labels).public()}

    # Adding machines -------------------------------------------------------------------------------------
    async def _open(self, client: Client, params: Params) -> dict[str, Any]:
        until = await self.hub.open_window(params.number("seconds", WINDOW_SECONDS, 3600))
        addresses, radio = self.hub.network.addresses(), self.hub.bluetooth
        port = self.hub.config.port
        return {
            "until": until,
            "addresses": addresses,
            "port": port,
            "bluetooth": radio.address if radio.is_open else "",
        }

    async def _close(self, client: Client, _: Params) -> dict[str, Any]:
        await self.hub.close_window()
        return {}

    async def _line(self, client: Client, params: Params) -> dict[str, Any]:
        return await self.hub.new_line(client.name, params.text("name", ""), params.texts("labels", []))

    async def _code(self, client: Client, params: Params) -> dict[str, Any]:
        name, labels = params.text("name", ""), params.texts("labels", [])
        found = await self.hub.find_code(params.text("code"), client.name, name, labels)
        return {"request": found.public()}

    async def _requests(self, client: Client, _: Params) -> dict[str, Any]:
        pairing = self.hub.pairing
        return {
            "requests": [request.public() for request in pairing.waiting.values()],
            # For the person in a terminal who is being asked about it.
            "ended": {one: f"{why}: {words}" if words else why for one, (why, words) in pairing.ended.items()},
            "window_until": pairing.window_until if pairing.window_open else 0,
            "closed": pairing.closed,
        }

    async def _answer(self, client: Client, params: Params) -> dict[str, Any]:
        name, labels = params.text("name", ""), params.texts("labels", [])
        by = params.text("by", client.name)
        machine = await self.hub.pairing.answer(params.text("request"), params.flag("yes"), by, name, labels)
        return {"machine": machine.public() if machine else None}

    # Commands --------------------------------------------------------------------------------------------
    def _progress(self, client: Client, params: Params) -> Progress | None:
        key = params.text("progress", "")
        if not key:
            return None
        return lambda done, total, text: client.spawn(
            client.tell("progress", key=key, done=done, total=total, text=text)
        )

    async def _run(self, client: Client, params: Params) -> dict[str, Any]:
        command = params.text("command")
        if not command.strip():
            raise CallError("the command is empty")
        if len(command.encode("utf-8", "replace")) > device.MAX_COMMAND:
            raise CallError(f"the command is longer than {device.MAX_COMMAND} bytes: put it into a file and run that")
        return await self.hub.calls.run(
            command,
            params.texts("on"),
            cwd=params.text("cwd", ""),
            wait=params.number("wait", 50, MOST_WAIT),
            stop_after=params.number("stop_after", device.STOP_AFTER, 1e9),
            one_by_one=params.flag("one_by_one"),
            token=params.text("token", ""),
            client=client.name,
            only=client.only,
            progress=self._progress(client, params),
            budget=int(params.number("budget", BUDGET, device.MAX_READ)),
        )

    async def _read(self, client: Client, params: Params) -> dict[str, Any]:
        return await self.hub.calls.read(
            params.text("job"),
            offset=int(params.number("offset", 0, 1 << 50)) if params.has("offset") else None,
            wait=params.number("wait", 0, MOST_WAIT),
            only=client.only,
            progress=self._progress(client, params),
            budget=int(params.number("budget", BUDGET, device.MAX_READ)),
        )

    async def _stop_job(self, client: Client, params: Params) -> dict[str, Any]:
        return await self.hub.calls.stop(params.text("job"), only=client.only, by=client.name)

    async def _cancel(self, client: Client, params: Params) -> dict[str, Any]:
        await self.hub.calls.cancel(params.text("token"), by=client.name)
        return {}

    # Files -----------------------------------------------------------------------------------------------
    async def _read_file(self, client: Client, params: Params) -> dict[str, Any]:
        return await self.hub.files.read(
            params.texts("on"),
            params.text("path"),
            first=params.whole("first", 1),
            count=params.whole("count", 2000),
            only=client.only,
            client=client.name,
            budget=int(params.number("budget", FILES_BUDGET, device.MAX_READ)),
        )

    async def _write_file(self, client: Client, params: Params) -> dict[str, Any]:
        edits = [(one.text("old"), one.text("new")) for one in params.objects("edits")]
        if params.has("content") == bool(edits):
            raise CallError("give either content, for the whole file, or edits, to change places in it")
        return await self.hub.files.write(
            params.texts("on"),
            params.text("path"),
            content=params.text("content") if params.has("content") else None,
            edits=edits,
            only=client.only,
            client=client.name,
        )

    async def _copy(self, client: Client, params: Params) -> dict[str, Any]:
        return await self.hub.calls.copy(
            params.text("source"),
            params.text("path"),
            params.texts("to"),
            params.text("to_path"),
            overwrite=params.flag("overwrite"),
            wait=params.number("wait", 50, MOST_WAIT),
            token=params.text("token", ""),
            client=client.name,
            only=client.only,
            local=client.local_files,
            progress=self._progress(client, params),
        )

    # Screens ---------------------------------------------------------------------------------------------
    async def _look(self, client: Client, params: Params) -> dict[str, Any]:
        return await self.hub.screens.look(
            params.texts("on"),
            region=params.numbers("region"),
            observation_id=params.text("observation_id", ""),
            window_id=params.text("window_id", ""),
            monitor=params.monitor("monitor"),
            scale=params.number("scale", 0, 1),
            only=client.only,
            client=client.name,
            token=params.text("token", ""),
        )

    async def _act(self, client: Client, params: Params) -> dict[str, Any]:
        return await self.hub.screens.act(
            params.texts("on"),
            params.any("steps"),
            observation_id=params.text("observation_id", ""),
            look=params.flag("look"),
            only=client.only,
            client=client.name,
            token=params.text("token", ""),
        )

    async def _cancel_screen(self, client: Client, params: Params) -> dict[str, Any]:
        await self.hub.screens.cancel(params.text("token"))
        return {}

    async def _jobs(self, client: Client, params: Params) -> dict[str, Any]:
        return {"jobs": self.hub.calls.recent(int(params.number("count", 20, 200)), client.only)}
