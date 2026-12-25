"""Names and labels of machines, and which machines a call means by them."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Protocol, TypeVar

NAME_LENGTH = 40
MAX_LABELS = 16
RESERVED = ("all", "local")  # every machine; this computer, in machine_copy
_NAME = re.compile(r"[\w.-]+")
_LABEL = re.compile(r"[a-z0-9_-]{1,32}")
_ID = re.compile(r"m-[0-9a-f]{8}")
_SHOWN = 30


class SelectionError(ValueError):
    """A call names a machine that is not there. The text is for whoever made the call."""


class Named(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def labels(self) -> list[str]: ...
    @property
    def off(self) -> bool: ...


Machine = TypeVar("Machine", bound=Named)


def tidy_name(text: str) -> str:
    """A name made of what a machine calls itself, which can be anything."""
    text = text.removesuffix(".local")  # as a Mac calls itself
    name = "-".join(_NAME.findall(text))[:NAME_LENGTH].strip("-.") or "machine"
    return f"{name}-1" if name.casefold() in RESERVED else name


def unique_name(wanted: str, taken: Iterable[str]) -> str:
    """The name, with a number when another machine has it: a command for "web" must reach one machine."""
    used = {name.casefold() for name in taken}
    candidate, number = wanted, 1
    while candidate.casefold() in used:
        number += 1
        suffix = f"-{number}"
        candidate = wanted[: NAME_LENGTH - len(suffix)] + suffix
    return candidate


def check_name(text: str, taken: Iterable[str]) -> str:
    name = text.strip()
    if not _NAME.fullmatch(name) or len(name) > NAME_LENGTH:
        raise ValueError(f"a name has 1 to {NAME_LENGTH} letters, digits, dots, hyphens or underscores: {text!r}")
    if name.casefold() in RESERVED or _ID.fullmatch(name.casefold()):
        raise ValueError(f"{name!r} means something else already: choose another name")
    if name.casefold() in {other.casefold() for other in taken}:
        raise ValueError(f"another machine is called {name!r}")
    return name


def check_labels(labels: Iterable[str]) -> list[str]:
    result: list[str] = []
    for given in labels:
        label = given.strip().lower()
        if not _LABEL.fullmatch(label):
            raise ValueError(f"a label has 1 to 32 letters a-z, digits, hyphens or underscores: {given!r}")
        if label not in result:
            result.append(label)
    if len(result) > MAX_LABELS:
        raise ValueError(f"a machine has at most {MAX_LABELS} labels")
    return result


def _listed(words: Iterable[str]) -> str:
    known = list(dict.fromkeys(words))
    more = f" and {len(known) - _SHOWN} more" if len(known) > _SHOWN else ""
    return ", ".join(known[:_SHOWN]) + more if known else "none"


def select(machines: Sequence[Machine], on: Sequence[str], off: bool = False) -> list[Machine]:
    """The machines that a call names: by name or id, by "label:web" or "label:web+prod" (both), or "all".

    They add up, in the order in which they are named: whoever goes one by one says who is first. One name that fits
    nothing is an error for the whole call: running a command on half of the machines somebody meant is worse than on
    none.

    A machine that the user has switched off is left out of a label and of "all". Named by itself it is an error, unless
    the call only changes the list (off).
    """
    if not machines:
        from . import guide

        how = f"with the tool machine_add, or with `{guide.called()} pair` in a terminal"
        raise SelectionError(f"there are no machines yet. One is added {how}")
    chosen: dict[str, Machine] = {}
    unknown: list[str] = []
    resting: list[str] = []
    wanted = [item.strip() for item in on if item.strip()]
    for item in wanted:
        if item.casefold() == "all":
            found = list(machines)
        elif item.casefold().startswith("label:"):
            labels = {label.strip().casefold() for label in item[len("label:") :].split("+")}
            found = [machine for machine in machines if labels <= set(machine.labels)]
        else:
            found = [machine for machine in machines if item.casefold() in (machine.id, machine.name.casefold())]
        there = [machine for machine in found if off or not machine.off]
        for machine in there:
            chosen.setdefault(machine.id, machine)
        if not found:
            unknown.append(item)
        elif not there:
            resting += [machine.name for machine in found]
    if resting:
        names = _listed(resting)
        raise SelectionError(
            f"{names} {'is' if len(set(resting)) == 1 else 'are'} switched off by the user, so nothing was done. "
            "Only the user switches a machine on again"
        )
    if unknown or not wanted:
        problem = f"no machine fits {_listed(unknown)}" if unknown else "name the machines"
        names = _listed(machine.name for machine in machines)
        labels_known = _listed(label for machine in machines for label in machine.labels)
        raise SelectionError(
            f"{problem}. Machines: {names}. Labels: {labels_known}. "
            'Name machines, "label:NAME", "label:ONE+TWO" for both labels, or "all"'
        )
    return list(chosen.values())
