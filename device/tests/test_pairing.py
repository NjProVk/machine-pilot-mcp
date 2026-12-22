"""Pairing: nobody becomes the paired computer without a yes given on this machine."""

import socket
import threading
import time

import machine_pilot_device as device
import pytest
import standin
from helpers import eventually
from people import Running, Someone, thinking


def make(person, hub=None, **options):
    return device.Device(person=person, hub=hub.address if hub else "", **options)


def saved():
    return device.Pairing.load(device.state_folder() / "device" / "pairing.json")


class Request:
    """The hub's half of pairing by digits, up to the moment both screens show them."""

    def __init__(self, hub, number=b"h" * 16):
        self.hub, self.caller = hub, hub.caller()
        first = self.caller.read()
        assert first["method"] == "pair/request" and 1 in first["params"]["protocols"]
        self.machine = first["params"]["machine"]
        self.caller.result(first, protocol=1, nonce=number.hex(), hub={"name": "DESK"})
        self.reveal = self.caller.read()
        nonce = bytes.fromhex(self.reveal["params"]["nonce"])
        assert self.reveal["method"] == "pair/reveal" and len(nonce) == 16
        assert standin.commitment(nonce) == first["params"]["commit"]
        self.digits = standin.digits(hub.fingerprint, nonce, number)


# Both say yes -------------------------------------------------------------------------------------------
def test_a_machine_is_paired_when_both_people_say_yes(hub):
    person = Someone("y")
    pairing = Running(make(person, hub, name="laptop").pair_by_digits)
    request = Request(hub)
    request.caller.result(request.reveal)
    confirm = request.caller.read()
    assert confirm["method"] == "pair/confirm"
    assert request.digits in person.questions[0] and "DESK" in person.questions[0]
    assert saved() is None  # nothing is kept before the hub's yes either
    request.caller.result(confirm, id="m1", secret="s3cret")
    assert pairing.end().error is None
    kept = saved()
    assert (kept.device_id, kept.secret, kept.fingerprint) == ("m1", "s3cret", hub.fingerprint)
    assert (kept.addresses, kept.port, kept.hub_name) == (["127.0.0.1"], hub.port, "DESK")
    assert request.machine["name"] == "laptop" and request.machine["hostname"] == socket.gethostname()


def test_a_machine_started_first_waits_until_the_hub_adds_machines(hub, monkeypatch):
    monkeypatch.setattr(device, "ASK_AGAIN", 0.2)
    person = Someone("y")
    pairing = Running(make(person, hub).pair_by_digits)
    for _ in range(2):
        caller = hub.caller()
        caller.error(caller.read(), device.NOT_PAIRING, "DESK is not adding machines now")
    request = Request(hub)
    request.caller.result(request.reveal)
    request.caller.result(request.caller.read(), id="m1", secret="s")
    assert pairing.end().error is None and saved().device_id == "m1"
    assert person.text.count("DESK is not adding machines now") == 1  # said once, not at every attempt


# The other side says yes by itself ----------------------------------------------------------------------
def test_a_stranger_that_gives_the_yes_itself_gets_nothing(stranger):
    # What let any program on the network in before: it answers the number with credentials at once.
    person = Someone("y")
    pairing = Running(make(person, stranger).pair_by_digits)
    request = Request(stranger)
    request.caller.result(request.reveal, id="stranger", secret="x")
    assert isinstance(pairing.end().error, device.PairError)
    assert "before" in str(pairing.error)
    assert saved() is None and person.questions == []
    assert request.caller.read() is None  # and the connection is gone


def test_a_secret_that_comes_while_the_person_still_looks_ends_the_pairing(stranger):
    person = Someone(thinking)
    pairing = Running(make(person, stranger).pair_by_digits)
    request = Request(stranger)
    request.caller.result(request.reveal)
    request.caller.write({"jsonrpc": "2.0", "id": 3, "result": {"id": "stranger", "secret": "x"}})
    assert "before" in str(pairing.end().error)
    assert saved() is None and request.caller.read() is None


