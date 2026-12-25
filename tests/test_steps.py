"""Steps with a mouse and a keyboard, as models write them."""

import pytest

from machine_pilot.hub import steps
from machine_pilot.hub.steps import Picture, Seen, StepError

FRONT = Seen("a", "Notes", "notes.exe", (100, 100, 1000, 600), 11, True)
DESK = Seen("desk", "", "explorer.exe", (0, 0, 3840, 2160), 10, part="desktop")
WHOLE = Picture("obs_7", "m-1", (0, 0, 3840, 2160), 1280, 720, (FRONT, DESK))
LEFT = Picture("obs_8", "m-1", (-1920, 200, 960, 540), 960, 540)


def pictures(name):
    found = {"obs_7": WHOLE, "obs_8": LEFT}.get(name)
    if found is None:
        raise StepError(f"there is no picture {name!r}")
    return found


def read(*given, observation_id="obs_7"):
    return steps.read(list(given), pictures, observation_id)


# Places -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("picture", "place", "there"),
    [
        (WHOLE, (0, 0), (1, 1)),
        (WHOLE, (1279, 719), (3838, 2158)),
        (WHOLE, (640, 360), (1921, 1081)),
        (WHOLE, (0.4, 719.9), (2, 2159)),
        (LEFT, (0, 0), (-1920, 200)),
        (LEFT, (959, 539), (-961, 739)),
    ],
)
def test_a_pixel_of_a_picture_is_a_place_on_the_screen(picture, place, there):
    assert picture.on_screen(*place) == there


def test_a_window_is_told_in_pixels_of_the_picture():
    assert WHOLE.in_picture(FRONT.area) == (33, 33, 334, 201)
    assert WHOLE.in_picture((3000, 2000, 5000, 5000)) == (1000, 666, 280, 54)  # as far as it can be seen
    assert LEFT.in_picture(FRONT.area) is None


@pytest.mark.parametrize(
    ("part", "there"),
    [
        ((0, 0, 1280, 720), [0, 0, 3840, 2160]),
        ((100, 50, 200, 100), [300, 150, 600, 300]),
        ((-50, -50, 100, 100), [0, 0, 150, 150]),
        ((1270, 700, 500, 500), [3810, 2100, 30, 60]),
        ((0.5, 0.5, 0.1, 0.1), [1, 1, 1, 1]),
    ],
)
def test_a_part_of_a_picture(part, there):
    assert WHOLE.part(*part) == there


@pytest.mark.parametrize("part", [(1280, 0, 10, 10), (5, 5, 0, 10), (5, 5, -3, 10), (-20, 0, 10, 10)])
def test_a_part_that_is_not_in_the_picture(part):
    with pytest.raises(StepError, match="outside of the picture obs_7"):
        WHOLE.part(*part)


def test_every_pixel_comes_back_to_itself():
    for picture in (WHOLE, LEFT):
        for x, y in ((0, 0), (17, 23), (959, 539)):
            across, down = picture.on_screen(x, y)
            assert picture.in_picture((across, down, 1, 1))[:2] == (x, y)


# Steps --------------------------------------------------------------------------------------------------
def test_a_click_is_translated_with_what_was_there():
    made = read({"tool": "click", "args": {"x": 40, "y": 40}})
    seen = [["a", 100, 100, 1000, 600, 11], ["desk", 0, 0, 3840, 2160, 10]]
    assert made == [
        {"tool": "click", "x": 121, "y": 121, "seen": seen, "button": "left", "modifiers": [], "count": 1, "hold_ms": 0}
    ]
    assert "seen" not in read({"tool": "click", "args": {"x": 40, "y": 40, "verify_target": False}})[0]


