"""Files of machines for a model: read by lines, written whole, or changed in a few places.

A machine may hold anything in its files, and may be hostile itself. So what it says is kept apart here from the hub's
own words: `text` and `words` are the machine's, everything else is not.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import hashlib
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

from .. import render
from .links import NotConnected
from .machines import Machines
from .output import decode, head_of, shares, visible
from .store import Journal, Machine

BUDGET = 40000  # bytes of files in one answer, for all machines together
PIECE = 256 * 1024
PATIENCE = 45.0  # for one answer; a client of the MCP server may give up after a minute
MOST_EDITED = 8 * 1024 * 1024  # a longer file is not one that a person or a model edits

# What a machine refuses, in the hub's own words. Its own are shown only when these do not say it.
_PROBLEMS = {
    device.NO_SUCH_FILE: "there is no such file or folder",
    device.EXISTS: "there is a folder or something else at this path",
    device.CHANGED: "the file was changed meanwhile, by somebody else. Read it again",
    device.NOT_ALLOWED: "the owner of this machine lets others only read its files (--read-only)",
}

Ask = Callable[..., Awaitable[dict[str, Any]]]


class FileError(Exception):
    """It cannot be done. The text is for whoever asked."""


@dataclass(frozen=True)
class Trouble:
    """Why a machine gave no file or took none."""

    problem: str
    words: str = ""  # the machine's


def trouble(exc: RpcError, otherwise: str) -> Trouble:
    if exc.code in _PROBLEMS:
        return Trouble(_PROBLEMS[exc.code])
    return Trouble(otherwise, exc.message)


@dataclass(frozen=True)
class _Seen:
    """What a machine gave of a file. Two are equal only when their bytes are."""

    kind: str  # text, folder, binary
    size: int
    data: bytes = b""  # whole lines, or the beginning of one that is too long
    first: int | None = None  # the number of the first line; None in the end of a very long file
    lines: int | None = None  # how many there are; None when nobody counted them
    after: int = 0  # bytes of the file after the data
    encoding: str = "utf-8"
    sha256: str = ""

    def show(self, room: int) -> dict[str, Any]:
        data = head_of(self.data, room)
        more = len(data) < len(self.data) + self.after
        if more and b"\n" in data:  # a line that is not here to its end begins the next answer
            data = data[: data.rfind(b"\n") + 1]
        count = data.count(b"\n") + (bool(data) and not data.endswith(b"\n"))
        last = None if self.first is None else self.first + count - 1
        text = decode(data, self.encoding)
        return {
            "kind": self.kind,
            "size": self.size,
            "first": self.first,
            "last": last,
            "lines": self.lines,
            "more": more,
            "cut": more and bool(data) and not data.endswith(b"\n"),  # in the middle of a very long line
            "sha256": self.sha256,
            "text": visible(text.removeprefix("\ufeff") if self.first == 1 else text),
        }


def _first_lines(data: bytes, count: int) -> bytes:
    end = -1
    for _ in range(count):
        end = data.find(b"\n", end + 1)
        if end < 0:
            return data
    return data[: end + 1]


def _number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def content_of(answer: dict[str, Any]) -> bytes:
    """The bytes of a file in a machine's answer."""
    try:
        return base64.b64decode(answer["data"], validate=True)
    except (KeyError, TypeError, ValueError):
        raise RpcError(device.INTERNAL_ERROR, "it sent something else than a file") from None


def _entry(entry: Any) -> bytes:
    """A line about something in a folder."""
    given = entry if isinstance(entry, dict) else {}
    name, kind, modified = device.clean(given.get("name"), 255), given.get("kind"), given.get("modified")
    if kind == "folder":
        return f"{name}/\n".encode()
    if kind != "file":
        return f"{name} ({'link' if kind == 'link' else 'special'})\n".encode()
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(modified)) if isinstance(modified, (int, float)) else ""
    return f"{name}  {render.size(_number(given.get('size')) or 0)}  {at}\n".encode()


# Editing ------------------------------------------------------------------------------------------------
_MARKS = ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"))
_BREAK = re.compile(r"(?<!\r)\n")


def read_text(data: bytes, other: str) -> tuple[str, str, bytes]:
    """The text of a file, its encoding, and the mark it begins with. `other` is what the machine's programs write that
    do not know UTF-8. ValueError when it is not text."""
    for mark, encoding in _MARKS:
        if data.startswith(mark):
            return data[len(mark) :].decode(encoding), encoding, mark
    if b"\0" in data:
        raise ValueError("it is not text")
    try:
        return data.decode("utf-8"), "utf-8", b""
    except UnicodeDecodeError:
        if other == "utf-8":
            raise ValueError("it is not text in UTF-8") from None
    return data.decode(other), other, b""


