"""Connections to machines: a stream of messages, and on it the link through which the hub asks."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Callable
from typing import Any

import machine_pilot_device as device
from machine_pilot_device import RpcError

PING_EVERY = 20.0
SILENCE = 60.0
UNASKED = 1000  # messages that answer nothing, between two pings: whoever sends more of them is cut off
LONG_REQUESTS = 32  # of the 64 requests a machine takes at once, those that wait for the end of a command


Progress = Callable[[int, int, str], None]  # how many are done, of how many, and what is being waited for


class LinkLost(ConnectionError):
    """The connection broke. Whether the last request arrived is not known; the text says what happened."""


class NotConnected(ConnectionError):
    """The machine is not here. The text says why, or since when."""


class WrongSecret(RpcError):
    """A secret or a proof that does not fit. It counts against the address it came from."""


class Stream:
    """One JSON object a line, over whatever carries the bytes."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, address: str, via: str = "network"):
        self._reader, self._writer = reader, writer
        self._buffer = bytearray()
        self.address, self.via = address, via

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

    async def send(self, message: dict[str, Any]) -> None:
        try:
            self._writer.write(device.encode(message))
            await self._writer.drain()
        except (OSError, RuntimeError) as exc:
            raise LinkLost(str(exc)) from None

    async def tell(self, method: str, **params: Any) -> None:
        await self.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def answer(self, number: Any, **result: Any) -> None:
        await self.send({"jsonrpc": "2.0", "id": number, "result": result})

    async def refuse(self, number: Any, exc: RpcError) -> None:
        await self.send({"jsonrpc": "2.0", "id": number, "error": {"code": exc.code, "message": exc.message}})

    def close(self) -> None:
        try:
            self._writer.close()
        except (OSError, RuntimeError):
            pass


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
        self._told, self._keeps, self._unasked = told, keep, 0
        self._numbers = itertools.count(1)
        self._answers: dict[int, asyncio.Future[dict[str, Any]]] = {}

    async def ask(self, method: str, patience: float = 30.0, **params: Any) -> dict[str, Any]:
        """The result of a request. RpcError when the machine refuses it, LinkLost when no answer will come."""
        if self.why:
            raise LinkLost(self.why)
        number = next(self._numbers)
        answer: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._answers[number] = answer
        if method != "ping":
            self._used = time.monotonic()
        try:
            await self.stream.send({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
            async with asyncio.timeout(patience):
                message = await answer
        except LinkLost as exc:
            del self._answers[number]  # nobody waits for it now
            self.close(str(exc))  # at once: whoever asks again must not get this link again
            raise
        except TimeoutError:
            # A machine that is there answers in time. Starting over is safe: every request can be repeated.
            self.close(f"it did not answer {method} in {patience:.0f} s")
            raise LinkLost(self.why) from None
        finally:
            self._answers.pop(number, None)
        error, result = message.get("error"), message.get("result")
        if isinstance(error, dict):
            code = error.get("code")
            text = device.clean(error.get("message"), 500) or "it refused without a word"
            raise RpcError(code if isinstance(code, int) else device.INTERNAL_ERROR, text)
        if not isinstance(result, dict):
            raise RpcError(device.INTERNAL_ERROR, "it answered with something that is not the protocol")
        return result

    async def serve(self) -> None:
        """Hand out the answers until the connection ends."""
        keeper = asyncio.create_task(self._keep()) if self._keeps else None
        try:
            while not self.why:
                message = await self.stream.read(None)
                method, number, params = message.get("method"), message.get("id"), message.get("params")
                if isinstance(method, str) and self._told is not None:
                    self._told(method, params if isinstance(params, dict) else {})
                answer = self._answers.get(number) if method is None and isinstance(number, int) else None
                if answer is not None and not answer.done():
                    answer.set_result(message)
                elif self._told is None:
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
        try:
            while True:
                await asyncio.sleep(PING_EVERY)
                if self._idle and not self._answers and time.monotonic() - self._used > self._idle:
                    raise LinkLost("nobody needed the connection")
                await self.ask("ping", SILENCE - PING_EVERY)
                self._unasked = 0
        except (LinkLost, RpcError) as exc:
            self.close(str(exc))

    def close(self, why: str) -> None:
        if self.why:
            return
        self.why, self._used = why, time.monotonic()
        self.stream.close()
        for answer in self._answers.values():
            if not answer.done():
                answer.set_exception(LinkLost(why))
