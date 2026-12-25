"""Looking at a screen and using a mouse and a keyboard, on a desktop that is only made up. What each system does itself
is in test_screen_live.py, for whoever has a screen to give away for a minute."""

import base64
import json
import os
import struct
import sys
import threading
import time
import zlib

import machine_pilot_device as device
import pytest
from helpers import eventually
from painted import Board, Painted, Seat
from people import Running


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(device, "QUIET", 0.3)
    monkeypatch.setattr(device, "QUIET_WAIT", 1.0)


@pytest.fixture
def seat(tmp_path):
    made = Seat(tmp_path / "device")
    yield made
    made.close()


def pixels(data):
    """Size and pixels of a PNG as this program makes them."""
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    parts, place = {}, 8
    while place < len(data):
        (size,), name = struct.unpack_from(">I", data, place), data[place + 4 : place + 8]
        body = data[place + 8 : place + 8 + size]
        assert struct.unpack_from(">I", data, place + 8 + size)[0] == zlib.crc32(name + body)
        parts[name], place = body, place + 12 + size
    width, height, depth, colour = struct.unpack_from(">IIBB", parts[b"IHDR"])
    assert (depth, colour) == (8, 2) and b"IEND" in parts
    rows, line = zlib.decompress(parts[b"IDAT"]), width * 3 + 1
    assert len(rows) == line * height and not any(rows[place] for place in range(0, len(rows), line))
    return width, height, b"".join(rows[place + 1 : place + line] for place in range(0, len(rows), line))


def refused(call, *arguments, **options):
    with pytest.raises(device.RpcError) as told:
        call(*arguments, **options)
    return told.value.code, told.value.reason


def click(x, y, **more):
    return dict({"tool": "click", "x": x, "y": y}, **more)


# Pictures -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("size", "how", "shown"),
    [
        ((1920, 1080), {}, (1280, 720)),
        ((3840, 2160), {}, (1280, 720)),
        ((1080, 1920), {}, (720, 1280)),
        ((800, 600), {}, (800, 600)),  # never larger than it is, unless somebody has chosen the part
        ((3840, 2160), {"scale": 0.5}, (1920, 1080)),
        ((300, 200), {"part": True}, (900, 600)),
        ((20, 10), {"part": True}, (80, 40)),
        ((1400, 700), {"part": True}, (1400, 700)),
        ((3000, 2000), {"part": True}, (1313, 876)),
        ((1, 1), {}, (1, 1)),
    ],
)
def test_the_size_of_a_picture(size, how, shown):
    assert device.picture_size(*size, **how) == shown


def test_a_png_has_every_pixel():
    raw = bytes(range(240)) + os.urandom(240)
    width, height, found = pixels(device.png(10, 12, device._rgb(raw)))
    assert (width, height) == (10, 12)
    assert found == b"".join(bytes([raw[at + 2], raw[at + 1], raw[at]]) for at in range(0, len(raw), 4))


def test_a_look_at_the_monitor_in_use(seat):
    seat.desktop.screens = [(0, 0, 1920, 1080), (-1600, 0, 1600, 900)]
    seen = seat.look()
    width, height, _ = pixels(base64.b64decode(seen["data"]))
    assert (seen["type"], width, height) == ("image/png", 1280, 720) == ("image/png", seen["width"], seen["height"])
    assert seen["area"] == [0, 0, 1920, 1080] and seen["monitors"] == [[0, 0, 1920, 1080], [-1600, 0, 1600, 900]]
    assert [(one["id"], one["front"]) for one in seen["windows"]] == [("a", True), ("b", False), ("desk", False)]
    assert seen["pointer"] == [5, 5] and not seen["blank"] and abs(seen["at"] - time.time()) < 60
    assert seat.sign.says == [("An agent on DESK", "look")]
    seat.desktop.window("c", "Chat", (-1500, 10, 200, 200), front=True)
    assert seat.look()["area"] == [-1600, 0, 1600, 900]


@pytest.mark.parametrize(
    ("what", "area"),
    [
        ({"monitor": 1}, [-1600, 0, 1600, 900]),
        ({"monitor": "all"}, [-1600, 0, 3520, 1080]),
        ({"window_id": "b"}, [600, 400, 900, 600]),
        ({"area": [1800, 1000, 500, 500]}, [1800, 1000, 120, 80]),
        ({"area": [-100, 50, 200, 10]}, [-100, 50, 200, 10]),
    ],
)
def test_a_look_at_something_else(seat, what, area):
    seat.desktop.screens = [(0, 0, 1920, 1080), (-1600, 0, 1600, 900)]
    assert seat.look(**what)["area"] == area


