"""What the hub answers, as text for a model or a person.

A machine may be hostile, or run a command that prints what a hostile person wrote. So everything that comes from a
machine stands between two marks with a random number of this one answer: it cannot know the number, so it cannot end
its own part and go on as another machine or as this server.
"""

from __future__ import annotations

import secrets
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


# Commands -----------------------------------------------------------------------------------------------
def outcome(part: dict[str, Any], seconds: float | None = None) -> str:
    """How a command stands on one machine. With seconds, also how long it took."""
    state, reason = part["state"], part["reason"]
    if state == "skipped":
        return str(part["error"])  # the hub's own words
    if state == "waiting":
        return "not started yet"
    if state == "unknown":
        return "the connection broke at the start: whether it started is not known yet"
    if state == "running":
        text = "running" if seconds is None else f"running for {duration(seconds)}"
        return text if part["connected"] else f"{text}, not connected now"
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


def groups(call: dict[str, Any]) -> Iterator[Group]:
    together: dict[Any, list[dict[str, Any]]] = {}
    for part in call["parts"]:
        together.setdefault((outcome(part), part["error"], part["output"]), []).append(part)
    for (_, error, output), parts in together.items():
        part = parts[0]
        yield Group(
            [one["name"] for one in parts],
            outcome(part, max(one["seconds"] for one in parts)),
            part["state"] in ("running", "unknown", "waiting"),
            "" if part["state"] == "skipped" else error,
            None if output is None else call["outputs"][output],
        )


def call(call: dict[str, Any], mark: str = "", offset: int | None = None) -> str:
    """One call with its output, for a model. With an offset, it is the answer to a question for that place."""
    mark = mark or secrets.token_hex(3)
    found = list(groups(call))
    title = f"{call['job']} on {len(call['parts'])} machines"
    texts = [] if len(found) == 1 else [title]
    for group in found:
        header = f"{', '.join(group.names)} · {group.outcome}"
        if len(found) == 1:
            header = f"{call['job']} · {header}"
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
    text = "".join(line if line.endswith("\n") else f"{line}\n" for line in lines if line)
    return f"\n[output {mark}{about}]\n{text}[end {mark}]"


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
            together.setdefault(outcome(part, seconds), []).append(part["name"])
        states = ", ".join(f"{_few(names)} {how}" for how, names in together.items())
        command = clean(one["command"], 10 * COMMAND_SHOWN)
        shown = command if len(command) <= COMMAND_SHOWN else command[:COMMAND_SHOWN] + "..."
        lines.append(f"{one['job']} · {shown} · {states} · {ago(now - one['at'])}")
    return "\n".join(lines) or "No jobs yet."


# Machines -----------------------------------------------------------------------------------------------
def machine(info: dict[str, str]) -> str:
    """What a machine is, in a line."""
    return " · ".join(part for part in (info.get("system"), info.get("shell"), info.get("user")) if part)


def standing(row: dict[str, Any], now: float) -> tuple[str, bool]:
    """How the connection to a machine stands, if that has to be said, and whether the machine is away."""
    if row["online"]:
        return "", False
    if row["problem"]:
        return f"not reachable: {row['problem']}", True
    if row["kind"] == "ssh":
        return "by ssh, when it is needed", False
    if row["expected"]:
        return "connecting: look again in a few seconds", False
    return f"not connected, last seen {ago(now - row['seen'])}", True


def machines(rows: list[dict[str, Any]], now: float, label: str = "") -> str:
    if not rows:
        if label:
            return f"No machine has the label {label}."
        return "No machines yet. machine_add tells how the user adds one."
    away = sum(standing(row, now)[1] for row in rows)
    lines = [f"{len(rows)} machine{'s' if len(rows) > 1 else ''}" + (f", {away} not connected" if away else "")]
    for row in rows:
        words = [row["name"], machine(row["info"])]
        if row["labels"]:
            words.append(f"labels: {', '.join(row['labels'])}")
        if "run" not in row["allows"]:
            words.append("runs no commands: its owner forbids it")
        words.append(standing(row, now)[0])
        lines.append(" · ".join(word for word in words if word))
    return "\n".join(lines)
