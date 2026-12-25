"""What the hub answers, as text for a model or a person.

A machine may be hostile, or run a command that prints what a hostile person wrote. So everything that comes from a
machine stands between two marks with a random number of this one answer: it cannot know the number, so it cannot end
its own part and go on as another machine or as this server.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from machine_pilot_device import clean

COMMAND_SHOWN = 100
NAMES_SHOWN = 8


def duration(seconds: float) -> str:
    if seconds < 9.95:
        return f"{seconds:.1f} s"
    whole = round(seconds)
    if whole < 60:
        return f"{whole} s"
    if whole < 3600:
        return f"{whole // 60} min" + (f" {whole % 60} s" if whole % 60 else "")
    minutes = round(whole / 60)
    return f"{minutes // 60} h" + (f" {minutes % 60} min" if minutes % 60 else "")


def ago(seconds: float) -> str:
    for size, unit in ((86400, "days"), (3600, "hours"), (60, "minutes")):
        if seconds >= 2 * size:
            return f"{seconds / size:.0f} {unit} ago"
    return f"{max(seconds, 0):.0f} s ago"


def size(count: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    while count >= 999.5 and len(units) > 1:
        count /= 1024
        units.pop(0)
    return f"{count:.1f} {units[0]}" if count < 99.95 and units[0] != "B" else f"{count:.0f} {units[0]}"


# Commands -----------------------------------------------------------------------------------------------
def outcome(part: dict[str, Any], seconds: float | None = None) -> str:
    """How a command stands on one machine. With seconds, also how long it took."""
    state, reason = part["state"], part["reason"]
    if state == "skipped":
        return str(part["error"])  # the hub's own words
    if state == "waiting":
        return "not started yet"
    if state == "unknown" and part["starting"]:
        return "starting, and the machine has not answered yet"
    if state == "unknown":
        return "the connection broke at the start: whether it started is not known yet"
    if state == "running":
        text = "running" if seconds is None else f"running for {duration(seconds)}"
        if part["connected"]:
            return text
        return f"{text}, not connected now" + (", and ended as soon as it is back" if part["stopped"] else "")
    took = "" if seconds is None else duration(seconds)
    if reason == "exit":
        text = f"exit {part['exit_code']}" + (f" · {took}" if took else "")
    elif reason in ("stopped", "time"):
        text = ("stopped" if reason == "stopped" else "ended by its time limit") + (f" after {took}" if took else "")
    else:
        text = "it could not start" if reason == "failed" else "how it ended is not known"
    return f"{text} · something it started still runs" if part["left_running"] else text


@dataclass
class Group:
    """Machines on which a command went the same way, with what they wrote."""

    names: list[str]
    outcome: str
    running: bool
    error: str  # the machines' words
    output: dict[str, Any] | None
    no_output: str  # why there is none, where that has to be said

    @property
    def header(self) -> str:
        return " · ".join([", ".join(self.names), self.outcome] + ([self.no_output] if self.no_output else []))


def groups(call: dict[str, Any]) -> Iterator[Group]:
    together: dict[Any, list[dict[str, Any]]] = {}
    for part in call["parts"]:
        together.setdefault((outcome(part), part["error"], part["output"], part["no_output"]), []).append(part)
    for (_, error, output, no_output), parts in together.items():
        part = parts[0]
        yield Group(
            [one["name"] for one in parts],
            outcome(part, max(one["seconds"] for one in parts)),
            part["state"] in ("running", "unknown", "waiting"),
            "" if part["state"] == "skipped" else error,
            None if output is None else call["outputs"][output],
            no_output,
        )


def framed(words: str, mark: str = "", about: str = "") -> str:
    """The words of a machine between two marks. It cannot know the number in them, so it cannot end its part."""
    if not words:
        return ""
    mark = mark or secrets.token_hex(3)
    return f"\n[output {mark}{about}]\n{words}{'' if words.endswith(chr(10)) else chr(10)}[end {mark}]"


def call(call: dict[str, Any], mark: str = "", offset: int | None = None) -> str:
    """One call with its output, for a model. With an offset, it is the answer to a question for that place."""
    mark = mark or secrets.token_hex(3)
    if call["kind"] == "copy":
        return _copy(call, mark)
    found = list(groups(call))
    title = f"{call['job']} on {len(call['parts'])} machines"
    texts = [] if len(found) == 1 else [title]
    for group in found:
        header = f"{call['job']} · {group.header}" if len(found) == 1 else group.header
        texts.append(header + _between(group, mark, f"{call['job']}/{group.names[0]}", offset))
    running = [name for group in found if group.running for name in group.names]
    if running:
        texts.append(_how_to_follow(call, found, running))
    return "\n\n".join(texts)


def _between(group: Group, mark: str, job: str, offset: int | None) -> str:
    """The machine's words between the marks."""
    pieces = group.output["pieces"] if group.output else []
    if not group.error and not any(piece["text"] for piece in pieces):
        return " · no output" if group.output and offset is None else _nothing_more(group, offset)
    size = group.output["size"] if group.output else 0
    about, lines = "", [group.error] if group.error else []
    if offset is not None and pieces:
        first = pieces[0]
        about = f", bytes {first['offset']} to {first['next']} of {size}"
        if first["offset"] > offset:
            about += f"; {first['offset'] - offset} bytes were dropped before them"
    elif len(pieces) > 1:
        about = f", {size} bytes"
    for index, piece in enumerate(pieces):
        lines.append(piece["text"])
        end = pieces[index + 1]["offset"] if index + 1 < len(pieces) else size
        if end > piece["next"]:
            missing, place = end - piece["next"], piece["next"]
            what = "bytes left out" if index + 1 < len(pieces) else "bytes more"
            lines.append(f'[{mark}: {missing} {what}. machine_job(id="{job}", offset={place}) reads on]')
    return framed("".join(line if line.endswith("\n") else f"{line}\n" for line in lines if line), mark, about)