@pytest.mark.parametrize(
    ("what", "code"),
    [
        ({"monitor": 1}, device.INVALID_PARAMS),
        ({"monitor": True}, device.INVALID_PARAMS),
        ({"monitor": "left"}, device.INVALID_PARAMS),
        ({"area": [5000, 0, 10, 10]}, device.INVALID_PARAMS),
        ({"area": [0, 0, 10]}, device.INVALID_PARAMS),
        ({"area": ["0", 0, 10, 10]}, device.INVALID_PARAMS),
        ({"window_id": "z"}, device.NO_SCREEN),
        ({"scale": "large"}, device.INVALID_PARAMS),
        ({"grant": ""}, device.INVALID_PARAMS),
        ({"grant": None}, device.INVALID_PARAMS),
    ],
)
def test_a_look_at_nothing_is_an_error(seat, what, code):
    assert refused(seat.look, **what)[0] == code
    assert seat.look()["width"] == 1280  # and the next one is a look again


def test_a_picture_fits_into_a_message_whatever_is_on_the_screen(seat):
    seat.desktop.noise = True
    seen = seat.look(scale=1.0)
    assert len(base64.b64decode(seen["data"])) <= device.PICTURE_BYTES
    assert seen["width"] / seen["height"] == pytest.approx(1920 / 1080, rel=0.01) and seen["area"] == [0, 0, 1920, 1080]


def test_the_shorter_of_two_kinds_is_taken(seat):
    seat.desktop.jpeg = lambda width, height, raw, quality: b"\xff\xd8\xff" + bytes(40)
    assert seat.look()["type"] == "image/jpeg"
    seat.desktop.jpeg = lambda width, height, raw, quality: b"\xff\xd8\xff" + bytes(3000000)
    assert seat.look()["type"] == "image/png"


def test_a_screen_of_one_colour_is_told_apart(seat):
    seat.desktop.grab = lambda area, width, height: b"\0\0\0\0" * (width * height)
    assert seat.look()["blank"] is True


# Steps --------------------------------------------------------------------------------------------------
def test_a_click_and_what_belongs_to_it(seat):
    done = seat.act(click(200, 300), click(900, 500, button="right", modifiers=["ctrl", "shift"]))
    assert done["done"] == 2 and done["why"] == "" and "picture" not in done
    assert seat.desktop.done == [
        ("move", 200, 300),
        ("down", "left"),
        ("up", "left"),
        ("move", 900, 500),
        ("press", "ctrl"),
        ("press", "shift"),
        ("down", "right"),
        ("up", "right"),
        ("release", "shift"),
        ("release", "ctrl"),
    ]
    assert seat.sign.says == [("An agent on DESK", "control")] and (200, 300) in seat.sign.moved


def test_two_clicks_are_no_double_click(seat, monkeypatch):
    times = []
    monkeypatch.setattr(seat.desktop, "twice", lambda: 1.5)  # a slow computer takes its time between two presses
    seat.desktop.button = lambda name, down: times.append(time.monotonic()) if down else None
    seat.act(click(200, 300, count=2))
    assert times[1] - times[0] < seat.desktop.twice()
    del times[:]
    seat.act(click(200, 300), click(201, 299))
    assert times[1] - times[0] > seat.desktop.twice()


def test_a_drag_goes_all_the_way(seat):
    seat.act({"tool": "drag", "start_x": 200, "start_y": 300, "end_x": 500, "end_y": 200})
    done = seat.desktop.done
    assert done[:2] == [("move", 200, 300), ("down", "left")] and done[-2:] == [("move", 500, 200), ("up", "left")]
    way = [what[1] for what in done if what[0] == "move"]
    assert len(way) > 10 and way == sorted(way)


def test_the_wheel_turns_notch_by_notch(seat):
    seat.act({"tool": "scroll", "x": 200, "y": 300, "dy": -2, "dx": 1}, {"tool": "scroll", "dy": 1})
    assert seat.desktop.done == [
        ("move", 200, 300),
        ("wheel", 0, -1),
        ("wheel", 0, -1),
        ("wheel", 1, 0),
        ("wheel", 0, 1),
    ]


@pytest.mark.parametrize("newline", ["enter", "shift+enter"])
def test_text_is_typed_as_it_is(seat, newline):
    text = "Привет, 漢字 🎄!\r\nsecond\tline that is longer than one piece\x07\n"
    done = seat.act({"tool": "type_text", "text": text, "newline": newline})
    assert done["done"] == 1 and done["typed"] == 0
    assert seat.desktop.typed == "Привет, 漢字 🎄!secondline that is longer than one piece"
    presses = [what[1:] for what in seat.desktop.done if what[0] == "press"]
    assert presses == [tuple(newline.split("+")), ("tab",), tuple(newline.split("+"))] and not seat.desktop.held()


def test_shortcuts_and_their_repeats(seat):
    seat.act({"tool": "press_keys", "keys": [["ctrl", "a"], ["delete"]], "repeat": 2})
    presses = [what[1:] for what in seat.desktop.done if what[0] == "press"]
    assert presses == [("ctrl", "a"), ("delete",)] * 2 and not seat.desktop.held()


