"""Connections to machines: a stream of messages, and on it the link through which the hub asks."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import sys
import time
from collections.abc import Callable
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

PING_EVERY = 20.0
SILENCE = 60.0  # after so long without a sign of life a machine is gone
IN_SYSTEM = 4 * 1024 * 1024  # what the systems on the way may have taken without its having arrived
SLOWEST = 32 * 1024  # bytes a second of a line on which that may take its time
UNASKED = 1000  # messages that answer nothing, between two pings: whoever sends more of them is cut off
LONG_REQUESTS = 32  # of the 64 requests a machine takes at once, those that wait for the end of a command
LARGE = 16 * 1024  # messages from this size on leave one after the other, and small ones pass between them
STILL_COMING = 4096  # so many bytes in the time that an answer has are part of a long one; a ping has fewer
FLUSH = 2.0  # what was said last may still leave after a link was closed


Progress = Callable[[int, int, str], None]  # how many are done, of how many, and what is being waited for


class Told(Exception):
    """An error whose text is this program's. `words` came from a machine or a server, or may have: whoever shows them
    to a model shows them apart. `reason` is a short name of what is wrong, for a program that says it in its own
    words, such as in another language."""

    def __init__(self, text: str, words: str = "", reason: str = ""):
        super().__init__(text)
        self.words = "\n".join(device.clean(line, 300) for line in words.splitlines()[:20])
        self.reason = reason


class Refusal(RpcError):
    """The same on its way to a program that uses the hub."""

    def __init__(self, code: int, message: str, words: str = "", reason: str = ""):
        super().__init__(code, message)
        self.words, self.reason = words, reason


class LinkLost(ConnectionError):
    """The connection broke. Whether the last request arrived is not known; the text says what happened."""


class NoAnswer(LinkLost):
    """The machine is there and did not answer this request in its time. It may still be at work on it."""


class NotConnected(Told, ConnectionError):
    """The machine is not here. The text says why, or since when."""


class WrongSecret(RpcError):
    """A secret or a proof that does not fit. It counts against the address it came from."""


class Stream:
    """One JSON object a line, over whatever carries the bytes."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, address: str, via: str = "network"):
        self._reader, self._writer = reader, writer
        self._buffer = bytearray()
        self._large, self._closed = asyncio.Lock(), False
        self.address, self.via = address, via
        self.received = self.written = 0  # bytes

    async def _line(self, most: int) -> bytes:
        searched = 0
        while (end := self._buffer.find(b"\n", searched)) < 0:
            searched = len(self._buffer)
            if searched > most:
                raise LinkLost(f"it sent a message longer than {most} bytes")
            data = await self._reader.read(65536)
            if not data:
                raise LinkLost("the connection was closed")
            self._buffer += data
            self.received += len(data)
        line = bytes(self._buffer[: end + 1])
        del self._buffer[: end + 1]
        return line

    async def read(self, wait: float | None, most: int = device.MAX_LINE) -> dict[str, Any]:
        try:
            async with asyncio.timeout(wait):
                return device.decode(await self._line(most))
        except TimeoutError:
            raise LinkLost(f"it was silent for {wait:.0f} s") from None
        except ValueError as exc:
            raise LinkLost(f"it sent something that is not the protocol: {exc}") from None
        except OSError as exc:
            raise LinkLost(str(exc)) from None

    @property
    def unsent(self) -> int:
        """Bytes that wait here because the other side, or the line to it, does not take them."""
        return 0 if self._closed else self._writer.transport.get_write_buffer_size()

    async def send(self, message: dict[str, Any]) -> None:
        """Returns when the message is on its way. It waits before writing, too: whoever does not read must not fill
        the memory here."""
        data = device.encode(message)
        try:
            if len(data) >= LARGE:
                async with self._large:
                    await self._write(data)
            else:
                await self._write(data)
            await self._writer.drain()
        except (OSError, RuntimeError) as exc:
            raise LinkLost(str(exc)) from None

    async def _write(self, data: bytes) -> None:
        await self._writer.drain()
        self._writer.write(data)  # in one piece: another message must never come into the middle of it
        self.written += len(data)

    async def tell(self, method: str, **params: Any) -> None:
        await self.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def answer(self, number: Any, **result: Any) -> None:
        await self.send({"jsonrpc": "2.0", "id": number, "result": result})

    async def refuse(self, number: Any, exc: RpcError) -> None:
        error: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if isinstance(exc, Refusal) and (exc.words or exc.reason):
            error["data"] = {"words": exc.words, "reason": exc.reason}
        await self.send({"jsonrpc": "2.0", "id": number, "error": error})

    def close(self) -> None:
        """What was written still leaves, but nobody waits for long for a side that does not take it."""
        if self._closed:
            return
        try:
            waiting, self._closed = self.unsent, True
            self._writer.close()
            if waiting:
                asyncio.get_running_loop().call_later(FLUSH, self._drop)
        except (OSError, RuntimeError):
            pass

    def _drop(self) -> None:
        with contextlib.suppress(AttributeError):  # what a pipe says that has come to its end meanwhile
            self._writer.transport.abort()


