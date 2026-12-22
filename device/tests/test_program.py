"""The program as a file people download: what it needs, what its commands say, what it finds out itself."""

import ast
import ipaddress
import os
import subprocess
import sys
import threading
from pathlib import Path

import machine_pilot_device as device
import pytest

PROGRAM = Path(device.__file__)
own_addresses = device.own_addresses  # the real one: conftest.py puts an empty one in its place for each test


def command(*arguments, **options):
    return subprocess.run(
        [sys.executable, str(PROGRAM), *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
        timeout=60,
        encoding="utf-8",
        **options,
    )


@pytest.mark.skipif(sys.version_info < (3, 10), reason="the list of standard modules came with Python 3.10")
def test_it_needs_nothing_but_python():
    names = set()
    for node in ast.walk(ast.parse(PROGRAM.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[0])
    assert names <= set(sys.stdlib_module_names) | {"__future__"}


def test_it_is_written_for_python_3_8():
    ast.parse(PROGRAM.read_text(encoding="utf-8"), feature_version=(3, 8))


def test_its_first_line_works_on_linux():
    assert PROGRAM.read_bytes().startswith(b"#!/usr/bin/env python3\n")


def test_a_module_beside_the_file_is_not_imported(tmp_path):
    # The file is often started right in a downloads folder.
    copy = tmp_path / PROGRAM.name
    copy.write_bytes(PROGRAM.read_bytes())
    (tmp_path / "json.py").write_text("raise SystemExit('the wrong json')")
    done = subprocess.run(
        [sys.executable, str(copy), "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
        timeout=60,
    )
    assert done.returncode == 0 and device.VERSION in done.stdout


def test_status_before_pairing(tmp_path):
    done = command("status")
    assert done.returncode == 0 and "not paired" in done.stdout


def test_the_limits_are_kept(tmp_path):
    assert command("--read-only", "--max-timeout", "30", "status").returncode == 0
    said = command("status").stdout
    assert "--read-only" in said and "30" in said
    assert "--read-only" not in command("--full-access", "status").stdout


def test_what_was_decided_is_read_while_it_is_written(tmp_path):
    # The running program looks at each request, and the owner may be changing it in another terminal.
    path, over, wrong = tmp_path / "limits.json", threading.Event(), []
    device.write_private(path, '{"number": 0}')

    def look():
        while not over.wait(0.001):
            if "number" not in device.read_json(path):
                wrong.append(1)

    readers = [threading.Thread(target=look) for _ in range(3)]
    for reader in readers:
        reader.start()
    try:
        for number in range(300):
            device.write_private(path, '{"number": %d}' % number)
    finally:
        over.set()
        for reader in readers:
            reader.join(20)
    assert not wrong and device.read_json(path) == {"number": 299}
    assert [one.name for one in tmp_path.iterdir()] == ["limits.json"]


def test_a_file_that_could_not_be_written_leaves_nothing(tmp_path, monkeypatch):
    path = tmp_path / "limits.json"
    device.write_private(path, "old")

    def full(*_):
        raise OSError("No space left on device")

    monkeypatch.setattr(device.os, "replace", full)
    with pytest.raises(OSError, match="No space"):
        device.write_private(path, "new")
    assert [one.name for one in tmp_path.iterdir()] == ["limits.json"] and path.read_text() == "old"


def test_status_and_forget_with_a_pairing():
    folder = device.make_private(device.state_folder() / "device")
    device.Pairing(b"f" * 32, ["10.0.0.2"], 47900, "m1", "topsecret", "DESK").save(folder / "pairing.json")
    said = command("status").stdout
    assert "DESK" in said and "10.0.0.2" in said and "topsecret" not in said
    assert command("forget").returncode == 0 and not (folder / "pairing.json").exists()


def test_without_a_terminal_it_says_how_to_pair():
    done = command()
    assert done.returncode == 1 and "machine-pilot-mcp pair --line" in done.stdout


def test_a_wrong_line_and_wrong_options_are_explained():
    done = command("pair", "mp1:nonsense")
    assert done.returncode == 1 and "pairing line" in done.stdout and "Traceback" not in done.stdout
    for wrong in (
        ("--hub", "a b", "status"),
        ("--hub", "host:99999", "status"),
        ("--max-timeout", "-1", "status"),
        ("--bluetooth", "nonsense", "status"),
        ("no-such-command",),
    ):
        done = command(*wrong)
        assert done.returncode == 2 and "Traceback" not in done.stdout, done.stdout


@pytest.mark.parametrize(
    ("text", "place"),
    [
        ("192.168.1.5", ("192.168.1.5", 47900)),
        ("192.168.1.5:1234", ("192.168.1.5", 1234)),
        ("desk.local", ("desk.local", 47900)),
        ("[2001:db8::7]:1234", ("2001:db8::7", 1234)),
        ("2001:db8::7", ("2001:db8::7", 47900)),
    ],
)
def test_where_the_hub_is(text, place):
    assert device.read_place(text) == place


def test_its_own_addresses():
    # The one test that looks at the real network cards; it sends nothing.
    found = own_addresses()
    for address, broadcast in found:
        assert not ipaddress.ip_address(address).is_loopback
        assert not broadcast or ipaddress.ip_address(broadcast).version == 4
    assert len({address for address, _ in found}) == len(found)


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_a_powershell_command_is_not_hidden_in_base64(tmp_path):
    # -EncodedCommand is what antivirus programs look for.
    assert not any("encoded" in part.lower() for part in device.command_line("Get-Date", tmp_path))
