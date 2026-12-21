"""The hub as a process: one for each user, started by whoever needs it first."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

import machine_pilot_device as device

from .control import Control
from .service import Hub
from .store import StoreError

IDLE_SECONDS = 600.0

log = logging.getLogger("machine_pilot")


async def serve(folder: Path | None = None, idle: float = IDLE_SECONDS) -> int:
    """Run until nobody needs the hub any more. A second hub finds the lock taken and leaves at once."""
    folder = device.make_private(folder or device.state_folder() / "hub")
    lock = device.FileLock(folder / "lock")
    if not lock.acquire():
        return 0
    try:
        hub = Hub(folder)
        control = Control(hub)
        try:
            await hub.start()
            await control.start()
            _on_signals(control)
            await control.until_done(idle)
        finally:
            await control.close()
            await hub.close()
    except (StoreError, OSError) as exc:
        log.error("%s", exc)  # the program that started this hub shows the last line of the log
        return 1
    finally:
        lock.release()
    return 0


def _on_signals(control: Control) -> None:
    if sys.platform != "win32":
        for wanted in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(wanted, control.finish)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    logging.getLogger("asyncio").setLevel(logging.CRITICAL)  # it tells of every connection that broke
    return asyncio.run(serve())