def edited(text: str, edits: Sequence[tuple[str, str]]) -> str:
    """The text after all changes, one after the other. Each old text must be there once, or ValueError says which one
    is not."""
    windows = "\r\n" in text and not _BREAK.search(text)
    for number, (old, new) in enumerate(edits, 1):
        if windows:  # the file has the line breaks of Windows, and nobody who read it was told so
            old, new = _BREAK.sub("\r\n", old), _BREAK.sub("\r\n", new)
        which = f"the old text of edit {number}" if len(edits) > 1 else "the old text"
        if not old:
            raise ValueError(f"{which} is empty")
        place = text.find(old)
        if place < 0:
            raise ValueError(f"{which} is not in the file. It must match to the letter, spaces included")
        if text.find(old, place + 1) >= 0:
            raise ValueError(f"{which} is there more than once. Take in more of what stands around it")
        text = text[:place] + new + text[place + len(old) :]
    return text


async def send(ask: Ask, path: str, data: bytes, **options: Any) -> dict[str, Any]:
    """Write a file in as many pieces as it takes. Options are those of the last piece."""
    identifier, place = f"write-{secrets.token_hex(8)}", 0
    while True:
        piece = data[place : place + PIECE]
        request: dict[str, Any] = {"id": identifier, "path": path, "offset": place}
        request["data"] = base64.b64encode(piece).decode("ascii")
        place += len(piece)
        if place >= len(data):
            return await ask("file/write", **request, last=True, sha256=hashlib.sha256(data).hexdigest(), **options)
        await ask("file/write", **request)


