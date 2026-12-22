"""Commands on many machines as one call: `j12` for all of them, `j12/web1` for one. Copies are calls too.

The promise is that a command runs once on each machine, whatever breaks. It rests on three things: a machine
starts a job id only once; the hub writes down the ids it will use before it sends the first one; and whoever is
cut off asks again under the same id (the hub a machine) or the same token (a client the hub).
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import secrets
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from . import copies
from .copies import CopyError, Side, Target, Transfer
from .links import LinkLost, NoAnswer, NotConnected, Progress, Told
from .machines import BUSY_PAUSE, Machines, tell
from .output import BUDGET, HEAD, decode, head_of, plain, shares, tail_of
from .store import Journal, Machine

FOLLOW = 50.0  # one question about a running job lasts this long
AT_LEAST = 1.0  # and there are no more of them than one in this time, also when a machine does not wait
PROGRESS_EVERY = 5.0
STOP_WAIT = 15.0  # for a machine that has not answered the start yet
COME_BACK = 300.0  # how long a rollout, or a copy, waits for a machine that went away in the middle of it
SHOWING, WHOLE_ANSWER = 8.0, 55.0  # for the output of one machine among several; and for a whole answer, as a client of
# the MCP server may give up after a minute
KEEP_CALLS, KEEP_SECONDS = 200, 7 * 86400
FOREVER = float("inf")
COMMAND_SHOWN = 2000


class CallError(Told):
    """The call cannot be done. The text is for whoever made it."""


@dataclass
class Part:
    """A call on one machine.

    waiting: not asked yet. unknown: asked, and the connection broke before an answer. running. ended: see reason.
    skipped: never started, and never will be. Of a copy, `machine` is where the files go.
    """

    machine: str
    name: str
    job: str
    state: str = "waiting"
    reason: str = ""
    exit_code: int | None = None
    error: str = ""
    size: int = 0
    sha256: str = ""
    seconds: float = 0.0
    left_running: bool = False
    stopped: bool = False  # somebody wants it ended. A machine that is away hears of it when it is back
    files: int = 0  # of a copy: how many have arrived; size is then their bytes
    words: str = ""  # of a copy: names and refusals as machines told them. `error` has the hub's own words

    @property
    def over(self) -> bool:
        return self.state in ("ended", "skipped")

    @property
    def succeeded(self) -> bool:
        return self.state == "ended" and self.reason == "exit" and self.exit_code == 0

    def take(self, status: dict[str, Any]) -> None:
        """What a machine says about the job. A machine can say anything: only what fits is taken."""

        def number(key: str) -> float:
            value = status.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1 << 53:
                return value
            return 0

        self.state = "ended" if status.get("state") == "ended" else "running"
        self.reason = device.clean(status.get("reason"), 16) if self.state == "ended" else ""
        code = status.get("exit_code")
        self.exit_code = code if isinstance(code, int) and abs(code) < 1 << 40 else None
        self.error = device.clean(status.get("error") or "", 500)
        self.size, self.seconds = int(number("size")), round(float(number("seconds")), 1)
        self.sha256 = device.clean(status.get("sha256") or "", 64)
        self.left_running = status.get("left_running") is True

    def skip(self, why: str) -> None:
        self.state, self.error = "skipped", why

    def fail(self, reason: str, error: str) -> None:
        self.state, self.reason, self.error, self.exit_code = "ended", reason, error, None


@dataclass
class Call:
    number: int
    token: str
    command: str  # of a copy: what it does, in words
    cwd: str = ""
    stop_after: float = 0.0
    one_by_one: bool = False
    client: str = ""
    at: float = 0.0
    parts: list[Part] = field(default_factory=list)
    kind: str = "run"  # or copy
    source: str = ""  # of a copy: the machine it comes from, how much there is, and what is not taken along
    files: int = 0
    bytes: int = 0
    left_out: int = 0

    @property
    def id(self) -> str:
        return f"j{self.number}"

    @property
    def over(self) -> bool:
        return all(part.over for part in self.parts)


class Calls:
    def __init__(self, folder: Path, machines: Machines, journal: Journal, changed: Callable[[str], None]):
        self.folder = device.make_private(folder)
        self.machines, self.journal, self.changed = machines, journal, changed
        self._calls = {call.number: call for call in self._load()}
        self._work: dict[int, asyncio.Task[None]] = {}  # follows a call to its end, whether or not anybody waits
        self._told = {part.job for call in self._calls.values() for part in call.parts if part.over}  # to the journal
        self._resumed: set[int] = set()  # begun by an earlier hub, and its client has not come back for it
        self._only_here: set[int] = set()  # rollouts and copies: no other hub could go on with them
        self._starting: dict[str, asyncio.Event] = {}  # jobs whose start was sent; set when it is answered
        self._preparing: list[tuple[str, asyncio.Event]] = []  # a token, and what is set when its client takes it back

    # On the disk -----------------------------------------------------------------------------------------
    def _load(self) -> Iterable[Call]:
        known, known_parts = ({item.name for item in fields(kind)} for kind in (Call, Part))
        for path in self.folder.glob("j*.json"):
            data = device.read_json(path)
            try:
                parts = [
                    Part(**{key: value for key, value in part.items() if key in known_parts}) for part in data["parts"]
                ]
                yield Call(
                    **{key: value for key, value in data.items() if key in known and key != "parts"}, parts=parts
                )
            except (AttributeError, KeyError, TypeError):
                continue  # the machines know their jobs themselves; only the number is lost

    def _path(self, call: Call) -> Path:
        return self.folder / f"{call.id}.json"

    def _save(self, call: Call) -> None:
        device.write_private(self._path(call), json.dumps(asdict(call), ensure_ascii=False))
        self.changed("job")

    def _prune(self) -> None:
        finished = [call for call in sorted(self._calls.values(), key=lambda call: -call.number) if call.over]
        for index, call in enumerate(finished):
            if index >= KEEP_CALLS or (index and time.time() - call.at > KEEP_SECONDS):
                del self._calls[call.number]
                self._told.difference_update(part.job for part in call.parts)
                self._path(call).unlink(missing_ok=True)

    # Running ---------------------------------------------------------------------------------------------
    @property
    def busy(self) -> bool:
        """There is a call that would stop in the middle without this hub."""
        return bool(self._only_here)

    async def run(
        self,
        command: str,
        on: Sequence[str],
        *,
        cwd: str = "",
        wait: float = 50.0,
        stop_after: float = device.STOP_AFTER,
        one_by_one: bool = False,
        token: str = "",
        client: str = "",
        only: str = "",
        progress: Progress | None = None,
        budget: int = BUDGET,
    ) -> dict[str, Any]:
        """Start a command and wait for its end, but not longer than told. Gives the call as show() does."""
        began, token = time.monotonic(), token or secrets.token_hex(8)
        until, call = began + wait, self._known(token)
        if call is None:
            rows = self.machines.select(on, only)
            await self._all_here(rows, "run", token)
            # Known by now when the client lost a connection and asked again over the next one.
            call = self._known(token) or self._make(rows, command, cwd, stop_after, one_by_one, token, client)
        if self._abandoned(call) and not call.over:
            # New, or begun under an earlier hub whose client has come back for it.
            if call.number in self._work:
                self._work[call.number].cancel()
                self._resumed.discard(call.number)
            self._work[call.number] = asyncio.create_task(self._carry(call, until))
        await self._wait(call, until, progress)
        return await self.show(call, call.parts, budget, began=began)

    def _known(self, token: str) -> Call | None:
        return next((call for call in self._calls.values() if call.token == token), None)

    def _abandoned(self, call: Call) -> bool:
        """Nobody would start the machines of this call that are still to come."""
        return call.number not in self._work or call.number in self._resumed

    def resume(self) -> None:
        """Find out what became of the commands that an earlier hub left behind."""
        for call in self._calls.values():
            if call.kind == "copy" and not call.over:
                for part in call.parts:
                    if not part.over:
                        part.fail("lost", "")
                self._note(call, *call.parts)
            elif any(part.state in ("running", "unknown") for part in call.parts):
                self._resumed.add(call.number)
                self._work[call.number] = asyncio.create_task(self._follow_all(call))

    async def _all_here(self, rows: list[Machine], right: str, token: str) -> None:
        """Before anything starts, every machine must be there and permit it: half a rollout is worse than none."""
        refused = [row.name for row in rows if right not in row.allows]
        if refused:
            raise CallError(
                f"{', '.join(refused)}: the owner of this machine lets others only read its files (--read-only). "
                "Nothing was started"
            )
        cancelled = asyncio.Event()
        self._preparing.append((token, cancelled))
        reaching = asyncio.create_task(self.machines.missing(rows))
        giving_up = asyncio.create_task(cancelled.wait())
        try:
            both: set[asyncio.Future[Any]] = {reaching, giving_up}
            await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
            if cancelled.is_set():
                raise CallError("the request was cancelled. Nothing was started")
            if reaching.result():
                text, words = tell(reaching.result())
                raise CallError(f"{text}. Nothing was started on any machine", words)
        finally:
            self._preparing.remove((token, cancelled))
            giving_up.cancel()
            reaching.cancel()

    def _add(self, machines: Iterable[tuple[str, str]], token: str, command: str, **more: Any) -> Call:
        """A new call on machines, given by id and name."""
        self._prune()
        number = max(self._calls, default=0) + 1
        parts = [
            Part(machine, name, f"job-{self.machines.mark}-{number}-{secrets.token_hex(4)}")
            for machine, name in machines
        ]
        call = self._calls[number] = Call(number, token, command, at=time.time(), parts=parts, **more)
        self._save(call)
        return call

    def _make(
        self, rows: list[Machine], command: str, cwd: str, stop_after: float, one_by_one: bool, token: str, client: str
    ) -> Call:
        more = {"cwd": cwd, "stop_after": stop_after, "one_by_one": one_by_one, "client": client}
        call = self._add([(row.id, row.name) for row in rows], token, command, **more)
        for part in call.parts:
            self.journal.write("run", client=client, job=call.id, machine=part.name, command=command, cwd=cwd)
        return call

    async def _carry(self, call: Call, until: float) -> None:
        try:
            if call.one_by_one:
                self._only_here.add(call.number)
                await self._in_turn(call)
            else:
                await asyncio.gather(*(self._carry_part(call, part, until) for part in call.parts))
        finally:
            self._only_here.discard(call.number)
            if self._work.get(call.number) is asyncio.current_task():
                del self._work[call.number]

    async def _carry_part(self, call: Call, part: Part, until: float) -> None:
        await self._start(call, part, until)
        await self._follow(call, part, FOREVER)

    async def _in_turn(self, call: Call) -> None:
        for index, part in enumerate(call.parts):
            await self._start(call, part, time.monotonic() + COME_BACK)
            await self._follow(call, part, COME_BACK)
            if part.succeeded:
                continue
            for later in call.parts[index + 1 :]:
                if not later.over:
                    later.skip(f"not started: the command did not succeed on {part.name}")
            self._note(call, *call.parts)
            self._work[call.number] = asyncio.create_task(self._follow_all(call))  # it may still be running there
            return

    async def _start(self, call: Call, part: Part, until: float) -> None:
        """Ask the machine to start its part. When the connection breaks, ask again under the same id."""
        if part.state not in ("waiting", "unknown"):
            return
        while part.state in ("waiting", "unknown"):
            row = self.machines.get(part.machine)
            if row is None or part.stopped:
                if part.state == "unknown":
                    return  # it may have begun: _follow() finds out
                part.skip("stopped before it was started" if part.stopped else "this machine was removed")
                break
            try:
                link = await self.machines.reach(row, until)
                if part.stopped or self.machines.get(part.machine) is None:
                    continue  # that was said while the machine was waited for
                part.state = "unknown"
                self._save(call)
                self._starting[part.job] = asyncio.Event()
                try:
                    status = await link.ask(
                        "job/start",
                        id=part.job,
                        command=call.command,
                        cwd=call.cwd,
                        stop_after=call.stop_after,
                        patience=device.START_WAIT + 10,
                    )
                finally:
                    self._starting.pop(part.job).set()
            except LinkLost:
                continue
            except NotConnected:
                if part.state == "unknown":
                    return  # and stays so until the machine is back. To start it then would surprise everybody
                part.skip("the machine went away before the command was started")
                break
            except RpcError as exc:
                if exc.code == device.BUSY:
                    await asyncio.sleep(BUSY_PAUSE)
                    continue
                part.fail("failed", exc.message)
                break
            part.take(status)
            if part.stopped:  # while the request was on its way
                await self._stop(part)
        self._note(call, part)

    async def _follow(self, call: Call, part: Part, patience: float) -> None:
        """Stay with a part to its end. Gives up on a machine that is away for longer than told."""
        if part.over or part.state == "waiting":
            return
        while not part.over:
            row, asked = self.machines.get(part.machine), time.monotonic()
            if row is None:
                part.fail("lost", "this machine was removed")
                break
            try:
                link = await self.machines.reach(row, time.monotonic() + (FOLLOW if patience is FOREVER else patience))
                if part.stopped:  # the machine was away then, or did not answer
                    await self._stop(part)
                else:
                    async with link.long:
                        status = await link.ask(
                            "job/read", id=part.job, limit=0, wait=FOLLOW, until="end", patience=FOLLOW + 15
                        )
                    part.take(status)
            except LinkLost:
                continue
            except NotConnected:
                if patience is not FOREVER:
                    return
                continue
            except RpcError as exc:
                if exc.code == device.BUSY:
                    await asyncio.sleep(BUSY_PAUSE)
                    continue
                self._refused(part, exc)
                break
            if not part.over:
                await asyncio.sleep(max(0.0, asked + AT_LEAST - time.monotonic()))
        self._note(call, part)

    async def _follow_all(self, call: Call) -> None:
        try:
            await asyncio.gather(*(self._follow(call, part, FOREVER) for part in call.parts))
        finally:
            if self._work.get(call.number) is asyncio.current_task():
                del self._work[call.number]
                self._resumed.discard(call.number)

    @staticmethod
    def _refused(part: Part, exc: RpcError) -> None:
        if part.over:
            part.left_running = False  # how it ended is known, and stays so
        elif exc.code != device.NO_SUCH_JOB:
            part.fail("lost", exc.message)
        elif part.state == "unknown":
            part.skip("it was never started: the connection broke before the request arrived")
        else:
            part.fail("lost", "the machine no longer has this job")

    def _note(self, call: Call, *parts: Part) -> None:
        """Keep what is known now. The journal hears of each end once, whoever comes upon it first."""
        self._save(call)
        for part in parts:
            if part.over and part.job not in self._told:
                self._told.add(part.job)
                self.journal.write(
                    "end",
                    client=call.client,
                    job=call.id,
                    machine=part.name,
                    state=part.state,
                    reason=part.reason,
                    exit_code=part.exit_code,
                    seconds=part.seconds,
                    **({"files": part.files, "size": part.size} if call.kind == "copy" else {}),
                )

    async def _wait(self, call: Call, until: float, progress: Progress | None = None) -> None:
        """Until the call is over or the time is up. The work goes on when the one who waits is gone."""
        while not call.over and time.monotonic() < until:
            work = self._work.get(call.number)
            if work is None or work.done():
                break
            pause = min(PROGRESS_EVERY, until - time.monotonic())
            await asyncio.wait({work}, timeout=pause)
            if progress is not None and not call.over and call.kind == "copy":
                progress(min(part.files for part in call.parts), call.files, "copying")
            elif progress is not None and not call.over:
                done = [part for part in call.parts if part.over]
                names = [part.name for part in call.parts if not part.over]
                progress(
                    len(done), len(call.parts), f"waiting for {', '.join(names[:5])}{'...' if len(names) > 5 else ''}"
                )

    # Copying ---------------------------------------------------------------------------------------------
    async def copy(
        self,
        source: str,
        path: str,
        to: Sequence[str],
        to_path: str,
        *,
        overwrite: bool = False,
        wait: float = 50.0,
        token: str = "",
        client: str = "",
        only: str = "",
        local: str = "",
        progress: Progress | None = None,
    ) -> dict[str, Any]:
        """Copy a file or a folder from one machine to others. Gives the call as show() does. `local` is the folder of
        this computer whose files may be copied and written; without it none may."""
        until, token = time.monotonic() + wait, token or secrets.token_hex(8)
        call = self._known(token)
        if call is None:
            origin, sides = self._sides(source, to, only, local)
            try:
                goals = [(side, copies.goal(path, origin, to_path, side)) for side in sides]
            except CopyError as exc:
                raise CallError(str(exc)) from None
            # "This file of web1, to all" means all the others.
            goals = [
                (side, base)
                for side, base in goals
                if side.id != origin.id or not copies.lies_in(base, path, side.system)
            ]
            if not goals:
                raise CallError("a copy cannot take the place of what is copied, or lie in itself")
            here = {row.id: row for row in self.machines.rows}
            await self._all_here([here[side.id] for side, _ in goals if side.id in here], "write", token)
            await self._all_here([here[origin.id]] if origin.id in here else [], "read", token)
            call = self._known(token)
            if call is None:
                names = [side.name for side, _ in goals]
                words = f"copy {origin.name}:{path} to {', '.join(names)}:{to_path}"
                machines = [(side.id, side.name) for side, _ in goals]
                call = self._add(machines, token, words, client=client, kind="copy", source=origin.id)
                self.journal.write(
                    "copy",
                    client=client,
                    job=call.id,
                    source=origin.name,
                    path=path,
                    machines=names,
                    to_path=to_path,
                    overwrite=overwrite,
                )
                targets = [Target(side, base, part) for (side, base), part in zip(goals, call.parts, strict=True)]
                self._only_here.add(call.number)
                self._work[call.number] = asyncio.create_task(self._carry_copy(call, origin, path, targets, overwrite))
        await self._wait(call, until, progress)
        return await self.show(call, call.parts, BUDGET)

    def _sides(self, source: str, to: Sequence[str], only: str, local: str) -> tuple[Side, list[Side]]:
        """The machine that is meant as the source, and those that are to get a copy."""

        def side(row: Machine) -> Side:
            async def ask(method: str, **params: Any) -> dict[str, Any]:
                return await self.machines.ask(row, method, time.monotonic() + COME_BACK, **params)

            return Side(row.id, row.name, row.info.get("os", ""), ask)

        def is_local(name: str) -> bool:
            return name.strip().casefold() == copies.LOCAL

        if not local and any(is_local(name) for name in (source, *to)):
            raise CallError(
                "files of this computer are copied only when its user has said which: the server is then started with "
                "--local-files FOLDER"
            )
        here = [copies.this_computer(local)] if any(is_local(name) for name in to) else []
        others = [name for name in to if not is_local(name)]
        targets = [side(row) for row in self.machines.select(others, only)] if others or not here else []
        if is_local(source):
            return copies.this_computer(local), targets + here
        rows = self.machines.select([source], only)
        if len(rows) != 1:
            raise CallError(f"a copy comes from one machine, and {source!r} means {len(rows)}")
        return side(rows[0]), targets + here

    async def _carry_copy(self, call: Call, origin: Side, path: str, targets: list[Target], overwrite: bool) -> None:
        began, lost, said = time.monotonic(), "", ""
        try:
            try:
                plan = await copies.survey(origin, path)
                call.files, call.bytes, call.left_out = len(plan.files), plan.size, plan.left_out
                await asyncio.gather(*(copies.check(plan, target.side, target.base, overwrite) for target in targets))
            except CopyError as exc:
                for part in call.parts:
                    part.skip(f"{exc}. Nothing was copied")
                    part.words = exc.words
                return
            for part in call.parts:
                part.state = "running"
            self._save(call)
            try:
                await Transfer(plan, origin, targets, overwrite, self.machines.mark).run()
            except NotConnected as exc:
                lost, said = f"{origin.name}, where it comes from: {exc}", exc.words
            for part, target in zip(call.parts, targets, strict=True):
                part.error, part.words = target.over or lost, target.words or said
                part.state, part.reason, part.exit_code = "ended", "exit", int(bool(part.error or part.words))
        finally:
            for part in call.parts:
                part.seconds = round(time.monotonic() - began, 1)
                if not part.over:
                    part.fail("stopped" if part.stopped else "lost", "")
            self._note(call, *call.parts)
            self._only_here.discard(call.number)
            del self._work[call.number]

    # Asking about a call ---------------------------------------------------------------------------------
    def find(self, job: str, only: str = "") -> tuple[Call, list[Part]]:
        """The call and the parts of it that `j12` or `j12/web1` means."""
        match = re.fullmatch(r"j?(\d+)(?:/([^/]+))?", job.strip(), re.IGNORECASE)
        call = self._calls.get(int(match.group(1))) if match else None
        parts = self._visible(call, only) if call else []
        if match and match.group(2):
            wanted = match.group(2).casefold()
            now = {row.id for row in self.machines.rows if wanted in (row.id, row.name.casefold())}
            parts = [part for part in parts if part.machine in now or part.name.casefold() == wanted]
        if call is None or not parts:
            known = ", ".join(row["job"] for row in self.recent(5, only)) or "none"
            raise CallError(f'there is no job {job!r}. The latest: {known}. One machine of a job is "j12/NAME"')
        return call, parts

    def _visible(self, call: Call, only: str) -> list[Part]:
        if not only:
            return call.parts
        allowed = {row.id for row in self.machines.seen_by(only)} | {copies.LOCAL}
        if call.source and call.source not in allowed:
            return []
        return [part for part in call.parts if part.machine in allowed]

    def recent(self, count: int = 20, only: str = "") -> list[dict[str, Any]]:
        """The latest calls, the newest first, without their output."""
        found: list[dict[str, Any]] = []
        for call in sorted(self._calls.values(), key=lambda call: -call.number):
            parts = self._visible(call, only)
            if parts and len(found) < count:
                found.append(self._describe(call, parts))
        return found

    def _describe(self, call: Call, parts: Sequence[Part]) -> dict[str, Any]:
        return {
            "job": call.id,
            "kind": call.kind,
            "command": call.command[:COMMAND_SHOWN],
            "cwd": call.cwd,
            "one_by_one": call.one_by_one,
            "at": call.at,
            "client": call.client,
            "files": call.files,
            "bytes": call.bytes,
            "left_out": call.left_out,
            "parts": [
                {
                    **asdict(part),
                    "connected": part.machine == copies.LOCAL or self.machines.online(part.machine),
                    "starting": part.job in self._starting,  # asked for, and not answered yet
                }
                for part in parts
            ],
        }

    async def read(
        self,
        job: str,
        *,
        offset: int | None = None,
        wait: float = 0.0,
        only: str = "",
        progress: Progress | None = None,
        budget: int = BUDGET,
    ) -> dict[str, Any]:
        began, (call, parts) = time.monotonic(), self.find(job, only)
        if offset is not None and call.kind == "copy":
            raise CallError(f"{call.id} is a copy: it has no output to read from an offset")
        if offset is not None and len(parts) != 1:
            raise CallError(f'name one machine to read on from an offset: "{call.id}/{parts[0].name}"')
        if not call.over and self._abandoned(call):
            for part in call.parts:
                if part.state == "waiting":  # its turn was to come under a hub that is no more
                    part.skip("not started: the hub ended before its turn")
            self._note(call, *call.parts)
            if call.number not in self._work:
                self._work[call.number] = asyncio.create_task(self._follow_all(call))
        await self._wait(call, began + wait, progress)
        return await self.show(call, parts, budget, offset, began)

    async def stop(self, job: str, *, only: str = "", by: str = "") -> dict[str, Any]:
        """End the command, and everything it started, on the machines meant."""
        call, parts = self.find(job, only)
        if call.kind == "copy" and len(parts) != len(call.parts):
            raise CallError(f"a copy is stopped as a whole: {call.id}")
        self.journal.write("stop", client=by, job=call.id, machines=[part.name for part in parts])
        for part in parts:
            part.stopped = True
        if call.kind == "copy":
            work = self._work.get(call.number)
            if work is not None:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            return await self.show(call, parts, BUDGET)
        for part in parts:
            if part.state == "waiting":
                part.skip("stopped before it was started")
        why = await asyncio.gather(*(self._stop(part) for part in parts))
        self._note(call, *parts)
        away = [f"{part.name}: {one}" for part, one in zip(parts, why, strict=True) if one]
        if away:
            raise CallError(
                f"{'; '.join(away)}. The command goes on there, and is ended as soon as the machine is back"
            )
        return await self.show(call, parts, BUDGET)

    async def _stop(self, part: Part) -> str:
        """End a part. Gives why that was not possible, if it was not."""
        starting = self._starting.get(part.job)
        if starting is not None:
            try:
                async with asyncio.timeout(STOP_WAIT):
                    await starting.wait()  # a machine can only end what it knows. _start() does it when that comes
            except TimeoutError:
                return "it is connected, but does not answer"
        began = time.monotonic()
        while part.state in ("running", "unknown") or part.left_running:
            link = await self.machines.fetch(self.machines.get(part.machine))
            if link is None:
                return "not connected"
            try:
                part.take(await link.ask("job/stop", id=part.job))
                break
            except NoAnswer:
                return "it is connected, but does not answer"
            except LinkLost:
                continue
            except RpcError as exc:
                if exc.code == device.BUSY:
                    if time.monotonic() - began > STOP_WAIT:
                        return "it is busy with other requests"
                    await asyncio.sleep(BUSY_PAUSE)
                    continue
                self._refused(part, exc)
                break
        return ""

    async def cancel(self, token: str, by: str = "") -> None:
        """The client took back a request that is still being answered."""
        for preparing, cancelled in self._preparing:
            if preparing == token:
                cancelled.set()
        call = self._known(token)
        if call is not None and not call.over:
            try:
                await self.stop(call.id, by=by)
            except CallError:
                pass  # a machine that is away: nobody waits for this answer any more

    async def close(self) -> None:
        for work in list(self._work.values()):
            work.cancel()
        await asyncio.gather(*self._work.values(), return_exceptions=True)

    # Showing ---------------------------------------------------------------------------------------------
    async def show(
        self, call: Call, parts: Sequence[Part], budget: int, offset: int | None = None, began: float | None = None
    ) -> dict[str, Any]:
        """The call with what its commands wrote, as much as fits. Machines that wrote exactly the same share one
        entry of `outputs`; each text was read from every one of them, so no machine speaks for another. began: when
        the client asked (of time.monotonic)."""
        read: Sequence[_Output | str] = [""] * len(parts)
        if call.kind == "run":
            left = WHOLE_ANSWER - (time.monotonic() - began if began is not None else 0.0)
            wait = SHOWING if len(parts) > 1 else max(SHOWING, left)
            read = await asyncio.gather(*(self._in_time(part, budget, offset, wait) for part in parts))
        if any(part.over and part.job not in self._told for part in parts):
            self._note(call, *parts)
        groups: dict[Any, int] = {}
        outputs: list[_Output] = []
        described = self._describe(call, parts)
        for part, row, found in zip(parts, described["parts"], read, strict=True):
            row["output"], row["no_output"] = None, found if isinstance(found, str) else ""
            if isinstance(found, str):
                continue
            key = (
                (part.state, part.reason, part.exit_code, part.error, part.left_running, found)
                if part.over
                else id(part)
            )
            if key not in groups:
                groups[key] = len(outputs)
                outputs.append(found)
            row["output"] = groups[key]
        room = shares([output.wanted for output in outputs], budget)
        described["outputs"] = [output.show(share) for output, share in zip(outputs, room, strict=True)]
        return described

    async def _in_time(self, part: Part, budget: int, offset: int | None, wait: float) -> _Output | str:
        """One machine must not hold up what the others have to say."""
        try:
            async with asyncio.timeout(wait):
                return await self._read(part, budget, offset)
        except TimeoutError:
            return "the machine did not give its output in time: ask for it alone"

    async def _read(self, part: Part, budget: int, offset: int | None) -> _Output | str:
        """As much of a part's output as one answer can hold: its beginning and its end. When there is none to show,
        why, unless how the part stands says that already."""
        if part.state not in ("running", "ended") or part.reason == "failed" or part.machine == copies.LOCAL:
            return ""

        def away() -> str:
            return "its output is on the machine, which is not connected" if part.over else ""

        row = self.machines.get(part.machine)
        link = await self.machines.fetch(row)
        if link is None:
            return away()
        encoding = row.info.get("encoding", "utf-8") if row else "utf-8"
        try:
            status = await link.ask("job/read", id=part.job, offset=offset or 0, limit=budget)
            part.take(status)
            pieces = [_piece(status)]
            if offset is None and pieces[0].next < part.size:
                # The end begins where the beginning stops, or later: nothing is shown twice.
                rest = part.size - pieces[0].next
                pieces.append(_piece(await link.ask("job/read", id=part.job, offset=-min(budget, rest), limit=budget)))
        except LinkLost:
            return away()
        except RpcError as exc:
            if exc.code == device.BUSY:
                return "the machine is too busy to give its output now"
            known = part.over
            self._refused(part, exc)
            gone = exc.code == device.NO_SUCH_JOB
            return ("the machine no longer has its output" if gone else "its output could not be read") if known else ""
        return _Output(part.size, part.sha256, encoding, offset is not None, tuple(pieces))


@dataclass(frozen=True)
class _Piece:
    offset: int
    data: bytes

    @property
    def next(self) -> int:
        return self.offset + len(self.data)


def _piece(status: dict[str, Any]) -> _Piece:
    offset, data = status.get("offset"), status.get("data")
    try:
        return _Piece(offset if isinstance(offset, int) and offset >= 0 else 0, base64.b64decode(data or ""))
    except (TypeError, ValueError):
        return _Piece(0, b"")


@dataclass(frozen=True)
class _Output:
    """What was read of one machine's output. Two are equal only when their bytes are."""

    size: int
    sha256: str
    encoding: str
    from_offset: bool
    pieces: tuple[_Piece, ...]

    @property
    def wanted(self) -> int:
        return len(self.pieces[0].data) if self.from_offset else self.size

    def show(self, room: int) -> dict[str, Any]:
        first, last = self.pieces[0], self.pieces[-1]
        if self.from_offset:
            shown = [_Piece(first.offset, head_of(first.data, room))]
        elif self.size <= room and len(self.pieces) == 1:
            shown = [first]
        else:
            head = head_of(first.data, int(room * HEAD))
            tail = tail_of(last.data, room - len(head))
            shown = [_Piece(first.offset, head), _Piece(last.next - len(tail), tail)]
        return {
            "size": max(self.size, last.next),
            "pieces": [
                {"offset": piece.offset, "next": piece.next, "text": plain(decode(piece.data, self.encoding))}
                for piece in shown
            ],
        }
