"""The command line: the MCP server, and what a person does with the machines from a terminal."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import machine_pilot_device as device

from . import __version__, doctor, guide, render
from .client import HubClient, HubError

PROGRAM = device.HUB_PROGRAM
LOOK_EVERY = 0.3
AT_ONCE = 0.5  # what comes this soon was there already
OUTPUT_AT_ONCE = 256 * 1024
REST_WAIT = 60.0  # for a machine that went away when its command had ended, and has not given all of the output


class Trouble(Exception):
    """Something is wrong with what was asked. The text is for the person at the terminal."""


def typed_by_a_person() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def say(text: str = "") -> None:
    print(text, flush=True)


def note(text: str = "") -> None:
    """Words about the answer that are not the answer: a script that reads the output does not get them."""
    print(text, file=sys.stderr, flush=True)


def try_it(name: str) -> str:
    return f"Try it: {guide.called()} run {name} hostname"


# Adding machines ----------------------------------------------------------------------------------------
class Asker:
    """Asks the person here about the machines that want to be added."""

    def __init__(self, hub: HubClient, person: device.Person, name: str = "", labels: list[str] | None = None):
        self.hub, self.person, self.name, self.labels = hub, person, name, labels or []
        self._ended: dict[str, str] = {}

    async def look(self) -> dict[str, Any]:
        """Who is waiting now, and until when machines are added at all."""
        state = await self.hub.call("requests")
        self._ended = state["ended"]
        return state

    async def about(self, request: dict[str, Any]) -> bool:
        """Put the question about one machine. True when it was added."""
        who, info = request["machine"]["name"] or request["address"], request["machine"]
        if request["how"] == "ssh":
            say(f"\n{request['by'] or 'A program'} asks for a server: {request['address']}, by ssh with your own keys.")
            question = f"Add {request['address']}? [y/N] "
        else:
            say(f"\n{who} asks to be added: {render.machine(info)}, at {request['address']}")
        if request["how"] == "digits":
            say(f"\n    {request['digits']}\n")
            question = f"Does {who} show {request['digits']}? [y/N] "
        elif request["how"] == "code":
            question = f"It showed the code that was given here. Add {who}? [y/N] "
        wanted = render.wanted(self.name or request["name"], self.labels or request["labels"])
        if wanted:
            say(f"It is to be added{wanted}.")
        try:
            yes = await self._ask(question, request["id"])
        except device.Interrupted as exc:
            say(f"{who} does not wait any more: {exc}.")
            return False
        answering = asyncio.ensure_future(
            self.hub.call(
                "pair/answer", request=request["id"], yes=yes, by="terminal", name=self.name, labels=self.labels
            )
        )
        if yes and request["how"] == "digits" and not (await asyncio.wait({answering}, timeout=AT_ONCE))[0]:
            say(f"Waiting for the yes on {who}.")
        try:
            answered = await answering
        except HubError as exc:
            say(f"{who} was not added: {exc.whole}.")
            return False
        added = answered["machine"]
        if added is None:
            say(f"{who} was refused.")
            return False
        say(f"Added {added['name']}. {try_it(added['name'])}")
        return True

    async def _ask(self, question: str, request_id: str) -> bool:
        """A yes or no typed here. Interrupted when the machine stops waiting first."""
        left = threading.Event()

        def gone() -> str:
            return "stopped" if left.is_set() else self._ended.get(request_id, "")

        watching = asyncio.create_task(self._watch())
        try:
            answer = await asyncio.to_thread(self.person.ask, question, gone)
        finally:
            left.set()  # after Ctrl+C the thread must not go on waiting for the keyboard
            watching.cancel()
        return answer.lower() in ("y", "yes")

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(LOOK_EVERY)
            await self.look()


async def pair(hub: HubClient, args: argparse.Namespace, person: device.Person) -> int:
    asker = Asker(hub, person, args.name, args.label)
    if args.line:
        made = await hub.call("pair/line", name=args.name, labels=args.label)
        note("This line adds one machine and is good for 10 minutes. On that machine run, with the line for LINE:")
        note(f"    {guide.commands('pair LINE')[0]}")
        say(made["line"])
        return 0
    if args.code:
        note("Looking for the machine that shows this code.")
        request = (await hub.call("pair/code", code=args.code, name=args.name, labels=args.label))["request"]
        if not person.present():
            who = request["machine"]["name"]
            raise Trouble(
                f"{who} was found and waits for a yes. A person gives it in a terminal: {guide.called()} approve"
            )
        return 0 if await asker.about(request) else 1
    if not person.present():
        raise Trouble(
            f"there is no terminal to ask in about the six digits. A script uses `{guide.called()} pair --line`"
        )
    say(guide.how_to_add(await hub.call("pair/open")))
    try:
        return await _wait_for_machines(asker)
    finally:
        await hub.call("pair/close")


async def _wait_for_machines(asker: Asker) -> int:
    asked: set[str] = set()
    say("\nWaiting for a machine. Ctrl+C ends this.")
    while True:
        state = await asker.look()
        for request in state["requests"]:
            if request["how"] == "digits" and request["id"] not in asked:
                asked.add(request["id"])
                if await asker.about(request):
                    return 0
                say("Waiting for a machine. Ctrl+C ends this.")
        if not state["window_until"]:
            say(f"No machine was added: {state['closed'] or 'the time is up'}.")
            if state["closed"]:
                line = f"{guide.called()} pair --line"
                say(f"Some program there may be guessing at the digits. Use a line instead: {line}")
            return 1
        await asyncio.sleep(LOOK_EVERY)


async def add(hub: HubClient, args: argparse.Namespace) -> int:
    added = (await hub.call("server/add", target=args.target, name=args.name, labels=args.label))["machine"]
    say(f"Added {added['name']} ({render.machine(added['info'])}). {try_it(added['name'])}")
    return 0


async def approve(hub: HubClient, args: argparse.Namespace, person: device.Person) -> int:
    asker = Asker(hub, person)
    requests = (await asker.look())["requests"]
    if not requests:
        say("No machine is waiting.")
        return 0
    if not person.present():
        raise Trouble("this needs a terminal: a person says yes here, not a program")
    added = [await asker.about(request) for request in requests]
    return 0 if all(added) else 1


# Machines -----------------------------------------------------------------------------------------------
async def list_machines(hub: HubClient, args: argparse.Namespace) -> int:
    rows = (await hub.call("machines", wait=5))["machines"]
    if args.json:
        say(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        say(f"No machines yet. Add one: {guide.called()} pair")
        return 0
    lines = [("NAME", "STATE", "SYSTEM", "USER", "SCREEN", "LABELS")]
    lines += [
        (
            row["name"],
            _state(row),
            row["info"]["system"],
            row["info"]["user"],
            f"{row['screen']}, in use" if row["screen_use"] else row["screen"],
            ", ".join(row["labels"]),
        )
        for row in rows
    ]
    widths = [max(len(line[column]) for line in lines) for column in range(6)]
    for line in lines:
        say("  ".join(word.ljust(width) for word, width in zip(line, widths, strict=True)).rstrip())
    for row in rows:
        if row["problem"]:
            say(f"\n{row['name']}: {row['problem']}" + (f": {row['words']}" if row["words"] else ""))
    return 0


def _state(row: dict[str, Any]) -> str:
    if row.get("off"):
        return "switched off"
    if row["online"]:
        return "connected"
    if row["kind"] == "ssh":
        return "not reachable" if row["problem"] else "by ssh"
    return f"last seen {render.ago(time.time() - row['seen'])}"


async def rename(hub: HubClient, args: argparse.Namespace) -> int:
    machine = (await hub.call("machine/rename", machine=args.machine, name=args.name))["machine"]
    say(f"It is called {machine['name']} now.")
    return 0


async def label(hub: HubClient, args: argparse.Namespace) -> int:
    machines = (await hub.call("machine/label", on=args.machine, add=args.add, remove=args.remove))["machines"]
    for machine in machines:
        say(f"{machine['name']}: {', '.join(machine['labels']) or 'no labels'}")
    return 0


async def switch(hub: HubClient, args: argparse.Namespace) -> int:
    off = args.command == "off"
    for machine in (await hub.call("machine/switch", on=args.machine, off=off))["machines"]:
        say(f"{machine['name']} is switched {'off: nothing is done there' if off else 'on'}.")
    return 0


def _screen(row: dict[str, Any]) -> str:
    """What agents may do with a screen, and whether that is possible now."""
    may = {
        "off": "nobody sees its screen",
        "look": "agents may look at its screen",
        "control": "agents may look at its screen and use its mouse and keyboard",
    }[row["screen"]]
    use = row["screen_use"]
    now = f". {use['by']} does so since {time.strftime('%H:%M', time.localtime(use['since']))}" if use else ""
    problem = ""
    if row["screen"] != "off" and row["screen_can"] not in (row["screen"], "control") and row["screen_text"]:
        problem = f". Not {'all of it ' if row['screen_can'] else ''}now: {row['screen_text']}"
        problem += f": {row['screen_words']}" if row["screen_words"] else ""
    return f"{row['name']}: {may}{now}{problem}."


async def screen(hub: HubClient, args: argparse.Namespace, person: device.Person) -> int:
    if args.right in ("look", "control") and not person.present():
        raise Trouble("this needs a terminal: a person allows it here, not a program")
    if args.right:
        rows = (await hub.call("machine/screen", on=[args.machine], screen=args.right))["machines"]
    else:
        rows = (await hub.call("screen/state", on=[args.machine]))["machines"]
    for row in rows:
        say(_screen(row))
    return 0


async def remove(hub: HubClient, args: argparse.Namespace) -> int:
    machine = (await hub.call("machine/remove", machine=args.machine, clean=args.clean))["machine"]
    if args.clean:
        say(f"Removed {machine['name']}, and what this computer had left there.")
    elif machine["kind"] == "ssh":
        say(
            f"Removed {machine['name']}. Commands that run there go on, and their outputs stay in ~/.machine-pilot: "
            "--clean ends them and removes those."
        )
    else:
        say(f"Removed {machine['name']}. It erases its half of the pairing, now or when it is connected next.")
    return 0


# Commands -----------------------------------------------------------------------------------------------
async def run(hub: HubClient, args: argparse.Namespace) -> int:
    token = secrets.token_hex(8)
    try:
        call = await hub.call(
            "run",
            command=" ".join(args.words[1:] if args.words[0] == "--" else args.words),
            on=args.machines.split(","),
            cwd=args.cwd,
            stop_after=args.stop_after,
            one_by_one=args.one_by_one,
            token=token,
            wait=0,
            budget=0,
        )
        if len(call["parts"]) == 1:
            return await _show_as_it_comes(hub, call)
        while any(part["state"] not in ("ended", "skipped") for part in call["parts"]):
            call = await hub.call("job/read", job=call["job"], wait=60, budget=0)
        call = await hub.call("job/read", job=call["job"], budget=OUTPUT_AT_ONCE)
    except asyncio.CancelledError:
        await hub.call("job/cancel", token=token)
        raise
    for group in render.groups(call):
        say(group.header)
        text = "\n".join(piece["text"].rstrip("\n") for piece in group.output["pieces"]) if group.output else ""
        for words in (group.error, text):
            if words:
                say(words)
    return 0 if all(part["reason"] == "exit" and part["exit_code"] == 0 for part in call["parts"]) else 1


async def _show_as_it_comes(hub: HubClient, call: dict[str, Any]) -> int:
    """One machine: its output while the command runs, and its exit code as this program's own."""
    place, connected, ended = 0, True, 0.0
    while True:
        call = await hub.call("job/read", job=call["job"], offset=place, wait=0.5, budget=OUTPUT_AT_ONCE)
        part = call["parts"][0]
        size = part["size"]
        if part["output"] is not None:
            output = call["outputs"][part["output"]]
            shown, size = output["pieces"][0], output["size"]
            if shown["offset"] > place:
                note(f"[{shown['offset'] - place} bytes were too many to keep]")
            sys.stdout.write(shown["text"])
            sys.stdout.flush()
            place = shown["next"]
        if part["state"] in ("ended", "skipped"):
            ended = ended or time.monotonic()
            if place >= size:
                break
            if part["output"] is None:
                if (part["connected"] and part["no_output"]) or time.monotonic() - ended > REST_WAIT:
                    note(f"[{part['name']}: {part['no_output'] or 'the rest of its output did not come'}]")
                    break
                await asyncio.sleep(0.3)
        if part["connected"] != connected:
            connected = part["connected"]
            note(f"[{part['name']} is back]" if connected else f"[{part['name']} is not connected now: waiting for it]")
    if part["reason"] == "exit":
        return int(part["exit_code"])
    why = render.outcome(part, part["seconds"])
    note(f"{part['name']}: {why}" + (f": {part['error']}" if part["error"] and part["state"] != "skipped" else ""))
    return 1