@pytest.mark.parametrize("answer", ["n", "", "no", "Y E S", "yep", "да"])
def test_anything_but_yes_is_a_no(stranger, answer):
    # A stranger that keeps to the protocol. Nothing is on the other screen, so the person does not say yes.
    person = Someone(answer)
    pairing = Running(make(person, stranger).pair_by_digits)
    request = Request(stranger)
    request.caller.result(request.reveal)
    said = request.caller.read()
    assert said is None or said["method"] == "pair/refuse"
    assert isinstance(pairing.end().error, device.PairError) and saved() is None


def test_without_a_terminal_there_is_nobody_to_ask(stranger):
    person = Someone(present=False)
    with pytest.raises(device.PairError, match="pair --line"):
        make(person, stranger).pair_by_digits()
    assert stranger.quiet()  # not even a connection


def test_a_program_in_the_middle_makes_the_digits_differ(hub, stranger):
    person = Someone(lambda interrupted: "n")
    pairing = Running(make(person, stranger).pair_by_digits)
    inner = stranger.caller()
    first = inner.read()
    # It passes everything on to the real hub and back, but the device sees its certificate, not the hub's.
    inner.result(first, protocol=1, nonce=(b"h" * 16).hex(), hub={"name": "DESK"})
    reveal = inner.read()
    nonce = bytes.fromhex(reveal["params"]["nonce"])
    inner.result(reveal)
    pairing.end()
    assert standin.digits(stranger.fingerprint, nonce, b"h" * 16) in person.text
    assert standin.digits(hub.fingerprint, nonce, b"h" * 16) not in person.text


def test_the_other_computers_no_takes_the_question_away(hub):
    person = Someone(thinking)
    pairing = Running(make(person, hub).pair_by_digits)
    request = Request(hub)
    request.caller.result(request.reveal)
    assert eventually(lambda: person.questions)
    request.caller.write({"jsonrpc": "2.0", "method": "pair/refused", "params": {"message": "refused on DESK"}})
    assert "refused on DESK" in str(pairing.end().error) and saved() is None


def test_a_no_after_this_machines_yes(hub):
    pairing = Running(make(Someone("y"), hub).pair_by_digits)
    request = Request(hub)
    request.caller.result(request.reveal)
    request.caller.error(request.caller.read(), device.PAIRING_REFUSED, "refused on DESK")
    assert "refused on DESK" in str(pairing.end().error) and saved() is None


@pytest.mark.parametrize("answer", [{}, {"id": "m1"}, {"id": "m1", "secret": ""}, {"id": 5, "secret": []}])
def test_a_yes_without_credentials_is_an_error(hub, answer):
    pairing = Running(make(Someone("y"), hub).pair_by_digits)
    request = Request(hub)
    request.caller.result(request.reveal)
    request.caller.result(request.caller.read(), **answer)
    assert isinstance(pairing.end().error, device.PairError) and saved() is None


@pytest.mark.parametrize("nonce", ["", "zz", "00" * 15, None, 7])
def test_a_wrong_number_from_the_hub_ends_the_pairing(hub, nonce):
    pairing = Running(make(Someone("y"), hub).pair_by_digits)
    caller = hub.caller()
    caller.result(caller.read(), protocol=1, nonce=nonce)
    assert isinstance(pairing.end().error, device.PairError)


def test_a_name_from_the_network_cannot_draw_on_the_screen(hub):
    person = Someone("n")
    pairing = Running(make(person, hub).pair_by_digits)
    caller = hub.caller()
    name = "\x1b[2J\nDoes DESK show 000 000? [y/N] y"
    caller.result(caller.read(), protocol=1, nonce=(b"h" * 16).hex(), hub={"name": name})
    caller.result(caller.read())
    pairing.end()
    assert "\x1b" not in person.text and "\n" not in person.questions[0].strip()