class Link:
    """A connection through which one side asks: the hub a machine, or a client the hub. Many requests may be
    under way at once."""

    def __init__(
        self,
        stream: Stream,
        told: Callable[[str, dict[str, Any]], None] | None = None,
        keep: bool = True,
        idle: float = 0.0,
    ):
        self.stream = stream
        self._idle, self._used = idle, time.monotonic()  # closed after this long without a question; 0 for never
        self.why = ""  # it is closed; what happened
        self.long = asyncio.Semaphore(LONG_REQUESTS)
        self.told, self._keeps, self._unasked = told, keep, 0
        self._numbers = itertools.count(1)
        self._answers: dict[int, asyncio.Future[dict[str, Any]]] = {}

    async def ask(self, method: str, patience: float = 30.0, **params: Any) -> dict[str, Any]:
        """The result of a request. RpcError when the machine refuses it, LinkLost when no answer will come, and
        NoAnswer when none came in time. The time begins when the request has left."""
        if self.why:
            raise LinkLost(self.why)
        number = next(self._numbers)
        answer: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._answers[number] = answer
        try:
            await self.stream.send({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
            message = await self._answered(answer, method, patience)
        except NoAnswer:
            raise
        except LinkLost as exc:
            self.close(str(exc))  # at once: whoever asks again must not get this link again
            raise LinkLost(self.why) from None
        finally:
            self._answers.pop(number, None)
            if method != "ping":
                self._used = time.monotonic()
        error, result = message.get("error"), message.get("result")
        if isinstance(error, dict):
            code, data = error.get("code"), error.get("data")
            text = device.clean(error.get("message"), 1000) or "it refused without a word"
            words, reason = (str(data.get(key) or "") if isinstance(data, dict) else "" for key in ("words", "reason"))
            raise Refusal(code if isinstance(code, int) else device.INTERNAL_ERROR, text, words, reason)
        if not isinstance(result, dict):
            raise RpcError(device.INTERNAL_ERROR, "it answered with something that is not the protocol")
        return result

    async def _answered(self, answer: asyncio.Future[dict[str, Any]], method: str, patience: float) -> dict[str, Any]:
        """The time begins anew while the machine is sending: a long answer takes long on a slow line."""
        for _ in range(6):
            heard = self.stream.received
            await asyncio.wait({answer}, timeout=patience)
            if answer.done():
                return answer.result()
            if self.stream.received - heard < STILL_COMING:
                break
        raise NoAnswer(f"it did not answer {method} within {patience:.0f} s")

    async def serve(self) -> None:
        """Hand out the answers until the connection ends."""
        keeper = asyncio.create_task(self._keep()) if self._keeps else None
        try:
            while not self.why:
                message = await self.stream.read(None)
                method, number, params = message.get("method"), message.get("id"), message.get("params")
                if isinstance(method, str) and self.told is not None:
                    self.told(method, params if isinstance(params, dict) else {})
                answer = self._answers.get(number) if method is None and isinstance(number, int) else None
                if answer is not None and not answer.done():
                    answer.set_result(message)
                elif self.told is None or self._keeps:  # a machine, which may be hostile
                    self._unasked += 1
                    if self._unasked > UNASKED:
                        raise LinkLost("it went on sending what nobody asked for")
        except LinkLost as exc:
            self.close(str(exc))
        finally:
            if keeper is not None:
                keeper.cancel()
            self.close("the connection was closed")

    async def _keep(self) -> None:
        """Ask now and then whether the machine is there. It is gone when for a while nothing came from it and nothing
        that waits here could leave. That the system takes a ping says nothing: it does so for a dead machine, too."""
        stream, ping = self.stream, None
        moved = pinged = time.monotonic()
        heard, left, waited, before = stream.received, 0, 0, 0
        try:
            while True:
                await asyncio.sleep(PING_EVERY / 4)
                now, waiting = time.monotonic(), ping is not None and not ping.done()
                waits = stream.unsent
                if stream.received > heard:
                    moved, before = now, stream.written
                elif waited and stream.written - waits > left:
                    moved = now
                heard, left, waited = stream.received, stream.written - waits, waits
                # When nothing waits here any more, the last of it may still be on a slow line. Windows says of a
                # message only when all of it is gone.
                stuck = waits > 0 and sys.platform != "win32"
                on_its_way = 0 if stuck else min(stream.written - before, IN_SYSTEM)
                if now - moved > SILENCE + on_its_way / SLOWEST:
                    raise LinkLost(f"it was silent for {now - moved:.0f} s")
                if self._idle and len(self._answers) == waiting and now - self._used > self._idle:
                    raise LinkLost("nobody needed the connection")
                if now - pinged >= PING_EVERY and not waiting:
                    pinged, ping = now, asyncio.create_task(self._ping())
        except LinkLost as exc:
            self.close(str(exc))
        finally:
            if ping is not None:
                ping.cancel()

    async def _ping(self) -> None:
        try:
            await self.ask("ping", SILENCE)
            self._unasked = 0
        except (LinkLost, RpcError):
            pass  # _keep() judges by what moves

    def close(self, why: str) -> None:
        if self.why:
            return
        self.why, self._used = why, time.monotonic()
        self.stream.close()
        for answer in self._answers.values():
            if not answer.done():
                answer.set_exception(LinkLost(why))
                answer.exception()  # whoever asked may have gone already
