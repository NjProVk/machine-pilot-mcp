"""Machines that reach the hub over Bluetooth. Real RFCOMM needs two computers near each other: here a TCP
connection on 127.0.0.1 stands in for the radio, and everything above it is the real code."""

import socket
from types import SimpleNamespace

import machine_pilot_device as device
import pytest
from bench import in_thread, until
from people import Running

from machine_pilot.hub import bluetooth, calls

pytestmark = pytest.mark.anyio

ADDRESS = "C0:BF:BE:9B:D7:D7"


@pytest.fixture
def radio(monkeypatch):
    """What both sides take for RFCOMM: the listener the hub opened last, and the links machines made."""
    air = SimpleNamespace(listeners=[], links=[])

    def listen(channel):
        assert channel == device.BLUETOOTH_CHANNEL
        air.listeners.append(socket.create_server(("127.0.0.1", 0)))
        return air.listeners[-1]

    def connect(address, channel, timeout):
        assert (address, channel) == (ADDRESS, device.BLUETOOTH_CHANNEL)
        try:
            air.links.append(socket.create_connection(air.listeners[-1].getsockname(), timeout))
        except (IndexError, OSError):
            raise ConnectionError("no answer") from None
        return air.links[-1]

    monkeypatch.setattr(bluetooth, "rfcomm_listener", listen)
    monkeypatch.setattr(bluetooth, "own_address", lambda _: ADDRESS)
    monkeypatch.setattr(device, "bluetooth_available", lambda: True)
    monkeypatch.setattr(device, "bluetooth_connect", connect)
    monkeypatch.setattr("machine_pilot.hub.machines.SETTLING", 0.0)
    return air


async def paired(hub, programs):
    await hub.configure({"bluetooth": True})
    await hub.open_window(60)
    program = programs("laptop", "y", bluetooth=ADDRESS)
    pairing = Running(program.device.pair_by_digits)
    request = await until(lambda: next(iter(hub.pairing.waiting.values()), None))
    assert request.via == "bluetooth" and request.digits
    machine = await hub.pairing.answer(request.id, True, by="test")
    pairing.end()
    program.serve()
    await until(lambda: hub.machines.online(machine.id))
    return program, machine


async def test_it_is_off_until_the_user_switches_it_on(hub, radio):
    await hub.open_window(60)
    assert not radio.listeners and not hub.bluetooth.is_open
    await hub.configure({"bluetooth": True})
    assert hub.bluetooth.is_open and hub.bluetooth.address == ADDRESS
    await hub.close_window()
    await until(lambda: not hub.bluetooth.is_open)  # nobody to listen for


async def test_a_machine_pairs_and_works_over_bluetooth_alone(hub, programs, radio):
    program, machine = await paired(hub, programs)
    assert machine.via == "bluetooth" and program.device.pairing.bluetooth == ADDRESS
    await hub.close_window()
    # The port on the network is not needed for it, so it is closed.
    await until(lambda: not hub.network.is_open)
    assert hub.bluetooth.is_open and hub.machines.online(machine.id)
    result = await hub.calls.run("echo on-air", ["laptop"], wait=30)
    assert result["outputs"][0]["pieces"][0]["text"] == "on-air\n"


async def test_a_machine_out_of_range_is_said_to_be_so_and_comes_back(hub, programs, radio):
    program, machine = await paired(hub, programs)
    listener = radio.listeners.pop()
    radio.links[-1].shutdown(socket.SHUT_RDWR)
    await until(lambda: not hub.machines.online(machine.id))
    with pytest.raises(calls.CallError, match=r"laptop.*Bluetooth.*in range"):
        await hub.calls.run("echo hi", ["laptop"], wait=5)
    assert await in_thread(lambda: device.time.sleep(0.5)) is None and "in range" not in program.person.text
    radio.listeners.append(listener)
    await until(lambda: hub.machines.online(machine.id))


async def test_switching_it_off_ends_its_connections(hub, programs, radio):
    _, machine = await paired(hub, programs)
    await hub.configure({"bluetooth": False})
    await until(lambda: not hub.machines.online(machine.id))
    assert not hub.bluetooth.is_open
    await hub.configure({"bluetooth": True})
    await until(lambda: hub.machines.online(machine.id))


async def test_a_computer_without_bluetooth_says_so(hub, monkeypatch):
    monkeypatch.setattr(device, "bluetooth_available", lambda: False)
    with pytest.raises(ValueError, match="Bluetooth"):
        await hub.configure({"bluetooth": True})
    assert hub.config.bluetooth is False
    monkeypatch.setattr(device, "bluetooth_available", lambda: True)

    def broken(channel):
        raise OSError("the radio is off")

    monkeypatch.setattr(bluetooth, "rfcomm_listener", broken)
    await hub.configure({"bluetooth": True})
    await hub.open_window(60)  # the network does its part all the same
    assert hub.network.is_open and "the radio is off" in hub.bluetooth.error


def test_the_address_of_this_computer(tmp_path, monkeypatch):
    asked = SimpleNamespace(getsockname=lambda: ("c0:bf:be:9b:d7:d7", 22))
    assert bluetooth.own_address(asked) == ADDRESS
    # Linux tells only zeros there: the adapter's own file knows.
    (tmp_path / "hci0").mkdir()
    (tmp_path / "hci0" / "address").write_text("c0:bf:be:9b:d7:d7\n")
    monkeypatch.setattr(bluetooth, "ADAPTERS", tmp_path)
    zeros = SimpleNamespace(getsockname=lambda: ("00:00:00:00:00:00", 22))
    assert bluetooth.own_address(zeros) == ADDRESS
    monkeypatch.setattr(bluetooth, "ADAPTERS", tmp_path / "none")
    assert bluetooth.own_address(zeros) == ""
