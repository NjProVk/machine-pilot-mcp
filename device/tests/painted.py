"""A desktop that is only made up, and the helper at work on it: no test looks at the screen of whoever runs it."""

import os
import threading
import time

import machine_pilot_device as device

Screen = device.Screen  # a test may put a seat in its place


class Painted(device.Desktop):
    """Each program has a colour of its own, and all that is done with the mouse and the keys is written down."""

    def __init__(self):
        self.screens, self.shown, self.done = [(0, 0, 1920, 1080)], [], []
        self.at, self.person, self.problem, self.admins = (5, 5), 0.0, None, set()
        self.colours = {}
        self.meanwhile = {}  # by the number of what is done: something that happens just then
        self.noise = False
        self.window("a", "Notes", (100, 100, 800, 600), front=True)
        self.window("b", "Mail", (600, 400, 900, 600))
        self.window("desk", "", (0, 0, 1920, 1080), part="desktop")

    def window(self, identifier, title, area, front=False, part="", process=None):
        for one in self.shown if front else []:
            one.front = False
        number = process or len(self.shown) + 10
        made = device.Window(identifier, title, "%s.exe" % identifier, area, number, front, part)
        self.shown.insert(0 if front else len([one for one in self.shown if not one.part]), made)
        return made

    def trouble(self):
        return self.problem

    def monitors(self):
        return self.screens

    def windows(self):
        return list(self.shown)

    def grab(self, area, width, height):
        if self.noise:
            return os.urandom(width * height * 4)
        colour = b"\x10\x20\x30\x00"
        for one in reversed(self.shown):
            if device._shared(one.area, area):
                colour = bytes([len(one.id), one.area[0] % 256, one.area[1] % 256, 0])
        half = width // 2
        return (colour * half + b"\xff\xff\xff\x00" * (width - half)) * height

    def pointer(self):
        return self.at

    def used(self):
        return self.person

    def twice(self):
        return 0.2

    def _do(self, *what):
        self.done.append(what)
        happens = self.meanwhile.pop(len(self.done), None)
        if happens:
            happens()

    def move(self, x, y):
        self.at = (x, y)
        self._do("move", x, y)

    def button(self, name, down):
        self._do("down" if down else "up", name)

    def wheel(self, across, down):
        self._do("wheel", across, down)

    def keys(self, names, down):
        self._do("press" if down else "release", *names)

    def write(self, text):
        self._do("write", text)

    def protected(self, window):
        return window.id in self.admins

    def arrange(self, window, action):
        self._do(action, window.id)
        if action == "activate":
            for one in self.shown:
                one.front = one.id == window.id
        return window.id != "stubborn"

    def uses_it(self):
        """The person takes the mouse."""
        self.person = time.monotonic()

    @property
    def typed(self):
        return "".join(what[1] for what in self.done if what[0] == "write")

    def held(self):
        """What is down and was never let go."""
        down = []
        for what, *names in self.done:
            for name in names:
                if what in ("down", "press"):
                    down.append(name)
                elif what in ("up", "release") and name in down:
                    down.remove(name)
        return down


class Board(device.Sign):
    """A sign that nobody has to look at."""

    def __init__(self, works=True):
        super().__init__()
        self.works, self.says, self.moved = works, [], []

    def show(self, who, right):
        self.says.append((who, right))
        return self.works

    def hide(self):
        self.says.append("hidden")

    def ended(self, who):
        self.says.append((who, "ended"))

    def make_way(self, places):
        self.moved += places


class Seat:
    """The helper on a desktop that is made up, in this process, and the program's way to it."""

    def __init__(self, folder, desktop=None, sign=None):
        self.folder = device.make_private(folder)
        self.desktop, self.sign = desktop or Painted(), sign or Board()
        self.operators, self.threads = [], []
        self.screen = Screen(self.folder, lambda: "")
        self.screen._start = self._start
        self.screen._look_for_it = lambda: self.desktop.missing

    def _start(self):
        if self.desktop.problem is not None and self.desktop.problem.reason == "nobody":
            raise self.desktop.problem
        self.sign._closed.clear()
        asks, helpers_end = os.pipe()
        answers, ours = os.pipe()
        link = device.Pipes(asks, ours, "the program")
        operator = device.Operator(link, self.desktop, self.sign, self.folder)

        def run():
            link.notify("ready", pid=0)
            operator.run()
            os.close(ours)

        self.operators.append(operator)
        self.threads.append(threading.Thread(target=run, daemon=True))
        self.threads[-1].start()
        return device.Helper(answers, helpers_end)

    def look(self, grant="grant-aaaa", **params):
        return self.screen.ask("screen/look", dict(params, grant=grant, by="An agent on DESK"))

    def act(self, *steps, **params):
        given = dict({"grant": "grant-aaaa", "by": "An agent on DESK"}, **params)
        return self.screen.ask("screen/act", dict(given, steps=list(steps)))

    def close(self):
        self.screen.close()
        for thread in self.threads:
            thread.join(10)
            assert not thread.is_alive()
