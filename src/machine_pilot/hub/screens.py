"""The screens of machines: who may look and act there, who does so now, and what a look gives.

The right is the user's alone. It is off until they allow it for a machine, apart from commands and files, as a screen
shows whatever a person happens to have open. Each time they allow it the hub makes a new grant. The machine keeps the
grants that the person there has stopped, so a stop holds, whatever becomes of this process or of the connection.

Pictures pass through and are kept nowhere. Of the last ones the hub remembers where their pixels are on the screen and
which windows were there, so that a click goes to what the model has seen or nowhere.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import secrets
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from .. import guide
from . import steps
from .links import LinkLost, NoAnswer, NotConnected, Told
from .machines import Machines
from .steps import Picture, Seen
from .store import Journal, Machine

LOOKING = 45.0  # for an answer: the first one waits for the helper there, and a picture takes long on a slow line
ACTING = device.STEPS_SECONDS + device.QUIET_WAIT + 14.0
KEEP_PICTURES = 200
WINDOWS_TOLD = 12

# Why there is nothing to see, by the names that machines have for it, in the hub's own words.
REASONS = {
    "old_program": "the program there is older than this and does not know the screen yet. Its user updates it: "
    f"`uvx {device.PROGRAM}@latest`, or the file from {device.RELEASE}",
    "owner": "the owner of this machine does not allow it (--screen)",
    "locked": "its screen is locked, and only the person there can unlock it",
    "secure": "Windows asks something there on a desktop of its own, such as for the rights of an administrator. No "
    "program can see or answer that, only the person there",
    "nobody": "nobody is signed in at its screen",
    "other": "another user is signed in at its screen",
    "disconnected": "its user is signed in, but on no screen, as after a remote desktop was closed",
    "none": "it has no desktop, as a server without a screen",
    "tools": "its system has no way for this that is installed",
    "permission": "its system asks its user for a permission first",
    "window": "there is no such window now, or it is minimized",
    "sign": "the sign that tells the person there that somebody looks cannot be shown, so nobody does",
    "start": "the helper that looks at the screen did not start there",
    "failed": "its system gave no picture",
}
LASTING = ("none", "tools", "permission")  # these are the same tomorrow
DETAILS = ("tools", "permission", "start", "failed")  # where the machine's words say more, such as what is missing


class ScreenError(Told):
    """Nothing was seen or done. The text is for whoever asked."""


@dataclass
class State:
    """What a machine said last about its screen: control, look or nothing, and why not more."""

    can: str = ""
    reason: str = "unknown"
    words: str = ""  # the machine's

    @property
    def text(self) -> str:
        """In the hub's words."""
        if not self.reason or self.reason == "unknown":
            return ""
        return REASONS.get(self.reason, "there is no way to its screen now")

    @property
    def details(self) -> str:
        return self.words if self.reason in DETAILS or self.reason not in REASONS else ""


@dataclass
class Use:
    """Somebody is at the screen of a machine."""

    by: str
    right: str
    since: float
    until: float  # of time.monotonic; the sign there stays as long