def test_keys_go_to_the_window_that_is_meant(seat):
    done = seat.act({"tool": "type_text", "text": "hello", "window_id": "b"}, {"tool": "press_keys", "keys": [["a"]]})
    assert done["done"] == 2 and seat.desktop.done[0] == ("activate", "b") and seat.desktop.typed == "hello"
    seat.desktop.window("stubborn", "Stubborn", (0, 0, 10, 10))
    done = seat.act({"tool": "type_text", "text": "hello", "window_id": "stubborn"})
    assert (done["done"], done["why"], done["words"]) == (0, "focus", "Stubborn") and seat.desktop.typed == "hello"
    assert seat.act({"tool": "window_control", "window_id": "b", "action": "maximize"})["done"] == 1
    assert seat.act({"tool": "window_control", "window_id": "gone"})["why"] == "changed"


def test_the_picture_afterwards_shows_where_something_was_done(seat):
    seat.desktop.screens = [(0, 0, 1920, 1080), (1920, 0, 1000, 1000)]
    assert seat.act(click(2000, 100), look=True)["picture"]["area"] == [1920, 0, 1000, 1000]


@pytest.mark.parametrize(
    "steps",
    [
        [],
        "click",
        [{"tool": "jump"}],
        [{}],
        [5],
        [click(1.5, 2)],
        [click(None, 2)],
        [click(True, 2)],
        [click(1, 1, button="fourth")],
        [click(1, 1, count=4)],
        [click(1, 1, modifiers=["enter"])],
        [click(1, 1, seen=[["a", 1]])],
        [{"tool": "drag", "start_x": 1, "start_y": 1}],
        [{"tool": "scroll", "dy": 1000}],
        [{"tool": "type_text", "text": ""}],
        [{"tool": "type_text", "text": "x" * (device.MAX_TYPED + 1)}],
        [{"tool": "type_text", "text": "x", "newline": "none"}],
        [{"tool": "press_keys", "keys": ["ctrl+a"]}],
        [{"tool": "press_keys", "keys": [["any"]]}],
        [{"tool": "pause"}],
        [{"tool": "pause", "ms": 60000}],
        [{"tool": "window_control", "action": "minimize"}],
        [{"tool": "window_control", "window_id": "a", "action": "close"}],
        [{"tool": "pause", "ms": 1}] * (device.MAX_STEPS + 1),
        [click(200, 300), {"tool": "jump"}],
    ],
)
def test_a_wrong_step_is_told_before_the_first_is_done(seat, steps):
    with pytest.raises(device.RpcError) as told:
        seat.screen.ask("screen/act", {"grant": "grant-aaaa", "by": "x", "steps": steps})
    assert told.value.code == device.INVALID_PARAMS and not seat.desktop.done and not seat.sign.says


# What ends them early -------------------------------------------------------------------------------------
LONG = {"tool": "type_text", "text": "x" * 4000}


def test_a_window_that_has_gone_and_left_nothing_takes_no_click(seat):
    seen = [["a", 100, 100, 800, 600, 10]]
    seat.desktop.shown.clear()
    done = seat.act({"tool": "click", "x": 150, "y": 150, "seen": seen})
    assert (done["done"], done["why"]) == (0, "changed") and not seat.desktop.done
    assert seat.act({"tool": "click", "x": 150, "y": 150, "seen": []})["done"] == 1  # nothing was there before either


def test_a_picture_that_is_much_too_large_does_not_take_long(seat):
    seat.desktop.noise = True
    sizes, grab = [], seat.desktop.grab
    seat.desktop.grab = lambda area, width, height: (sizes.append((width, height)), grab(area, width, height))[1]
    seen = seat.look(scale=1.0)
    assert len(sizes) <= 3 and sizes[0] == (1920, 1080), sizes
    data = device.base64.b64decode(seen["data"])
    assert 500000 < len(data) <= device.PICTURE_BYTES and (seen["width"], seen["height"]) == sizes[-1]


def test_the_person_comes_first(seat):
    seat.desktop.meanwhile[5] = seat.desktop.uses_it
    done = seat.act(click(200, 300), LONG, click(200, 300), look=True)
    assert (done["done"], done["why"]) == (1, "person") and 0 < done["typed"] < 100 and done["picture"]["width"] == 1280
    # They go on for a while: nothing is done meanwhile, and that is said.
    going_on = threading.Event()

    def person():
        while not going_on.wait(0.05):
            seat.desktop.uses_it()

    using = Running(person)
    assert eventually(lambda: time.monotonic() - seat.desktop.person < 0.05)
    count, began = len(seat.desktop.done), time.monotonic()
    done = seat.act(click(200, 300))
    assert (done["done"], done["why"]) == (0, "person") and len(seat.desktop.done) == count
    assert 0.9 < time.monotonic() - began < 5
    going_on.set()
    using.end()
    assert seat.act(click(200, 300))["done"] == 1  # after a little quiet
    assert time.monotonic() - seat.desktop.person >= 0.3


