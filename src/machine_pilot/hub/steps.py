"""What is to be done with the mouse and the keyboard of a machine, step by step, as models write it.

Names, arguments and places are those of desktop-pilot, which does the same on this computer: a model that knows one of
the two knows the other. A place is a pixel of a picture that the model has seen, and becomes one of the screen here.
What was typed never comes into an error, as errors are written down in places that nobody thinks of.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import machine_pilot_device as device

TOOLS: dict[str, tuple[str, ...]] = {
    "click": ("x", "y", "button", "count", "modifiers", "hold_ms"),
    "mouse_move": ("x", "y"),
    "drag": ("start_x", "start_y", "end_x", "end_y", "button", "modifiers"),
    "scroll": ("x", "y", "dy", "dx"),
    "type_text": ("text", "window_id", "newline"),
    "press_keys": ("keys", "repeat", "window_id"),
    "window_control": ("window_id", "action"),
    "pause": ("ms",),
}
_PLACED = ("observation_id", "verify_target")  # what every step with a place may have, too
_NEWLINES = {"enter": "enter", "shift_enter": "shift+enter", "ctrl_enter": "ctrl+enter"}

# Other names that people and models have for keys. A character that needs Shift on an American keyboard is its key with
# Shift.
_ALIASES = {
    **dict.fromkeys(("control", "ctl", "lctrl", "rctrl", "leftctrl", "rightctrl"), "ctrl"),
    **dict.fromkeys(("lshift", "rshift", "leftshift", "rightshift"), "shift"),
    **dict.fromkeys(("option", "opt", "lalt", "leftalt"), "alt"),
    **dict.fromkeys(("ralt", "rightalt"), "altgr"),
    **dict.fromkeys(("meta", "super", "cmd", "command", "windows", "lwin", "rwin", "start"), "win"),
    **dict.fromkeys(("return", "ret"), "enter"),
    **dict.fromkeys(("back", "bksp"), "backspace"),
    **dict.fromkeys(("pgup", "prior"), "pageup"),
    **dict.fromkeys(("pgdn", "pgdown", "next"), "pagedown"),
    **dict.fromkeys(("prtsc", "prtscr", "print", "snapshot"), "printscreen"),
    **dict.fromkeys(("apps", "contextmenu", "application"), "menu"),
    **dict.fromkeys(("plus", "equal", "equals"), "="),
    **dict.fromkeys(("minus", "hyphen", "dash"), "-"),
    **dict.fromkeys(("quote", "apostrophe"), "'"),
    **dict.fromkeys(("backquote", "backtick", "grave", "tilde"), "`"),
    **{f"arrow{side}": side for side in ("up", "down", "left", "right")},
    **{f"{side}arrow": side for side in ("up", "down", "left", "right")},
    **{f"num{number}": f"numpad{number}" for number in range(10)},
    "escape": "esc",
    "spacebar": "space",
    "del": "delete",
    "ins": "insert",
    "caps": "capslock",
    "comma": ",",
    "period": ".",
    "dot": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "bracketleft": "[",
    "bracketright": "]",
    "mute": "volumemute",
    "play": "playpause",
}
_SHIFTED = dict(zip('~!@#$%^&*()_+{}|:"<>?', "`1234567890-=[]\\;',./", strict=True))


class StepError(ValueError):
    """A step cannot be done as it is written. The text says which one and why, and never what was to be typed."""


@dataclass(frozen=True)
class Seen:
    """A window in a picture: its place is in pixels of the screen."""

    id: str
    title: str
    program: str
    area: device.Area
    process: int = 0
    front: bool = False
    part: str = ""


@dataclass(frozen=True)
class Picture:
    """What is kept of a picture that somebody was given: where its pixels are on the screen, and what was there."""

    id: str
    machine: str
    area: device.Area
    width: int
    height: int
    windows: tuple[Seen, ...] = ()

    def on_screen(self, x: float, y: float) -> tuple[int, int]:
        """The pixel of the screen under the middle of a pixel of the picture."""
        left, top, width, height = self.area
        across = left + math.floor((x + 0.5) * width / self.width)
        down = top + math.floor((y + 0.5) * height / self.height)
        return min(max(across, left), left + width - 1), min(max(down, top), top + height - 1)

    def part(self, x: float, y: float, width: float, height: float) -> list[int]:
        """The place on the screen of a part of the picture, as far as it is in it."""
        right, bottom = min(x + width, self.width), min(y + height, self.height)
        x, y = max(x, 0), max(y, 0)
        if right <= x or bottom <= y:
            raise StepError(f"region is outside of the picture {self.id}, which has {self.width}x{self.height} pixels")
        across, down = self.area[2] / self.width, self.area[3] / self.height
        left, top = math.floor(x * across), math.floor(y * down)
        size = math.ceil(right * across) - left, math.ceil(bottom * down) - top
        return [self.area[0] + left, self.area[1] + top, *size]

    def in_picture(self, area: device.Area) -> device.Area | None:
        """A place of the screen in pixels of the picture, as far as it is in it."""
        shown = device._shared(area, self.area)
        if shown is None:
            return None
        across, down = self.width / self.area[2], self.height / self.area[3]
        left, top = math.floor((shown[0] - self.area[0]) * across), math.floor((shown[1] - self.area[1]) * down)
        right = math.ceil((shown[0] + shown[2] - self.area[0]) * across)
        bottom = math.ceil((shown[1] + shown[3] - self.area[1]) * down)
        return left, top, min(right, self.width) - left, min(bottom, self.height) - top

    def at(self, x: int, y: int) -> list[list[Any]]:
        """The windows at a place of the screen, the topmost first, as a machine wants to hear of them."""
        return [[one.id, *one.area, one.process] for one in self.windows if device._within(one.area, x, y)][:20]


def number(value: Any, name: str) -> float:
    if isinstance(value, str):  # some models write every value as a text
        try:
            value = float(value)
        except ValueError:
            value = None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise StepError(f"{name} is a number")
    return value


def _whole(value: Any, name: str, least: int, most: int) -> int:
    given = number(value, name)
    if not least <= given <= most:
        raise StepError(f"{name} is from {least} to {most}")
    return round(given)


def place(picture: Picture, x: Any, y: Any, names: tuple[str, str] = ("x", "y")) -> tuple[int, int]:
    across, down = number(x, names[0]), number(y, names[1])
    if not (0 <= across < picture.width and 0 <= down < picture.height):
        raise StepError(
            f"{across:g},{down:g} is outside of the picture {picture.id}, which has {picture.width}x{picture.height} "
            "pixels"
        )
    return picture.on_screen(across, down)


def shortcuts(keys: Any) -> list[list[str]]:
    """`ctrl+s`, `ctrl+a delete` or a list of such, as names of keys."""
    items = keys.split() if isinstance(keys, str) else keys
    if keys == " ":
        items = ["space"]
    if not isinstance(items, (list, tuple)) or not items or not all(isinstance(item, str) for item in items):
        raise StepError('keys is a shortcut such as "ctrl+s", or a list of them')
    found = [_shortcut(word) for item in items for word in ([" "] if item == " " else item.split())]
    if not 0 < len(found) <= 100:
        raise StepError("keys has 1 to 100 shortcuts")
    return found


def _shortcut(text: str) -> list[str]:
    if text == " ":
        return ["space"]
    words = ["+"] if text == "+" else text.split("+")
    if text.endswith("++"):  # Ctrl and the plus key
        words = [*text[:-2].split("+"), "+"]
    names: list[str] = []
    for word in words:
        lower = word.lower()
        name = lower if len(word) == 1 else lower.replace("_", "").replace("-", "").removeprefix("kp")
        name = _ALIASES.get(name, name)
        if word in _SHIFTED:
            names.append("shift")
            name = _SHIFTED[word]
        if name not in device.KEY_NAMES:
            # The word itself may be a password that somebody has put into the wrong place.
            raise StepError(
                "press_keys has a name that is no key. Keys are written like ctrl+s, enter, f5 or pagedown; type_text "
                "writes text"
            )
        names.append(name)
    held = [name for name in dict.fromkeys(names) if name in ("ctrl", "shift", "alt", "altgr", "win")]
    others = [name for name in names if name not in held]
    if len(others) > 1:
        raise StepError("a shortcut has one key beside ctrl, shift, alt and win. Write several of them as a list")
    if {"ctrl", "alt", "delete"} <= set(names):
        raise StepError("ctrl+alt+delete is for the person at the machine alone")
    return held + others


def _modifiers(given: Any) -> list[str]:
    words = given.replace("+", ",").split(",") if isinstance(given, str) else given or []
    names = [_ALIASES.get(str(word).strip().lower(), str(word).strip().lower()) for word in words]
    if not all(name in device.MODIFIERS for name in names):
        raise StepError(f"modifiers are some of {', '.join(device.MODIFIERS)}")
    return names


def _one_of(given: Any, name: str, words: Sequence[str]) -> str:
    if given not in words:
        raise StepError(f"{name} is one of {', '.join(words)}")
    return str(given)


def read(steps: Any, pictures: Any, observation_id: str = "") -> list[dict[str, Any]]:
    """The steps as a machine takes them. pictures: gives the picture with an id, or StepError. observation_id: the one
    whose pixels the places are when a step does not name another."""
    if not isinstance(steps, (list, tuple)) or not steps:
        raise StepError("steps is a list with at least one step")
    if len(steps) > device.MAX_STEPS:
        raise StepError(f"one call has {device.MAX_STEPS} steps at most. Look at the screen now and then")
    read = []
    for index, step in enumerate(steps, 1):
        name = step.get("tool") if isinstance(step, dict) else None
        try:
            read.append(_read(name, step, pictures, observation_id))
        except StepError as exc:
            which = f"step {index}" + (f" ({name})" if name in TOOLS else "")
            raise StepError(f"{which}: {exc}") from None
    return read


def _read(name: Any, step: Any, pictures: Any, observation_id: str) -> dict[str, Any]:
    if name not in TOOLS:
        raise StepError(f'a step is {{"tool": one of {", ".join(TOOLS)}, "args": {{...}}}}')
    given = {key: value for key, value in step.items() if key not in ("tool", "args")}
    args = step.get("args") or {}
    if not isinstance(args, dict):
        raise StepError("args is an object")
    args = {key: value for key, value in {**given, **args}.items() if value is not None}
    placed = "x" in TOOLS[name] or name == "drag"
    known = TOOLS[name] + (_PLACED if placed else ())
    unknown = [key for key in args if key not in known]
    if unknown:
        raise StepError(f"there is no {device.clean(unknown[0], 30)!r}. It takes {', '.join(known)}")
    made: dict[str, Any] = {"tool": name}
    if placed and (name != "scroll" or "x" in args or "y" in args):
        picture: Picture = pictures(str(args.get("observation_id") or observation_id))
        pairs = [("start_x", "start_y"), ("end_x", "end_y")] if name == "drag" else [("x", "y")]
        for across, down in pairs:
            missing = [key for key in (across, down) if key not in args]
            if missing:
                raise StepError(f"{missing[0]} is missing")
            made[across], made[down] = place(picture, args[across], args[down], (across, down))
        if args.get("verify_target", True) is not False:
            made["seen"] = picture.at(made[pairs[0][0]], made[pairs[0][1]])
    if name in ("click", "drag"):
        made["button"] = _one_of(args.get("button", "left"), "button", device.BUTTONS)
        made["modifiers"] = _modifiers(args.get("modifiers"))
    if name == "click":
        made["count"] = _whole(args.get("count", 1), "count", 1, 3)
        made["hold_ms"] = _whole(args.get("hold_ms", 0), "hold_ms", 0, 5000)
    elif name == "scroll":
        for key in ("dx", "dy"):
            notches = number(args.get(key, 0), key)
            if abs(notches) > 100:
                raise StepError(f"{key} is from -100 to 100 notches of the wheel")
            made[key] = math.ceil(notches) if notches > 0 else math.floor(notches)
        if not made["dx"] and not made["dy"]:
            raise StepError("dy says how many notches down, or up when it is negative")
    elif name == "type_text":
        text = args.get("text")
        if not isinstance(text, str) or not text:
            raise StepError("text is what to type")
        if len(text) > device.MAX_TYPED:
            raise StepError(f"text has {len(text)} characters, and {device.MAX_TYPED} is the most for one step")
        made["text"] = text
        made["newline"] = _NEWLINES[_one_of(args.get("newline", "enter"), "newline", tuple(_NEWLINES))]
    elif name == "press_keys":
        made["keys"] = shortcuts(args.get("keys"))
        made["repeat"] = _whole(args.get("repeat", 1), "repeat", 1, 50)
    elif name == "window_control":
        actions = ("activate", "minimize", "maximize", "restore")
        made["action"] = _one_of(args.get("action", "activate"), "action", actions)
        if not args.get("window_id"):
            raise StepError("window_id is missing")
    elif name == "pause":
        made["ms"] = _whole(args.get("ms"), "ms", 0, int(device.MAX_PAUSE * 1000))
    if args.get("window_id"):
        made["window_id"] = str(args["window_id"])[:80]
    return made
