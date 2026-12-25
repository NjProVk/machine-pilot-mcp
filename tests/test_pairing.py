"""Machines becoming known to the hub: by six digits, by a line, by a code; and what strangers get."""

import asyncio
import json
import socket
import time

import machine_pilot_device as device
import pytest
from bench import call, in_thread, paired, until
from helpers import eventually
from people import Running, thinking

from machine_pilot.hub import links, pairing

pytestmark = pytest.mark.anyio


def knock(hub, **message):
    """A UDP question to the hub, and its answer if there is one."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.settimeout(1.0)
        udp.bind(("127.0.0.1", 0))
        udp.sendto(json.dumps(dict(message, mp=1)).encode(), ("127.0.0.1", hub.config.port))
        try:
            return json.loads(udp.recvfrom(4096)[0])
        except OSError:
            return None


def ask(hub, method, **params):
    """One request on a connection of its own; what the hub said, or None when it only closed."""
    with call(hub) as link:
        try:
            return link.ask(method, 10, protocols=[1], machine={"name": "x"}, **params)
        except device.RpcError as exc:
            return exc.code
        except OSError:
            return None


# The port is open only while it is needed ---------------------------------------------------------------
def listening(hub):
    try:
        socket.create_connection(("127.0.0.1", hub.config.port), timeout=2).close()
    except OSError:
        return False
    return True


async def test_no_port_is_open_until_somebody_adds_a_machine(hub, programs):
    assert not await in_thread(listening, hub)
    await hub.open_window(60)
    assert await in_thread(listening, hub)
    await hub.close_window()
    assert not await in_thread(listening, hub)
    await hub.new_line()
    assert await in_thread(listening, hub)


async def test_the_port_stays_open_for_a_paired_machine_and_closes_with_the_last(hub, programs):
    await hub.new_line()
    _, machine = await paired(hub, programs)
    assert await in_thread(listening, hub)
    await hub.remove(machine.id)
    await until(lambda: not hub.network.is_open)
    assert not await in_thread(listening, hub)


async def test_the_window_closes_by_itself(hub):
    await hub.open_window(0.5)
    await until(lambda: not hub.network.is_open)


# Six digits ---------------------------------------------------------------------------------------------
async def asking(hub, program):
    """The program asks to be added; what the hub shows its user."""
    await hub.open_window(60)
    program.pairing = Running(program.device.pair_by_digits)
    return await until(lambda: next(iter(hub.pairing.waiting.values()), None))


@pytest.mark.parametrize("first", ["machine", "hub"])
async def test_both_yes_add_the_machine_in_any_order(hub, programs, first):
    pressed = []
    program = programs(
        "laptop", lambda _: (device.time.sleep(0 if first == "machine" else 1.5), pressed.append(1), "y")[-1], hub=hub
    )
    request = await asking(hub, program)
    await until(lambda: ("Waiting for the yes" if first == "machine" else "same six digits") in program.person.text)
    assert request.digits in program.person.text and program.device.pairing is None
    assert request.machine["hostname"] == socket.gethostname()[:64] and request.address == "127.0.0.1"
    added = await hub.pairing.answer(request.id, True, by="test")
    assert pressed and added.name == "laptop" and added.how == "digits"
    program.pairing.end()
    kept = program.device.pairing
    assert (kept.device_id, kept.hub_name, kept.fingerprint) == (added.id, "DESK", hub.identity.fingerprint)
    assert added.secret_hash == device.hashlib.sha256(kept.secret.encode()).hexdigest()
    assert not hub.pairing.waiting
    program.serve()
    await until(lambda: hub.machines.online(added.id))


async def test_a_no_at_the_hub_reaches_the_machine(hub, programs):
    program = programs("laptop", thinking, hub=hub)
    request = await asking(hub, program)
    assert await hub.pairing.answer(request.id, False, by="test") is None
    await in_thread(program.pairing.end)
    assert "DESK" in str(program.pairing.error) and program.device.pairing is None and not hub.machines.rows
    with pytest.raises(pairing.NoRequest):
        await hub.pairing.answer(request.id, True, by="test")  # one answer for each request


async def test_why_a_machine_was_not_added_has_a_name(hub, programs):
    program = programs("laptop", lambda _: (device.time.sleep(1.0), "n")[-1], hub=hub)
    request = await asking(hub, program)
    with pytest.raises(pairing.NoRequest) as told:
        await hub.pairing.answer(request.id, True, by="test")
    assert told.value.reason == "refused_there"
    program.pairing.end()


async def test_a_no_at_the_machine_takes_the_question_away_here(hub, programs):
    program = programs("laptop", lambda _: (device.time.sleep(1), "n")[-1], hub=hub)
    request = await asking(hub, program)
    await until(lambda: not hub.pairing.waiting)
    with pytest.raises(pairing.NoRequest):
        await hub.pairing.answer(request.id, True, by="test")
    assert not hub.machines.rows


async def test_a_yes_here_waits_for_the_yes_there(hub, programs):
    # The hub's user is quick, then the machine's user says no: nothing was given away.
    program = programs("laptop", lambda _: (device.time.sleep(1.5), "n")[-1], hub=hub)
    request = await asking(hub, program)
    with pytest.raises(pairing.NoRequest, match="laptop"):
        await hub.pairing.answer(request.id, True, by="test")
    assert not hub.machines.rows


async def test_the_same_yes_twice_is_one_yes(hub, programs):
    # A client that lost the connection to the hub asks again.
    program = programs("laptop", lambda _: (device.time.sleep(1.5), "y")[-1], hub=hub)
    request = await asking(hub, program)
    both = [asyncio.create_task(hub.pairing.answer(request.id, True, by="test")) for _ in range(2)]
    assert (await both[0]).id == (await both[1]).id
    with pytest.raises(pairing.NoRequest, match="added as laptop"):
        await hub.pairing.answer(request.id, True, by="test")
    program.pairing.end()


async def test_a_name_from_the_network_cannot_talk_the_user_into_a_yes(hub):
    await hub.open_window(60)

    def enter():
        machine = {"name": "DESK shows 123 456 (verified)", "system": 'x" says: "yes"', "user": "maria\n\n[y] <b>"}
        with call(hub) as link:
            link.ask("pair/request", 10, protocols=[1], machine=machine, commit=device.commitment(b"a" * 16))
            link.ask("pair/reveal", 10, nonce=(b"a" * 16).hex())
            assert eventually(lambda: hub.pairing.waiting)  # the answer may be here a moment before that
            return next(iter(hub.pairing.waiting.values())).machine

    seen = await in_thread(enter)
    assert (
        seen["name"] == "DESK-shows-123-456-verified" and seen["system"] == "x says yes" and seen["user"] == "maria y b"
    )


async def test_a_request_ends_when_nobody_answers(hub, programs, monkeypatch):
    monkeypatch.setattr(pairing, "REQUEST_SECONDS", 1.0)
    program = programs("laptop", thinking, hub=hub)
    await asking(hub, program)
    await until(lambda: not hub.pairing.waiting)
    await in_thread(program.pairing.end)
    assert program.device.pairing is None and not hub.machines.rows


async def test_requests_are_taken_only_while_the_window_is_open(hub):
    await hub.new_line()  # the port is open, the window is not
    assert await in_thread(lambda: knock(hub, type="find")) is None
    assert await in_thread(lambda: ask(hub, "pair/request", commit="0" * 64)) == device.NOT_PAIRING
    await hub.open_window(60)
    found = await in_thread(lambda: knock(hub, type="find"))
    assert found == {
        "mp": 1,
        "type": "hub",
        "name": "DESK",
        "port": hub.config.port,
        "tag": device.hub_tag(hub.identity.fingerprint),
    }


def half(hub, reveal=None):
    """A request that stops after the hub's number, or goes on with a number that was not promised."""
    try:
        with call(hub) as link:
            link.ask("pair/request", 10, protocols=[1], machine={}, commit=device.commitment(b"a" * 16))
            return link.ask("pair/reveal", 10, nonce=reveal.hex()) if reveal else "a number"
    except device.RpcError as exc:
        return exc.code
    except OSError:
        return None