def test_whatever_is_held_down_is_let_go(seat):
    seat.desktop.meanwhile[8] = seat.desktop.uses_it
    drag = {"tool": "drag", "start_x": 200, "start_y": 300, "end_x": 500, "end_y": 200, "modifiers": ["shift", "alt"]}
    assert seat.act(drag)["why"] == "person"
    assert ("down", "left") in seat.desktop.done and not seat.desktop.held()


def test_a_click_goes_to_what_was_seen_or_nowhere(seat):
    a = seat.desktop.shown[0]
    seen = [["a", *a.area, a.process], ["desk", 0, 0, 1920, 1080, 10]]
    assert seat.act(click(200, 300, seen=seen))["done"] == 1
    a.area = (110, 100, 800, 600)
    assert seat.act(click(200, 300, seen=seen))["why"] == "changed"
    assert seat.act(click(200, 300))["done"] == 1  # whoever does not mind
    a.area = (100, 100, 800, 600)
    news = seat.desktop.window("news", "A message for you", (150, 250, 300, 100), front=True)
    done = seat.act(click(200, 300, seen=seen))
    assert (done["why"], done["words"]) == ("changed", "A message for you") and done["done"] == 0
    # What lay on top is gone, and something else takes the click now.
    before = [["news", *news.area, news.process], *seen]
    seat.desktop.shown.remove(news)
    assert seat.act(click(200, 300, seen=before))["why"] == "changed"


def test_a_menu_that_the_first_click_has_opened_is_no_surprise(seat):
    a = seat.desktop.shown[0]
    seen = [["a", *a.area, a.process]]

    def opens(process):
        return lambda: seat.desktop.window("menu", "", (150, 250, 300, 100), front=True, process=process)

    seat.desktop.meanwhile[3] = opens(a.process)
    assert seat.act(click(120, 120, seen=seen), click(200, 300, seen=seen))["done"] == 2
    seat.desktop.shown = [one for one in seat.desktop.shown if one.id != "menu"]
    seat.desktop.meanwhile[len(seat.desktop.done) + 3] = opens(99)
    done = seat.act(click(120, 120, seen=seen), click(200, 300, seen=seen))
    assert (done["done"], done["why"]) == (1, "changed")


def test_text_does_not_go_on_into_another_window(seat):
    seat.desktop.meanwhile[4] = lambda: seat.desktop.window("chat", "Chat", (0, 0, 500, 500), front=True)
    done = seat.act(LONG)
    assert (done["why"], done["words"], done["typed"]) == ("focus", "Chat", 64) and len(seat.desktop.typed) == 64


def test_a_window_with_more_rights_is_told_and_not_tried(seat):
    seat.desktop.admins.add("a")
    for step in (click(200, 300), {"tool": "type_text", "text": "x"}):
        assert seat.act(step)["why"] == "protected" and not [what for what in seat.desktop.done if what[0] != "move"]


def test_steps_have_an_end(seat, monkeypatch):
    monkeypatch.setattr(device, "STEPS_SECONDS", 0.3)
    done = seat.act({"tool": "pause", "ms": 200}, {"tool": "pause", "ms": 5000})
    assert (done["done"], done["why"]) == (1, "time")


def test_the_hub_can_end_them(seat):
    going = Running(lambda: seat.act({"tool": "pause", "ms": 9000}, look=True))
    assert eventually(lambda: seat.sign.says)
    time.sleep(0.2)
    began = time.monotonic()
    seat.screen.hush()
    done = going.end().value
    assert done["why"] == "ended" and "picture" not in done and time.monotonic() - began < 2
    assert seat.sign.says[-1] == "hidden" and seat.act(click(200, 300))["done"] == 1


def test_a_screen_that_is_locked_meanwhile(seat):
    locked = device.no_screen("locked", "the screen is locked")
    seat.desktop.problem = locked
    assert refused(seat.look) == (device.NO_SCREEN, "locked") and not seat.sign.says
    seat.desktop.problem = None

    def locks():
        seat.desktop.problem = locked
        raise locked

    seat.desktop.meanwhile[2] = locks
    done = seat.act(click(200, 300), click(200, 300), look=True)
    assert (done["done"], done["why"], done["reason"]) == (0, "screen", "locked") and "picture" not in done


def test_nobody_is_there(seat):
    seat.desktop.problem = device.no_screen("nobody", "nobody is signed in at the screen")
    assert refused(seat.look) == (device.NO_SCREEN, "nobody") and not seat.operators
    seat.desktop.problem = None
    assert seat.look()["width"] == 1280


