"""What has to be right before anybody is given a release: versions, links, workflows, the documents' own claims."""

import re
import runpy
from pathlib import Path

import machine_pilot_device as device
import pytest

import machine_pilot
from machine_pilot import cli
from machine_pilot.hub.store import Config

ROOT = Path(__file__).resolve().parent.parent
RELEASE = runpy.run_path(str(ROOT / "scripts" / "release.py"))
DOCUMENTS = [ROOT / "README.md", ROOT / "SECURITY.md", ROOT / "device" / "README.md", *(ROOT / "docs").glob("*.md")]


def test_all_places_name_one_version(capsys):
    assert set(RELEASE["versions"]().values()) == {machine_pilot.__version__, device.VERSION}
    assert RELEASE["main"](f"v{device.VERSION}") == 0 and capsys.readouterr().out.strip()
    assert RELEASE["main"]("v99.0.0") == 1 and "CHANGELOG.md" in capsys.readouterr().err


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
def test_links_lead_somewhere(document):
    text = document.read_text(encoding="utf-8")

    def anchors(path):
        headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
        return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}

    for target in re.findall(r"\]\(([^)]+)\)", text):
        address = target.removeprefix("https://github.com/NjProVk/machine-pilot-mcp/blob/main/")
        if address.startswith("http"):
            continue
        file, _, anchor = address.partition("#")
        path = (document.parent if address == target else ROOT) / file if file else document
        assert path.exists(), target
        assert not anchor or anchor in anchors(path), target


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
def test_nothing_is_left_to_be_filled_in(document):
    assert not re.findall(r"^[A-Z]{3,}$|TODO|FIXME|XXX", document.read_text(encoding="utf-8"), re.MULTILINE)


def test_the_documents_name_the_errors_and_limits_of_the_program():
    text = (ROOT / "docs" / "PROTOCOL.md").read_text(encoding="utf-8")
    named = {int(code): name for code, name in re.findall(r"^\| (\d{4}) \| `(\w+)` \|", text, re.MULTILINE)}
    assert named == {code: name for name, code in vars(device).items() if isinstance(code, int) and code in named}
    assert {1001, 1006, 2001, 2007} <= set(named)
    for number in (device.KEEP_JOBS, device.MAX_REQUESTS, device.MAX_ENTRIES):
        assert f"{number}" in text


def test_the_readme_works_on_pypi_too():
    # There it stands alone: a link to a file beside it leads nowhere.
    for document in (ROOT / "README.md", ROOT / "device" / "README.md"):
        for target in re.findall(r"\]\(([^)]+)\)", document.read_text(encoding="utf-8")):
            assert target.startswith(("https://", "#")), target


def test_the_documents_know_every_command_and_setting():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    commands = next(action.choices for action in cli.parser()._actions if isinstance(action.choices, dict))
    assert [name for name in commands if f"`{name}`" not in readme and f"`{name} " not in readme] == []
    assert [name for name in vars(Config()) if f"`{name}`" not in readme] == []
    about = (ROOT / "device" / "README.md").read_text(encoding="utf-8")
    options = [option for action in device._parser()._actions for option in action.option_strings]
    assert [name for name in options if name.startswith("--") and name not in about] == ["--help", "--version"]


def test_actions_are_pinned_to_a_commit():
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        for used in re.findall(r"uses: (.+)", workflow.read_text(encoding="utf-8")):
            assert used.startswith("./") or re.fullmatch(r"[\w./-]+@[0-9a-f]{40} # v[\d.]+", used), used


def test_the_device_file_stands_alone():
    text = (ROOT / "device" / "machine_pilot_device.py").read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env python3\n") and "Copyright (c) 2026 NjProVk" in text
    assert (ROOT / "LICENSE").read_bytes() == (ROOT / "device" / "LICENSE").read_bytes()