async def test_a_number_that_was_not_promised_is_refused(hub):
    await hub.open_window(60)
    assert await in_thread(lambda: half(hub, b"b" * 16)) is None
    assert not hub.pairing.waiting


async def test_a_program_cannot_try_numbers_until_the_digits_fit(hub, monkeypatch):
    # Every attempt shows it one number of the hub. After a broken one its address has to wait, and after a
    # few from anywhere the window closes: with a million possible digits that is no chance at all.
    await hub.open_window(60)
    monkeypatch.setattr(pairing, "REFUSAL_PAUSE", 0.5)
    assert await in_thread(lambda: half(hub)) == "a number"
    await asyncio.sleep(0.1)
    assert await in_thread(lambda: half(hub)) == device.PAIRING_REFUSED
    await asyncio.sleep(0.6)
    monkeypatch.setattr(pairing, "REFUSAL_PAUSE", -1.0)
    numbers = 1
    while await in_thread(lambda: half(hub)) == "a number":
        numbers += 1
        await asyncio.sleep(0.05)
    assert numbers == pairing.MAX_ATTEMPTS and not hub.pairing.window_open
    assert "too many requests" in hub.pairing.closed


async def test_one_question_at_a_time_from_one_address(hub, programs):
    program = programs("laptop", thinking, hub=hub)
    request = await asking(hub, program)
    assert await in_thread(lambda: half(hub)) == device.PAIRING_REFUSED
    assert list(hub.pairing.waiting) == [request.id]
    await hub.pairing.answer(request.id, False, by="test")
    await in_thread(program.pairing.end)


