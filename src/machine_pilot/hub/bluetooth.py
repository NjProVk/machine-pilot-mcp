"""The hub over Bluetooth, for machines near it that share no network with it. Off until the user switches it on.

Bluetooth only carries the bytes: TLS, the six digits and the secrets are the same as over the network. The two
computers are paired in the system's own Bluetooth settings first.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import threading
from pathlib import Path

import machine_pilot_device as device

from .links import Stream
from .network import Caller
from .store import Config, Identity

ADAPTERS = Path("/sys/class/bluetooth")


def rfcomm_listener(channel: int) -> socket.socket:
    if sys.platform == "darwin" or not device.bluetooth_available():
        raise OSError("this Python has no Bluetooth (RFCOMM) sockets")
    listener = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    try:
        listener.bind((socket.BDADDR_ANY, channel))
        listener.listen(4)
    except BaseException:
        listener.close()
        raise
    return listener


def own_address(listener: socket.socket) -> str:
    """This computer's Bluetooth address: Windows tells it from the bound socket, Linux from the adapter."""
    found = [str(listener.getsockname()[0])]
    for path in sorted(ADAPTERS.glob("hci*/address")):
        try:
            found.append(path.read_text(encoding="ascii").strip())
        except OSError:
            continue
    for address in found:
        try:
            wanted, _ = device.read_bluetooth(address)
        except ValueError:
            continue
        if wanted != "00:00:00:00:00:00":
            return wanted
    return ""


def _pump(source: socket.socket, target: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    for end in (source, target):  # either side closing closes both
        try:
            end.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        end.close()


class Bluetooth:
    def __init__(self, identity: Identity, config: Config, caller: Caller):
        self.identity, self.config, self._caller = identity, config, caller
        self.address, self.error = "", ""
        self._listener: socket.socket | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def is_open(self) -> bool:
        return self._listener is not None

    def open(self) -> None:
        if self.is_open:
            return
        try:
            listener = rfcomm_listener(self.config.bluetooth_channel)
        except OSError as exc:
            self.error = f"Bluetooth cannot be used: {exc.strerror or exc}"
            return
        listener.settimeout(1.0)  # accept() has to look up now and then: closing does not wake it on Linux
        self._listener, self.address, self.error = listener, own_address(listener), ""
        loop = asyncio.get_running_loop()
        threading.Thread(target=self._listen, args=(listener, loop), daemon=True, name="bluetooth").start()

    def close(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()

    def _listen(self, listener: socket.socket, loop: asyncio.AbstractEventLoop) -> None:
        while self._listener is listener:
            try:
                raw, peer = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            raw.settimeout(None)
            try:
                loop.call_soon_threadsafe(self._welcome, raw, str(peer[0]))
            except RuntimeError:  # the hub has ended meanwhile
                raw.close()
                return

    def _welcome(self, raw: socket.socket, address: str) -> None:
        task = asyncio.create_task(self._accept(raw, address))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _accept(self, raw: socket.socket, address: str) -> None:
        # asyncio cannot wait on RFCOMM sockets everywhere: two threads carry the bytes to a socket it can.
        near, far = socket.socketpair()
        for source, target in ((raw, far), (far, raw)):
            threading.Thread(target=_pump, args=(source, target), daemon=True, name="bluetooth").start()
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=device.MAX_LINE)
        protocol = asyncio.StreamReaderProtocol(reader)
        try:
            transport, _ = await loop.connect_accepted_socket(
                lambda: protocol, near, ssl=self.identity.context, ssl_handshake_timeout=30
            )
        except OSError:
            near.close()
            return
        await self._caller(
            Stream(reader, asyncio.StreamWriter(transport, protocol, reader, loop), address, "bluetooth")
        )
