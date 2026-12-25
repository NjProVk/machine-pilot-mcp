"""Makes the clips of the README: plays what they show, writes down what happened and when, and draws that.

    uv run --with playwright --with pillow python scripts/clips/play.py pair      # docs/media/pair.webp
    uv run --with playwright --with pillow python scripts/clips/play.py --redraw pair     # only drawn, not played again

The programs are the real ones, on 127.0.0.1 and in a folder of their own that is removed afterwards. Made up are the
people, what the agent says, and all that would tell of the computer that records (stand_in.py). It needs Chrome.
"""

import asyncio
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import draw
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp_types import Implementation

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
STUDIO, LAPTOP = "192.168.1.20", "192.168.1.23"
QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}

# The command of the web servers. It keeps its version beside it, and writes down when it ran and what it said.
MYAPP = r"""
import json, sys, time
from pathlib import Path
here, began = Path(__file__).parent, time.time()
version = (here / "version").read_text()
said = f"myapp {version}"
if sys.argv[1] == "update":
    said = f"updating {version} to 2.5.0\nrestarted, healthy"
    time.sleep(1.2)
    (here / "version").write_text("2.5.0")
print(said)
with (here / "log").open("a") as log:
    print(json.dumps([began, time.time(), "myapp " + sys.argv[1], said]), file=log)
"""


class Play:
    """A clip while it is played: its folder, its programs and what is written down."""

    def __init__(self, folder: Path):
        self.folder, self.began = folder, time.time()
        self.events: list[dict] = []
        self.programs: list[subprocess.Popen] = []
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]

    def note(self, what: str, at: float = 0.0, **more) -> None:
        self.events.append({"at": round((at or time.time()) - self.began, 3), "what": what, **more})

    def caption(self, text: str) -> None:
        self.note("caption", text=text)

    def environment(self, name: str) -> dict[str, str]:
        """A home of its own for one of the computers, and in front of all other commands those that are made up."""
        home = self.folder / name
        (home / "bin").mkdir(parents=True, exist_ok=True)
        path = os.pathsep.join([str(home / "bin"), os.environ["PATH"]])
        mine = {"MACHINE_PILOT_HOME": str(home / ".machine-pilot"), "HOME": str(home), "USERPROFILE": str(home)}
        return {**os.environ, **mine, "PATH": path, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}

    def command(self, name: str, command: str, program: str) -> Path:
        """A command that is made up, for one of the computers: a program in Python. Gives the folder that it is in."""
        folder = Path(self.environment(name)["HOME"]) / "bin"
        (folder / f"{command}.py").write_text(program, encoding="utf-8")
        line = f'"{sys.executable}" "{folder / command}.py"'
        if sys.platform == "win32":
            (folder / f"{command}.cmd").write_text(f"@{line} %*\n", encoding="utf-8")
        else:
            (folder / command).write_text(f'#!/bin/sh\nexec {line} "$@"\n', encoding="utf-8")
            (folder / command).chmod(0o755)
        return folder

    def start(self, name: str, *arguments: str, system: str = "Ubuntu 24.04", **options) -> subprocess.Popen:
        argv = [sys.executable, str(HERE / "stand_in.py"), str(self.port), name, "maria", system, *arguments]
        program = subprocess.Popen(argv, env=self.environment(name), **QUIET, **options)
        self.programs.append(program)
        return program

    def hub(self, *arguments: str) -> str:
        """Something said to the hub that nobody has to see."""
        pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
        return self.start("studio", "machine-pilot-mcp", *arguments, **pipes).communicate(timeout=60)[0].decode()

    def settle(self) -> None:
        """The hub listens to this computer alone."""
        for setting in (("listen", "127.0.0.1"), ("port", str(self.port)), ("name", "studio")):
            self.hub("config", *setting)

    def paired(self, name: str, *labels: str, **about) -> None:
        """One of the computers is a machine of the hub before the clip begins."""
        labelled = [word for label in labels for word in ("--label", label)]
        line = self.hub("pair", "--line", "--name", name, *labelled).strip()
        silent = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
        self.start(name, "machine-pilot-device", "pair", line, **about, **silent)
        until = time.time() + 60
        while not any(row["name"] == name and row["online"] for row in json.loads(self.hub("list", "--json"))):
            if time.time() > until:
                raise TimeoutError(f"{name} did not come")

    def close(self) -> None:
        self.hub("stop")
        for program in self.programs:
            if program.poll() is None:
                program.kill()
                program.wait()