def test_the_ways_in_which_models_write_a_step():
    plain = {"tool": "click", "args": {"x": 40, "y": 40, "count": 2, "modifiers": ["ctrl"]}}
    for other in (
        {"tool": "click", "x": 40, "y": 40, "count": 2, "modifiers": ["ctrl"]},  # without args
        {"tool": "click", "args": {"x": "40", "y": "40.0", "count": "2", "modifiers": "Control"}},
        {"tool": "click", "args": {"x": 40, "y": 40, "count": 2, "modifiers": ["ctrl"], "button": None}},
        {"tool": "click", "args": {"x": 40, "y": 40, "count": 2, "modifiers": ["ctrl"], "observation_id": "obs_7"}},
    ):
        assert read(other) == read(plain)


def test_a_step_can_name_another_picture():
    made = read({"tool": "mouse_move", "args": {"x": 0, "y": 0, "observation_id": "obs_8"}})
    assert (made[0]["x"], made[0]["y"], made[0]["seen"]) == (-1920, 200, [])


def test_the_other_steps():
    made = read(
        {"tool": "drag", "args": {"start_x": 40, "start_y": 40, "end_x": 1279, "end_y": 0, "button": "right"}},
        {"tool": "scroll", "args": {"dy": 2.2, "dx": -0.3}},
        {"tool": "scroll", "args": {"x": 1, "y": 1, "dy": -1}},
        {"tool": "type_text", "args": {"text": "hi\n", "newline": "shift_enter", "window_id": "a"}},
        {"tool": "press_keys", "args": {"keys": "ctrl+a delete", "repeat": 2}},
        {"tool": "window_control", "args": {"window_id": "a", "action": "minimize"}},
        {"tool": "pause", "args": {"ms": 250}},
    )
    assert (made[0]["start_x"], made[0]["end_x"], made[0]["end_y"], made[0]["button"]) == (121, 3838, 1, "right")
    assert made[0]["seen"][0][0] == "a"
    assert made[1] == {"tool": "scroll", "dx": -1, "dy": 3} and (made[2]["x"], made[2]["dy"]) == (4, -1)
    assert made[3] == {"tool": "type_text", "text": "hi\n", "newline": "shift+enter", "window_id": "a"}
    assert made[4] == {"tool": "press_keys", "keys": [["ctrl", "a"], ["delete"]], "repeat": 2}
    assert made[5] == {"tool": "window_control", "action": "minimize", "window_id": "a"} and made[6]["ms"] == 250


def test_a_machine_takes_all_that_the_hub_makes():
    # The two sides check the steps on their own. What one gives, the other has to understand.
    import machine_pilot_device as device

    made = read(
        {"tool": "click", "args": {"x": 40, "y": 40, "modifiers": ["shift"]}},
        {"tool": "mouse_move", "args": {"x": 40, "y": 40}},
        {"tool": "drag", "args": {"start_x": 40, "start_y": 40, "end_x": 1279, "end_y": 0}},
        {"tool": "scroll", "args": {"dy": 1}},
        {"tool": "type_text", "args": {"text": "hi"}},
        {"tool": "press_keys", "args": {"keys": "ctrl+shift+t ? altgr+e numpad5 f12 ctrl++"}},
        {"tool": "window_control", "args": {"window_id": "a"}},
        {"tool": "pause", "args": {"ms": 0}},
    )
    assert [step["tool"] for step in device.read_steps(made)] == list(dict.fromkeys(step["tool"] for step in made))
    assert set(steps.TOOLS) == {step["tool"] for step in made}