class Screens:
    def __init__(self, machines: Machines, journal: Journal, name: Callable[[], str]):
        self.machines, self.journal, self._name = machines, journal, name
        self._states: dict[str, State] = {}
        self._uses: dict[str, Use] = {}
        self._pictures: dict[str, Picture] = {}
        self._number = secrets.randbelow(900) + 100  # so that no picture of an earlier hub is taken for one of this
        self._running: dict[str, Machine] = {}  # by the tokens of clients, who may take back what they have asked
        self._tasks: set[asyncio.Task[Any]] = set()
        machines.arrived, machines.about = self._arrived, self._about

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # What the list says of a machine -----------------------------------------------------------------------
    def _about(self, row: Machine) -> dict[str, Any]:
        state, use = self._state(row), self._uses.get(row.id)
        return {
            "screen_can": state.can,
            "screen_reason": state.reason,
            "screen_text": state.text,
            "screen_words": state.details,
            "screen_use": {"by": use.by, "right": use.right, "since": use.since} if use else None,
        }

    def _state(self, row: Machine) -> State:
        if row.screen_there == "old":
            return State("", "old_program")
        if row.screen_there == "off":
            return State("", "owner")
        state = self._states.get(row.id, State())
        if not self.machines.online(row.id) and state.reason not in LASTING:
            return State()
        if state.can == "control" and row.screen_there == "look":
            return State("look", "owner")
        return state

    def _arrived(self, row: Machine) -> None:
        self._states.pop(row.id, None)
        link = self.machines.link(row.id)
        if link is not None:
            link.told = functools.partial(self._told, row)
        if row.screen_there in ("look", "control"):
            self._spawn(self.ask(row))

    def _told(self, row: Machine, method: str, params: dict[str, Any]) -> None:
        """What a machine says by itself: the person there has pressed Stop, so the right ends here, too."""
        grants = params.get("grants")
        if method == "screen/stopped" and row.grant and isinstance(grants, list) and row.grant in grants:
            self._stopped(row)

    async def ask(self, row: Machine) -> None:
        """Hear from a machine what can be done with its screen now."""
        link = self.machines.link(row.id)
        if link is None or row.screen_there not in ("look", "control"):
            return
        with contextlib.suppress(LinkLost, RpcError):
            told = await link.ask("screen/state", 20.0)
            can = str(told.get("can"))
            can = can if can in ("look", "control") else ""
            reason, words = device.clean(told.get("reason"), 20), device.clean(told.get("words"), 300)
            self._note(row, State(can, reason or ("" if can else "failed"), words))

    def _note(self, row: Machine, state: State) -> None:
        if self._states.get(row.id) != state:
            self._states[row.id] = state
            self.machines.changed("machines")

    async def refresh(self, rows: Sequence[Machine]) -> None:
        """Ask those that are here now. A server is not called for it."""
        await asyncio.gather(*(self.ask(row) for row in rows))

    # The user's word -------------------------------------------------------------------------------------
    def allow(self, rows: Sequence[Machine], right: str, by: str) -> None:
        """What agents may do with the screens of machines from now on: off, look or control."""
        if right not in device.SCREEN_RIGHTS:
            raise ValueError(f"the right to a screen is one of {', '.join(device.SCREEN_RIGHTS)}, not {right!r}")
        for row in rows:
            row.screen_stopped = False
            if row.screen == right:
                continue
            self.journal.write("screen", machine=row.name, id=row.id, right=right, by=by)
            less = device.SCREEN_RIGHTS.index(right) < device.SCREEN_RIGHTS.index(row.screen)
            row.screen, row.grant = right, "" if right == "off" else secrets.token_hex(8)
            if less:
                self._end(row)
        self.machines.save()

    def stop(self, rows: Sequence[Machine], by: str) -> None:
        """What the button on the sign there does: whoever looks or acts stops at once, and the right is off."""
        for row in rows:
            if row.screen == "off":  # else the next line does it
                self._end(row)
        self.allow(rows, "off", by)

    def leave(self, rows: Sequence[Machine]) -> None:
        """Whoever is at these screens goes. The rights stay as they are."""
        for row in rows:
            if row.id in self._uses:
                self._end(row)
                self.machines.changed("machines")

    def _end(self, row: Machine) -> None:
        self._uses.pop(row.id, None)
        self._spawn(self._hush(row))

    async def _hush(self, row: Machine) -> None:
        link = self.machines.link(row.id)
        if link is not None and row.screen_there in ("look", "control"):
            with contextlib.suppress(LinkLost, RpcError):
                await link.ask("screen/end", 10.0)

    async def cancel(self, token: str) -> None:
        """A client took back what it had asked."""
        row = self._running.get(token)
        if row is not None:
            await self._hush(row)

    # Before anything else ----------------------------------------------------------------------------------
    def _one(self, on: Sequence[str], only: str, right: str) -> Machine:
        rows = self.machines.select(on, only)
        if len(rows) != 1:
            raise ScreenError(f"name one machine: a screen is looked at by itself, and this means {len(rows)}")
        row = rows[0]
        how = f"and only they can: `{guide.called()} screen {row.name}"
        if row.screen == "off":
            if row.screen_stopped:
                raise self._stopped(row)
            raise ScreenError(
                f"{row.name}: the user has not allowed its screen to be seen, {how} look` in a terminal of this "
                "computer, or `control` in place of `look` for its mouse and keyboard too",
                reason="screen_off",
            )
        if right == "control" and row.screen != "control":
            raise ScreenError(
                f"{row.name}: the user has allowed its screen to be seen, but not its mouse and keyboard to be used, "
                f"{how} control` in a terminal of this computer",
                reason="screen_look",
            )
        state = self._state(row)
        if state.reason in ("old_program", "owner") and device.SCREEN_RIGHTS.index(state.can or "off") < (
            device.SCREEN_RIGHTS.index(right)
        ):
            raise ScreenError(f"{row.name}: {REASONS[state.reason]}", reason=state.reason)
        return row

    @contextlib.contextmanager
    def _using(self, row: Machine, client: str, right: str, token: str) -> Any:
        """While it lasts, and for as long as the sign there stays, the list says who is at the screen."""
        use = self._uses.get(row.id)
        if use is None or use.by != client:
            use = self._uses[row.id] = Use(client, right, time.time(), 0.0)
            self.machines.changed("machines")
        elif use.right != right:
            use.right = right
            self.machines.changed("machines")
        use.until = float("inf")
        if token:
            self._running[token] = row
        try:
            yield
        finally:
            self._running.pop(token, None)
            use.until = time.monotonic() + device.SIGN_STAYS
            self._spawn(self._leave(row, use))

    async def _leave(self, row: Machine, use: Use) -> None:
        # Again and again: a clock may wake some milliseconds early, and then nobody else would look any more. While
        # somebody is at the screen there is no end yet, and whoever leaves last waits for it.
        while True:
            left = use.until - time.monotonic()
            if left <= 0 or left == float("inf"):
                break
            await asyncio.sleep(left)
        if self._uses.get(row.id) is use and time.monotonic() >= use.until:
            del self._uses[row.id]
            self.machines.changed("machines")

    def _request(self, row: Machine, client: str, **more: Any) -> dict[str, Any]:
        by = f"{client or 'A program'} on {self._name()}"
        return {"grant": row.grant, "by": by, **{key: value for key, value in more.items() if value is not None}}

    def _refused(self, row: Machine, exc: RpcError, right: str) -> ScreenError:
        """Why a machine shows nothing, in the hub's words where it has some."""
        reason, words = str(getattr(exc, "reason", "") or ""), exc.message
        if exc.code == device.SCREEN_STOPPED:
            return self._stopped(row)
        if exc.code == device.NOT_ALLOWED:
            return ScreenError(f"{row.name}: {REASONS['owner']}", reason="owner")
        if exc.code == device.METHOD_NOT_FOUND:
            return ScreenError(f"{row.name}: {REASONS['old_program']}", reason="old_program")
        if exc.code == device.BUSY:
            return ScreenError(f"{row.name}: somebody else is using its screen. Try again in a moment", reason="busy")
        if exc.code != device.NO_SCREEN:
            return ScreenError(f"{row.name}: it could not be done there", words)
        # Where only the mouse and the keyboard cannot be had, there may be pictures all the same.
        half = right == "control" and reason in ("tools", "permission")
        state = State("look" if half else "", reason or "failed", words)
        if reason not in ("window", "failed"):
            self._note(row, state)
        return ScreenError(f"{row.name}: {state.text}", state.details, reason)

    def _stopped(self, row: Machine) -> ScreenError:
        if row.screen != "off":
            self.stop([row], by=f"the person at {row.name}")
            row.screen_stopped = True
            self.machines.save()
        return ScreenError(
            f"{row.name}: the person there has stopped it, and nobody sees its screen now. Only the user can allow it "
            f"again: `{guide.called()} screen {row.name} look`",
            reason="stopped",
        )

    # Looking ---------------------------------------------------------------------------------------------
    async def look(
        self,
        on: Sequence[str],
        *,
        region: Sequence[Any] = (),
        observation_id: str = "",
        window_id: str = "",
        monitor: int | str | None = None,
        scale: float = 0.0,
        only: str = "",
        client: str = "",
        token: str = "",
    ) -> dict[str, Any]:
        """A picture of the screen of one machine, or of a part of it: region, in pixels of the picture observation_id,
        a window or a monitor."""
        row = self._one(on, only, "look")
        what, area = "the screen", None
        try:
            if region:
                what, area = "a part of the screen", self._part(row, region, observation_id)
            elif window_id:
                what = "a window"
        except steps.StepError as exc:
            raise ScreenError(str(exc)) from None
        self.journal.write("look", client=client, machine=row.name, what=what)
        more = {"area": area, "window_id": window_id or None, "monitor": monitor, "scale": scale or None}
        with self._using(row, client, "look", token):
            try:
                request = self._request(row, client, **more)
                answer = await self.machines.ask(row, "screen/look", patience=LOOKING, **request)
            except NotConnected as exc:
                raise ScreenError(f"{row.name}: {exc}", exc.words, exc.reason) from None
            except RpcError as exc:
                raise self._refused(row, exc, "look") from None
        if row.screen == "off" or row.off:  # meanwhile
            raise ScreenError(f"{row.name}: the user has stopped it", reason="stopped")
        if not self._states.get(row.id, State()).can:  # it was locked before, or nobody has asked yet
            self._spawn(self.ask(row))
        return self._shown(row, answer)

    def _part(self, row: Machine, region: Sequence[Any], observation_id: str) -> list[int]:
        picture = self._picture(row, observation_id)
        if len(region) != 4:
            raise steps.StepError("region has x, y, width and height")
        names = ("x", "y", "width", "height")
        return picture.part(*(steps.number(value, name) for value, name in zip(region, names, strict=True)))

    def _picture(self, row: Machine, observation_id: str) -> Picture:
        """The picture whose pixels a caller speaks of. Never a guess: a click beside the mark is worse than none."""
        latest = next((one.id for one in reversed(self._pictures.values()) if one.machine == row.id), "")
        if not observation_id:
            hint = f"the latest of {row.name} is {latest}" if latest else "look at the screen first"
            raise steps.StepError(f"observation_id says which picture the places are in: {hint}")
        picture = self._pictures.get(observation_id)
        if picture is None or picture.machine != row.id:
            of = "of another machine" if picture is not None else "not known any more"
            raise steps.StepError(f"the picture {device.clean(observation_id, 20)} is {of}. Look at the screen again")
        return picture

    def _shown(self, row: Machine, answer: dict[str, Any]) -> dict[str, Any]:
        """A picture for the caller. The machine may be hostile: only what fits is taken."""
        try:
            kind, data = answer["type"], base64.b64decode(answer["data"], validate=True)
            begin = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}[kind]
            width, height = (_size(answer[key]) for key in ("width", "height"))
            area = _area(answer["area"])
            if not data.startswith(begin):
                raise ValueError("no picture")
            monitors = [_area(one) for one in answer["monitors"][:16]]
            windows = tuple(_window(one) for one in answer["windows"][:60])
            pointer = answer.get("pointer") or []
            at = tuple(int(value) for value in pointer) if len(pointer) == 2 else None
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ScreenError(f"{row.name}: it sent something else than a picture") from None
        self._number += 1
        picture = Picture(f"obs_{self._number}", row.id, area, width, height, windows)
        self._pictures[picture.id] = picture
        for old in list(self._pictures)[:-KEEP_PICTURES]:
            del self._pictures[old]
        there = picture.in_picture((at[0], at[1], 1, 1)) if at else None
        seen = [
            {"id": one.id, "title": one.title, "program": one.program, "front": one.front, "place": list(place)}
            for one in windows
            if not one.part and (one.title or one.front) and (place := picture.in_picture(one.area)) is not None
        ]
        return {
            "machine": row.id,
            "name": row.name,
            "observation_id": picture.id,
            "type": kind,
            "data": answer["data"],
            "width": width,
            "height": height,
            "area": list(area),
            "monitor": monitors.index(area) if area in monitors else None,
            "monitors": [list(one) for one in monitors],
            "pointer": list(there[:2]) if there else None,
            "windows": seen[:WINDOWS_TOLD],
            "more_windows": max(0, len(seen) - WINDOWS_TOLD),
            "blank": answer.get("blank") is True,
            "at": time.time(),
        }

    # Acting ----------------------------------------------------------------------------------------------
    async def act(
        self,
        on: Sequence[str],
        wanted: Any,
        *,
        observation_id: str = "",
        look: bool = True,
        only: str = "",
        client: str = "",
        token: str = "",
    ) -> dict[str, Any]:
        """Do steps with the mouse and the keyboard of one machine, and look at the screen after them. They are sent
        once: when nobody knows whether they were done, the caller has to look and not to repeat them."""
        row = self._one(on, only, "control")
        try:
            todo = steps.read(wanted, lambda named: self._picture(row, named), observation_id)
        except steps.StepError as exc:
            raise ScreenError(f"{exc}. Nothing was done") from None
        try:
            link = await self.machines.reach(row, self.machines.back_by(row.id), patient=False)
        except NotConnected as exc:
            raise ScreenError(f"{row.name}: {exc}. Nothing was done", exc.words, exc.reason) from None
        told = [device.told_step(step) for step in todo]
        self.journal.write("control", client=client, machine=row.name, steps=told)
        with self._using(row, client, "control", token):
            try:
                request = self._request(row, client, steps=todo, look=look)
                answer = await link.ask("screen/act", ACTING, **request)
            except LinkLost as exc:
                why = "it did not answer in time" if isinstance(exc, NoAnswer) else "the connection broke"
                self.journal.write("halt", client=client, machine=row.name, done=None, why="lost")
                raise ScreenError(
                    f"{row.name}: {why}, so it is not known which of the steps were done. Look at the screen before "
                    "anything else",
                    reason="lost",
                ) from None
            except RpcError as exc:
                self.journal.write("halt", client=client, machine=row.name, done=0, why="refused")
                raise self._refused(row, exc, "control") from None
            except asyncio.CancelledError:  # the program that asked has gone
                self._spawn(self._hush(row))
                raise
        return self._done(row, answer, todo, client)

    def _done(self, row: Machine, answer: dict[str, Any], todo: list[dict[str, Any]], client: str) -> dict[str, Any]:
        done, why = answer.get("done"), str(answer.get("why") or "")
        done = done if isinstance(done, int) and 0 <= done <= len(todo) else 0
        reason = device.clean(answer.get("reason"), 20)
        typed = answer.get("typed")
        if why:
            self.journal.write("halt", client=client, machine=row.name, done=done, why=reason or device.clean(why, 20))
        if why == "stopped":
            self._stopped(row)
        elif why == "screen" and reason not in ("window", "failed"):
            self._note(row, State("", reason if reason in REASONS else "failed"))
        picture = answer.get("picture")
        return {
            "machine": row.id,
            "name": row.name,
            "steps": len(todo),
            "done": done,
            "tool": todo[done]["tool"] if done < len(todo) else "",
            "why": why if why in ("", *_HALTS) else "failed",
            "text": _halt(why, reason),
            "reason": reason,
            "words": device.clean(answer.get("words"), 200) if why in ("changed", "focus", "protected") else "",
            "typed": typed if isinstance(typed, int) and 0 < typed <= device.MAX_TYPED else 0,
            "picture": self._shown(row, picture) if isinstance(picture, dict) else None,
        }


