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
        ("\x1b]0;title\x07after", "]0;titleafter"),
        ("\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\", "]8;;http://x\\link]8;;\\"),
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


def test_no_text_is_lost_with_what_steers_a_terminal():
    # Colours and movements hold numbers. The title of a window, or a link, can hold a whole command.
    assert output.plain("\x1b[1;31mred\x1b[0m\x1b[2K done") == "red done"
    assert output.plain("a\x1b]0;rm -rf ~\x07b") == "a]0;rm -rf ~b"
    assert output.visible("\x1b[31mred\x1b[0m") == "red" and "rm" in output.visible("a\x1bPrm\x1b\\")
    assert output.visible("\x1b[2Ja") == "<U+001B>[2Ja"


@pytest.mark.parametrize("hidden", ["͏", "ᅟ", "ᅠ", "឴", "᠋", "᠏", "⠀", "ㅤ", "︅", "ﾠ", "󠄀", "\U0001d173"])
def test_every_letter_that_nobody_sees_is_written_out(hidden):
    assert output.visible(f"a{hidden}b") == f"a<U+{ord(hidden):04X}>b"
    assert output.plain(f"a{hidden}b").replace(" ", "") == "ab"


def test_an_emoji_stays_one():
    # Its second character says how to draw it. A row of such characters can hold a message.
    assert output.visible("\u2764\ufe0f ok") == output.plain("\u2764\ufe0f ok") == "\u2764\ufe0f ok"
    assert output.visible("a\ufe0f\ufe0e\ufe01") == "a<U+FE0F><U+FE0E><U+FE01>"
    assert output.plain("a\ufe0f\ufe0e\ufe01") == "a"
