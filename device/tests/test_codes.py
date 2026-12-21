"""What people and models carry between two machines: the pairing line, the code, the six digits."""

import machine_pilot_device as device
import pytest

FINGERPRINT, KEY = bytes(range(32)), bytes(range(100, 116))


def line(**changes):
    fields = {
        "addresses": ["192.168.1.10", "100.64.0.2"],
        "port": 47900,
        "fingerprint": FINGERPRINT,
        "key": KEY,
        "until": 1_900_000_000,
    }
    fields.update(changes)
    return device.PairingLine(**fields)


def test_a_line_carries_every_kind_of_address():
    given = line(addresses=["192.168.1.10", "2001:db8::7", "build.example.net"])
    text = device.make_line(given)
    assert text.startswith("mp1:")
    assert device.read_line("  " + text + "\n") == given
    assert device.read_line(text.upper()) == given


def test_a_line_fits_a_qr_code_a_phone_can_read():
    text = device.make_line(line(addresses=["192.168.100.200", "100.100.100.100", "10.10.10.10"]))
    assert len(text) <= 150


def test_a_record_of_an_unknown_type_is_skipped():
    records = device.line_records(line())
    later = [(200, b"something a later version adds"), *records]
    assert device.read_line(device.pack_line(later)) == line()


@pytest.mark.parametrize("missing", ["address", "port", "fingerprint", "key", "until"])
def test_a_line_without_a_needed_record_is_refused(missing):
    kinds = {"address": {1, 2, 3}, "port": {4}, "fingerprint": {5}, "key": {6}, "until": {7}}[missing]
    records = [record for record in device.line_records(line()) if record[0] not in kinds]
    with pytest.raises(ValueError, match="pairing line"):
        device.read_line(device.pack_line(records))


def test_a_changed_or_shortened_line_is_noticed():
    text = device.make_line(line())
    place = len(text) // 2
    changed = text[:place] + ("A" if text[place] != "A" else "B") + text[place + 1 :]
    for bad in (changed, text[:-3], text[:20], "mp1:", "hello", ""):
        with pytest.raises(ValueError, match="pairing line"):
            device.read_line(bad)


def test_a_code_reads_back_from_a_photo():
    code = device.make_code(KEY)
    assert code.startswith("MP-")
    data = code[3:].replace("-", "")
    assert len(data) == 27
    assert device.read_code(code) == KEY
    assert device.read_code(code.lower().replace("0", "O").replace("1", "l")) == KEY
    assert device.read_code(code.replace("-", " ")) == KEY
    assert device.read_code(data) == KEY


def test_a_misread_code_is_refused():
    data = device.make_code(KEY)[3:].replace("-", "")
    swapped = data[:-1] + device.ALPHABET[(device.ALPHABET.index(data[-1]) + 1) % 32]
    with pytest.raises(ValueError, match="misread"):
        device.read_code(swapped)
    with pytest.raises(ValueError, match="27 characters"):
        device.read_code(data[:-2])
    with pytest.raises(ValueError, match="27 characters"):
        device.read_code("")
    with pytest.raises(ValueError, match="never have"):
        device.read_code("U" + data[1:])


def test_the_digits_depend_on_the_certificate_and_both_numbers():
    theirs, ours = b"d" * 16, b"h" * 16
    digits = device.check_digits(FINGERPRINT, theirs, ours)
    assert len(digits) == 7 and digits[3] == " " and digits.replace(" ", "").isdigit()
    assert digits == device.check_digits(FINGERPRINT, theirs, ours)
    others = {
        device.check_digits(b"x" * 32, theirs, ours),
        device.check_digits(FINGERPRINT, b"e" * 16, ours),
        device.check_digits(FINGERPRINT, theirs, b"i" * 16),
        device.check_digits(FINGERPRINT, ours, theirs),
    }
    assert digits not in others and len(others) == 4


def test_a_commitment_binds_the_number():
    assert device.commitment(b"a" * 16) == device.commitment(b"a" * 16)
    assert device.commitment(b"a" * 16) != device.commitment(b"b" * 16)
    assert len(device.commitment(b"a" * 16)) == 64


def test_proofs_do_not_run_together():
    assert device.proof(KEY, "one", b"ab", b"c") != device.proof(KEY, "one", b"a", b"bc")
    assert device.proof(KEY, "one", b"a") != device.proof(KEY, "two", b"a")


def test_a_laptop_looking_for_its_hub_shows_no_lasting_mark():
    first, second = device.seek_tag(FINGERPRINT, b"1" * 16), device.seek_tag(FINGERPRINT, b"2" * 16)
    assert first != second
    assert first == device.seek_tag(FINGERPRINT, b"1" * 16)


def test_messages_are_one_json_object_a_line():
    assert device.encode({"method": "ping", "id": 1}) == b'{"method":"ping","id":1}\n'
    assert device.decode(b'{"id": 2}\n') == {"id": 2}
    nested = b"[" * 200000 + b"\n"
    for bad in (b"[1]\n", b"nonsense\n", b"\xff\xfe\n", nested, b'{"a":' + b"1" * device.MAX_LINE + b"}\n"):
        with pytest.raises(ValueError):
            device.decode(bad)


def test_text_from_another_machine_cannot_move_the_cursor():
    assert device.clean("web\x1b[2J1\r\nother\x07", 40) == "web[2J1 other"
    assert device.clean("  a\u202eb  c  ", 40) == "ab c"
    assert device.clean("x" * 100, 10) == "x" * 10
    assert device.clean(None, 10) == ""
