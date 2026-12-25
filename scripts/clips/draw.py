"""Draws the clips from what play.py has written down, frame by frame in a Chrome that nobody sees."""

import contextlib
import io
from collections.abc import Iterator
from pathlib import Path

from PIL import Image
from playwright.sync_api import Page, sync_playwright

HERE = Path(__file__).resolve().parent
FRAMES = 10  # in a second


@contextlib.contextmanager
def look(width: int, height: int) -> Iterator[Page]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": width, "height": height})
        page.goto((HERE / "look.html").as_uri())
        yield page
        browser.close()


def desk(shows: list[tuple[str, str]]) -> list[bytes]:
    """What the laptop's screen shows, one after the other: blue, green, red and a spare byte for each pixel."""
    pictures = []
    with look(1280, 720) as page:
        for shown, typed in shows:
            page.evaluate("([shown, typed]) => document.body.innerHTML = desk(shown, typed)", [shown, typed])
            picture = Image.open(io.BytesIO(page.screenshot())).convert("RGBA")
            pictures.append(picture.tobytes("raw", "BGRA"))
    return pictures


def clip(played: dict, target: Path) -> None:
    pictures, lengths, before = [], [], b""
    with look(1200, 675) as page:
        page.evaluate("played => load(played)", played)
        for number in range(round(played["length"] * FRAMES)):
            page.evaluate("now => at(now)", number / FRAMES)
            shot = page.screenshot()
            if shot == before:
                lengths[-1] += 1
                continue
            before = shot
            pictures.append(Image.open(io.BytesIO(shot)).convert("RGB"))
            lengths.append(1)
    target.parent.mkdir(parents=True, exist_ok=True)
    times = [round(1000 * length / FRAMES) for length in lengths]
    options = {"quality": 80, "method": 4, "allow_mixed": True, "loop": 0}
    pictures[0].save(target, save_all=True, append_images=pictures[1:], duration=times, **options)
