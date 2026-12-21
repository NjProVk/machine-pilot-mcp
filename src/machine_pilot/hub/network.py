"""The hub on the user's networks: a TLS server that machines call, and answers to their questions over UDP."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Awaitable, Callable
from typing import Any, cast

import machine_pilot_device as device

from .links import Stream
from .store import Config, Identity

JOIN_EVERY = 30.0

Caller = Callable[[Stream], Awaitable[None]]
Question = Callable[[dict[str, Any], str], dict[str, Any] | None]


class Network:
    """Closed until the hub needs it: whoever only has servers reached over SSH never opens a port."""

    def __init__(self, identity: Identity, config: Config, caller: Caller, question: Question):
        self.identity, self.config = identity, config
        self._caller, self._question = caller, question
        self._servers: list[asyncio.Server] = []
        self._udp: asyncio.DatagramTransport | None = None
        self._joiner: asyncio.Task[None] | None = None

    @property
    def is_open(self) -> bool:
        return bool(self._servers)

    def addresses(self) -> list[str]:
        """Where a machine can reach this hub, the most likely first."""
        if self.config.listen:
            return [self.config.listen]
        found = [address for address, _ in device.own_addresses()]
        return sorted(found, key=lambda address: ":" in address)[:6]

    async def open(self) -> None:
        if self.is_open:
            return
        port = self.config.port
        for host in [self.config.listen] if self.config.listen else ["0.0.0.0", "::"]:
            try:
                server = await asyncio.start_server(
                    self._accept, host, port, ssl=self.identity.context, ssl_handshake_timeout=15
                )
            except OSError:
                if host == "::" and self._servers:
                    continue  # no IPv6 on this computer
                await self.close()
                raise
            self._servers.append(server)
        await self._open_udp()

    async def _open_udp(self) -> None:
        host = self.config.listen or "0.0.0.0"
        if ":" in host:
            return
        try:
            self._udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _Answers(self._question), local_addr=(host, self.config.port)
            )
        except OSError:
            return  # machines are then added by a line, which needs no questions
        if not self.config.listen:
            self._joiner = asyncio.create_task(self._join())

    async def _join(self) -> None:
        """Listen to the multicast group on every network, those that appear later included."""
        joined: set[str] = set()
        while self._udp is not None:
            here = {address for address, _ in device.own_addresses() if ":" not in address}
            joined &= here
            for address in here - joined:
                group = socket.inet_aton(device.MULTICAST) + socket.inet_aton(address)
                try:
                    self._udp.get_extra_info("socket").setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
                    joined.add(address)
                except OSError:
                    pass  # this network has no multicast: broadcasts may still do
            await asyncio.sleep(JOIN_EVERY)

    async def close(self) -> None:
        servers, self._servers = self._servers, []
        for server in servers:
            server.close()  # connections that are open stay open: the caller closes them
        if self._joiner is not None:
            self._joiner.cancel()
            self._joiner = None
        if self._udp is not None:
            self._udp.close()
            self._udp = None

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername") or ("?",)
        await self._caller(Stream(reader, writer, str(peer[0]).removeprefix("::ffff:")))


class _Answers(asyncio.DatagramProtocol):
    def __init__(self, question: Question):
        self._question = question
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        # Not isinstance(): on Linux, Python 3.11 gives a transport that does not name this class as its own.
        self._transport = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        try:
            message = json.loads(data)
        except (ValueError, RecursionError):
            return
        if self._transport is None or not isinstance(message, dict) or message.get("mp") != 1:
            return
        answer = self._question(message, str(addr[0]))
        if answer is not None:
            self._transport.sendto(json.dumps(dict(answer, mp=1), ensure_ascii=False).encode("utf-8"), addr)

    def error_received(self, exc: Exception) -> None:
        pass  # Windows reports an earlier answer that reached a closed port