# The hub ------------------------------------------------------------------------------------------------
def _entry(entry: dict[str, Any]) -> str:
    """A line of the journal for a person."""
    match entry["action"]:
        case "run":
            details = f"{entry['job']}  {device.clean(entry['command'], 200)}"
        case "end":
            how = f"exit {entry['exit_code']}" if entry["reason"] == "exit" else entry["reason"] or entry["state"]
            if "files" in entry:  # a copy
                many = "1 file" if entry["files"] == 1 else f"{entry['files']} files"
                how = f"{many}, {render.size(entry['size'])}, {how}"
            details = f"{entry['job']}  {how} after {render.duration(entry['seconds'])}"
        case "stop":
            details = entry["job"]
        case "read":
            details = device.clean(entry["path"], 200)
        case "write":
            details = f"{device.clean(entry['path'], 200)}, {render.size(entry['size'])}, {entry['result']}"
        case "copy":
            path, to_path = (device.clean(entry[key], 200) for key in ("path", "to_path"))
            details = f"{entry['job']}  {entry['source']}:{path} to {to_path}"
        case "add":
            details = f"by {entry['how']} at {entry['address']}"
        case "rename":
            details = f"to {entry['to']}"
        case "label":
            details = ", ".join(entry["labels"]) or "no labels"
        case "screen":
            details = entry["right"]
        case "look":
            details = entry["what"]
        case "control":
            details = device.clean("; ".join(entry["steps"]), 300)
        case "halt":
            after = "" if entry["done"] is None else f" after {entry['done']} steps"
            details = f"{entry['why']}{after}"
        case _:
            details = ""
    at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["at"]))
    machine = entry.get("machine") or ", ".join(entry.get("machines", []))
    who = entry.get("client") or entry.get("by")
    return f"{at}  {entry['action']:<7} {machine:<16}  {details}" + (f"  ({who})" if who else "")