_HALTS = {
    "person": "the person there is using the mouse or the keyboard. They come first: wait a little, and look again "
    "before going on",
    "stopped": "the person there has pressed Stop. Nobody sees that screen now, until the user allows it again",
    "ended": "the user has stopped it",
    "changed": "something else is at that place now than in the picture. Look again",
    "focus": "another window has come to the front, and the rest would have gone there. Look again",
    "protected": "that window runs as administrator, and Windows lets nothing of other programs through to it. Only "
    "the person there can use it",
    "time": f"the steps took longer than {device.STEPS_SECONDS:.0f} seconds. Do the rest in another call",
}


def _halt(why: str, reason: str) -> str:
    """Why the steps ended before the last of them."""
    if why == "screen":
        return REASONS.get(reason, REASONS["failed"])
    return _HALTS.get(why, "it could not be done") if why else ""


def _size(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 20000:
        raise ValueError("no size")
    return value


def _area(value: Any) -> device.Area:
    left, top, width, height = value
    if not all(isinstance(one, int) and abs(one) < 1 << 24 for one in (left, top)):
        raise ValueError("no place")
    return left, top, _size(width), _size(height)


def _window(value: Any) -> Seen:
    process = value.get("process")
    return Seen(
        device.clean(value["id"], 40),
        device.clean(value.get("title"), 120),
        device.clean(value.get("program"), 40),
        _area(value["area"]),
        process if isinstance(process, int) else 0,
        value.get("front") is True,
        device.clean(value.get("part"), 10),
    )