def test_a_desktop_that_can_only_be_seen(seat):
    seat.desktop.missing = "this needs a tool that is not here"
    assert seat.screen.state() == {"can": "look", "reason": "tools", "words": "this needs a tool that is not here"}
    assert refused(seat.act, click(200, 300)) == (device.NO_SCREEN, "tools") and seat.look()["width"] == 1280


# The person says stop -------------------------------------------------------------------------------------
def test_stop_holds_until_the_user_of_the_hub_allows_it_anew(seat, tmp_path):
    going = Running(lambda: seat.act({"tool": "pause", "ms": 9000}, look=True))
    assert eventually(lambda: seat.sign.says)
    time.sleep(0.1)
    began = time.monotonic()
    seat.sign.pressed()
    done = going.end().value
    assert done["why"] == "stopped" and "picture" not in done and time.monotonic() - began < 2
    assert seat.sign.says[-1] == ("An agent on DESK", "ended")
    assert refused(seat.look)[0] == device.SCREEN_STOPPED == refused(seat.act, click(1, 1))[0]
    journal = (seat.folder / "journal.log").read_text(encoding="utf-8")
    assert '"stop"' in journal and "An agent on DESK" in journal
    # Another program in the same account, as ssh starts one for each connection, holds to it as well.
    other = Seat(tmp_path / "device")
    assert refused(other.look)[0] == device.SCREEN_STOPPED and not other.operators
    assert other.look(grant="grant-bbbb")["width"] == 1280
    other.sign.pressed()
    assert eventually(lambda: device.stopped_grants(seat.folder) == ["grant-aaaa", "grant-bbbb"])
    other.close()


def test_a_stop_is_told_at_once_and_holds_where_nothing_can_be_written(seat, monkeypatch):
    # As it was with a folder that ssh had made as an administrator, and the helper runs as the person.
    told = []
    seat.screen.tell = told.append
    seat.look()

    def refused_there(path, text):
        raise PermissionError(13, "Access is denied", str(path))

    monkeypatch.setattr(device, "write_private", refused_there)
    seat.sign.pressed()
    assert eventually(lambda: told == [["grant-aaaa"]], 2)
    assert refused(seat.look)[0] == device.SCREEN_STOPPED
    seat.sign.close()  # the helper goes, and nothing is left on the disk
    seat.threads[0].join(10)
    assert device.stopped_grants(seat.folder) == [] and refused(seat.look)[0] == device.SCREEN_STOPPED
    seat.sign = Board()  # the next helper has one of its own
    assert seat.look(grant="grant-bbbb")["width"] == 1280 and refused(seat.look)[0] == device.SCREEN_STOPPED


def test_it_can_be_allowed_anew_at_once(seat):
    # The helper that was stopped says so for a moment before it goes.
    seat.look()
    seat.sign.pressed()
    assert refused(seat.look)[0] == device.SCREEN_STOPPED
    assert seat.look(grant="grant-bbbb")["width"] == 1280 and len(seat.operators) == 2


def test_whoever_goes_for_the_button_moves_the_mouse_first(seat):
    seat.desktop.meanwhile[1] = seat.desktop.uses_it
    grab = seat.desktop.grab
    seat.desktop.grab = lambda *what: (seat.sign.pressed(), grab(*what))[1]
    done = seat.act(click(200, 300), click(200, 300), look=True)
    assert done["why"] == "stopped" and "picture" not in done


def test_a_picture_that_was_taken_when_somebody_said_stop_is_not_given(seat):
    grab = seat.desktop.grab

    def slowly(*what):
        seat.sign.pressed()
        return grab(*what)

    seat.desktop.grab = slowly
    assert refused(seat.look)[0] == device.SCREEN_STOPPED


def test_without_a_sign_nobody_looks(tmp_path):
    seat = Seat(tmp_path / "device", sign=Board(works=False))
    assert refused(seat.look) == (device.NO_SCREEN, "sign") and refused(seat.act, click(200, 300))[1] == "sign"
    assert not seat.desktop.done
    seat.close()


# The helper ---------------------------------------------------------------------------------------------
def test_the_helper_ends_with_whoever_has_started_it(seat):
    seat.look()
    first = seat.threads[0]
    going = Running(lambda: seat.act({"tool": "drag", "start_x": 1, "start_y": 1, "end_x": 900, "end_y": 900}))
    assert eventually(lambda: ("down", "left") in seat.desktop.done)
    seat.screen._drop()
    going.end()
    first.join(5)
    assert not first.is_alive() and not seat.desktop.held()
    assert seat.look()["width"] == 1280 and len(seat.operators) == 2


