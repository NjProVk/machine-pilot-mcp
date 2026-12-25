"""The screen, the mouse and the keyboard of the computer that runs this, with a window of its own to try them on.

For half a minute nobody else can use that computer, so it is only done when somebody says so: MACHINE_PILOT_LIVE=1. A
desktop on Windows or X11 is needed, and tkinter. An X server without a screen, such as Xvfb, will do."""

import json
import os
import subprocess
import sys
import threading
import time

import machine_pilot_device as device
import pytest
from helpers import eventually

pytestmark = pytest.mark.skipif(os.environ.get("MACHINE_PILOT_LIVE") != "1", reason="it takes the mouse: see above")

TARGET = """
import json, os, sys, tkinter as tk
path, log = sys.argv[1], {"events": [], "pressed": 0}
root = tk.Tk(); root.title("a window to try things on"); root.geometry("700x460+200+160")
button = tk.Button(root, text="Press", command=lambda: log.update(pressed=log["pressed"] + 1)); button.pack(fill="x")
text = tk.Text(root, height=8, undo=True); text.pack(fill="x")
canvas = tk.Canvas(root, background="#dfe8ff", height=100); canvas.pack(fill="x")
box = tk.Listbox(root); box.pack(fill="both", expand=True)
for number in range(300): box.insert("end", "entry %d" % number)
def note(kind): return lambda event: log["events"].append([kind, event.x_root, event.y_root])
for name, kind in (("<Button-1>", "down"), ("<ButtonRelease-1>", "up"), ("<Double-Button-1>", "double"),
                   ("<Button-3>", "right"), ("<B1-Motion>", "drag")):
    canvas.bind(name, note(kind), add="+")
def write():
    log["text"], log["top"] = text.get("1.0", "end-1c"), box.nearest(0)
    log["places"] = {name: [one.winfo_rootx(), one.winfo_rooty(), one.winfo_width(), one.winfo_height()]
                     for name, one in (("button", button), ("text", text), ("canvas", canvas), ("list", box))}
    with open(path + ".new", "w", encoding="utf-8") as stream: json.dump(log, stream)
    os.replace(path + ".new", path)
def tell(): write(); root.after(50, tell)
# At once after whatever is done here: timers stand still while the clock of a system is set back.
for name in ("<ButtonPress>", "<ButtonRelease>", "<B1-Motion>", "<KeyRelease>", "<MouseWheel>"):
    root.bind_all(name, lambda event: root.after_idle(write), add="+")
root.after(100, tell); root.after(120000, root.destroy); root.lift(); root.focus_force(); root.mainloop()
"""


