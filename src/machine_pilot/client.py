"""A program's side of the hub: finds the hub of this user, starts it when there is none, and comes back to it."""

from __future__ import annotations

import asyncio
import hmac
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from . import __version__, guide
from .hub import API
from .hub.links import Link, LinkLost, NoAnswer, Progress, Refusal, Stream, Told

TRIES = 5
ANSWER = 180.0  # for an answer to come, beside the time that the request itself allows for something
PATIENCE = {"pair/answer": 340.0}  # the person at the other machine has five minutes


class HubError(Told):
    """The hub refused, or there is no hub to ask. The text is for whoever asked."""

    @property
    def whole(self) -> str:
        """For a person, who can tell the two voices apart."""
        return f"{self}: {self.words}" if self.words else str(self)


def is_newer(one: str, other: str) -> bool:
    def numbers(version: str) -> tuple[int, ...]:
        found = [int(number) for number in re.findall(r"\d+", version.partition("+")[0])[:3]]
        return tuple(found + [0] * (3 - len(found)))

    return numbers(one) > numbers(other)


def launch_hub(folder: Path, modules: Sequence[Path] = ()) -> subprocess.Popen[bytes]:
    """Start a hub that outlives this program. Two at once do no harm: the second finds the lock and leaves. modules:
    the folders with this package and all that it needs, where a program has brought them along without installing."""
    device.make_private(folder)
    log = folder / "hub.log"
    if log.exists() and log.stat().st_size > 1024 * 1024:
        log.replace(folder / "hub.log.1")
    # -P: a folder called machine_pilot where the client happens to stand must not be taken for the package.
    argv = [sys.executable, "-P", "-m", "machine_pilot", "_hub"]
    environment = dict(os.environ, **{device.HOME_VARIABLE: str(folder.parent)})
    if modules:
        environment.update(PYTHONPATH=os.pathsep.join(map(str, modules)), PYTHONNOUSERSITE="1")
    with log.open("ab") as stream:
        options: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": stream,
            "stderr": stream,
            "cwd": str(Path.home()),
            "env": environment,
        }
        if sys.platform != "win32":
            return subprocess.Popen(argv, start_new_session=True, **options)
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            # A client may end everything it started when it ends, through a job object. Leave that if it lets us.
            return subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
        except PermissionError:
            return subprocess.Popen(argv, creationflags=flags, **options)