# Two terminals ------------------------------------------------------------------------------------------
class Terminal:
    """A terminal in which somebody types. Nobody sees it here: its letters are written down."""

    def __init__(self, play: Play, name: str, prompt: str, **about):
        self.play, self.name, self.prompt, self.about = play, name, prompt, about
        self.program: subprocess.Popen | None = None
        self.said = ""
        self._reading: threading.Thread | None = None
        play.note("said", where=name, text=prompt)

    def type(self, text: str) -> None:
        self.play.note("focus", where=self.name)
        time.sleep(0.35)
        for letter in text:
            time.sleep(random.uniform(0.025, 0.065))
            self.play.note("typed", where=self.name, text=letter)
        time.sleep(0.3)
        self.play.note("typed", where=self.name, text="\n")

    def run(self, command: str) -> None:
        """Type a command and start it."""
        self.type(command)
        pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
        self.program = self.play.start(self.name, *command.split()[1:], **self.about, **pipes)  # after uvx
        self._reading = threading.Thread(target=self._read, args=(self.program,), daemon=True)
        self._reading.start()

    def _read(self, program: subprocess.Popen) -> None:
        while data := os.read(program.stdout.fileno(), 65536):
            text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace(f":{self.play.port}", ":47900")
            text = re.sub(r"(?<= at )127\.0\.0\.1", LAPTOP, text).replace("127.0.0.1", STUDIO)
            self.said += text
            self.play.note("said", where=self.name, text=text)

    def answer(self, text: str) -> None:
        self.type(text)
        self.program.stdin.write(f"{text}\n".encode())
        self.program.stdin.flush()

    def wait(self, words: str) -> None:
        """Until the program has said this."""
        until = time.time() + 60
        while words not in self.said:
            if time.time() > until:
                raise TimeoutError(f"{self.name} did not say {words!r}: {self.said}")
            time.sleep(0.02)

    def end(self) -> None:
        """Until the program has ended by itself."""
        self.program.wait(60)
        self._reading.join(10)
        self.play.note("said", where=self.name, text=self.prompt)


def pair(play: Play) -> None:
    """Two computers become acquainted, and the first command runs on the other one."""
    play.settle()
    play.command("laptop", "hostname", 'print("laptop")')
    play.began = time.time()
    studio = Terminal(play, "studio", "$ ")
    laptop = Terminal(play, "laptop", "PS C:\\Users\\maria> ", system="Windows 11")
    play.caption("Add a laptop: one command on each computer")
    time.sleep(0.9)
    studio.run("uvx machine-pilot-mcp pair")
    studio.wait("Waiting for a machine")
    time.sleep(1.2)
    laptop.run("uvx machine-pilot-device")
    laptop.wait("[y/N]")
    studio.wait("[y/N]")
    play.caption("Both show the same six digits")
    play.note("same")
    time.sleep(3.2)
    play.caption("So say yes on both")
    laptop.answer("y")
    time.sleep(0.6)
    studio.answer("y")
    studio.end()
    laptop.wait("Connected to")
    play.note("differ")
    time.sleep(1.2)
    play.caption("Now commands from here run there")
    studio.run("uvx machine-pilot-mcp run laptop hostname")
    laptop.wait("  run  ")
    play.note("there")
    studio.end()
    time.sleep(4.0)