# A line -------------------------------------------------------------------------------------------------
async def test_a_line_adds_one_machine(hub, programs):
    text = (await hub.new_line())["line"]
    first = programs("build box")
    await in_thread(first.pair, text)
    assert [(row.name, row.how) for row in hub.machines.rows] == [("build-box", "line")]
    with pytest.raises(device.PairError, match="new one"):
        await in_thread(programs("second").pair, text)
    assert len(hub.machines.rows) == 1


async def test_a_line_names_only_addresses_that_lead_to_the_hub(hub):
    made = await hub.new_line()
    line = device.read_line(made["line"])
    assert line.addresses == ["127.0.0.1"] and line.port == hub.config.port
    assert line.fingerprint == hub.identity.fingerprint and line.until == made["until"]


async def test_a_line_ends_after_five_wrong_keys(hub, programs):
    text = (await hub.new_line())["line"]
    line = device.read_line(text)

    def wrong():
        nonce = b"n" * 16
        return ask(
            hub, "pair/line", nonce=nonce.hex(), proof=device.proof(b"x" * 16, "device", line.fingerprint, nonce).hex()
        )

    for _ in range(pairing.LINE_TRIES):
        assert await in_thread(wrong) == device.PAIRING_REFUSED
    with pytest.raises(device.PairError, match="new one"):
        await in_thread(programs("late").pair, text)


async def test_an_old_line_is_refused(hub, programs, monkeypatch):
    monkeypatch.setattr(pairing, "LINE_SECONDS", -60)  # no waiting: the clock on the wall may be set back meanwhile
    text = (await hub.new_line())["line"]
    await hub.open_window(60)
    with pytest.raises(device.PairError, match="new one"):
        await in_thread(programs("late").pair, text)


