"""The real device program beside the real hub, everything on 127.0.0.1."""

import asyncio
import contextlib
import json
import os
import signal
import socket
import time
from pathlib import Path

import machine_pilot_device as device
from people import Running, Someone
from standin import free_port as free_ports


def free_port():
    tcp, udp = free_ports()
    port = tcp.getsockname()[1]
    tcp.close()
    udp.close()
    return port


@contextlib.contextmanager
def home(path):
    """Device() reads where its files are once, when it is made."""
    before = os.environ[device.HOME_VARIABLE]
    os.environ[device.HOME_VARIABLE] = str(path)
    try:
        yield
    finally:
        os.environ[device.HOME_VARIABLE] = before


class Program:
    def __init__(self, folder, name, *answers, hub=None, present=None, bluetooth=""):
        self.home, self.name, self.hub = folder, name, hub
        self.person = Someone(*answers, present=bool(answers) if present is None else present)
        self.bluetooth = bluetooth
        self.running = None
        self.device = self._make()

    def _make(self):
        with home(self.home):
            return device.Device(
                person=self.person,
                hub=f"127.0.0.1:{self.hub.config.port}" if self.hub else "",
                name=self.name,
                bluetooth=self.bluetooth,
            )

    def pair(self, line):
        self.device.pair_by_line(line)
        return self

    def serve(self):
        self.running = Running(self.device.serve)
        return self

    def restart(self):
        """As when the program was ended and started again: only its files are left of it."""
        self.close(jobs=False)
        self.device = self._make()
        return self.serve()

    def close(self, jobs=True):
        self.device.stop()
        if self.running is not None:
            self.running.thread.join(10)
        if jobs:
            self.device.machine.jobs.stop_all()


class Servers:
    """The servers that the stand-in knows."""

    def __init__(self, folder):
        self.folder, self.file, self.plan = folder, folder / "servers.json", {}
        self.write()

    def write(self):
        self.file.write_text(json.dumps(self.plan), encoding="utf-8")

    def add(self, host, **how):
        self.plan[host] = {"home": str(self.folder / host), **how}
        self.write()

    @property
    def calls(self):
        log = Path(f"{self.file}.log")
        return [json.loads(line) for line in log.read_text("utf-8").splitlines()] if log.exists() else []

    def cut(self):
        """The connection that was made last breaks."""
        os.kill(self.calls[-1]["pid"], signal.SIGTERM)

    def jobs(self, host):
        return device.JobStore(self.folder / host / "device" / "jobs")


class AtHome:
    """The files of a machine, all of them in one folder: in a test, the machines share a disk."""

    def __init__(self, inner, folder):
        self.inner, self.folder = inner, folder

    def answer(self, method, params):
        return self.inner.answer(method, dict(params, path=str(self.folder / params["path"])))


async def in_thread(call, *arguments):
    def run():
        try:
            return call(*arguments)
        except StopIteration:  # asyncio cannot hand this one over: the test would wait for ever
            raise AssertionError("there was nothing to take") from None

    return await asyncio.to_thread(run)


async def until(check, seconds=20.0):
    """Wait for something another task or thread does."""
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        assert time.monotonic() < end, "it never came"
        await asyncio.sleep(0.02)


async def paired(hub, programs, name="web1", **options):
    """A machine that was paired by a line and is connected."""
    program = programs(name, **options)
    text = (await hub.new_line())["line"]
    await in_thread(program.pair, text)
    program.serve()
    machine = next(row for row in hub.machines.rows if row.id == program.device.pairing.device_id)
    await until(lambda: hub.machines.online(machine.id))
    return program, machine


def call(hub, wait=10.0):
    """A bare connection to the hub, for a program that does not keep to the rules."""
    return device.Connection(socket.create_connection(("127.0.0.1", hub.config.port)), "the hub", wait)
