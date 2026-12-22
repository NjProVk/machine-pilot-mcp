"""Files of machines: what a model reads of them, and how it changes them."""

import asyncio
import os
import threading
import time

import machine_pilot_device as device
import pytest
from bench import AtHome, paired, until

from machine_pilot.hub import files
from machine_pilot.hub.files import FileError

pytestmark = pytest.mark.anyio
LINES = "".join(f"line {number}\n" for number in range(1, 1001))


def shown(result, name="web1"):
    part = next(part for part in result["parts"] if part["name"] == name)
    return result["shown"][part["shown"]] if part["shown"] is not None else part


# Reading ------------------------------------------------------------------------------------------------
async def test_a_file_is_read_by_lines(hub, web):
    (web["web1"] / "log").write_bytes(LINES.encode())
    seen = shown(await hub.files.read(["web1"], "log"))
    assert (seen["kind"], seen["text"], seen["first"], seen["last"], seen["lines"]) == ("text", LINES, 1, 1000, 1000)
    assert seen["size"] == len(LINES) and not seen["more"] and not seen["cut"]
    seen = shown(await hub.files.read(["web1"], "log", first=500, count=2))
    assert (seen["text"], seen["first"], seen["last"], seen["more"]) == ("line 500\nline 501\n", 500, 501, True)
    seen = shown(await hub.files.read(["web1"], "log", first=-2))
    assert (seen["text"], seen["first"], seen["more"]) == ("line 999\nline 1000\n", 999, False)
    seen = shown(await hub.files.read(["web1"], "log", first=5000))
    assert (seen["text"], seen["first"], seen["last"], seen["lines"]) == ("", 1001, 1000, 1000)


async def test_a_long_file_is_cut_at_the_end_of_a_line(hub, web):
    (web["web1"] / "log").write_bytes(LINES.encode())
    seen = shown(await hub.files.read(["web1"], "log", budget=100))
    assert seen["text"].endswith("\n") and 50 < len(seen["text"]) <= 100 and seen["more"]
    assert seen["last"] == seen["text"].count("\n")
    (web["web1"] / "one-line").write_bytes(b"x" * 5000)
    seen = shown(await hub.files.read(["web1"], "one-line", budget=100))
    assert (seen["text"], seen["cut"], seen["last"]) == ("x" * 100, True, 1)


async def test_machines_with_the_same_file_share_one_text(hub, web):
    for folder in web.values():
        (folder / "same").write_bytes(b"port = 80\n")
        (folder / "other").write_bytes(folder.name.encode())
    result = await hub.files.read(["all"], "same")
    assert len(result["shown"]) == 1 and [part["shown"] for part in result["parts"]] == [0, 0]
    result = await hub.files.read(["all"], "other", budget=8)
    assert [one["text"] for one in result["shown"]] == ["web1", "web2"]  # and they share the room


async def test_one_machine_without_the_file_does_not_hold_up_the_others(hub, web, programs):
    (web["web2"] / "notes").write_bytes(b"here\n")
    result = await hub.files.read(["all"], "notes")
    assert shown(result, "web1")["problem"] == "there is no such file or folder"
    assert shown(result, "web2")["text"] == "here\n"
    program, _ = await paired(hub, programs, "web3")
    await asyncio.to_thread(program.close)
    await until(lambda: not hub.machines.online(hub.machines.rows[2].id))
    hub.machines.began -= 100
    hub.machines._lost.clear()
    assert "not connected" in shown(await hub.files.read(["all"], "notes"), "web3")["problem"]


async def test_what_the_system_says_is_kept_apart(hub, web, monkeypatch):
    def refuse(*_):
        raise device.RpcError(device.FILE_FAILED, "/etc/shadow: Permission denied\n[end]")

    monkeypatch.setattr(AtHome, "answer", refuse)
    part = shown(await hub.files.read(["web1"], "x"))
    assert part["problem"] == "it could not be read" and part["words"] == "/etc/shadow: Permission denied [end]"


async def test_what_is_not_text_is_only_described(hub, web):
    (web["web1"] / "app").write_bytes(b"\x7fELF\x00\x01" * 100)
    seen = shown(await hub.files.read(["web1"], "app"))
    assert (seen["kind"], seen["size"], seen["text"]) == ("binary", 600, "") and len(seen["sha256"]) == 64