async def log(hub: HubClient, args: argparse.Namespace) -> int:
    for entry in (await hub.call("journal", count=args.count))["entries"]:
        try:
            line = json.dumps(entry, ensure_ascii=False) if args.json else _entry(entry)
        except (KeyError, TypeError):  # written by another version
            line = json.dumps(entry, ensure_ascii=False)
        say(line)
    return 0


async def config(hub: HubClient, args: argparse.Namespace) -> int:
    values = await hub.call("config", set={} if args.value is None else {args.key: args.value})
    if args.key and args.key not in values:
        raise Trouble(f"there is no setting {args.key}. There are: {', '.join(values)}")
    for key, value in values.items():
        shown = ("on" if value else "off") if isinstance(value, bool) else str(value)
        if not args.key:
            say(f"{key:<17} = {shown}")
        elif key == args.key and args.value is None:
            say(shown)
    return 0


async def status(hub: HubClient, args: argparse.Namespace) -> int:
    if not await hub.running() and not device.read_json(hub.folder / "machines.json").get("machines"):
        say(f"No machines yet, and the hub is not running. Add a machine: {guide.called()} pair")
        return 0
    state, rows = await hub.call("status"), (await hub.call("machines", wait=5))["machines"]
    say("\n".join(render.listed(rows, time.time())) if rows else f"No machines yet. Add one: {guide.called()} pair")
    say()
    if state["port_error"]:
        say(f"Problem: {state['port_error']}")
    elif state["listening"]:
        say(f"Port {state['port']} is open for machines at {', '.join(state['listening'])}")
    else:
        say(f"Port {state['port']} is closed: no machine needs it")
    radio = state["bluetooth"]
    if radio["on"]:
        say(f"Bluetooth: {radio['error'] or radio['address'] or 'on, and closed until a machine needs it'}")
    others = [client["name"] for client in state["clients"] if client["pid"] != hub.pid]
    say(f"Hub {state['version']}, process {state['pid']}, used by {', '.join(others) or 'no other program'}")
    say(f"Its files are in {state['folder']}")
    return 0