def test_the_helper_ends_when_nobody_needs_it(seat, monkeypatch):
    monkeypatch.setattr(device, "HELPER_IDLE", 0.3)
    seat.look()
    seat.threads[0].join(10)
    assert not seat.threads[0].is_alive()
    assert seat.look()["width"] == 1280 and len(seat.operators) == 2


def test_requests_wait_for_each_other(seat):
    calls = [Running(lambda: seat.act({"tool": "pause", "ms": 150})) for _ in range(4)]
    assert [call.end().value["done"] for call in calls] == [1] * 4 and len(seat.operators) == 1


def test_a_helper_that_cannot_start_says_why(tmp_path, monkeypatch):
    screen = device.Screen(device.make_private(tmp_path / "device"), lambda: str(tmp_path / "nothing.py"))
    monkeypatch.setattr(device, "HELPER_WAIT", 5.0)
    if sys.platform == "win32":
        monkeypatch.setattr(device, "persons_session", device._own_session)
    monkeypatch.setattr(device.Screen, "_look_for_it", staticmethod(lambda: ""))
    assert refused(screen.ask, "screen/look", {"grant": "grant-aaaa"}) == (device.NO_SCREEN, "start")


@pytest.mark.skipif(os.name != "nt", reason="pipes with names")
def test_pipes_between_two_sessions_of_windows():
    # What the Task Scheduler starts has no pipes in common with the program that wanted it.
    name = "machine-pilot-test-%s" % os.urandom(8).hex()
    helper = Running(lambda: device.make_pipes(name))
    until = time.monotonic() + 10
    asks, answers = (device._open_pipe(name + end, flags, until) for end, flags in device._PIPES)
    reading, writing = helper.end().value
    with pytest.raises(OSError):  # nobody else takes the name, or a second place at it
        os.open("\\\\.\\pipe\\" + name + "-asks", os.O_WRONLY | os.O_BINARY)
    one, other = device.Pipes(reading, writing, "one"), device.Pipes(answers, asks, "other")
    long = "x" * 3000000
    sending = Running(lambda: one.send({"text": long}))
    assert other.receive(10)["text"] == long
    sending.end()
    other.send({"id": 1})
    assert one.receive(10) == {"id": 1}
    for handle in (asks, writing):
        os.close(handle)
    assert one.over.wait(10) and other.over.wait(10)


# As a hub sees it ---------------------------------------------------------------------------------------
@pytest.fixture
def machine(tmp_path):
    said = []
    made = device.Machine(device.make_private(tmp_path / "device"), say=said.append)
    made.said, made.seat = said, Seat(tmp_path / "device")
    made.screen = made.seat.screen
    yield made
    made.seat.close()


def ask(machine, method, **params):
    return machine.answer(method, dict({"grant": "grant-aaaa", "by": "An agent on DESK"}, **params), threading.Event())


@pytest.mark.parametrize(
    ("limits", "right"),
    [
        ({}, "control"),  # whoever may run commands can get to the screen anyway
        ({"screen": "look"}, "look"),
        ({"screen": "off"}, "off"),
        ({"read_only": True}, "off"),  # as it always was with --read-only
        ({"read_only": True, "screen": "look"}, "look"),
        ({"read_only": True, "screen": "control"}, "look"),  # whoever has the keyboard can run commands
        ({"screen": "nonsense"}, "off"),
    ],
)
def test_what_the_owner_allows(machine, limits, right):
    if limits:
        device.write_private(machine.folder / "limits.json", json.dumps(limits))
    assert machine.introduction()["screen"] == right
    codes = []
    for method, params in (("screen/look", {}), ("screen/act", {"steps": [click(200, 300)]})):
        try:
            ask(machine, method, **params)
            codes.append(0)
        except device.RpcError as exc:
            codes.append(exc.code)
    no = device.NOT_ALLOWED
    assert codes == {"off": [no, no], "look": [0, no], "control": [0, 0]}[right]
    assert ask(machine, "screen/end") == {}  # that is always welcome


def test_the_journal_knows_what_was_done_and_not_what_was_typed(machine):
    ask(machine, "screen/look")
    steps = [
        click(200, 300, count=2, modifiers=["ctrl"]),
        {"tool": "type_text", "text": "topsecret"},
        {"tool": "press_keys", "keys": [["ctrl", "s"], ["t"], ["o"], ["enter"]], "repeat": 2},
        {"tool": "drag", "start_x": 200, "start_y": 300, "end_x": 250, "end_y": 300, "button": "left"},
        {"tool": "scroll", "dy": 3},
        {"tool": "pause", "ms": 5},
        {"tool": "mouse_move", "x": 200, "y": 300},
        {"tool": "window_control", "window_id": "a"},
    ]
    assert ask(machine, "screen/act", steps=steps)["done"] == len(steps)
    lines = [json.loads(line) for line in (machine.folder / "journal.log").read_text("utf-8").splitlines()]
    assert [line["action"] for line in lines] == ["look", "control"] and "An agent on DESK" in lines[0]["detail"]
    assert lines[1]["detail"].startswith("ctrl+double click at 200,300; type 9 characters; press ctrl+s a letter ")
    said = "\n".join(machine.said) + str(lines)
    assert "topsecret" not in said and "a letter a letter enter x2" in said and "An agent on DESK" in said