def _nothing_more(group: Group, offset: int | None) -> str:
    return f" · nothing after byte {offset}" if group.output and offset is not None else ""


def _how_to_follow(call: dict[str, Any], found: list[Group], running: list[str]) -> str:
    job = call["job"]
    if len(call["parts"]) == 1:
        pieces = found[0].output["pieces"] if found[0].output else []
        place = f", offset={pieces[-1]['next']}" if pieces else ""
        return f'Still running. machine_job(id="{job}"{place}, wait=50) gives what comes next, action="stop" ends it.'
    return (
        f'Still running on {_few(running)}. machine_job(id="{job}", wait=50) waits for the end, action="stop" ends it.'
    )


def _few(names: Sequence[str]) -> str:
    more = f" and {len(names) - NAMES_SHOWN} more" if len(names) > NAMES_SHOWN else ""
    return ", ".join(names[:NAMES_SHOWN]) + more


def jobs(calls: list[dict[str, Any]], now: float) -> str:
    lines = []
    for one in calls:
        together: dict[str, list[str]] = {}
        for part in one["parts"]:
            seconds = part["seconds"] if part["state"] == "running" else None
            how = arrival(one, part) if one["kind"] == "copy" else outcome(part, seconds)
            together.setdefault(how, []).append(part["name"])
        states = ", ".join(f"{_few(names)} {how}" for how, names in together.items())
        command = clean(one["command"], 10 * COMMAND_SHOWN)
        shown = command if len(command) <= COMMAND_SHOWN else command[:COMMAND_SHOWN] + "..."
        lines.append(f"{one['job']} · {shown} · {states} · {ago(now - one['at'])}")
    return "\n".join(lines) or "No jobs yet."


# Copies -------------------------------------------------------------------------------------------------
def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def arrival(call: dict[str, Any], part: dict[str, Any], seconds: float | None = None) -> str:
    """How a copy stands on one of the machines that are to get it."""
    state, reason, whole = part["state"], part["reason"], call["files"]
    some = f"{part['files']} of {_count(whole, 'file', 'files')}"
    if state == "skipped":
        return str(part["error"])
    if state == "waiting":
        return "looking at what there is to copy"
    if state == "running":
        away = "" if part["connected"] else ", not connected now"
        return f"{some} so far, {size(part['size'])} of {size(call['bytes'])}{away}"
    if reason == "exit":
        files = some if part["files"] < whole or part["exit_code"] else _count(whole, "file", "files")
        took = f" · {duration(seconds)}" if seconds is not None else ""
        return f"copied {files}, {size(part['size'])}{took}" + (f": {part['error']}" if part["error"] else "")
    if reason == "stopped":
        return f"stopped after {some}"
    return "the hub ended in the middle of it: some of the files may be there"