async def examine(hub: HubClient, args: argparse.Namespace) -> int:
    found = await doctor.examine(hub)
    for one in found:
        say(str(one))
    return 1 if any(one.state == doctor.PROBLEM for one in found) else 0


async def stop(hub: HubClient, args: argparse.Namespace) -> int:
    if not await hub.running():
        say("The hub is not running.")
        return 0
    await hub.call("stop")
    for _ in range(200):  # until its files are free as well
        if not device.FileLock.held(hub.folder / "lock"):
            break
        await asyncio.sleep(0.05)
    say("The hub has ended. It starts again when a program needs it. Commands on machines go on.")
    return 0


async def overview(hub: HubClient, args: argparse.Namespace) -> int:
    say(f"{PROGRAM} {__version__}: lets an AI model work on your other machines.")
    say(f"MCP clients start it themselves. In a terminal, `{guide.called()} pair` adds a machine and")
    say(f"`{guide.called()} --help` lists the other commands.\n")
    return await status(hub, args)


# The parser ---------------------------------------------------------------------------------------------
Work = Callable[..., Awaitable[int]]


def _seconds(text: str) -> float:
    if not text.isdigit():
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds")
    return float(text)


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Lets an AI model work on your other machines. Without a command it is the MCP server, which "
        "an MCP client starts.",
    )
    top.add_argument("--version", action="version", version=f"{PROGRAM} {__version__}")
    only = "see the machines with this label alone; the model then cannot add or label machines either"
    top.add_argument("--only", metavar="LABEL", default="", help=only)
    local = "let the model copy files between machines and this folder; without it no file of this computer is touched"
    top.add_argument("--local-files", metavar="FOLDER", default="", help=local)
    commands = top.add_subparsers(dest="command", metavar="COMMAND")

    def command(name: str, work: Work, text: str) -> argparse.ArgumentParser:
        made = commands.add_parser(name, help=text, description=f"{text[0].upper()}{text[1:]}.")
        made.set_defaults(work=work)
        return made

    one = command("add", add, "add a server that you can reach with ssh; nothing is installed on it")
    one.add_argument("target", metavar="[USER@]HOST[:PORT]", help="or a name from ~/.ssh/config")
    one.add_argument("--name", default="", help="what to call it; its host name by default")
    one.add_argument("--label", action="append", default=[], help="a label for it; can be repeated")
    one = command("pair", pair, "add a machine by comparing six digits here and there")
    ways = one.add_mutually_exclusive_group()
    ways.add_argument("--line", action="store_true", help="for a machine without a terminal or on another network")
    ways.add_argument("--code", metavar="CODE", help=f"for a machine that shows a code (`{device.PROGRAM} code`)")
    one.add_argument("--name", default="", help="what to call the machine")
    one.add_argument("--label", action="append", default=[], help="a label for it; can be repeated")
    command("approve", approve, "answer the machines that are waiting, and the servers that a model asked for")
    one = command("list", list_machines, "list the machines")
    one.add_argument("--json", action="store_true", help="with everything that is known, as JSON")
    one = command("rename", rename, "call a machine something else")
    one.add_argument("machine")
    one.add_argument("name")
    one = command("label", label, "give machines labels, to name them together as label:NAME")
    one.add_argument("machine", nargs="+", help='names, "label:NAME" or "all"')
    one.add_argument("--add", action="append", default=[], metavar="LABEL")
    one.add_argument("--remove", action="append", default=[], metavar="LABEL")
    for word, what in (("off", "keep machines in the list, and let nothing be done on them"), ("on", "the opposite")):
        one = command(word, switch, what)
        one.add_argument("machine", nargs="+", help='names, "label:NAME" or "all"')
    one = command("screen", screen, "say whether agents may look at the screen of a machine and use its mouse and keys")
    one.add_argument("machine")
    one.add_argument("right", nargs="?", choices=device.SCREEN_RIGHTS, help="off by default; without it: how it stands")
    one = command("remove", remove, "take a machine off the list")
    one.add_argument("machine")
    one.add_argument("--clean", action="store_true", help="also remove from it the outputs of commands and the like")
    one = command("run", run, "run a command on one machine or on several")
    one.add_argument("--cwd", default="", help="the folder there; the home folder by default")
    one.add_argument("--one-by-one", action="store_true", help="one machine after the other, up to the first failure")
    one.add_argument("--stop-after", type=_seconds, default=0.0, metavar="SECONDS", help="end it after this long")
    one.add_argument("machines", help='names with commas between them, "label:NAME" or "all"')
    one.add_argument("words", nargs=argparse.REMAINDER, metavar="command", help="for the shell of the machine")
    one = command("log", log, "show what was done on the machines, and by which program")
    one.add_argument("-n", "--count", type=int, default=50, help="how many entries; 50 by default")
    one.add_argument("--json", action="store_true", help="one JSON object a line")
    one = command("config", config, "show the settings, or change one")
    one.add_argument("key", nargs="?", default="")
    one.add_argument("value", nargs="?")
    command("status", status, "show the state of the hub and of the machines")
    command("doctor", examine, "check all that a connection needs, and say what to do where it is missing")
    command("stop", stop, "end the hub process; it starts again when it is needed")
    return top


