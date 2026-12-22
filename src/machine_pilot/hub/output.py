"""What commands wrote, on its way to a reader with little room: shared out, cut in neat places, made plain."""

from __future__ import annotations

import re
from collections.abc import Sequence

BUDGET = 24000  # bytes of output in one answer, for all machines together
HEAD = 0.4  # of a cut output, this much is its beginning and the rest its end, where errors are


def shares(sizes: Sequence[int], budget: int) -> list[int]:
    """How much of each output to show: small ones whole, and what is left in equal parts for the others."""
    result, left = [0] * len(sizes), budget
    order = sorted(range(len(sizes)), key=lambda index: sizes[index])
    for position, index in enumerate(order):
        result[index] = min(sizes[index], left // (len(order) - position))
        left -= result[index]
    return result


def head_of(data: bytes, limit: int) -> bytes:
    """The beginning, up to the end of a line if there is one near, never through the middle of a letter."""
    if len(data) <= limit:
        return data
    cut = data[: max(limit, 0)]
    line = cut.rfind(b"\n") + 1
    if line >= limit * 0.75:
        return cut[:line]
    for back in range(1, min(4, len(cut)) + 1):
        byte = cut[-back]
        if byte & 0xC0 != 0x80:  # the first byte of a letter: is all of it here?
            size = 2 if 0xC0 <= byte < 0xE0 else 3 if 0xE0 <= byte < 0xF0 else 4 if 0xF0 <= byte < 0xF8 else 1
            return cut if size <= back else cut[:-back]
    return cut


def tail_of(data: bytes, limit: int) -> bytes:
    """The end, from the beginning of a line if there is one near."""
    if len(data) <= limit:
        return data
    start = len(data) - max(limit, 0)
    if data[start - 1 : start] == b"\n":
        return data[start:]
    line = data.find(b"\n", start) + 1
    if 0 < line - start <= limit * 0.25:
        return data[line:]
    letter = start
    while letter < min(start + 3, len(data)) and data[letter] & 0xC0 == 0x80:
        letter += 1
    return data[letter:]


def decode(data: bytes, encoding: str) -> str:
    """Text as UTF-8, or in the machine's own encoding when most of it clearly is not UTF-8."""
    text = data.decode("utf-8", "replace")
    if encoding != "utf-8" and text.count("\ufffd") > len(text) / 500:
        return data.decode(encoding, "replace")
    return text


# Colours, and movements of the cursor. They hold numbers and no words, so nothing is lost with them. Other sequences
# can hold a whole text that a terminal would not show: of those only the characters go that nobody sees.
_SEQUENCES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_COLOURS = re.compile(r"\x1b\[[0-9;:]*m")
# The two joiners: words of some scripts and many emoji need one between two characters. Elsewhere, or in a row, they
# have nothing to join.
_JOINED = (
    "[\u0600-\u10ff\u1780-\u1cff\u20e3\u2190-\u2bff\ua800-\uabff\ufb50-\ufdff\ufe0f\ufe70-\ufefc\U00010a00-\U0001faff]"
)
# Control characters, and those that are not seen or turn the text around: a person would not notice them, and a
# model would read what they hide. All that Unicode calls "default ignorable" is among them.
_UNSEEN = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b\u200e\u200f"
    "\u2028-\u202e\u2060-\u206f\u2800\u3164\ufeff\uffa0\ufff0-\ufffb\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
    "\U000e0000-\U000e00ff\U000e01f0-\U000e0fff]"
    f"|(?<!{_JOINED})[\u200c\u200d]|[\u200c\u200d](?!{_JOINED})"
)
# One of these after a character says how to draw it. Of an emoji that is worth something; elsewhere they are not seen.
_EMOJI = "[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2190-\u2bff\u3030\u303d\u3297\u3299\U0001f000-\U0001faff]"
_VARIATIONS = re.compile(f"[\ufe00-\ufe0d\U000e0100-\U000e01ef]|(?<!{_EMOJI})[\ufe0e\ufe0f](?!\u20e3)")


def _written(found: re.Match[str]) -> str:
    return "".join("<CR>" if char == "\r" else f"<U+{ord(char):04X}>" for char in found[0])


def visible(text: str) -> str:
    """The text of a file as it is, without colours, and with whatever else nobody would see written out."""
    text = _UNSEEN.sub(_written, _COLOURS.sub("", text).replace("\r\n", "\n"))
    return _VARIATIONS.sub(_written, text)


def plain(text: str) -> str:
    """The text as it would look when the command was done: no colours, and of a progress bar only its last state."""
    text = _VARIATIONS.sub("", _SEQUENCES.sub("", text))
    lines = text.replace("\u2800", " ").split("\n")
    return "\n".join(_UNSEEN.sub("", line.rstrip("\r").rpartition("\r")[2]) for line in lines)