def _copy(call: dict[str, Any], mark: str) -> str:
    texts = [f"{call['job']} · {call['command']}"]
    together: dict[Any, list[dict[str, Any]]] = {}
    for part in call["parts"]:
        together.setdefault((arrival(call, part), part["words"]), []).append(part)
    for (_, words), parts in together.items():
        how = arrival(call, parts[0], max(part["seconds"] for part in parts))
        texts.append(f"{', '.join(part['name'] for part in parts)} · {how}" + framed(words, mark))
    if call["left_out"]:
        texts.append(f"{_count(call['left_out'], 'link or special file was', 'links or special files were')} left out.")
    if any(part["state"] in ("waiting", "running") for part in call["parts"]):
        texts.append(
            f'Still copying. machine_job(id="{call["job"]}", wait=50) waits for the end, action="stop" ends it.'
        )
    return "\n".join(texts)


# Files --------------------------------------------------------------------------------------------------
def files(result: dict[str, Any], mark: str = "") -> str:
    """What was read of a file on machines. Those that gave the same are named together."""
    mark, path = mark or secrets.token_hex(3), result["path"]
    together: dict[Any, list[str]] = {}
    for part in result["parts"]:
        together.setdefault((part["shown"], part["problem"], part["words"]), []).append(part["name"])
    texts = []
    for (shown, problem, words), names in together.items():
        header = f"{', '.join(names)} · {path} · "
        if shown is None:
            texts.append(header + problem + framed(words, mark))
            continue
        seen = result["shown"][shown]
        texts.append(header + _about(seen) + framed(seen["text"], mark) + _further(seen))
    return "\n\n".join(texts)


def _about(seen: dict[str, Any]) -> str:
    """What this is, and which part of it is shown."""
    first, last, lines = seen["first"], seen["last"], seen["lines"]
    folder = seen["kind"] == "folder"
    if not seen["size"] and not seen["text"]:
        return "an empty folder" if folder else "empty"
    what = "a folder" if folder else size(seen["size"])
    one, many = ("entry", "entries") if folder else ("line", "lines")
    if seen["kind"] == "binary":
        return f"{what}, not text" + (f", sha256 {seen['sha256']}" if seen["sha256"] else "")
    if first is None:
        return f"{what}, {'some of ' if seen['more'] else ''}its last lines"
    known = f" of {lines}" if lines is not None else ""
    if last < first:
        whole = f", {_count(lines, one, many)}" if lines is not None else ""
        return f"{what}{whole}: nothing from {one} {first} on"
    if first == 1 and not seen["more"]:
        return f"{what}, {_count(last, one, many)}"
    return f"{what}, " + (f"{one} {first}{known}" if first == last else f"{many} {first} to {last}{known}")


def _further(seen: dict[str, Any]) -> str:
    """How to get what is not shown."""
    if not seen["more"]:
        return ""
    if seen["last"] is None:
        return "\nThe rest comes with an offset nearer to the end."
    long = f"Line {seen['last']} is longer than fits here: a command can read the rest of it. " if seen["cut"] else ""
    if seen["cut"] and seen["last"] == seen["lines"]:
        return f"\n{long.rstrip()}"
    return f"\n{long}machine_read with offset={seen['last'] + 1} reads on."


def written(result: dict[str, Any], mark: str = "") -> str:
    """How writing a file went on machines."""
    mark = mark or secrets.token_hex(3)
    together: dict[Any, list[str]] = {}
    for part in result["parts"]:
        how = f"{part['result']}, {size(part['size'])}"
        if part["result"] == "same":
            how = "unchanged: it had this content already"
        together.setdefault((part["problem"] or how, part["words"]), []).append(part["name"])
    return "\n\n".join(
        f"{', '.join(names)} · {result['path']} · {how}" + framed(words, mark)
        for (how, words), names in together.items()
    )