async def _work(args: argparse.Namespace, person: device.Person) -> int:
    hub = HubClient("terminal", only=args.only, agent=os.environ.get("SSH_AUTH_SOCK", ""))
    try:
        if args.command in ("pair", "approve", "screen"):
            return int(await args.work(hub, args, person))
        return int(await (args.work if args.command else overview)(hub, args))
    finally:
        await hub.close()


def main(argv: list[str] | None = None, person: device.Person | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments == ["_hub"]:
        from .hub import process

        return process.main()
    top = parser()
    args = top.parse_args(arguments)
    if args.local_files:
        args.local_files = os.path.abspath(os.path.expanduser(args.local_files))
        if not os.path.isdir(args.local_files):
            top.error(f"--local-files: there is no folder {args.local_files}")
    if args.command is None and not typed_by_a_person():
        from .server import serve

        return serve(args.only, args.local_files)
    if args.command == "run" and not args.words:
        top.error("run: write the command after the machines")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # a console or a file may not take every letter
    try:
        return asyncio.run(_work(args, person or device.Person()))
    except (HubError, Trouble) as exc:
        note(f"{PROGRAM}: {exc.whole if isinstance(exc, HubError) else exc}")
        return 1
    except KeyboardInterrupt:
        note("Stopped.")
        return 130
