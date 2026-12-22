"""Commands on many machines as one call: `j12` for all of them, `j12/web1` for one.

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

from .links import LinkLost, NotConnected, Progress
from .machines import Machines
from .output import BUDGET, HEAD, decode, head_of, plain, shares, tail_of
from .store import Journal, Machine

FOLLOW = 50.0  # one question about a running job lasts this long
PROGRESS_EVERY = 5.0
BUSY_PAUSE = 2.0
COME_BACK = 300.0  # how long a rollout waits for a machine that went away in the middle of its turn
KEEP_CALLS, KEEP_SECONDS = 200, 7 * 86400
FOREVER = float("inf")
COMMAND_SHOWN = 2000


class CallError(Exception):
    """The call cannot be done. The text is for whoever made it."""


@dataclass
class Part:
    """A call on one machine.

    waiting: not asked yet. unknown: asked, and the connection broke before an answer. running. ended: see reason.
    skipped: never started, and never will be.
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
            return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else 0

        self.state = "ended" if status.get("state") == "ended" else "running"
        self.reason = device.clean(status.get("reason"), 16) if self.state == "ended" else ""
        code = status.get("exit_code")
        self.exit_code = code if isinstance(code, int) and not isinstance(code, bool) else None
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
    command: str
    cwd: str
    stop_after: float
    one_by_one: bool
    client: str
    at: float
    parts: list[Part] = field(default_factory=list)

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
        self._rollouts: set[int] = set()
        self._starting: dict[str, asyncio.Event] = {}  # jobs whose start was sent; set when it is answered
        self._stopped: set[str] = set()  # jobs that somebody has stopped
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
                for gone in (self._told, self._stopped):
                    gone.difference_update(part.job for part in call.parts)
                self._path(call).unlink(missing_ok=True)

    # Running ---------------------------------------------------------------------------------------------
    @property
    def busy(self) -> bool:
        """A rollout is under way: nobody else would start the machines that are still to come."""
        return bool(self._rollouts)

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
        until, token = time.monotonic() + wait, token or secrets.token_hex(8)
        call = self._known(token)
        if call is None:
            rows = await self._all_here(self.machines.select(on, only), token)
            # Known by now when the client lost a connection and asked again over the next one.
            call = self._known(token) or self._make(rows, command, cwd, stop_after, one_by_one, token, client)
        if self._abandoned(call) and not call.over:
            # New, or begun under an earlier hub whose client has come back for it.
            if call.number in self._work:
                self._work[call.number].cancel()
                self._resumed.discard(call.number)
            self._work[call.number] = asyncio.create_task(self._carry(call, until))
        await self._wait(call, until, progress)
        return await self.show(call, call.parts, budget)

    def _known(self, token: str) -> Call | None:
        return next((call for call in self._calls.values() if call.token == token), None)

    def _abandoned(self, call: Call) -> bool:
        """Nobody would start the machines of this call that are still to come."""
        return call.number not in self._work or call.number in self._resumed

    def resume(self) -> None:
        """Find out what became of the commands that an earlier hub left behind."""
        for call in self._calls.values():
            if any(part.state in ("running", "unknown") for part in call.parts):
                self._resumed.add(call.number)
                self._work[call.number] = asyncio.create_task(self._follow_all(call))

    async def _all_here(self, rows: list[Machine], token: str) -> list[Machine]:
        """Before anything starts, every machine must be there: half a rollout is worse than none."""
        refused = [row.name for row in rows if "run" not in row.allows]
        if refused:
            raise CallError(
                f"{', '.join(refused)}: the owner of this machine does not let it run commands (--no-run). "
                "Nothing was started"
            )
        cancelled = asyncio.Event()
        self._preparing.append((token, cancelled))
        reaching = asyncio.gather(
            *(self.machines.reach(row, self.machines.back_by(row.id), patient=False) for row in rows),
            return_exceptions=True,
        )
        giving_up = asyncio.create_task(cancelled.wait())
        try:
            both: set[asyncio.Future[Any]] = {reaching, giving_up}
            await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
            if cancelled.is_set():
                raise CallError("the request was cancelled. Nothing was started")
            away = [
                f"{row.name}: {found}"
                for row, found in zip(rows, reaching.result(), strict=True)
                if isinstance(found, NotConnected)
            ]
            if away:
                raise CallError(f"{'; '.join(away)}. Nothing was started on any machine")
        finally:
            self._preparing.remove((token, cancelled))
            giving_up.cancel()
            reaching.cancel()
        return rows

    def _make(
        self, rows: list[Machine], command: str, cwd: str, stop_after: float, one_by_one: bool, token: str, client: str
    ) -> Call:
        self._prune()
        number = max(self._calls, default=0) + 1
        # The part after the number tells this hub's jobs from those of another hub on the same machine.
        parts = [Part(row.id, row.name, f"job-{number}-{secrets.token_hex(4)}") for row in rows]
        call = Call(number, token, command, cwd, stop_after, one_by_one, client, time.time(), parts)
        self._calls[number] = call
        self._save(call)
        for part in parts:
            self.journal.write("run", client=client, job=call.id, machine=part.name, command=command, cwd=cwd)
        return call

    async def _carry(self, call: Call, until: float) -> None:
        try:
            if call.one_by_one:
                self._rollouts.add(call.number)
                await self._in_turn(call)
            else:
                await asyncio.gather(*(self._carry_part(call, part, until) for part in call.parts))
        finally:
            self._rollouts.discard(call.number)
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
            row, stopped = self.machines.get(part.machine), part.job in self._stopped
            if row is None or stopped:
                if part.state == "unknown":
                    return  # it may have begun: _follow() finds out
                part.skip("stopped before it was started" if stopped else "this machine was removed")
                break
            try:
                link = await self.machines.reach(row, until)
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
            if part.job in self._stopped:  # while the request was on its way
                await self._stop(part)
        self._note(call, part)

    async def _follow(self, call: Call, part: Part, patience: float) -> None:
        """Stay with a part to its end. Gives up on a machine that is away for longer than told."""
        if part.over or part.state == "waiting":
            return
        while not part.over:
            row = self.machines.get(part.machine)
            if row is None:
                part.fail("lost", "this machine was removed")
                break
            try:
                link = await self.machines.reach(row, time.monotonic() + (FOLLOW if patience is FOREVER else patience))
                async with link.long:
                    status = await link.ask(
                        "job/read", id=part.job, limit=0, wait=FOLLOW, until="end", patience=FOLLOW + 15
                    )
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
            part.take(status)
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
        if exc.code != device.NO_SUCH_JOB:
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
                )

    async def _wait(self, call: Call, until: float, progress: Progress | None = None) -> None:
        """Until the call is over or the time is up. The work goes on when the one who waits is gone."""
        while not call.over and time.monotonic() < until:
            work = self._work.get(call.number)
            if work is None:
                break
            pause = min(PROGRESS_EVERY, until - time.monotonic())
            await asyncio.wait({work}, timeout=pause)
            if progress is not None and not call.over:
                done = [part for part in call.parts if part.over]
                names = [part.name for part in call.parts if not part.over]
                progress(
                    len(done), len(call.parts), f"waiting for {', '.join(names[:5])}{'...' if len(names) > 5 else ''}"
                )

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
        allowed = {row.id for row in self.machines.seen_by(only)}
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
            "command": call.command[:COMMAND_SHOWN],
            "cwd": call.cwd,
            "one_by_one": call.one_by_one,
            "at": call.at,
            "client": call.client,
            "parts": [dict(asdict(part), connected=self.machines.online(part.machine)) for part in parts],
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
        call, parts = self.find(job, only)
        if offset is not None and len(parts) != 1:
            raise CallError(f'name one machine to read on from an offset: "{call.id}/{parts[0].name}"')
        if not call.over and self._abandoned(call):
            for part in call.parts:
                if part.state == "waiting":  # its turn was to come under a hub that is no more
                    part.skip("not started: the hub ended before its turn")
            self._note(call, *call.parts)
            if call.number not in self._work:
                self._work[call.number] = asyncio.create_task(self._follow_all(call))
        await self._wait(call, time.monotonic() + wait, progress)
        return await self.show(call, parts, budget, offset)

    async def stop(self, job: str, *, only: str = "", by: str = "") -> dict[str, Any]:
        """End the command, and everything it started, on the machines meant."""
        call, parts = self.find(job, only)
        self.journal.write("stop", client=by, job=call.id, machines=[part.name for part in parts])
        self._stopped.update(part.job for part in parts)
        for part in parts:
            if part.state == "waiting":
                part.skip("stopped before it was started")
        reached = await asyncio.gather(*(self._stop(part) for part in parts))
        self._note(call, *parts)
        away = [part.name for part, was in zip(parts, reached, strict=True) if not was]
        if away:
            raise CallError(
                f"{', '.join(away)}: not connected, so the command goes on there. Try again when it is back"
            )
        return await self.show(call, parts, BUDGET)

    async def _stop(self, part: Part) -> bool:
        """End a part. False when its machine is not there to be told."""
        starting = self._starting.get(part.job)
        if starting is not None:
            await starting.wait()  # a machine can only end what it knows
        while part.state in ("running", "unknown") or part.left_running:
            link = await self.machines.fetch(self.machines.get(part.machine))
            if link is None:
                return False
            try:
                part.take(await link.ask("job/stop", id=part.job))
                break
            except LinkLost:
                continue
            except RpcError as exc:
                self._refused(part, exc)
                break
        return True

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
    async def show(self, call: Call, parts: Sequence[Part], budget: int, offset: int | None = None) -> dict[str, Any]:
        """The call with what its commands wrote, as much as fits. Machines that wrote exactly the same share one
        entry of `outputs`; each text was read from every one of them, so no machine speaks for another."""
        read = await asyncio.gather(*(self._read(part, budget, offset) for part in parts))
        if any(part.over and part.job not in self._told for part in parts):
            self._note(call, *parts)
        groups: dict[Any, int] = {}
        outputs: list[_Output] = []
        described = self._describe(call, parts)
        for part, row, found in zip(parts, described["parts"], read, strict=True):
            if found is None:
                row["output"] = None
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

    async def _read(self, part: Part, budget: int, offset: int | None) -> _Output | None:
        """As much of a part's output as one answer can hold: its beginning and its end."""
        if part.state not in ("running", "ended"):
            return None
        row = self.machines.get(part.machine)
        link = await self.machines.fetch(row)
        if link is None:
            return None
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
            return None
        except RpcError as exc:
            if exc.code != device.BUSY:
                self._refused(part, exc)
            return None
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
