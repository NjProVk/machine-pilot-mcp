"""Bytes from machines on their way to a reader: shared out, cut in neat places, made plain."""

import pytest

from machine_pilot.hub import output


def test_small_outputs_are_whole_and_the_rest_is_shared():
    assert output.shares([10, 20], 100) == [10, 20]
    assert output.shares([10, 5000, 90000], 24000) == [10, 5000, 18990]
    assert output.shares([90000, 90000], 24000) == [12000, 12000]
    assert output.shares([0, 7], 100) == [0, 7] and output.shares([], 100) == []
    assert sum(output.shares([50000] * 7, 24000)) <= 24000


def test_a_cut_falls_between_lines_when_one_is_near():
    data = b"".join(b"line %03d\n" % number for number in range(100))
    head, tail = output.head_of(data, 100), output.tail_of(data, 100)
    assert head.endswith(b"\n") and data.startswith(head) and 70 <= len(head) <= 100
    assert tail.startswith(b"line") and data.endswith(tail) and 70 <= len(tail) <= 100


def test_a_cut_never_splits_a_letter():
    data = "Привіт".encode() * 50
    for limit in range(20, 40):
        assert "\ufffd" not in output.head_of(data, limit).decode("utf-8", "replace")
        assert "\ufffd" not in output.tail_of(data, limit).decode("utf-8", "replace")
    assert output.head_of(b"\xff" * 50, 10) == b"\xff" * 10  # not UTF-8 at all: any place will do
    assert output.head_of(b"short", 10) == b"short" == output.tail_of(b"short", 10)


def test_bytes_are_read_as_utf8_or_as_the_machine_says():
    assert output.decode("Привіт, 語".encode(), "cp866") == "Привіт, 語"
    assert output.decode("Том в устройстве".encode("cp866"), "cp866") == "Том в устройстве"
    assert output.decode(b"ok \xff\xfe", "utf-8") == "ok \ufffd\ufffd"
    # One stray byte in a page of UTF-8 does not turn the page into nonsense.
    assert output.decode("ж".encode() * 2000 + b"\xff", "cp866").startswith("жж")


@pytest.mark.parametrize(
    ("raw", "plain"),
    [
        ("\x1b[1;31mred\x1b[0m text", "red text"),
        ("\x1b]0;title\x07after", "after"),
        ("\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\", "link"),
        ("one\r\ntwo\r\n", "one\ntwo\n"),
        ("10%\r55%\r100%\ndone\r", "100%\ndone"),
        ("a\x08b\x00c\x7f", "abc"),
        ("tab\there", "tab\there"),
        ("up\u202edown", "updown"),
        ("", ""),
    ],
)
def test_what_only_a_terminal_understands_is_left_out(raw, plain):
    assert output.plain(raw) == plain
