"""One of the two programs on a computer that is made up. What it does and says is its own. Replaced is only what would
tell of the computer that records: its name, user, system and networks, its screen, and the terminal, a pipe here.

    python stand_in.py PORT NAME USER SYSTEM machine-pilot-device --screen look
"""

import json
import sys
import threading
import time
from pathlib import Path

import machine_pilot_device as device

WIDE, HIGH = 1280, 720


class Near(device.Shout):
    """Looks for a hub on this computer alone: no question goes out to a network."""

    def __init__(self, places, port, everywhere=True):
        super().__init__([("127.0.0.1", port)], port, everywhere=False)


class Screen(device.Screen):
    """The helper at the screen is this file, and there it finds a screen that is made up."""

    _look_for_it = staticmethod(lambda: "")

    def __init__(self, folder, program):
        super().__init__(folder, lambda: __file__)


class Desk(device.Desktop):
    """A screen that is drawn (look.html), with one program on it, which shows three pictures: a question, after a click
    a field, and that with letters in it. What the mouse and the keys do is written down."""

    def __init__(self, folder: Path):
        self.folder, self.log = folder, (folder / "log").open("a", encoding="utf-8")
        self.shown, self.at, self.person = 0, (1010, 610), 0.0
        self.stopped = threading.Event()
        threading.Thread(target=self._heed, daemon=True).start()

    def note(self, what: str, **more) -> None:
        print(json.dumps({"at": time.time(), "what": what, **more}), file=self.log, flush=True)

    def _heed(self) -> None:
        """The person in front of it: where the mouse is now, or that Stop was pressed."""
        with (self.folder / "person").open(encoding="utf-8") as person:
            while True:
                line = person.readline()
                if not line:
                    time.sleep(0.01)
                elif line == "stop\n":
                    self.stopped.set()
                else:
                    self.at, self.person = tuple(json.loads(line)), time.monotonic()

    def monitors(self):
        return [(0, 0, WIDE, HIGH)]

    def windows(self):
        behind = device.Window("win:0x10010", "", "explorer.exe", (0, 0, WIDE, HIGH), 1, part="desktop")
        return [device.Window("win:0x20a4c", "Photos", "photos.exe", (190, 105, 900, 500), 2, front=True), behind]

    def grab(self, area, width, height):
        raw, size = (self.folder / f"{self.shown}.raw").read_bytes(), (WIDE, HIGH)
        return raw if (width, height) == size else device.resized(raw, 4 * WIDE, size, (width, height))

    def pointer(self):
        return self.at

    def used(self):
        return self.person

    def move(self, x, y):
        self.at = (x, y)
        self.note("pointer", who="agent", to=[x, y])

    def button(self, name, down):
        if down:
            self.note("press")
        elif not self.shown:
            self.shown = 1
            self.note("screen", shows="album")

    def write(self, text):
        for letter in text:
            time.sleep(0.055)
            self.note("key", text=letter)
        self.shown = 2


class Sign(device.TkSign):
    """The words on it, and when it comes and goes, are the program's. Here they are written down."""

    def __init__(self, desk: Desk):
        super().__init__()
        self.desk = desk

    def _say(self, text, colour, seconds):
        self.desk.note("sign", text=text, colour=colour, button=seconds == device.SIGN_STAYS)
        return True

    def make_way(self, places):
        pass

    def run(self):
        while not self._closed.wait(0.01):
            if self.desk.stopped.is_set():
                self.desk.stopped.clear()
                self.pressed()
        self.desk.note("sign", text="")


def main(*arguments: str) -> int:
    if arguments[0] == "_screen":
        desk = Desk(Path(arguments[1]).parents[1] / "screen")
        device.this_desktop = lambda: (desk, Sign(desk))
        return device.main(list(arguments))
    port, name, user, system, program, *rest = arguments
    device.DEFAULT_PORT = int(port)  # so both programs speak as they do at the usual one
    device.Shout, device.Screen, device.own_addresses = Near, Screen, list
    device.socket.gethostname = lambda: name
    device._user, device._system = lambda: user, lambda: (system.split()[0], system)
    device._how_started = lambda: f"uvx {device.PROGRAM}"
    device.Person.present = lambda self: True
    if program == device.PROGRAM:
        return device.main(rest)
    from machine_pilot import cli

    return cli.main(rest)


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