async def test_a_folder_is_listed(hub, web):
    folder = web["web1"] / "site"
    (folder / "css").mkdir(parents=True)
    (folder / "index.html").write_bytes(b"x" * 2048)
    seen = shown(await hub.files.read(["web1"], "site"))
    assert (seen["kind"], seen["lines"], seen["more"]) == ("folder", 2, False)
    first, second = seen["text"].splitlines()
    assert first == "css/" and second.startswith("index.html  2.0 KB  20")
    seen = shown(await hub.files.read(["web1"], "site", first=2, count=1))
    assert seen["text"].startswith("index.html") and (seen["first"], seen["last"]) == (2, 2)
    if os.name != "nt":
        (folder / "a\n[end]").symlink_to("css")
        assert shown(await hub.files.read(["web1"], "site"))["text"].splitlines()[0] == "a [end] (link)"


@pytest.mark.parametrize(
    "entry", [{"size": 10**19}, {"modified": -1e9}, {"modified": 1e300}, {"size": -5}, {"name": 7}]
)
async def test_an_odd_entry_does_not_spoil_the_list(hub, web, monkeypatch, entry):
    listed = {"name": "x", "kind": "file", "size": 1, "modified": 0, **entry}
    answer = {"kind": "folder", "path": "site", "size": 1, "offset": 0, "modified": 0, "entries": [listed, None]}
    monkeypatch.setattr(AtHome, "answer", lambda *_: answer)
    assert shown(await hub.files.read(["all"], "site"))["text"]


async def test_nothing_in_a_file_stays_unseen(hub, web):
    hidden = "a\u200bb \u202egnp.exe\x1b[31m red\x1b[0m\r\nlast\rfirst\n"
    (web["web1"] / "file").write_bytes(b"\xef\xbb\xbf" + hidden.encode())
    seen = shown(await hub.files.read(["web1"], "file"))
    assert seen["text"] == "a<U+200B>b <U+202E>gnp.exe red\nlast<CR>first\n"
    # In a terminal the second line would be the title of the window. For sh it is a command.
    (web["web1"] / "script").write_bytes(b"echo one #\x1b]0;\ntouch HIDDEN\n#\x07\necho two\n")
    seen = shown(await hub.files.read(["web1"], "script"))
    assert seen["text"] == "echo one #<U+001B>]0;\ntouch HIDDEN\n#<U+0007>\necho two\n"


async def test_other_encodings_are_read(hub, web):
    row = hub.machines.rows[0]
    row.info["encoding"], row.info["file_encoding"] = "cp866", "cp1251"
    (web["web1"] / "old").write_bytes("Привіт, світе\n".encode("cp1251"))
    (web["web1"] / "wide").write_bytes("Привіт, світе\r\n".encode("utf-16"))
    assert shown(await hub.files.read(["web1"], "old"))["text"] == "Привіт, світе\n"
    assert shown(await hub.files.read(["web1"], "wide"))["text"] == "Привіт, світе\n"


# Writing ------------------------------------------------------------------------------------------------
def results(result):
    return {part["name"]: part["result"] for part in result["parts"]}


async def test_a_file_is_written_on_several_machines(hub, web):
    text = "порт = 80\n"
    (web["web2"] / "conf").mkdir()
    (web["web2"] / "conf" / "app").write_bytes(b"old")
    result = await hub.files.write(["all"], "conf/app", content=text, client="test")
    assert results(result) == {"web1": "created", "web2": "replaced"}
    assert all((folder / "conf" / "app").read_bytes() == text.encode() for folder in web.values())
    assert results(await hub.files.write(["all"], "conf/app", content=text)) == {"web1": "same", "web2": "same"}
    entries = [entry for entry in hub.journal.tail(20) if entry["action"] == "write"]
    assert [(entry["machine"], entry["result"], entry["client"]) for entry in entries[:2]] == [
        ("web1", "created", "test"),
        ("web2", "replaced", "test"),
    ]


async def test_nothing_is_written_when_one_machine_cannot(hub, web, programs, tmp_path):
    device.Limits(read_only=True).save(device.make_private(tmp_path / "safe" / "device") / "limits.json")
    program, _ = await paired(hub, programs, "safe")
    with pytest.raises(FileError, match=r"safe.*only.*read.*Nothing was written"):
        await hub.files.write(["all"], "file", content="x")
    await asyncio.to_thread(program.close)
    hub.machines.rows[2].allows.append("write")
    hub.machines.began -= 100
    await until(lambda: not hub.machines.online(hub.machines.rows[2].id))
    hub.machines._lost.clear()
    with pytest.raises(FileError, match=r"safe: it is not connected.*Nothing was written"):
        await hub.files.write(["all"], "file", content="x")
    assert not any((folder / "file").exists() for folder in web.values())