# An agent -----------------------------------------------------------------------------------------------
class Agent:
    """In the place of a model: a real MCP client that calls what the scene says. What comes back is written down."""

    def __init__(self, play: Play):
        self.play = play
        argv = [str(HERE / "stand_in.py"), str(play.port), "studio", "maria", "Ubuntu 24.04", "machine-pilot-mcp"]
        server = StdioServerParameters(command=sys.executable, args=argv, env=play.environment("studio"))
        self.client = Client(server, client_info=Implementation(name="The agent", version="1"))

    def asked(self, text: str) -> None:
        self.play.note("ask", text=text)

    def says(self, text: str) -> None:
        self.play.note("words", text=text)

    async def call(self, tool: str, shown: str = "", **arguments) -> str:
        """shown: the arguments as the clip has them, where all of them would be too much to read."""
        values = {name: value if value is True else json.dumps(value) for name, value in arguments.items()}
        shown = shown or ", ".join(f"{name}={value}" for name, value in values.items())
        self.play.note("call", tool=tool, arguments=shown)
        result = await self.client.call_tool(tool, arguments)
        words = "\n".join(one.text for one in result.content if one.type == "text")
        pictures = [f"data:{one.mime_type};base64,{one.data}" for one in result.content if one.type == "image"]
        self.play.note("back", text=words, picture=pictures[0] if pictures else "", failed=bool(result.is_error))
        return words


async def group(play: Play) -> None:
    """One question to a group of servers, and an update that goes from one to the next."""
    play.settle()
    folders = {}
    for name, version in (("web1", "2.4.1"), ("web2", "2.5.0"), ("web3", "2.4.1")):
        folders[name] = play.command(name, "myapp", MYAPP)
        (folders[name] / "version").write_text(version)
        play.paired(name, "web")
    agent = Agent(play)
    async with agent.client:
        await agent.client.list_tools()
        play.began = time.time()
        play.caption("One question to a whole group of servers")
        await asyncio.sleep(0.6)
        agent.asked("Which web servers still run the old version? Bring them up to date, one after the other.")
        await asyncio.sleep(3.0)
        await agent.call("machine_run", command="myapp --version", on=["label:web"])
        await asyncio.sleep(0.9)
        play.caption("Servers that say the same stand together")
        play.note("same")
        await asyncio.sleep(3.6)
        play.note("differ")
        agent.says("web1 and web3 are behind.")
        await asyncio.sleep(1.0)
        play.caption("The update goes from one to the next")
        await agent.call("machine_run", command="myapp update", on=["web1", "web3"], one_by_one=True)
        await asyncio.sleep(2.2)
        play.caption("And a last look at all of them")
        await agent.call("machine_run", command="myapp --version", on=["label:web"])
        await asyncio.sleep(0.6)
        play.note("same")
        await asyncio.sleep(0.8)
        agent.says("All three run 2.5.0 now. web1 and web3 still had 2.4.1, and web2 was up to date already.")
        await asyncio.sleep(4.4)
    for name, folder in folders.items():
        for line in (folder / "log").read_text().splitlines():
            began, ended, command, said = json.loads(line)
            play.note("said", began, where=name, text=f"$ {command}\n")
            play.note("said", ended, where=name, text=f"{said}\n")


class Maria:
    """The person in front of the laptop. Her hand is written down, and the program there feels it (stand_in.py)."""

    def __init__(self, play: Play, folder: Path, at: tuple[int, int]):
        self.play, self.at = play, at
        self.hand = (folder / "person").open("a", encoding="utf-8")

    async def move(self, x: int, y: int, seconds: float) -> None:
        (left, top), steps = self.at, round(seconds * 30)
        for step in range(1, steps + 1):
            part = step / steps
            part = part * part * (3 - 2 * part)
            bow = 120 * part * (1 - part)  # no hand goes straight
            self.at = round(left + (x - left) * part), round(top + (y - top) * part - bow)
            print(json.dumps(self.at), file=self.hand, flush=True)
            self.play.note("pointer", who="maria", to=self.at)
            await asyncio.sleep(seconds / steps)

    def press_stop(self) -> None:
        self.play.note("press")
        print("stop", file=self.hand, flush=True)