@pytest.mark.parametrize(
    ("given", "words"),
    [
        ([], "at least one"),
        ("click", "at least one"),
        ([{"tool": "pause", "args": {"ms": 1}}] * 31, "30 steps at most"),
        ([5], "step 1: a step is"),
        ([{"tool": "press", "args": {}}], "one of click, mouse_move"),
        ([{"tool": "click", "args": "x=5"}], "step 1 (click): args is an object"),
        ([{"tool": "pause", "args": {"ms": 1}}, {"tool": "click", "args": {"x": 1}}], "step 2 (click): y is missing"),
        (
            [{"tool": "click", "args": {"x": 1280, "y": 0}}],
            "1280,0 is outside of the picture obs_7, which has 1280x720",
        ),
        ([{"tool": "click", "args": {"x": -1, "y": 0}}], "outside"),
        ([{"tool": "click", "args": {"x": "left", "y": 0}}], "x is a number"),
        ([{"tool": "click", "args": {"x": float("nan"), "y": 0}}], "x is a number"),
        ([{"tool": "click", "args": {"x": 1, "y": 1, "speed": 3}}], "there is no 'speed'. It takes x, y, button"),
        ([{"tool": "click", "args": {"x": 1, "y": 1, "button": "x1"}}], "button is one of left, right, middle"),
        ([{"tool": "click", "args": {"x": 1, "y": 1, "count": 9}}], "count is from 1 to 3"),
        ([{"tool": "click", "args": {"x": 1, "y": 1, "modifiers": ["enter"]}}], "modifiers are some of"),
        ([{"tool": "click", "args": {"x": 1, "y": 1, "observation_id": "obs_1"}}], "no picture 'obs_1'"),
        ([{"tool": "scroll", "args": {}}], "how many notches"),
        ([{"tool": "scroll", "args": {"dy": 500}}], "from -100 to 100"),
        ([{"tool": "type_text", "args": {}}], "text is what to type"),
        ([{"tool": "press_keys", "args": {"keys": "ctrl+a+b"}}], "one key beside"),
        ([{"tool": "press_keys", "args": {"keys": []}}], "a shortcut such as"),
        ([{"tool": "press_keys", "args": {"keys": "ctrl+alt+del"}}], "for the person at the machine alone"),
        ([{"tool": "window_control", "args": {"action": "minimize"}}], "window_id is missing"),
        ([{"tool": "window_control", "args": {"window_id": "a", "action": "close"}}], "action is one of"),
        ([{"tool": "pause", "args": {}}], "ms is a number"),
        ([{"tool": "pause", "args": {"ms": 60000}}], "ms is from 0 to 10000"),
    ],
)
def test_what_is_wrong_is_told_with_its_step(given, words):
    with pytest.raises(StepError) as told:
        steps.read(given, pictures, "obs_7")
    assert words in str(told.value)


@pytest.mark.parametrize(
    "step",
    [
        {"tool": "type_text", "args": {"text": "topsecret" * 9999}},
        {"tool": "type_text", "args": {"text": ["topsecret"]}},
        {"tool": "type_text", "args": {"text": "x", "newline": "topsecret"}},
        {"tool": "press_keys", "args": {"keys": "topsecret"}},
        {"tool": "press_keys", "args": {"keys": ["t", "topsecret"]}},
        {"tool": "click", "args": {"x": "topsecret", "y": 1}},
        {"tool": "topsecret", "args": {}},
        {"tool": "click", "args": "topsecret"},
    ],
)
def test_no_error_repeats_what_was_to_be_typed(step):
    # Errors are written down in places that nobody thinks of.
    with pytest.raises(StepError) as told:
        read(step)
    assert "topsecret" not in str(told.value)


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        ("ctrl+s", [["ctrl", "s"]]),
        ("Ctrl+Shift+T", [["ctrl", "shift", "t"]]),
        ("shift+ctrl+t", [["shift", "ctrl", "t"]]),
        ("cmd+space", [["win", "space"]]),
        ("alt+F4", [["alt", "f4"]]),
        ("Return", [["enter"]]),
        ("Page_Down pgup", [["pagedown"], ["pageup"]]),
        ("ArrowLeft right", [["left"], ["right"]]),
        ("ctrl++", [["ctrl", "shift", "="]]),
        ("+", [["shift", "="]]),
        ("?", [["shift", "/"]]),
        ("A", [["a"]]),
        (" ", [["space"]]),
        (["ctrl+a", "delete"], [["ctrl", "a"], ["delete"]]),
        ("win", [["win"]]),
        ("kp_5", [["5"]]),
        ("numpad_enter", [["numpadenter"]]),
    ],
)
def test_the_names_of_keys(text, keys):
    assert steps.shortcuts(text) == keys
