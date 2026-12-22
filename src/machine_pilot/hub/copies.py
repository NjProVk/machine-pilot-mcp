"""Copies of files and folders, from one machine to others.

Machines do not know each other, so every byte passes through the hub: a piece is read once and written to all that
want it. Before the first one is written everything is looked at: what there is to copy, whether the targets can have
files with such names, and what would be replaced.

Names of files are a machine's words, and it may be hostile. None is used before it was checked, and none is shown
among the hub's own words.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import posixpath
import re
import secrets
import sys
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import machine_pilot_device as device
from machine_pilot_device import RpcError

from .files import Ask, content_of, trouble
from .links import NotConnected, Told

FIRST, LEAST, PIECE = 128 * 1024, 16 * 1024, device.MAX_READ  # bytes that are read and written at once
QUICK, SLOW = 1.0, 5.0  # seconds for a piece: below the one the next is larger, above the other smaller
AT_ONCE = 8  # files on their way, and folders that are looked at, at the same time
MOST = 20000  # files and folders in one copy
BEYOND = 64 * 1024 * 1024  # a log may grow while it is copied, but not without end
MOST_REFUSED = 10  # after so many files that a machine did not take it is given up
SHOWN = 5
SLOWEST = 5e6  # bytes a second at which a machine makes the digest of a file
LOCAL = "local"

Way = tuple[str, ...]  # the names that lead to a file from the top of what is copied; none for the top itself


class CopyError(Told):
    """It cannot be copied. The words are names of files, as a machine told them, or what it said."""

    def __init__(self, text: str, names: Sequence[str] = ()):
        more = [f"and {len(names) - SHOWN} more"] if len(names) > SHOWN else []
        super().__init__(text, "\n".join([device.clean(name, 200) for name in names[:SHOWN]] + more))


@dataclass(frozen=True)
class Side:
    """A machine that files come from or go to, or the folder of this computer that was opened for that."""

    id: str
    name: str
    system: str
    ask: Ask

    @property
    def one_case(self) -> bool:
        """README and readme are the same file there."""
        return self.system in ("Windows", "macOS")


def _real(path: Path) -> Path:
    """Where a path leads when its links are followed."""
    found = os.path.realpath(path)
    # Windows gives the long form of a path when the folder above it was made at this very moment.
    if found.startswith("\\\\?\\UNC\\"):
        found = "\\\\" + found[8:]
    return Path(found.removeprefix("\\\\?\\"))


def this_computer(folder: str) -> Side:
    """Files of this computer, but only those in one folder that its user named."""
    root = _real(Path(os.path.expanduser(folder)))
    files = device.Files(device.state_folder() / "hub" / "pieces")

    def answer(method: str, params: dict[str, Any]) -> dict[str, Any]:
        path = os.path.expanduser(params["path"])
        if sys.platform == "win32" and path.startswith(("\\\\", "//")):  # only to look would already go there
            raise CopyError("a path to another computer is not opened here")
        # Links are followed first: one that lies in the folder must not lead out of it.
        place = _real(root / path)
        if place != root and root not in place.parents:
            raise CopyError(f"on this computer only what is in {root} can be copied, as --local-files says")
        return files.answer(method, {**params, "path": str(place)})

    async def ask(method: str, patience: float = 0.0, **params: Any) -> dict[str, Any]:
        return await asyncio.to_thread(answer, method, params)

    return Side(LOCAL, LOCAL, {"win32": "Windows", "darwin": "macOS"}.get(sys.platform, "Linux"), ask)


# Paths --------------------------------------------------------------------------------------------------
def join(path: str, way: Way) -> str:
    return "/".join((path.rstrip("/\\"), *way)) if way else path


def goal(path: str, origin: Side, to_path: str, target: Side) -> str:
    """Where the copy goes. A path that ends with a slash is the folder to put it into."""
    if not to_path.endswith(("/", "\\") if target.system == "Windows" else "/"):
        return to_path
    name = re.split(r"[/\\]" if origin.system == "Windows" else "/", path.rstrip("/\\"))[-1]
    if name in ("", ".", "..", "~") or name.endswith(":"):
        raise CopyError("say what it is to be called: with a to_path that does not end with a slash")
    return to_path + name


def lies_in(inner: str, outer: str, system: str) -> bool:
    """Whether one path is the other or lies in it, as far as their texts tell."""

    def plain(path: str) -> str:
        return posixpath.normpath(path.replace("\\", "/").casefold() if system == "Windows" else path)

    return f"{plain(inner)}/".startswith(f"{plain(outer)}/")


# What Windows has no files for: characters, a dot or a space at the end, and the names of devices.
_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DEVICES = re.compile(r"(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9\u00b9\u00b2\u00b3]) *(\..*)?", re.IGNORECASE)


def _unfit(name: str) -> bool:
    return bool(_FORBIDDEN.search(name) or _DEVICES.fullmatch(name)) or name[-1] in " ."


# Looking ------------------------------------------------------------------------------------------------
@dataclass
class Plan:
    """What there is to copy. A single file is a way without names."""

    path: str
    files: list[Way] = field(default_factory=list)
    folders: list[Way] = field(default_factory=list)
    sizes: dict[Way, int] = field(default_factory=dict)
    modes: dict[Way, int | None] = field(default_factory=dict)  # of the folders, the top included
    size: int = 0
    left_out: int = 0  # links, pipes and the like

    @property
    def single(self) -> bool:
        return self.files == [()]


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 1 << 50 else 0


def _mode(answer: dict[str, Any]) -> int | None:
    """The rights that a machine tells. Never more than reading, writing and entering."""
    mode = answer.get("mode")
    return mode & 0o777 if isinstance(mode, int) and not isinstance(mode, bool) and mode >= 0 else None


async def _listed(side: Side, path: str) -> list[tuple[str, str, int, int | None]]:
    """Name, kind, size and rights of all that is in a folder."""
    found: list[tuple[str, str, int, int | None]] = []
    while True:
        answer = await side.ask("file/read", path=path, offset=len(found), limit=device.MAX_ENTRIES)
        entries = answer.get("entries")
        if answer.get("kind") != "folder" or not isinstance(entries, list):
            raise CopyError(f"{side.name} has something else than a folder there", [path])
        for entry in entries:
            given = entry if isinstance(entry, dict) else {}
            name, kind = _checked(side, given.get("name")), str(given.get("kind"))
            found.append((name, kind, _count(given.get("size")), _mode(given)))
        if not entries or len(found) >= _count(answer.get("size")) or len(found) > MOST:
            return found


def _checked(side: Side, name: Any) -> str:
    """The name of a file, and nothing that would lead to another place."""
    slashes = "/\\" if side.system == "Windows" else "/"
    if isinstance(name, str) and name not in ("", ".", "..") and len(name) < 256 and not set(name) & {*slashes, "\0"}:
        return name
    raise CopyError(f"{side.name} sent a name that no file can have", [repr(name)[:200]])


@contextlib.contextmanager
def _about(side: Side) -> Iterator[None]:
    """Whatever goes wrong in here went wrong with this machine."""
    try:
        yield
    except NotConnected as exc:
        raise CopyError(f"{side.name}: {exc}", [exc.words] if exc.words else []) from None
    except RpcError as exc:
        found = trouble(exc, "it could not be looked at")
        raise CopyError(f"{side.name}: {found.problem}", [found.words] if found.words else []) from None


async def survey(source: Side, path: str) -> Plan:
    """Everything that is to be copied from there."""
    with _about(source):
        return await _survey(source, path)


async def _survey(source: Side, path: str) -> Plan:
    top = await source.ask("file/read", path=path, limit=0)
    if top.get("kind") != "folder":
        size = _count(top.get("size"))
        return Plan(path, files=[()], sizes={(): size}, size=size)
    plan = Plan(path, modes={(): _mode(top)})
    level: list[Way] = [()]
    while level:
        inner: list[Way] = []
        for begin in range(0, len(level), AT_ONCE):
            ways = level[begin : begin + AT_ONCE]
            lists = await asyncio.gather(*(_listed(source, join(path, way)) for way in ways))
            for way, entries in zip(ways, lists, strict=True):
                for name, kind, size, mode in entries:
                    here = (*way, name)
                    if kind == "folder":
                        inner.append(here)
                        plan.modes[here] = mode
                    elif kind == "file":
                        plan.files.append(here)
                        plan.sizes[here] = size
                        plan.size += size
                    else:
                        plan.left_out += 1
            if len(plan.files) + len(plan.folders) + len(inner) > MOST:
                raise CopyError(
                    f"there are more than {MOST} files and folders. Pack them into one file on {source.name} with a "
                    "command, such as tar, and copy that"
                )
        plan.folders += inner
        level = inner
    return plan


async def check(plan: Plan, target: Side, base: str, overwrite: bool) -> None:
    """CopyError when the target cannot have this, or would lose something nobody said it may lose."""
    with _about(target):
        await _check(plan, target, base, overwrite)


async def _check(plan: Plan, target: Side, base: str, overwrite: bool) -> None:
    def shown(ways: Sequence[Way]) -> list[str]:
        return [join(base, way) for way in ways]

    _check_names(plan, target)
    try:
        top = await target.ask("file/read", path=base, limit=0)
    except RpcError as exc:
        if exc.code == device.NO_SUCH_FILE:
            return
        raise
    if plan.single and top.get("kind") == "folder":
        raise CopyError(f"{base} is a folder there on {target.name}. End to_path with a slash to copy into it")
    if not plan.single and top.get("kind") != "folder":
        raise CopyError(f"{base} is a file there on {target.name}")
    taken, wrong = await _in_common(plan, target, base)
    if wrong:
        raise CopyError(f"{target.name} has a file where a folder is to go, or the other way round", shown(wrong))
    if taken and not overwrite:
        many = "this file" if plan.single else f"{len(taken)} of these files"
        raise CopyError(f"{target.name} has {many} already. To replace: overwrite=true", shown(taken))


async def _in_common(plan: Plan, target: Side, base: str) -> tuple[list[Way], list[Way]]:
    """Files that would be replaced, and what cannot be: a folder by a file or a file by a folder."""
    if plan.single:
        return [()], []

    def key(name: str) -> str:
        return name.casefold() if target.one_case else name

    wanted: dict[Way, list[tuple[Way, bool]]] = {}
    for ways, is_folder in ((plan.folders, True), (plan.files, False)):
        for way in ways:
            wanted.setdefault(way[:-1], []).append((way, is_folder))
    taken: list[Way] = []
    wrong: list[Way] = []
    level: list[Way] = [()]
    while level:
        inner: list[Way] = []
        for begin in range(0, len(level), AT_ONCE):
            some = level[begin : begin + AT_ONCE]
            lists = await asyncio.gather(*(_listed(target, join(base, way)) for way in some))
            for parent, entries in zip(some, lists, strict=True):
                there = {key(name): kind for name, kind, _, _ in entries}
                for way, is_folder in wanted.get(parent, ()):
                    kind = there.get(key(way[-1]))
                    if kind is None:
                        continue
                    if kind == "link" or kind == ("folder" if is_folder else "file"):
                        (inner if is_folder else taken).append(way)
                    else:
                        wrong.append(way)
        level = inner
    return taken, wrong


def _check_names(plan: Plan, target: Side) -> None:
    ways = [way for way in (*plan.folders, *plan.files) if way]
    if target.system == "Windows":
        unfit = ["/".join(way) for way in ways if _unfit(way[-1])]
        if unfit:
            raise CopyError(f"{target.name} cannot have files with these names", unfit)
    if target.one_case:
        seen: set[Way] = set()
        double: list[str] = []
        for way in ways:
            folded = tuple(name.casefold() for name in way)
            if folded in seen:
                double.append("/".join(way))
            seen.add(folded)
        if double:
            raise CopyError(f"names that differ only in upper and lower case are one name on {target.name}", double)


# Copying ------------------------------------------------------------------------------------------------
class Tally(Protocol):
    """Who counts what has arrived."""

    files: int
    size: int


@dataclass
class Target:
    side: Side
    base: str
    tally: Tally
    troubles: list[str] = field(default_factory=list)  # with single files, in the words of a machine
    refused: int = 0
    over: str = ""  # why nothing more is sent to it

    def refuse(self, path: str, exc: RpcError) -> None:
        self.troubles.append(_line(path, exc))
        self.refused += 1
        if self.refused == MOST_REFUSED:
            self.over = f"given up after {MOST_REFUSED} files that it did not take"

    @property
    def words(self) -> str:
        more = [f"and {len(self.troubles) - SHOWN} more"] if len(self.troubles) > SHOWN else []
        return "\n".join(self.troubles[:SHOWN] + more)


def _line(path: str, exc: RpcError | CopyError) -> str:
    if isinstance(exc, CopyError):
        return device.clean(f"{path}: {exc}", 300)
    found = trouble(exc, "")
    return device.clean(found.words or f"{path}: {found.problem}", 300)


Look = tuple[str, int, Any]  # which file it was, its size, and when it was changed


class Transfer:
    """The way of the files. It goes on when a machine does not take one of them, and when a connection breaks."""

    def __init__(self, plan: Plan, source: Side, targets: Sequence[Target], overwrite: bool, mark: str):
        self.plan, self.source, self.targets, self.overwrite, self.mark = plan, source, targets, overwrite, mark
        self._unfinished: dict[str, Way] = {}  # files of which some pieces were sent, by the id of the write
        self._piece = min(FIRST, PIECE)

    async def run(self) -> None:
        """NotConnected when the machine that the files come from is gone."""
        todo = iter(self.plan.files)

        async def work() -> None:
            for way in todo:
                await self._copy(way)

        workers: list[asyncio.Task[None]] = []
        try:
            await self._make_folders()
            workers = [asyncio.create_task(work()) for _ in range(AT_ONCE)]
            await asyncio.gather(*workers)
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await self._tidy()

    async def _make_folders(self) -> None:
        """All of them first, each after the one it lies in: a private folder is private before something is in it."""
        if self.plan.single:
            return
        ways = [(), *sorted(self.plan.folders, key=len)]
        while ways:
            some = [way for way in ways[:AT_ONCE] if len(way) == len(ways[0])]
            del ways[: len(some)]
            await asyncio.gather(*(self._make(way) for way in some))

    async def _make(self, way: Way) -> None:
        takers = [target for target in self.targets if not target.over]
        await self._give(takers, way, "folder/make", {"mode": self.plan.modes.get(way)})

    async def _copy(self, way: Way) -> None:
        """One file. If it is another one by the time it has been read, it is copied once more."""
        takers = [target for target in self.targets if not target.over]
        path = join(self.plan.path, way)
        try:
            for _ in range(2):
                if not takers or await self._send(way, path, takers):
                    return
            raise CopyError("it was changed each time while it was copied")
        except (RpcError, CopyError) as exc:  # of the machine it comes from
            for target in takers:
                target.troubles.append(_line(path, exc))

    async def _send(self, way: Way, path: str, takers: list[Target]) -> bool:
        """While a piece is written the next one is read. Takes those out of the list that did not take it. False when
        the file was replaced or rewritten meanwhile: what has come would be a mixture."""
        identifier = f"copy-{self.mark}-{secrets.token_hex(8)}"
        most = 2 * self.plan.sizes.get(way, 0) + BEYOND
        digest, place, asked = hashlib.sha256(), 0, self._piece
        first: Look | None = None
        self._unfinished[identifier] = way
        reading = asyncio.create_task(self._read(path, 0, asked))
        try:
            while takers:
                began = time.monotonic()
                answer = await reading
                data = content_of(answer)
                last = len(data) < asked
                now = (str(answer.get("identity")), _count(answer.get("size")), answer.get("modified"))
                first = first or now
                if await self._is_another(path, first, now):
                    await self._take_back(identifier, takers, place)
                    return False
                if place > most:
                    await self._take_back(identifier, takers, place)
                    raise CopyError("it goes on far beyond the size that it was said to have")
                digest.update(data)
                piece = {"id": identifier, "offset": place, "data": answer["data"], "overwrite": self.overwrite}
                piece.update(mode=_mode(answer), patience=60.0)
                place += len(data)
                if last:
                    piece.update(last=True, sha256=digest.hexdigest(), patience=60.0 + place / SLOWEST)
                else:
                    asked = self._piece
                    reading = asyncio.create_task(self._read(path, place, asked))
                takers[:] = await self._give(takers, way, "file/write", piece)
                for target in takers:
                    target.tally.size += len(data)
                    target.tally.files += last
                if last:
                    break
                self._pace(time.monotonic() - began)
            self._unfinished.pop(identifier, None)
            return True
        except RpcError:
            if not place:  # nothing of it has left
                del self._unfinished[identifier]
            raise
        finally:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)

    async def _is_another(self, path: str, first: Look, now: Look) -> bool:
        """Whether this is not the file any more of which the first piece came. One that only grows is a log, and what
        came of it is right."""
        if now[0] != first[0]:
            # Some disks are not a disk but a program, and number a file anew each time somebody looks at it.
            again = await self._read(path, 0, 0)
            if str(again.get("identity")) == now[0]:
                return True
        return now[1] < first[1] or (now[1] == first[1] and now[2] != first[2])

    async def _take_back(self, identifier: str, takers: Sequence[Target], size: int) -> None:
        for target in takers:
            target.tally.size -= size
        await self._drop(takers, {identifier: self._unfinished.pop(identifier)})

    def _pace(self, seconds: float) -> None:
        """Large pieces are fast on a fast line, and on a slow one they hold up everything else that goes over it."""
        if seconds < QUICK:
            self._piece = min(self._piece * 2, PIECE)
        elif seconds > SLOW:
            self._piece = max(self._piece // 2, min(LEAST, PIECE))

    async def _read(self, path: str, place: int, limit: int) -> dict[str, Any]:
        return await self.source.ask("file/read", path=path, offset=place, limit=limit)

    async def _give(self, takers: Sequence[Target], way: Way, method: str, params: dict[str, Any]) -> list[Target]:
        """Ask all of them for the same. Gives those that did it."""

        async def ask(target: Target) -> bool:
            path = join(target.base, way)
            try:
                await target.side.ask(method, path=path, **params)
            except (NotConnected, CopyError) as exc:
                target.over = str(exc)
                target.troubles += [exc.words] if exc.words else []
                return False
            except RpcError as exc:
                target.refuse(path, exc)
                return False
            return True

        done = await asyncio.gather(*(ask(target) for target in takers))
        return [target for target, was in zip(takers, done, strict=True) if was]

    async def _tidy(self) -> None:
        await self._drop([target for target in self.targets if not target.over], self._unfinished)

    async def _drop(self, targets: Sequence[Target], unfinished: dict[str, Way]) -> None:
        """Take back the pieces of files that will not be finished. A machine that is away does so itself in a day."""

        async def forget(target: Target, identifier: str, way: Way) -> None:
            await target.side.ask("file/drop", path=join(target.base, way), id=identifier)

        forgetting = [forget(target, identifier, way) for identifier, way in unfinished.items() for target in targets]
        try:
            async with asyncio.timeout(5):
                await asyncio.gather(*forgetting, return_exceptions=True)
        except TimeoutError:
            pass