async def screen(play: Play) -> None:
    """The agent at a screen, and the person in front of it, who comes first."""
    play.settle()
    album = "Autumn in the Carpathians"
    before, after = album[:16], album[16:]  # it is typed in pieces of this length
    folder = play.folder / "laptop" / "screen"
    folder.mkdir(parents=True)
    shows = [("ask", ""), ("album", ""), ("album", before)]
    for number, picture in enumerate(await asyncio.to_thread(draw.desk, shows)):
        (folder / f"{number}.raw").write_bytes(picture)
    maria = Maria(play, folder, (1010, 610))
    play.paired("laptop", system="Windows 11")
    play.hub("screen", "laptop", "control")
    agent, laptop = Agent(play), {"on": ["laptop"]}
    async with agent.client:
        await agent.client.list_tools()
        play.began = time.time()
        play.note("pointer", who="", to=maria.at)
        play.note("screen", shows="ask")
        play.caption("Once you allow it, the agent sees a screen and uses it")
        await asyncio.sleep(0.6)
        agent.asked(
            f"The photo program on the laptop waits for an answer. Start the import, and call the album “{album}”."
        )
        await asyncio.sleep(3.4)
        seen = await agent.call("machine_screen", **laptop)
        await asyncio.sleep(2.6)
        agent.says("It asks about 214 photos. I press Import.")
        await asyncio.sleep(0.8)
        play.caption("It presses what no command can")
        steps = [{"tool": "click", "args": {"x": 440, "y": 465}}]
        shown = 'on=["laptop"], steps=[click(440, 465)]'
        seen = await agent.call("machine_control", shown, **laptop, steps=steps, observation_id=_picture(seen))
        await asyncio.sleep(2.4)
        steps = [{"tool": "click", "args": {"x": 620, "y": 385}}, {"tool": "type_text", "args": {"text": album}}]
        shown = f'on=["laptop"], steps=[click(620, 385), type_text("{album}")]'
        call = agent.call("machine_control", shown, **laptop, steps=steps, observation_id=_picture(seen))
        writing = asyncio.create_task(call)
        await asyncio.to_thread(_until_typed, folder / "log", 9)
        play.caption("But whoever sits there comes first")
        await maria.move(860, 330, 0.9)
        await writing
        await asyncio.sleep(4.2)
        agent.says("Somebody uses the laptop. I wait, and then write the rest.")
        await asyncio.sleep(1.2)
        going = asyncio.create_task(maria.move(1090, 60, 1.8))
        await asyncio.sleep(0.4)
        steps, shown = [{"tool": "type_text", "args": {"text": after}}], f'on=["laptop"], steps=[type_text("{after}")]'
        writing = asyncio.create_task(agent.call("machine_control", shown, **laptop, steps=steps))
        await going
        play.caption("And Stop ends it at once")
        await asyncio.sleep(0.3)
        maria.press_stop()
        await writing
        await asyncio.sleep(3.0)
        play.caption("After that, only you can allow it again")
        await asyncio.sleep(4.0)
    for line in (folder / "log").read_text(encoding="utf-8").splitlines():
        happened = json.loads(line)
        play.note(happened.pop("what"), happened.pop("at"), **happened)


def _until_typed(log: Path, letters: int) -> None:
    while log.read_text(encoding="utf-8").count('"key"') < letters:
        time.sleep(0.01)


def _picture(words: str) -> str:
    """The number of the picture that came with these words."""
    return re.search(r"obs_\d+", words)[0]


# All of it ----------------------------------------------------------------------------------------------
SCENES = {"pair": pair, "group": group, "screen": screen}


def played(name: str) -> dict:
    random.seed(name)  # so that who types has the same hand each time
    folder = Path(tempfile.mkdtemp(prefix="clip-"))
    play = Play(folder)
    try:
        playing = SCENES[name](play)
        if playing is not None:
            asyncio.run(playing)
        length = round(time.time() - play.began, 3)
    finally:
        play.close()
        while folder.exists():  # the hub needs a moment to end
            time.sleep(0.2)
            shutil.rmtree(folder, ignore_errors=True)
    return {"scene": name, "length": length, "events": sorted(play.events, key=lambda one: one["at"])}


def main(arguments: list[str]) -> None:
    again = "--redraw" in arguments
    for name in [one for one in arguments if one != "--redraw"] or SCENES:
        kept, clip = ROOT / "out" / "clips" / f"{name}.json", ROOT / "docs" / "media" / f"{name}.webp"
        if not again:
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_text(json.dumps(played(name), indent=1, ensure_ascii=False), encoding="utf-8")
        was = json.loads(kept.read_text(encoding="utf-8"))
        draw.clip(was, clip)
        print(f"{clip.relative_to(ROOT)}: {was['length']:.1f} s, {clip.stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    main(sys.argv[1:])