class Files:
    def __init__(self, machines: Machines, journal: Journal):
        self.machines, self.journal = machines, journal
        self.writing = 0  # requests that change files and are not done

    def _asking(self, row: Machine, until: float = 0.0) -> Ask:
        async def ask(method: str, **params: Any) -> dict[str, Any]:
            return await self.machines.ask(row, method, until, **params)

        return ask

    # Reading ---------------------------------------------------------------------------------------------
    async def read(
        self,
        on: Sequence[str],
        path: str,
        *,
        first: int = 1,
        count: int = 2000,
        only: str = "",
        client: str = "",
        budget: int = BUDGET,
    ) -> dict[str, Any]:
        """Lines of a file, or what is in a folder. Machines that have the same share one entry of `shown`."""
        rows = self.machines.select(on, only)
        self.journal.write("read", client=client, machines=[row.name for row in rows], path=path)
        found = await asyncio.gather(*(self._read(row, path, first or 1, max(count, 1), budget) for row in rows))
        seen = list(dict.fromkeys(one for one in found if isinstance(one, _Seen)))
        room = shares([len(one.data) for one in seen], budget)
        parts = []
        for row, one in zip(rows, found, strict=True):
            part: dict[str, Any] = {"machine": row.id, "name": row.name, "problem": "", "words": "", "shown": None}
            if isinstance(one, Trouble):
                part.update(problem=one.problem, words=one.words)
            else:
                part["shown"] = seen.index(one)
            parts.append(part)
        shown = [one.show(share) for one, share in zip(seen, room, strict=True)]
        return {"path": path, "parts": parts, "shown": shown}

    async def _read(self, row: Machine, path: str, first: int, count: int, budget: int) -> _Seen | Trouble:
        ask, encoding = self._asking(row), row.info.get("file_encoding", "utf-8")
        try:
            answer = await ask("file/read", path=path, line=first, limit=budget, patience=PATIENCE)
            size = _number(answer.get("size")) or 0
            if answer.get("kind") == "folder":
                entries, offset = answer.get("entries"), _number(answer.get("offset")) or 0
                listed = entries[:count] if isinstance(entries, list) else []
                after = size - offset - len(listed)
                data = b"".join(_entry(entry) for entry in listed)
                return _Seen("folder", size, data, offset + 1, size, after, "utf-8")
            data = content_of(answer)
            if b"\0" in data:
                told = await ask("file/read", path=path, limit=0, digest=True, patience=PATIENCE)
                return _Seen("binary", size, sha256=device.clean(told.get("sha256") or "", 64))
        except NotConnected as exc:
            return Trouble(str(exc))
        except RpcError as exc:
            return trouble(exc, "it could not be read")
        number, lines = _number(answer.get("line")), _number(answer.get("lines"))
        asked = _first_lines(data, count)
        # What comes after: in bytes where they are known, else at least that there is something.
        after = len(data) - len(asked) or max(0, size - (_number(answer.get("offset")) or 0) - len(data))
        if number is not None and lines is not None and number + asked.count(b"\n") > lines:
            after = 0
        return _Seen("text", size, asked, number, lines, after, encoding)

    # Writing ---------------------------------------------------------------------------------------------
    async def write(
        self,
        on: Sequence[str],
        path: str,
        *,
        content: str | None = None,
        edits: Sequence[tuple[str, str]] = (),
        only: str = "",
        client: str = "",
    ) -> dict[str, Any]:
        """The same content on several machines, or the same changes. Before anything is written, every machine must be
        there, and every change must fit on every one of them."""
        rows = self.machines.select(on, only)
        self.writing += 1
        try:
            await self._all_ready(rows)
            if content is not None:
                try:
                    wanted = [(content.encode("utf-8"), "")] * len(rows)
                except UnicodeEncodeError:
                    raise FileError("the content is not text: it has half of a letter in it") from None
            else:
                wanted = await self._edit(rows, path, edits)
            results = await asyncio.gather(
                *(self._write(row, path, data, before) for row, (data, before) in zip(rows, wanted, strict=True))
            )
        finally:
            self.writing -= 1
        parts = []
        for row, one, (data, _) in zip(rows, results, wanted, strict=True):
            part: dict[str, Any] = {"machine": row.id, "name": row.name, "size": len(data)}
            part.update(result="", problem="", words="")
            part.update({"problem": one.problem, "words": one.words} if isinstance(one, Trouble) else {"result": one})
            self.journal.write(
                "write",
                client=client,
                machine=row.name,
                path=path,
                size=len(data),
                result=part["result"] or part["problem"],
            )
            parts.append(part)
        return {"path": path, "parts": parts}

    async def _all_ready(self, rows: Sequence[Machine]) -> None:
        nothing = "Nothing was written on any machine"
        refused = [row.name for row in rows if "write" not in row.allows]
        if refused:
            raise FileError(f"{', '.join(refused)}: {_PROBLEMS[device.NOT_ALLOWED]}. {nothing}")
        away = await self.machines.missing(rows)
        if away:
            raise FileError(f"{'; '.join(away)}. {nothing}")

    async def _edit(
        self, rows: Sequence[Machine], path: str, edits: Sequence[tuple[str, str]]
    ) -> list[tuple[bytes, str]]:
        found = await asyncio.gather(*(self._edited(row, path, edits) for row in rows))
        wrong = [f"{row.name}: {one}" for row, one in zip(rows, found, strict=True) if isinstance(one, str)]
        if wrong:
            raise FileError(f"{'; '.join(wrong)}. Nothing was changed on any machine")
        return [one for one in found if not isinstance(one, str)]

    async def _edited(self, row: Machine, path: str, edits: Sequence[tuple[str, str]]) -> tuple[bytes, str] | str:
        """The file with the changes made and the digest of what it was before, or why that is not possible."""
        try:
            before = await self._whole(row, path)
            text, encoding, mark = read_text(before, row.info.get("file_encoding", "utf-8"))
            after = edited(text, edits)
            try:
                return mark + after.encode(encoding), hashlib.sha256(before).hexdigest()
            except UnicodeEncodeError:
                return f"the new text has characters that {encoding}, the encoding of this file, does not have"
        except UnicodeDecodeError:
            return "it is not text"
        except (NotConnected, FileError, ValueError) as exc:
            return str(exc)
        except RpcError as exc:
            return trouble(exc, "it could not be read").problem

    async def _whole(self, row: Machine, path: str) -> bytes:
        ask, data = self._asking(row), b""
        while len(data) <= MOST_EDITED:
            answer = await ask("file/read", path=path, offset=len(data), limit=PIECE, patience=PATIENCE)
            if answer.get("kind") == "folder":
                raise FileError("it is a folder")
            piece = content_of(answer)
            data += piece
            if len(piece) < PIECE:
                return data
        raise FileError(f"it is longer than {render.size(MOST_EDITED)}: change it with a command")

    async def _write(self, row: Machine, path: str, data: bytes, before: str) -> str | Trouble:
        ask = self._asking(row, time.monotonic() + 60.0)  # begun is to be ended, also after a break
        try:
            answer = await send(ask, path, data, if_sha256=before)
        except NotConnected as exc:
            return Trouble(f"{exc}. Whether the file was written is not known: read it when the machine is back")
        except RpcError as exc:
            return trouble(exc, "it could not be written")
        result = answer.get("result")
        return result if result in ("created", "replaced", "same") else Trouble("it gave no clear answer")