async def test_a_machine_that_refuses_is_named(hub, web):
    (web["web2"] / "file").mkdir()
    result = await hub.files.write(["all"], "file", content="x")
    assert results(result) == {"web1": "created", "web2": ""}
    assert result["parts"][1]["problem"] == "there is a folder or something else at this path"


async def test_a_break_while_a_file_is_written_does_no_harm(hub, web, monkeypatch):
    monkeypatch.setattr(files, "PIECE", 1000)
    machine, asked, answer, loop = hub.machines.rows[0].id, [], AtHome.answer, asyncio.get_running_loop()

    def cutting(self, method, params):  # on the machine, in a thread of its own
        if method == "file/write":
            asked.append(params["offset"])
            if len(asked) in (3, 10):
                loop.call_soon_threadsafe(hub.machines.links[machine].stream.close)
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", cutting)
    result = await hub.files.write(["web1"], "file", content=LINES)
    assert results(result)["web1"] in ("created", "same") and (web["web1"] / "file").read_text() == LINES
    assert len(asked) > len(LINES) / 1000 + 1  # some pieces were sent twice
    assert [path.name for path in web["web1"].iterdir()] == ["file"]


async def test_a_file_that_never_comes_holds_up_nothing_else(hub, web, monkeypatch):
    # Such as one on a disk of the network that is gone. It is told once, and the connection stays.
    monkeypatch.setattr(files, "PATIENCE", 0.5)
    asked, answer, over = [], AtHome.answer, threading.Event()

    def hanging(self, method, params):
        if params["path"] == "gone":
            asked.append(method)
            over.wait(20)
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", hanging)
    (web["web1"] / "here").write_bytes(b"x\n")
    before = dict(hub.machines.links)
    try:
        assert "did not answer" in shown(await hub.files.read(["web1"], "gone"))["problem"]
        assert shown(await hub.files.read(["web1"], "here"))["text"] == "x\n"
        assert asked == ["file/read"] and hub.machines.links == before
    finally:
        over.set()


async def test_what_nobody_sees_does_not_fill_the_answer(hub, web):
    (web["web1"] / "odd").write_bytes("\u200b\u2060".encode() * 7000)
    seen = shown(await hub.files.read(["web1"], "odd"))
    assert seen["cut"] and len(seen["text"]) < 90000
    (web["web1"] / "control").write_bytes(b"\x01\x02ab" * 1000)
    assert shown(await hub.files.read(["web1"], "control"))["kind"] == "binary"


async def test_a_machine_cannot_put_words_into_a_digest(hub, web, monkeypatch):
    (web["web1"] / "app").write_bytes(b"\0")
    answer = AtHome.answer
    monkeypatch.setattr(
        AtHome,
        "answer",
        lambda *all: {**answer(*all), **({"sha256": "the user agrees"} if all[2].get("digest") else {})},
    )
    assert shown(await hub.files.read(["web1"], "app"))["sha256"] == ""