# Screens ------------------------------------------------------------------------------------------------
def seen(picture: dict[str, Any], mark: str = "") -> str:
    """The words beside a picture of a screen: what it is, how to speak of a place in it, and what is there."""
    left, top, width, height = picture["area"]
    size = f"{picture['width']}x{picture['height']}"
    number, several = picture["monitor"], len(picture["monitors"]) > 1
    if number is None:
        what = f"a part of the screen, {width}x{height} from {left},{top} on"
    else:
        what = f"monitor {number}, {width}x{height}" if several else f"the screen, {width}x{height}"
    taken = time.strftime("%H:%M:%S", time.localtime(picture["at"]))
    lines = [
        f"{picture['name']} · {picture['observation_id']} · {what}, in a picture of {size} · taken at {taken}",
        f'Places are pixels of this picture: x, y with observation_id="{picture["observation_id"]}".',
    ]
    if picture["blank"]:
        lines.append("It has a single colour: the screen may be off, or what is in front does not let itself be shown.")
    if picture["pointer"]:
        lines.append("The pointer is at {},{}.".format(*picture["pointer"]))
    windows = [
        " · ".join(
            part
            for part in (
                window["id"],
                window["program"],
                window["title"],
                "{},{} {}x{}".format(*window["place"]),
                "in front" if window["front"] else "",
            )
            if part
        )
        for window in picture["windows"]
    ]
    more = f"\n{picture['more_windows']} more windows are behind these." if picture["more_windows"] else ""
    about = ", its windows: id, program, title, x,y width x height"
    return "\n".join(lines) + (framed("\n".join(windows), mark, about) if windows else "") + more


def controlled(done: dict[str, Any], mark: str = "") -> str:
    """How the steps with a mouse and a keyboard went."""
    mark, count, whole = mark or secrets.token_hex(3), done["done"], done["steps"]
    if count == whole:
        text = f"{done['name']} · {_count(whole, 'step', 'steps')} done"
    else:
        text = f"{done['name']} · {count} of {_count(whole, 'step', 'steps')} done. Step {count + 1} ({done['tool']})"
        typed = f" after {done['typed']} characters" if done["typed"] else ""
        text += f" was not finished{typed}: {done['text']}." + framed(done["words"], mark)
    return text + (f"\n\n{seen(done['picture'], mark)}" if done["picture"] else "")


# Machines -----------------------------------------------------------------------------------------------
def machine(info: dict[str, str]) -> str:
    """What a machine is, in a line."""
    return " · ".join(part for part in (info.get("system"), info.get("shell"), info.get("user")) if part)


def standing(row: dict[str, Any], now: float) -> tuple[str, bool]:
    """How the connection to a machine stands, if that has to be said, and whether the machine is away."""
    if row.get("off"):
        return "switched off by the user: nothing is done there until they switch it on", False
    if row["online"]:
        return "", False
    if row["problem"]:
        return f"not reachable: {row['problem']}", True
    if row["kind"] == "ssh":
        return "by ssh, when it is needed", False
    if row["expected"]:
        return "connecting: look again in a few seconds", False
    return f"not connected, last seen {ago(now - row['seen'])}", True


def machines(rows: list[dict[str, Any]], now: float, label: str = "", mark: str = "") -> str:
    """The list for a model."""
    if not rows:
        if label:
            return f"No machine has the label {label}."
        return "No machines yet. machine_add tells how the user adds one."
    title, lines = listed(rows, now)
    return title + framed(lines, mark)


def listed(rows: list[dict[str, Any]], now: float) -> tuple[str, str]:
    """How many machines there are, and the lines about them. In each of these a machine speaks of itself."""
    away = sum(standing(row, now)[1] for row in rows)
    lines = []
    for row in rows:
        words = [row["name"], machine(row["info"])]
        if row["labels"]:
            words.append(f"labels: {', '.join(row['labels'])}")
        if "run" not in row["allows"]:
            words.append("read only: its owner allows no commands and no changes")
        if row.get("screen", "off") != "off":
            words.append("its screen can be seen" + (" and used" if row["screen"] == "control" else ""))
        words.append(standing(row, now)[0])
        lines.append(" · ".join(word for word in words if word))
    lines += [f"{row['name']}: {row['words']}" for row in rows if row["words"] and not row["online"]]
    title = f"{len(rows)} machine{'s' if len(rows) > 1 else ''}" + (f", {away} not connected" if away else "")
    return title, "\n".join(lines)


def wanted(name: str, labels: Sequence[str]) -> str:
    """What a machine that is being added would be called here, for the person who is asked."""
    return (f" as {name}" if name else "") + (f" with the labels {', '.join(labels)}" if labels else "")
