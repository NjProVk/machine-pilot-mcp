"""The hub's files: settings, machines, the certificate, the journal."""

import json
import os

import pytest

from machine_pilot.hub import store


def test_settings_have_defaults_and_can_be_changed(tmp_path):
    path = tmp_path / "config.json"
    config = store.Config.load(path)
    assert (config.port, config.listen, config.bluetooth) == (47900, "", False) and config.hub_name
    for key, value in {
        "port": "48000",
        "listen": "100.64.0.1",
        "bluetooth": "on",
        "bluetooth_channel": "5",
        "name": "DESK",
    }.items():
        config.change(key, value)
    config.save(path)
    again = store.Config.load(path)
    assert again == config and again.port == 48000 and again.bluetooth is True and again.hub_name == "DESK"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("port", "0"),
        ("port", "x"),
        ("port", "70000"),
        ("listen", "localhost"),
        ("bluetooth", "maybe"),
        ("bluetooth_channel", "31"),
        ("colour", "red"),
    ],
)
def test_a_wrong_setting_is_refused(key, value):
    with pytest.raises(ValueError, match=key):
        store.Config().change(key, value)


def test_a_setting_of_a_later_version_is_left_alone(tmp_path):
    (tmp_path / "config.json").write_text('{"port": 48000, "something_new": [1]}')
    assert store.Config.load(tmp_path / "config.json").port == 48000


def test_machines_come_back_as_they_were(tmp_path):
    path = tmp_path / "machines.json"
    row = store.Machine("m-1", "ПК", labels=["web"], info={"os": "Linux"}, secret_hash="ab", added=5.0)
    store.save_machines(path, [row])
    assert store.load_machines(path) == [row]
    assert "secret_hash" not in row.public()
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("text", ["", "{broken", "[]", '{"machines": [{"id": "m-1"}]}', '{"machines": 5}'])
def test_a_broken_list_is_never_taken_for_an_empty_one(tmp_path, text):
    path = tmp_path / "machines.json"
    path.write_text(text)
    with pytest.raises(store.StoreError, match=r"machines\.json"):
        store.load_machines(path)
    assert path.read_text() == text


def test_the_certificate_stays_the_same(tmp_path):
    first = store.Identity(tmp_path)
    assert store.Identity(tmp_path).fingerprint == first.fingerprint and len(first.fingerprint) == 32
    (tmp_path / "key.pem").unlink()
    with pytest.raises(store.StoreError, match="paired again"):
        store.Identity(tmp_path)


def test_the_journal_keeps_the_last_entries_across_its_files(tmp_path, monkeypatch):
    monkeypatch.setattr(store.Journal, "LIMIT", 400)
    journal = store.Journal(tmp_path / "journal.jsonl")
    assert journal.tail(5) == []
    for number in range(20):
        journal.write("run", number=number, command="ехо")
    assert [entry["number"] for entry in journal.tail(5)] == [15, 16, 17, 18, 19]
    files = sorted(path.name for path in tmp_path.iterdir())
    assert files == ["journal.jsonl", "journal.jsonl.1", "journal.jsonl.2"]
    assert all(path.stat().st_size <= 400 for path in tmp_path.iterdir())
    with (tmp_path / "journal.jsonl").open("a") as stream:
        stream.write("{cut off")
    assert journal.tail(3)[-1]["number"] == 19
    assert json.loads((tmp_path / "journal.jsonl").read_text("utf-8").splitlines()[0])["at"] > 0


def test_what_a_machine_says_is_kept_short_and_plain():
    info = store.clean_info({"user": "a\nb" * 99, "shell": "bash -c x", "encoding": "cp866", "system": None, "x": "y"})
    assert len(info["user"]) <= 64 and "\n" not in info["user"] and info["shell"] == "sh"
    assert info["encoding"] == "cp866" and info["system"] == "" and "x" not in info
    assert store.clean_info("nonsense")["encoding"] == "utf-8"


def test_only_encodings_that_a_machine_can_have_are_taken():
    for given in ("cp1251", "cp866", "utf-8"):
        assert store.clean_info({"encoding": given})["encoding"] == given
    for given in ("idna", "rot13", "undefined", "cp99999", "", None, 7):
        assert store.clean_info({"file_encoding": given})["file_encoding"] == "utf-8"