class HubClient:
    """One program's connection to the hub. A call survives the death of the hub: it is made again to the next
    one, and a command that has begun is found there by its token and not started again."""

    def __init__(
        self,
        name: str,
        *,
        agent: str = "",
        version: str = __version__,
        only: str = "",
        local_files: str = "",
        folder: Path | None = None,
        launch: Callable[[Path], subprocess.Popen[bytes] | None] = launch_hub,
    ):
        self.name, self.version, self.only, self.local_files = name, version, only, local_files
        self.folder, self.pid = folder or device.state_folder() / "hub", os.getpid()
        self.agent = agent  # the ssh agent of the terminal this program was started in
        self.patience = 20.0  # for a hub to be there
        self._launch = launch
        self._lock = asyncio.Lock()
        self._link: Link | None = None
        self._listening: asyncio.Task[None] | None = None
        self._progress: dict[str, Progress] = {}
        self._events: set[asyncio.Queue[str]] = set()

    async def call(self, method: str, *, on_progress: Progress | None = None, **params: Any) -> dict[str, Any]:
        """Ask the hub. HubError with the hub's own words when it refuses."""
        began, wait = time.monotonic(), params.get("wait", 0)
        if method in ("run", "copy"):
            params.setdefault("token", secrets.token_hex(8))
        key = ""
        if on_progress is not None:
            key = params["progress"] = secrets.token_hex(4)
            self._progress[key] = on_progress
        try:
            for _ in range(TRIES):
                if "wait" in params:
                    params["wait"] = max(0.0, wait - (time.monotonic() - began))
                link = await self._connected()
                try:
                    patience = params.get("wait", 0) + PATIENCE.get(method, ANSWER)
                    return await link.ask(method, patience=patience, **params)
                except NoAnswer as exc:
                    raise HubError(f"the hub is there, but {exc}") from None
                except LinkLost:
                    if params.get("edits"):  # they fit only once: the next hub would find nothing to change
                        raise HubError(
                            "the hub ended while files were being changed. Read them to see which of them were"
                        ) from None
                    if method == "screen/act":  # a click that is made twice is another one
                        raise HubError(
                            "the hub ended while this was done. Look at the screen to see how far it came"
                        ) from None
                    continue  # the next hub is asked the same
                except RpcError as exc:
                    if exc.code == device.METHOD_NOT_FOUND:  # one of an earlier build runs on while somebody uses it
                        raise HubError(
                            f"{exc.message}: it is older than this program. `{guide.called()} stop` ends it, the "
                            "next one that starts is up to date, and commands on the machines go on meanwhile"
                        ) from None
                    said = (exc.words, exc.reason) if isinstance(exc, Refusal) else ()
                    raise HubError(exc.message, *said) from None
        finally:
            self._progress.pop(key, None)
        raise HubError(f"the hub ended {TRIES} times while it was asked. What it wrote is in {self.folder / 'hub.log'}")

    async def introduce(self, name: str) -> None:
        """Who uses this connection. An MCP client tells its name only after the server was started."""
        if name and name != self.name:
            self.name = name
            if self._link is not None and not self._link.why:
                await self.call("introduce", name=name)

    async def running(self) -> bool:
        """Whether there is a hub, without starting one."""
        async with self._lock:
            return (self._link is not None and not self._link.why) or await self._enter() is not None

    async def watch(self) -> AsyncIterator[str]:
        """What changes at the hub: machines, request, window, job, config. First, and after each break, "all"."""
        events: asyncio.Queue[str] = asyncio.Queue()
        self._events.add(events)
        try:
            while True:
                await self.call("watch")
                yield "all"
                while (what := await events.get()) != "gone":
                    yield what
        finally:
            self._events.discard(events)

    async def close(self) -> None:
        if self._link is not None:
            self._link.close("this program ended")
        if self._listening is not None:
            self._listening.cancel()
            await asyncio.wait({self._listening}, timeout=2)

    # Finding the hub -------------------------------------------------------------------------------------
    async def _connected(self) -> Link:
        async with self._lock:
            if self._link is not None and not self._link.why:
                return self._link
            started: subprocess.Popen[bytes] | None = None
            asked_to_retire = False
            problem = f"the hub does not answer. What it wrote is in {self.folder / 'hub.log'}"
            until = time.monotonic() + self.patience
            while time.monotonic() < until:
                found = await self._enter()
                if found is not None:
                    link, version, api = found
                    if not asked_to_retire and is_newer(self.version, version):
                        asked_to_retire = True
                        if await self._retire(link):
                            continue
                    if api == API:
                        return link
                    link.close("the hub speaks another version of the channel")
                    if not asked_to_retire:
                        raise HubError(
                            f"the hub here is version {version}, and this program is {self.version}: update it"
                        )
                    problem = (
                        f"an older hub, version {version}, is in the middle of a command. Try again when it is done"
                    )
                    await asyncio.sleep(0.5)
                    continue
                if started is None or started.poll() is not None:
                    if started is not None and started.returncode:
                        raise HubError(f"the hub did not start: {self._last_words()}")
                    started = self._launch(self.folder)
                await asyncio.sleep(0.05)
            raise HubError(problem)

    def _last_words(self) -> str:
        try:
            lines = (self.folder / "hub.log").read_text(encoding="utf-8", errors="replace").strip().splitlines()
        except OSError:
            lines = []
        return lines[-1] if lines else "it said nothing"

    async def _enter(self) -> tuple[Link, str, int] | None:
        """Connect to the hub that hub.json names, if it is one and lives. Gives its version and its channel's."""
        told = device.read_json(self.folder / "hub.json")
        try:
            key, port = bytes.fromhex(told["key"]), int(told["port"])
            async with asyncio.timeout(5):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except (KeyError, TypeError, ValueError, OSError):
            return None
        link = Link(Stream(reader, writer, "127.0.0.1", "control"), self._heard, keep=False)
        listening = asyncio.create_task(link.serve())
        try:
            mine = secrets.token_bytes(16)
            about = {"name": self.name, "version": self.version, "pid": self.pid}
            hello = await link.ask("hello", 10, api=[API], nonce=mine.hex(), client=about)
            theirs = bytes.fromhex(hello["nonce"])
            if not hmac.compare_digest(hello["proof"], device.proof(key, "hub", mine, theirs).hex()):
                raise ValueError("not our hub")
            proof = device.proof(key, "client", theirs, mine).hex()
            await link.ask("enter", 10, proof=proof, only=self.only, local_files=self.local_files, agent=self.agent)
            if self.name != about["name"]:  # told meanwhile
                await link.ask("introduce", 10, name=self.name)
        except (LinkLost, RpcError, KeyError, TypeError, ValueError):
            link.close("this is not the hub")
            return None
        listening.add_done_callback(lambda _: self._gone())
        self._link, self._listening = link, listening
        return link, str(hello.get("version") or "0"), hello.get("api") or 0

    @staticmethod
    async def _retire(link: Link) -> bool:
        """Ask an older hub to make room for one of this version. It stays while it is in a rollout."""
        try:
            if not (await link.ask("retire", 10)).get("retiring"):
                return False
        except LinkLost:
            return True
        except RpcError:
            return False
        for _ in range(100):
            if link.why:
                break
            await asyncio.sleep(0.05)
        link.close("a newer hub takes its place")
        return True

    def _heard(self, method: str, params: dict[str, Any]) -> None:
        if method == "progress" and params.get("key") in self._progress:
            self._progress[params["key"]](int(params["done"]), int(params["total"]), str(params["text"]))
        elif method == "event":
            for events in self._events:
                events.put_nowait(str(params.get("what")))

    def _gone(self) -> None:
        for events in self._events:
            events.put_nowait("gone")
