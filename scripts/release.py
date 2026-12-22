"""Before a release: the tag, both packages, both programs and the changelog must name the same version. Prints what the
changelog says about it. Usage: python scripts/release.py v0.1.0"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLACES = {
    "pyproject.toml": r'^version = "(.+)"$',
    "pyproject.toml, the device package it needs": r'^    "machine-pilot-device==(.+)",$',
    "device/pyproject.toml": r'^version = "(.+)"$',
    "device/machine_pilot_device.py": r'^VERSION = "(.+)"$',
    "src/machine_pilot/__init__.py": r'^__version__ = "(.+)"$',
}


def versions(root: Path = ROOT) -> dict[str, str]:
    """What each place says."""
    found = {}
    for place, pattern in PLACES.items():
        match = re.search(pattern, (root / place.partition(",")[0]).read_text(encoding="utf-8"), re.MULTILINE)
        found[place] = match.group(1) if match else ""
    return found


def notes(version: str, root: Path = ROOT) -> str:
    """The part of the changelog about a version; empty when it has none."""
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    match = re.search(rf"^## {re.escape(version)}\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    return match.group(1).strip() if match else ""


def main(tag: str) -> int:
    version = tag.removeprefix("v")
    wrong = [f"{place} says {said or 'nothing'}" for place, said in versions().items() if said != version]
    if not notes(version):
        wrong.append(f"CHANGELOG.md has nothing under ## {version}")
    if wrong:
        sys.stderr.write(f"The tag is {tag}, but:\n" + "".join(f"  {line}\n" for line in wrong))
        return 1
    sys.stdout.reconfigure(encoding="utf-8")
    print(notes(version))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