def test_a_wrong_step_is_an_error_without_its_text(machine):
    for step in ({"tool": "type_text", "text": "topsecret" * 9999}, {"tool": "press_keys", "keys": [["topsecret"]]}):
        with pytest.raises(device.RpcError) as told:
            ask(machine, "screen/act", steps=[step])
        assert told.value.code == device.INVALID_PARAMS and "topsecret" not in told.value.message
    assert "topsecret" not in "\n".join(machine.said)


def test_the_state_of_the_screen(machine):
    assert ask(machine, "screen/state") == {"can": "control", "reason": "", "words": ""}
    machine.seat.desktop.problem = locked = device.no_screen("locked", "the screen is locked")

    def look():
        raise locked

    machine.screen._look_for_it = look
    assert ask(machine, "screen/state") == {"can": "", "reason": "locked", "words": "the screen is locked"}
    assert not machine.seat.operators  # nothing was started to find that out


def test_the_name_of_a_reason_goes_with_the_error():
    reply = device.reply_to(7, lambda: (_ for _ in ()).throw(device.no_screen("locked", "the screen is locked")))
    assert reply["error"] == {"code": 2008, "message": "the screen is locked", "data": {"reason": "locked"}}
    wire = device.Wire("a machine")
    with pytest.raises(device.RpcError) as told:
        wire.result(reply, 7)
    assert (told.value.code, told.value.reason) == (2008, "locked")


def test_the_owner_says_it_in_a_terminal(capsys):
    assert device.main(["--screen", "look", "status"]) == 0 and "may look at this screen" in capsys.readouterr().out
    assert device.main(["--read-only", "status"]) == 0 and "may look at this screen" in capsys.readouterr().out
    assert device.main(["--screen", "off", "status"]) == 0 and "do not see this screen" in capsys.readouterr().out
    assert device.main(["--full-access", "--screen", "control", "status"]) == 0
    assert "use the mouse and the keyboard" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        device.main(["--screen", "everything"])


def test_a_desktop_that_is_made_up_can_do_what_a_real_one_can():
    # Else a test here would pass with something that no system has.
    known = set(dir(device.Desktop))
    assert {name for name in vars(Painted) if not name.startswith("_")} - known == {
        "window",
        "uses_it",
        "typed",
        "held",
    }


# What systems give in their own forms -----------------------------------------------------------------------
def shown(raw):
    """Pixels as pairs of digits: how much blue each has."""
    return [raw[place] for place in range(0, len(raw), 4)]


def test_a_picture_is_made_smaller_by_averages_and_larger_by_repeats():
    line = b"".join(bytes([value, 0, 255 - value, 0]) for value in (0, 100, 200, 40)) + b"padding!"
    raw = line + line[::1]
    assert shown(device.resized(raw, len(line), (4, 2), (4, 2))) == [0, 100, 200, 40] * 2
    assert shown(device.resized(raw, len(line), (4, 2), (2, 1))) == [50, 120]
    assert shown(device.resized(raw, len(line), (4, 2), (1, 1))) == [70]  # its quarters: 100 and 40
    assert shown(device.resized(raw, len(line), (4, 2), (8, 4)))[:8] == [0, 0, 100, 100, 200, 200, 40, 40]


def test_a_thin_line_does_not_fall_out_of_a_smaller_picture():
    width, dark = 1920, b"\0\0\0\0"
    for place in range(1000, 1004):
        raw = b"\xff\xff\xff\0" * place + dark * 2 + b"\xff\xff\xff\0" * (width - place - 2)
        assert min(shown(device.resized(raw, 4 * width, (width, 1), (1280, 1)))) < 140


@pytest.mark.parametrize("bits", [24, 32])
@pytest.mark.parametrize("upside_down", [True, False])
def test_the_pictures_of_a_mac(bits, upside_down):
    size = bits // 8
    rows = [bytes([number, 1, 2, 9][:size]) * 3 for number in (10, 20)]  # the upper one, and the lower one
    padded = [row + bytes(-len(row) % 4) for row in rows]
    body = b"".join(padded[::-1] if upside_down else padded)
    head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54)
    head += struct.pack("<IiiHHIIiiII", 40, 3, 2 if upside_down else -2, 1, bits, 0, 0, 0, 0, 0, 0)
    width, height, raw = device.read_bmp(head + body)
    assert (width, height, shown(raw)) == (3, 2, [10] * 3 + [20] * 3) and raw[1:3] == b"\x01\x02"
    assert refused(device.read_bmp, b"PK" + head[2:] + body)[1] == "failed"