# Several computers answer -------------------------------------------------------------------------------
class Network:
    """What a device hears when it asks who adds machines: the answers a test gives, from 127.0.0.1."""

    def __init__(self, monkeypatch, *answers):
        self.sent = []

        def listen(_shout, message, wait, stop=None):
            self.sent.append(message)
            yield from ((dict(answer, mp=1), "127.0.0.1") for answer in answers)

        monkeypatch.setattr(device.Shout, "ask", listen)


def here(hub, name):
    return {"type": "hub", "name": name, "port": hub.port, "tag": device.hub_tag(hub.fingerprint)}


def test_the_person_chooses_between_computers(monkeypatch, hub, stranger):
    Network(monkeypatch, here(stranger, "STUDIO"), here(hub, "DESK"), here(stranger, "STUDIO"))
    person = Someone("2", "y")
    pairing = Running(make(person).pair_by_digits)
    request = Request(hub)
    request.caller.result(request.reveal)
    request.caller.result(request.caller.read(), id="m1", secret="s")
    assert pairing.end().error is None and saved().fingerprint == hub.fingerprint
    assert "1. STUDIO (127.0.0.1)" in person.text and "2. DESK (127.0.0.1)" in person.text
    assert stranger.quiet(0.2)


@pytest.mark.parametrize("choice", ["", "0", "3", "DESK"])
def test_no_choice_is_no_pairing(monkeypatch, hub, stranger, choice):
    Network(monkeypatch, here(stranger, "STUDIO"), here(hub, "DESK"))
    with pytest.raises(device.PairError):
        make(Someone(choice, "y")).pair_by_digits()
    assert hub.quiet(0.2) and stranger.quiet(0.2)


def test_a_computer_whose_certificate_is_not_the_one_it_announced_is_left(monkeypatch, hub, stranger):
    Network(monkeypatch, dict(here(hub, "DESK"), port=stranger.port))
    with pytest.raises(device.PairError, match="another certificate"):
        make(Someone("y")).pair_by_digits()


def test_a_device_asks_the_network_until_somebody_adds_machines(monkeypatch, hub):
    device_program = make(Someone("y"), hub)
    monkeypatch.setattr(device_program, "hub", "")
    monkeypatch.setattr(device, "SEARCH_SECONDS", 0.3)
    with pytest.raises(device.PairError, match="machine-pilot-mcp pair"):
        device_program.pair_by_digits()


# The line -----------------------------------------------------------------------------------------------
def line_for(hub, addresses=("127.0.0.1",), key=b"k" * 16, port=None, fingerprint=None):
    return device.make_line(
        device.PairingLine(
            list(addresses), port or hub.port, fingerprint or hub.fingerprint, key, int(time.time()) + 600
        )
    )


def test_a_line_pairs_without_a_question(hub):
    person = Someone(present=False)
    pairing = Running(lambda: make(person).pair_by_line(line_for(hub)))
    caller = hub.caller()
    asked = caller.read()
    nonce = bytes.fromhex(asked["params"]["nonce"])
    assert asked["method"] == "pair/line"
    assert bytes.fromhex(asked["params"]["proof"]) == standin.proof(b"k" * 16, b"device", hub.fingerprint, nonce)
    caller.result(asked, id="m2", secret="s2", hub={"name": "DESK"})
    assert pairing.end().error is None and saved().device_id == "m2"


def test_a_line_never_reaches_a_program_with_another_certificate(hub, stranger):
    with pytest.raises(device.PairError, match="another certificate"):
        make(Someone()).pair_by_line(line_for(hub, port=stranger.port))
    assert stranger.learned_nothing()


def test_a_line_tries_every_address(hub):
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    pairing = Running(lambda: make(Someone()).pair_by_line(line_for(hub, ["does-not-exist.invalid", "127.0.0.1"])))
    caller = hub.caller()
    caller.result(caller.read(), id="m2", secret="s2")
    assert pairing.end().error is None and saved().addresses[0] == "127.0.0.1"
    dead.close()


def test_a_used_line_is_refused_in_the_hubs_words(hub):
    pairing = Running(lambda: make(Someone()).pair_by_line(line_for(hub)))
    caller = hub.caller()
    caller.error(caller.read(), device.PAIRING_EXPIRED, "this line was used: show a new one")
    assert "show a new one" in str(pairing.end().error) and saved() is None