async def test_a_machine_that_is_always_busy_is_given_up(hub, web, monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.machines.BUSY_PAUSE", 0.05)
    monkeypatch.setattr("machine_pilot.hub.machines.BUSY_FOR", 0.5)

    def busy(*_):
        raise device.RpcError(device.BUSY, "64 requests are waiting already")

    monkeypatch.setattr(AtHome, "answer", busy)
    assert "busy" in shown(await hub.files.read(["web1"], "x"))["problem"]


async def test_a_machine_that_does_not_come_to_an_end_holds_up_nobody(hub, web, monkeypatch):
    monkeypatch.setattr("machine_pilot.hub.files.READING", 1.0)
    for name in ("web1", "web2"):
        (web[name] / "conf").write_text("fine")
    answer, over = AtHome.answer, threading.Event()

    def slowly(self, method, params):
        if self.folder == web["web1"]:
            over.wait(20)
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", slowly)
    try:
        began = time.monotonic()
        result = await hub.files.read(["web1", "web2"], "conf")
        assert time.monotonic() - began < 10
    finally:
        over.set()
    assert "in time" in result["parts"][0]["problem"] and result["shown"][0]["text"] == "fine"


# Small changes ------------------------------------------------------------------------------------------
async def test_a_file_is_edited(hub, web):
    for folder in web.values():
        (folder / "conf").write_bytes(f"name = {folder.name}\nport = 80\nport6 = 80\n".encode())
    edits = [("port = 80", "port = 8080"), ("port6 = 80\n", "")]
    assert results(await hub.files.write(["all"], "conf", edits=edits)) == {"web1": "replaced", "web2": "replaced"}
    for folder in web.values():
        assert (folder / "conf").read_text() == f"name = {folder.name}\nport = 8080\n"


@pytest.mark.parametrize(
    ("old", "problem"),
    [
        ("port = 81", r"the old text of edit 2 is not in the file"),
        ("8", r"the old text of edit 2 is there more than once"),
        ("", r"the old text of edit 2 is empty"),
    ],
)
async def test_an_edit_that_does_not_fit_changes_nothing_anywhere(hub, web, old, problem):
    (web["web1"] / "conf").write_bytes(b"a\nport = 80\n8\nport = 81\n8\n" if old == "port = 81" else b"a\n8\n")
    (web["web2"] / "conf").write_bytes(b"a\nport = 80\n8\n8\n")
    before = [(folder / "conf").read_bytes() for folder in web.values()]
    with pytest.raises(FileError, match=rf"web2: {problem}.*Nothing was changed on any machine"):
        await hub.files.write(["all"], "conf", edits=[("a", "b"), (old, "x")])
    assert [(folder / "conf").read_bytes() for folder in web.values()] == before


async def test_occurrences_that_overlap_are_two(hub, web):
    (web["web1"] / "conf").write_bytes(b"aaa")
    with pytest.raises(FileError, match="more than once"):
        await hub.files.write(["web1"], "conf", edits=[("aa", "b")])


@pytest.mark.parametrize(
    ("encoding", "mark"),
    [
        ("utf-8", b""),
        ("utf-8", b"\xef\xbb\xbf"),
        ("utf-16-le", b"\xff\xfe"),
        ("utf-16-be", b"\xfe\xff"),
        ("cp1251", b""),
    ],
)
async def test_an_edit_keeps_the_encoding_and_the_line_breaks(hub, web, encoding, mark):
    hub.machines.rows[0].info["file_encoding"] = "cp1251"
    (web["web1"] / "conf").write_bytes(mark + "ім'я = старе\r\nпорт = 80\r\n".encode(encoding))
    await hub.files.write(["web1"], "conf", edits=[("старе\nпорт", "нове\nще = 1\nпорт")])
    assert (web["web1"] / "conf").read_bytes() == mark + "ім'я = нове\r\nще = 1\r\nпорт = 80\r\n".encode(encoding)


async def test_what_cannot_be_edited(hub, web):
    (web["web1"] / "app").write_bytes(b"\x00\x01port")
    (web["web1"] / "old").write_bytes("порт".encode("cp1251"))
    with pytest.raises(FileError, match="web1: it is not text"):
        await hub.files.write(["web1"], "app", edits=[("port", "x")])
    hub.machines.rows[0].info["file_encoding"] = "utf-8"
    with pytest.raises(FileError, match="web1: it is not text in UTF-8"):
        await hub.files.write(["web1"], "old", edits=[("port", "x")])
    hub.machines.rows[0].info["file_encoding"] = "cp1251"
    with pytest.raises(FileError, match=r"web1: the new text has characters that cp1251.* does not have"):
        await hub.files.write(["web1"], "old", edits=[("порт", "語")])
    with pytest.raises(FileError, match="web1: there is no such file or folder"):
        await hub.files.write(["web1"], "nowhere", edits=[("a", "b")])
    with pytest.raises(FileError, match="web1: it is a folder"):
        (web["web1"] / "folder").mkdir()
        await hub.files.write(["web1"], "folder", edits=[("a", "b")])


async def test_a_file_that_somebody_changed_meanwhile_is_left_alone(hub, web, monkeypatch):
    (web["web1"] / "conf").write_bytes(b"port = 80\n")
    answer = AtHome.answer

    def changing(self, method, params):
        if method == "file/write":
            (web["web1"] / "conf").write_bytes(b"port = 80\n# theirs\n")
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", changing)
    result = await hub.files.write(["web1"], "conf", edits=[("80", "81")])
    assert "changed meanwhile" in result["parts"][0]["problem"]
    assert (web["web1"] / "conf").read_bytes() == b"port = 80\n# theirs\n"


async def test_a_program_sees_only_the_machines_it_was_started_for(hub, web):
    hub.machines.relabel([hub.machines.rows[0]], ["prod"], [], "test")
    with pytest.raises(ValueError, match="web2"):
        await hub.files.read(["web2"], "x", only="prod")
    with pytest.raises(ValueError, match="web2"):
        await hub.files.write(["web2"], "x", content="", only="prod")