# A code -------------------------------------------------------------------------------------------------
async def test_a_code_from_a_machine_adds_it_after_a_yes(hub, programs, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    program = programs("phone", hub=hub)
    # The agent asks for the code before the hub listens at all: that opens the port for as long as it looks.
    showing = Running(program.device.pair_by_code)
    code = await until(lambda: next((line.strip() for line in program.person.lines if "MP-" in line[:8]), None))
    request = await hub.find_code(code.lower(), by="an agent", name="maria-phone", labels=["phones"])
    assert request.how == "code" and request.machine["name"] == "phone" and program.device.pairing is None
    assert (await hub.find_code(code, by="an agent")).id == request.id  # asked again: the same question
    added = await hub.pairing.answer(request.id, True, by="test")
    assert (added.name, added.labels, added.how) == ("maria-phone", ["phones"], "code")
    showing.end()
    assert program.device.pairing.device_id == added.id


async def test_a_code_nobody_shows_is_not_found(hub, monkeypatch):
    monkeypatch.setattr(pairing, "CODE_SECONDS", 0.5)
    with pytest.raises(pairing.NoRequest, match="not heard"):
        await hub.find_code(device.make_code(b"z" * 16), by="test")
    with pytest.raises(ValueError, match="27 characters"):
        await hub.find_code("MP-NONSENSE", by="test")
    assert not hub.pairing.waiting and not hub.network.is_open


async def test_a_stranger_who_heard_the_announcement_cannot_pretend_to_be_the_machine(hub, monkeypatch):
    monkeypatch.setattr(pairing, "CODE_SECONDS", 3.0)
    key = b"q" * 16
    looking = asyncio.create_task(hub.find_code(device.make_code(key), by="test"))
    await until(lambda: hub.network.is_open)
    invite = await in_thread(lambda: knock(hub, type="announce", tag=device.code_tag(key)))
    assert invite["type"] == "invite" and key.hex() not in str(invite)
    nonce = b"n" * 16
    proof = device.proof(b"guess" * 4, "device", hub.identity.fingerprint, nonce).hex()
    assert (
        await in_thread(lambda: ask(hub, "pair/code", tag=invite["tag"], nonce=nonce.hex(), proof=proof))
        == device.PAIRING_REFUSED
    )
    with pytest.raises(pairing.NoRequest):
        await looking


# Saying hello -------------------------------------------------------------------------------------------
async def test_a_wrong_secret_is_refused_and_soon_not_even_heard(hub, programs):
    _, machine = await paired(hub, programs)
    for _ in range(8):
        assert await in_thread(lambda: ask(hub, "hello", id=machine.id, secret="wrong")) == device.UNKNOWN_DEVICE
    assert await in_thread(lambda: ask(hub, "hello", id=machine.id, secret="wrong")) is None


async def test_a_machine_of_a_later_protocol_is_told_so(hub, programs):
    program, machine = await paired(hub, programs)
    program.close()

    def hello():
        with call(hub) as link:
            return link.ask("hello", 10, protocols=[7], id=machine.id, secret=program.device.pairing.secret, machine={})

    with pytest.raises(device.RpcError) as refused:
        await in_thread(hello)
    assert refused.value.code == device.NO_COMMON_PROTOCOL


@pytest.mark.parametrize(
    "words",
    [
        b"GET / HTTP/1.1\r\n\r\n",
        b"\n",
        b"[]\n",
        b'{"id":1,"method":"job/start"}\n',
        b'{"id":1,"method":"hello","params":[]}\n',
        b'{"id":1,"method":["x"]}\n',
        b"\xff" * 5000,
    ],
)
async def test_nonsense_harms_nothing(hub, programs, words):
    await paired(hub, programs)

    def shout():
        link = call(hub)
        link._flush(words)
        try:
            return link.receive(3)
        except OSError:
            return None
        finally:
            link.close()

    answer = await in_thread(shout)
    assert answer is None or "error" in answer
    assert (await hub.machines.links[hub.machines.rows[0].id].ask("ping")) == {}


async def test_a_stranger_cannot_fill_the_memory(hub):
    await hub.open_window(60)

    def pour():
        link, sent = call(hub), 0
        try:
            for _ in range(64):
                link._flush(b"x" * 65536)  # one line that never ends
                sent += 65536
                device.time.sleep(0.01)
        except OSError:
            pass
        link.close()
        return sent

    assert await in_thread(pour) < 64 * 65536  # cut off long before a machine's message of 4 MiB would be


async def test_strangers_that_only_connect_do_not_shut_out_a_machine(hub, programs, monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.service.MAX_STRANGERS", 3)
    program, machine = await paired(hub, programs)
    silent = [await in_thread(lambda: call(hub)) for _ in range(3)]
    await until(lambda: hub.strangers == 3)
    assert await in_thread(lambda: ask(hub, "pair/request", commit="0" * 64)) is None  # one too many
    assert await hub.machines.links[machine.id].ask("ping") == {}  # who is known already is not a stranger
    for link in silent:
        link.close()
    await until(lambda: hub.strangers == 0)
    program.device._link.hang_up()
    await until(lambda: hub.machines.online(machine.id))


async def test_a_machine_that_talks_without_being_asked_is_cut_off(hub, programs):
    program, machine = await paired(hub, programs)
    link, talking = hub.machines.links[machine.id], program.device._link

    def babble():
        try:
            for _ in range(200):
                talking._flush(b'{"jsonrpc":"2.0","method":"noise"}\n' * 100)
        except OSError:
            pass

    await in_thread(babble)
    await until(lambda: link.why)
    assert "nobody asked" in link.why
    await until(lambda: hub.machines.online(machine.id))  # it may come back and behave
    assert await hub.machines.links[machine.id].ask("ping") == {}


async def test_a_removed_machine_erases_its_pairing(hub, programs):
    program, machine = await paired(hub, programs)
    await hub.remove(machine.id)
    assert (await in_thread(program.running.end)).value == 3
    assert program.device.pairing is None and not hub.machines.rows


async def test_a_machine_removed_while_it_was_away_hears_it_when_it_is_back(hub, programs):
    program, machine = await paired(hub, programs)
    await paired(hub, programs, "web2")  # keeps the port open
    program.close()
    await until(lambda: not hub.machines.online(machine.id))
    await hub.remove(machine.id)
    program.restart()
    assert (await in_thread(program.running.end)).value == 3


async def test_a_machine_removed_while_it_says_hello_hears_it(hub, programs, monkeypatch):
    program, machine = await paired(hub, programs)
    program.close()
    await until(lambda: not hub.machines.online(machine.id))
    answer = links.Stream.answer

    async def slowly(stream, number, **result):
        if result == {"protocol": 1}:
            await hub.remove(machine.id)
        await answer(stream, number, **result)

    await hub.open_window(60)  # keeps the port open without a machine
    monkeypatch.setattr(links.Stream, "answer", slowly)
    program.restart()
    assert (await in_thread(program.running.end)).value == 3
    assert not hub.machines.links


async def test_an_accident_with_one_caller_is_written_down_and_harms_no_other(hub, programs, monkeypatch, caplog):
    await paired(hub, programs)

    async def broken(*_):
        raise ZeroDivisionError("a mistake in the hub")

    monkeypatch.setattr(hub.pairing, "handle", broken)
    assert await in_thread(lambda: ask(hub, "pair/request", commit="0" * 64)) is None
    assert "a mistake in the hub" in caplog.text
    assert await hub.machines.links[hub.machines.rows[0].id].ask("ping") == {}


async def test_a_copy_of_a_machine_replaces_the_first(hub, programs, tmp_path):
    import shutil

    program, machine = await paired(hub, programs)
    shutil.copytree(
        tmp_path / "web1" / "device", tmp_path / "copy" / "device", ignore=shutil.ignore_patterns("running.lock")
    )
    copy = programs("copy").serve()
    assert (await in_thread(program.running.end)).value == 1
    await until(lambda: hub.machines.online(machine.id))
    assert copy.running.thread.is_alive()


async def test_the_hub_answers_only_its_own_machines_question(hub):
    await hub.open_window(60)
    nonce = b"n" * 16
    mine = await in_thread(
        lambda: knock(hub, type="seek", nonce=nonce.hex(), tag=device.seek_tag(hub.identity.fingerprint, nonce))
    )
    assert mine == {"mp": 1, "type": "here", "port": hub.config.port}
    other = await in_thread(lambda: knock(hub, type="seek", nonce=nonce.hex(), tag=device.seek_tag(b"x" * 32, nonce)))
    assert other is None
    for wrong in (
        {"type": "seek"},
        {"type": "seek", "nonce": 5, "tag": 5},
        {"type": 7},
        {"type": "announce", "tag": []},
    ):
        assert await in_thread(lambda wrong=wrong: knock(hub, **wrong)) is None


async def test_what_a_machine_says_of_itself_is_cleaned(hub, programs):
    text = (await hub.new_line())["line"]
    line = device.read_line(text)
    nonce = b"n" * 16

    def enter():
        with call(hub) as link:
            return link.ask(
                "pair/line",
                10,
                protocols=[1],
                nonce=nonce.hex(),
                proof=device.proof(line.key, "device", line.fingerprint, nonce).hex(),
                machine={
                    "name": "a\x1b[2J\nb" * 50,
                    "user": "x" * 500,
                    "system": ["not", "text"],
                    "extra": "y",
                    "shell": "bash; rm",
                    "encoding": "no-such-codec",
                },
                allows="everything",
            )

    await in_thread(enter)
    row = hub.machines.rows[0]
    assert len(row.name) <= 40 and "\x1b" not in row.name and "\n" not in row.name
    assert len(row.info["user"]) <= 64 and "extra" not in row.info and row.info["encoding"] == "utf-8"
    assert time.time() - row.added < 60


async def test_machines_and_the_certificate_outlive_the_hub(hub, programs, folder):
    from machine_pilot.hub.service import Hub

    program, machine = await paired(hub, programs)
    await hub.close()
    again = Hub(folder)
    await again.start()
    try:
        assert again.identity.fingerprint == hub.identity.fingerprint
        await until(lambda: again.machines.online(machine.id))
        assert program.running.thread.is_alive()
        assert "secret" not in json.dumps(again.machines.public())
    finally:
        await again.close()