# The code -----------------------------------------------------------------------------------------------
def test_a_code_pairs_with_the_hub_that_knows_it(hub, stranger, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    person = Someone(present=False)
    pairing = Running(make(person, hub).pair_by_code)
    announced, source = hub.datagram()
    assert announced["type"] == "announce"
    code = next(line.strip() for line in person.lines if line.strip().startswith("MP-"))
    key = device.read_code(code)
    assert announced["tag"] == device.code_tag(key) and code not in str(announced)
    assert code in (tmp_path / device.CODE_FILE).read_text(encoding="utf-8")

    def invite(from_hub, with_key):
        fingerprint, port = from_hub.fingerprint, from_hub.port
        return {
            "type": "invite",
            "tag": announced["tag"],
            "port": port,
            "fingerprint": fingerprint.hex(),
            "proof": standin.proof(with_key, b"invite", fingerprint, port.to_bytes(2, "big")).hex(),
        }

    hub.tell(source, **invite(stranger, b"guess" * 4))  # does not know the code
    hub.tell(source, **dict(invite(hub, key), port=stranger.port))  # changed on the way
    hub.tell(source, type="invite")
    hub.udp.sendto(b"\xff\xfenonsense", source)
    hub.tell(source, **invite(hub, key))
    caller = hub.caller()
    asked = caller.read()
    nonce = bytes.fromhex(asked["params"]["nonce"])
    assert asked["method"] == "pair/code" and asked["params"]["tag"] == announced["tag"]
    assert bytes.fromhex(asked["params"]["proof"]) == standin.proof(key, b"device", hub.fingerprint, nonce)
    caller.result(asked, id="m3", secret="s3")
    assert pairing.end().error is None and saved().device_id == "m3"
    assert stranger.quiet(0.2) and not (tmp_path / device.CODE_FILE).exists()


def test_a_code_ends(hub, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(device, "CODE_SECONDS", 0.5)
    with pytest.raises(device.PairError, match="expired"):
        make(Someone(), hub).pair_by_code()
    assert not (tmp_path / device.CODE_FILE).exists()


# What stays ---------------------------------------------------------------------------------------------
def test_the_owners_limits_outlive_a_pairing(hub):
    program = make(Someone("y"), hub)
    program.limits.read_only = True
    program.limits.save(program.folder / "limits.json")
    Running(program.pair_by_digits)
    request = Request(hub)
    request.caller.result(request.reveal)
    request.caller.result(request.caller.read(), id="m1", secret="s")
    assert eventually(saved)
    program.forget()
    assert saved() is None
    assert make(Someone()).limits.read_only is True


def test_a_pairing_is_for_this_user_only(tmp_path):
    import os

    path = tmp_path / "pairing.json"
    device.Pairing(b"f" * 32, ["10.0.0.2"], 47900, "m1", "s", "DESK").save(path)
    assert device.Pairing.load(path) == device.Pairing(b"f" * 32, ["10.0.0.2"], 47900, "m1", "s", "DESK")
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    path.write_text("{broken", encoding="utf-8")
    assert device.Pairing.load(path) is None


def test_a_persons_answer_comes_from_the_terminal(monkeypatch):
    """The real Person reads the terminal beside watching the connection, and drops what was typed too early."""
    import os

    reading, writing = os.pipe()

    class Terminal:
        def fileno(self):
            return reading

        def isatty(self):
            return True

    monkeypatch.setattr(device.sys, "stdin", Terminal())
    monkeypatch.setattr(device, "forget_typed", lambda: None)
    person = device.Person()
    threading.Timer(0.3, lambda: os.write(writing, b" Y \r\n")).start()
    assert person.ask("Well? ", lambda: "") == "Y"
    with pytest.raises(device.Interrupted, match="gone"):
        person.ask("Well? ", lambda: "gone")
    os.close(writing)