@pytest.mark.parametrize(
    ("console", "reason"),
    [
        ([{"kCGSSessionOnConsoleKey": True, "kCGSSessionUserNameKey": "maria"}], ""),
        (
            [{"kCGSSessionOnConsoleKey": True, "kCGSSessionUserNameKey": "maria", "CGSSessionScreenIsLocked": True}],
            "locked",
        ),
        ([{"kCGSSessionOnConsoleKey": True, "kCGSSessionUserNameKey": "john"}], "other"),
        ([{"kCGSSessionOnConsoleKey": False, "kCGSSessionUserNameKey": "maria"}], "nobody"),
        ([], "nobody"),
        (None, "nobody"),
    ],
)
def test_who_is_at_the_screen_of_a_mac(monkeypatch, console, reason):
    told = device.plistlib.dumps({"IOConsoleUsers": console} if console is not None else {}).decode()
    monkeypatch.setattr(device, "_call", lambda *command: (0, told) if command[0] == "ioreg" else (1, ""))
    monkeypatch.setattr(device, "_user", lambda: "maria")
    trouble = device.mac_console()
    assert (trouble.reason if trouble else "") == reason


def test_where_the_desktop_of_linux_is(monkeypatch):
    # A program that ssh or the system has started does not know it.
    for name in device._OF_A_DESKTOP:
        monkeypatch.delenv(name, raising=False)
    words = ["DISPLAY=:1\nXAUTHORITY=/run/user/1000/auth\nPATH=/bin"]
    monkeypatch.setattr(device, "_call", lambda *command: (0, words[0]))
    assert device.desktop_environment() == {"DISPLAY": ":1", "XAUTHORITY": "/run/user/1000/auth"}
    monkeypatch.setattr(device.os, "listdir", lambda path: [])
    words[0] = "PATH=/bin"
    assert device.desktop_environment() == {}
    words[0] = "DISPLAY=localhost:10.0"  # the screen of whoever has come over ssh, not of this machine
    assert device.desktop_environment() == {}
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert device.desktop_environment() == {"WAYLAND_DISPLAY": "wayland-0"}


@pytest.mark.parametrize(
    ("environment", "locked", "tools", "state"),
    [
        ({}, False, None, ("", "none")),
        ({"DISPLAY": ":0"}, False, None, ("control", "")),
        ({"DISPLAY": ":0"}, True, None, ("", "locked")),
        ({"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}, False, None, ("", "tools")),
        ({"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}, False, "/usr/bin/grim", ("look", "tools")),
    ],
)
def test_what_can_be_done_on_linux(tmp_path, monkeypatch, environment, locked, tools, state):
    monkeypatch.setattr(device.sys, "platform", "linux")
    monkeypatch.setattr(device, "_system", lambda: ("Linux", "Linux"))
    monkeypatch.setattr(device, "desktop_environment", lambda: environment)
    monkeypatch.setattr(device, "session_is_locked", lambda: locked)
    monkeypatch.setattr(device.shutil, "which", lambda name: tools)
    told = device.Screen(tmp_path, lambda: "").state()
    assert (told["can"], told["reason"]) == state and ("Wayland" in told["words"]) == (state[1] == "tools")


@pytest.mark.skipif(os.name == "nt", reason="a program of Linux")
def test_a_picture_on_wayland(tmp_path, monkeypatch):
    # In the place of grim: a program that says what it was asked, and gives a picture of the size it was asked for.
    grim = tmp_path / "grim"
    grim.write_text(
        "#!%s\nimport re, sys\nopen(%r, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
        "scale = float(sys.argv[sys.argv.index('-s') + 1])\n"
        "found = re.search(r'(\\d+)x(\\d+)', ' '.join(sys.argv))\n"
        "width, height = (round(int(size) * scale) for size in (found.groups() if found else (1600, 900)))\n"
        "sys.stdout.buffer.write(b'P6\\n%%d %%d\\n255\\n' %% (width, height) + b'\\x01\\x02\\x03' * width * height)\n"
        % (sys.executable, str(tmp_path / "asked"))
    )
    grim.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    desktop = device.WaylandDesktop()
    assert desktop.monitors() == [(0, 0, 1600, 900)]
    assert desktop.grab((10, 20, 800, 450), 400, 225) == b"\x03\x02\x01\0" * 400 * 225
    assert (tmp_path / "asked").read_text().splitlines()[-1] == "-t ppm -g 10,20 800x450 -s 0.500000 -"
    grim.write_text("#!/bin/sh\necho 'compositor doesn'\\''t support it' >&2\nexit 1\n")
    code, reason = refused(desktop.grab, (0, 0, 10, 10), 10, 10)
    assert (code, reason) == (device.NO_SCREEN, "failed")