class Window:
    def __init__(self, folder):
        self.path = folder / "window.json"
        self.process = subprocess.Popen([sys.executable, "-c", TARGET, str(self.path)])
        assert eventually(lambda: self.now().get("places"))
        time.sleep(0.5)

    def now(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def middle(self, name):
        left, top, width, height = self.now()["places"][name]
        return {"x": left + width // 2, "y": top + height // 2}

    def events(self):
        time.sleep(0.4)
        return self.now()["events"]


@pytest.fixture
def window(tmp_path):
    made = Window(tmp_path)
    yield made
    made.process.kill()
    made.process.wait(10)


@pytest.fixture
def screen(tmp_path):
    made = device.Screen(device.make_private(tmp_path / "device"), lambda: os.path.abspath(device.__file__))
    yield made
    made.close()


def ask(screen, *steps, grant="grant-live", **params):
    method = "screen/act" if steps else "screen/look"
    more = {"steps": list(steps)} if steps else {}
    return screen.ask(method, dict(params, grant=grant, by="A test on this computer", **more))


def test_it_is_seen_with_its_windows(screen, window):
    assert screen.state() == {"can": "control", "reason": "", "words": ""}
    seen = ask(screen)
    ours = next(one for one in seen["windows"] if one["title"] == "a window to try things on")
    button = window.middle("button")
    assert device._within(tuple(ours["area"]), button["x"], button["y"]) and not seen["blank"]
    alone = ask(screen, window_id=ours["id"])
    assert alone["area"][2:] == ours["area"][2:] and alone["type"] in ("image/png", "image/jpeg")
    seconds = time.monotonic()
    ask(screen)
    assert time.monotonic() - seconds < 1.5


def test_the_mouse(screen, window):
    canvas = window.middle("canvas")
    assert ask(screen, dict(canvas, tool="click"))["done"] == 1
    assert window.events() == [["down", canvas["x"], canvas["y"]], ["up", canvas["x"], canvas["y"]]]
    ask(screen, dict(canvas, tool="click", count=2), dict(canvas, tool="click", button="right"))
    kinds = [kind for kind, _, _ in window.events()]
    assert kinds.count("double") == 1 and kinds[-1] == "right"
    before = len(kinds)
    x, y = canvas["x"], canvas["y"]
    ask(screen, {"tool": "drag", "start_x": x - 50, "start_y": y, "end_x": x + 60, "end_y": y + 10})
    drawn = window.events()[before:]
    assert drawn[0] == ["down", x - 50, y] and drawn[-1] == ["up", x + 60, y + 10] and len(drawn) > 10
    ask(screen, dict(window.middle("list"), tool="scroll", dy=3))
    assert eventually(lambda: window.now()["top"] > 0, 3)
    ask(screen, dict(window.middle("button"), tool="click"))
    assert eventually(lambda: window.now()["pressed"] == 1, 3)


def test_the_keyboard(screen, window):
    # The tkinter of some Pythons takes nothing but ASCII on X11, whoever types.
    text = "Hello%s!\nsecond line\twith a tab ~\"'\\" % (", Привет, ünï, 漢字 🎄" if os.name == "nt" else "")
    done = ask(screen, dict(window.middle("text"), tool="click"), {"tool": "type_text", "text": text})
    assert done["done"] == 2 and eventually(lambda: window.now()["text"] == text, 5), repr(window.now()["text"])
    keys = {
        "tool": "press_keys",
        "keys": [["ctrl", "a"], ["delete"]] if os.name == "nt" else [["ctrl", "/"], ["delete"]],
    }
    ask(screen, keys, {"tool": "type_text", "text": "new"})
    assert eventually(lambda: window.now()["text"] == "new", 5), window.now()["text"]


def test_somebody_else_moves_the_mouse(screen, window):
    # A second hand on the same mouse, which does not carry the mark of the first.
    code = "import sys, time; sys.path.insert(0, sys.argv[1]); import machine_pilot_device as d; d.OWN_EVENT = 0; "
    code += (
        "one = d.this_desktop()[0]; time.sleep(1.0); [(one.move(300 + n, 400), time.sleep(0.02)) for n in range(40)]"
    )
    ask(screen, dict(window.middle("text"), tool="click"))
    other = subprocess.Popen([sys.executable, "-c", code, os.path.dirname(os.path.abspath(device.__file__))])
    done = ask(screen, {"tool": "type_text", "text": "x\n" * 5000})
    assert done["why"] == "person" and 0 < done["typed"] < 10000
    other.wait(10)


def test_the_button_on_the_sign(screen, tmp_path):
    ask(screen)
    if sys.platform == "win32":
        user, rect = device._user32(), device.wintypes.RECT()
        sign = user.FindWindowExW(None, None, "MachinePilotSign", None)
        assert sign and user.GetWindowRect(sign, device.ctypes.byref(rect))
        place = rect.right - 30, rect.top + 15
    else:
        server = device.XServer()
        tops = [server.place(one) for one in server.children(server.root)[1] if server.shown(one) == (True, True)]
        left, top, width, height = next(area for area in tops if area and area[3] == 32)
        place = left + width - 30, top + height // 2

    def press():
        device.OWN_EVENT = 0
        desktop = device.this_desktop()[0]
        desktop.move(*place)
        desktop.button("left", True)
        desktop.button("left", False)

    pressing = threading.Thread(target=press)
    pressing.start()
    pressing.join(10)
    assert eventually(lambda: device.stopped_grants(screen.folder) == ["grant-live"], 5)
    with pytest.raises(device.RpcError) as told:
        ask(screen)
    assert told.value.code == device.SCREEN_STOPPED
    assert ask(screen, grant="grant-anew")["width"] > 0
