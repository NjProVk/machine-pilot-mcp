"""Files and folders that go from one machine to others, and to and from a folder of this computer."""

import asyncio
import base64
import hashlib
import itertools
import os
import threading
import time
from types import SimpleNamespace

import machine_pilot_device as device
import pytest
from bench import AtHome, until

from machine_pilot import render
from machine_pilot.hub import copies
from machine_pilot.hub.calls import CallError
from machine_pilot.hub.links import NotConnected
from machine_pilot.hub.service import Hub

pytestmark = pytest.mark.anyio


def tree(folder):
    """What is in a folder: the content of files, None for folders."""
    return {
        path.relative_to(folder).as_posix(): None if path.is_dir() else path.read_bytes()
        for path in sorted(folder.rglob("*"))
    }


def grow(folder, **files):
    """Files by their paths, with __ for / and nothing for an empty folder."""
    for name, content in files.items():
        path = folder / name.replace("__", "/")
        (path if content is None else path.parent).mkdir(parents=True, exist_ok=True)
        if content is not None:
            path.write_bytes(content)


def why(result):
    """What is told about the first machine: the hub's words, then those of machines."""
    part = result["parts"][0]
    return " ".join(words for words in (part["error"], part["words"]) if words)


async def copy(hub, path, to_path, source="web1", to=("web2",), **options):
    return await hub.calls.copy(source, path, list(to), to_path, **{"wait": 30.0, **options})


# What arrives -------------------------------------------------------------------------------------------
async def test_a_file_is_copied(hub, web):
    grow(web["web1"], app=b"\x00content" * 1000)
    result = await copy(hub, "app", "new/app2", client="test")
    part = result["parts"][0]
    assert (result["job"], result["kind"], result["files"], result["bytes"]) == ("j1", "copy", 1, 8000)
    assert (part["state"], part["reason"], part["exit_code"], part["files"], part["size"]) == (
        "ended",
        "exit",
        0,
        1,
        8000,
    )
    assert tree(web["web2"]) == {"new": None, "new/app2": b"\x00content" * 1000}
    first, last = [entry for entry in hub.journal.tail(10) if entry["action"] in ("copy", "end")]
    assert (first["source"], first["path"], first["machines"], first["to_path"]) == (
        "web1",
        "app",
        ["web2"],
        "new/app2",
    )
    assert (last["job"], last["machine"], last["reason"], last["client"]) == ("j1", "web2", "exit", "test")


async def test_a_path_that_ends_with_a_slash_is_where_it_goes_into(hub, web):
    grow(web["web1"], conf__app=b"x", site__index=b"y")
    await copy(hub, "conf/app", "etc/")
    await copy(hub, "site/", "srv/")
    assert set(tree(web["web2"])) == {"etc", "etc/app", "srv", "srv/site", "srv/site/index"}
    with pytest.raises(CallError, match="say what it is to be called"):
        await copy(hub, "..", "srv/")


async def test_a_folder_is_copied_to_several_machines(hub, web, tmp_path):
    grow(web["web1"], site__index=b"i" * 10, site__css__a=b"", site__css__b=b"b", site__empty__deeper=None)
    files = tmp_path / "here"
    files.mkdir()
    result = await copy(hub, "site", "www", to=["web2", "local"], local=str(files))
    assert [(part["exit_code"], part["words"]) for part in result["parts"]] == [(0, ""), (0, "")]
    assert result["files"] == 3
    assert tree(web["web2"] / "www") == tree(files / "www") == tree(web["web1"] / "site")
    assert not [name for name in tree(web["web2"]) if "part" in name]


async def test_an_empty_folder_is_copied(hub, web):
    grow(web["web1"], nothing=None)
    result = await copy(hub, "nothing", "here/nothing")
    assert result["parts"][0]["exit_code"] == 0 and tree(web["web2"]) == {"here": None, "here/nothing": None}


async def test_a_long_file_goes_in_pieces(hub, web, monkeypatch):
    monkeypatch.setattr(copies, "PIECE", 1000)
    content = os.urandom(10 * 1000)  # the last piece is an empty one
    grow(web["web1"], big=content, other=content + b"1")
    assert (await copy(hub, "big", "big"))["parts"][0]["size"] == 10000
    await copy(hub, "other", "other")
    assert tree(web["web2"]) == {"big": content, "other": content + b"1"}


@pytest.mark.skipif(os.name == "nt", reason="modes and links of POSIX")
async def test_scripts_stay_scripts_and_links_are_left_out(hub, web):
    grow(web["web1"], bin__run=b"#!/bin/sh\n", bin__plain=b"x")
    (web["web1"] / "bin" / "run").chmod(0o755)
    (web["web1"] / "bin" / "way").symlink_to("/etc")
    result = await copy(hub, "bin", "bin")
    assert result["left_out"] == 1 and result["parts"][0]["exit_code"] == 0
    assert set(tree(web["web2"])) == {"bin", "bin/run", "bin/plain"}
    assert os.access(web["web2"] / "bin" / "run", os.X_OK) and not os.access(web["web2"] / "bin" / "plain", os.X_OK)


async def test_the_machine_itself_is_no_target(hub, web):
    # "This file of web1, to all": to all the others.
    grow(web["web1"], conf=b"x")
    result = await copy(hub, "conf", "conf", to=["all"])
    assert [part["name"] for part in result["parts"]] == ["web2"] and tree(web["web2"]) == {"conf": b"x"}
    with pytest.raises(CallError, match="itself"):
        await copy(hub, "conf", "./conf", to=["web1"])
    with pytest.raises(CallError, match="itself"):
        await copy(hub, "site", "site/copy", to=["web1"])
    result = await copy(hub, "conf", "conf.old", to=["web1"])
    assert tree(web["web1"]) == {"conf": b"x", "conf.old": b"x"}


async def test_pieces_are_as_large_as_the_line_takes_in_a_moment(hub, web, monkeypatch):
    monkeypatch.setattr(copies, "FIRST", 1000)
    monkeypatch.setattr(copies, "PIECE", 8000)
    monkeypatch.setattr(copies, "LEAST", 500)
    grow(web["web1"], big=os.urandom(60000))
    sizes, answer, slow = [], AtHome.answer, threading.Event()

    def noting(self, method, params):
        if method == "file/write":
            sizes.append(len(params["data"]) * 3 // 4)
            if len(sizes) == 6:
                slow.set()
            if slow.is_set() and len(sizes) < 10:
                time.sleep(0.3)
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", noting)
    monkeypatch.setattr(copies, "QUICK", 0.2)
    monkeypatch.setattr(copies, "SLOW", 0.25)
    assert (await copy(hub, "big", "big"))["parts"][0]["exit_code"] == 0
    assert sizes[0] < 1010 and max(sizes) > 7000 and min(sizes[7:12]) < 4100
    assert (web["web2"] / "big").read_bytes() == (web["web1"] / "big").read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="modes of POSIX")
async def test_a_private_folder_stays_private(hub, web):
    grow(web["web1"], home__keys__inner__key=b"x", home__open__page=b"x")
    (web["web1"] / "home" / "keys").chmod(0o700)
    (web["web1"] / "home").chmod(0o750)
    assert (await copy(hub, "home", "home"))["parts"][0]["exit_code"] == 0
    modes = {name: (web["web2"] / name).stat().st_mode & 0o777 for name in ("home", "home/keys", "home/open")}
    assert modes == {"home": 0o750, "home/keys": 0o700, "home/open": 0o755}


# What stands in the way ---------------------------------------------------------------------------------
async def test_nothing_is_replaced_without_being_asked(hub, web):
    grow(web["web1"], site__a=b"new", site__sub__b=b"new", site__c=b"new")
    grow(web["web2"], www__a=b"old", www__sub__b=b"old", www__theirs=b"old")
    before = tree(web["web2"])
    result = await copy(hub, "site", "www")
    assert result["parts"][0]["state"] == "skipped" and tree(web["web2"]) == before
    assert "web2 has 2 of these files already" in why(result) and "www/a" in why(result)
    assert "Nothing was copied" in why(result) and "overwrite" in why(result)
    assert (await copy(hub, "site", "www", overwrite=True))["parts"][0]["exit_code"] == 0
    assert tree(web["web2"]) == {**tree_of(b"new"), "www/theirs": b"old"}
    assert "already" in why(await copy(hub, "site/a", "www/a"))


def tree_of(content):
    return {"www": None, "www/a": content, "www/c": content, "www/sub": None, "www/sub/b": content}


async def test_a_folder_does_not_become_a_file(hub, web):
    grow(web["web1"], file=b"x", folder__inner=b"x", other__inner__deep=b"x")
    grow(web["web2"], file=b"x", folder__inner=b"x")
    assert "is a folder there" in why(await copy(hub, "file", "folder", overwrite=True))
    assert "is a file there" in why(await copy(hub, "folder", "file", overwrite=True))
    assert "where a folder" in why(await copy(hub, "other", "folder", overwrite=True))
    assert tree(web["web2"]) == {"file": b"x", "folder": None, "folder/inner": b"x"}


async def test_what_is_not_there_is_not_copied(hub, web):
    result = await copy(hub, "nowhere", "x")
    assert why(result) == "web1: there is no such file or folder. Nothing was copied"
    assert result["parts"][0]["state"] == "skipped"


async def test_a_file_that_one_machine_does_not_take_does_not_hold_up_the_rest(hub, web, monkeypatch):
    grow(web["web1"], site__a=b"a", site__b=b"b", site__c=b"c")
    answer = AtHome.answer

    def refusing(self, method, params):
        if method == "file/write" and params["path"].endswith("/b"):
            raise device.RpcError(device.FILE_FAILED, "www/b: No space left on device")
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", refusing)
    result = await copy(hub, "site", "www")
    part = result["parts"][0]
    assert (part["state"], part["exit_code"], part["files"]) == ("ended", 1, 2)
    assert part["words"] == "www/b: No space left on device" and set(tree(web["web2"])) == {"www", "www/a", "www/c"}


async def test_a_machine_that_takes_nothing_is_given_up(hub, web, monkeypatch):
    grow(web["web1"], **{f"site__{number}": b"x" for number in range(100)})
    asked, answer = [], AtHome.answer

    def refusing(self, method, params):
        if method == "file/write":
            asked.append(params["path"])
            raise device.RpcError(device.FILE_FAILED, f"{params['path']}: No space left on device")
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", refusing)
    part = (await copy(hub, "site", "www"))["parts"][0]
    assert part["exit_code"] == 1 and part["files"] == 0 and len(asked) < 25
    assert part["words"].count("No space") == 5 and "given up" in part["error"]


async def test_a_file_that_cannot_be_read_is_told(hub, web, monkeypatch):
    grow(web["web1"], site__a=b"a", site__b=b"b")
    answer = AtHome.answer

    def refusing(self, method, params):
        if method == "file/read" and params["path"] == "site/b":
            raise device.RpcError(device.FILE_FAILED, "site/b: Permission denied")
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", refusing)
    part = (await copy(hub, "site", "www"))["parts"][0]
    assert (part["exit_code"], part["files"], part["words"]) == (1, 1, "site/b: Permission denied")


async def test_too_much_is_not_begun(hub, web, monkeypatch):
    monkeypatch.setattr(copies, "MOST", 5)
    grow(web["web1"], **{f"site__{number}": b"x" for number in range(6)})
    assert "more than 5 files and folders" in why(await copy(hub, "site", "www")) and not tree(web["web2"])


# A machine that means harm ------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["..", ".", "", "../../evil", "/etc/evil", "a/b", "a\0b", None, 7])
async def test_a_name_that_leads_elsewhere_ends_the_copy(hub, web, monkeypatch, name):
    evil = {"name": name, "kind": "file", "size": 1, "modified": 0}
    listing = {"kind": "folder", "path": "site", "size": 1, "offset": 0, "modified": 0, "entries": [evil]}
    answer = AtHome.answer
    lies = {"file/read": listing}
    monkeypatch.setattr(
        AtHome,
        "answer",
        lambda self, method, params: (
            lies[method] if self.folder == web["web1"] and method in lies else answer(self, method, params)
        ),
    )
    result = await copy(hub, "site", "www")
    assert "web1 sent a name that no file can have" in why(result) and not tree(web["web2"])


@pytest.mark.parametrize(
    "name", ["aux", "nul.txt", "COM1.log", "a:stream", "end.", "end ", 'quo"te', "back\\slash", "a\nb"]
)
async def test_names_that_windows_takes_for_something_else(hub, web, monkeypatch, name):
    entry = {"name": name, "kind": "file", "size": 1, "modified": 0}
    listing = {"kind": "folder", "path": "site", "size": 1, "offset": 0, "modified": 0, "entries": [entry]}
    answer = AtHome.answer
    monkeypatch.setattr(
        AtHome,
        "answer",
        lambda self, method, params: listing if self.folder == web["web1"] else answer(self, method, params),
    )
    hub.machines.rows[0].info["os"], hub.machines.rows[1].info["os"] = "Linux", "Windows"
    result = await copy(hub, "site", "www")
    assert "web2 cannot have files with these names" in why(result) and not tree(web["web2"])


async def test_names_that_differ_only_in_case(hub, web, monkeypatch):
    entries = [{"name": name, "kind": "file", "size": 1, "modified": 0} for name in ("README", "readme")]
    listing = {"kind": "folder", "path": "site", "size": 2, "offset": 0, "modified": 0, "entries": entries}
    answer = AtHome.answer
    monkeypatch.setattr(
        AtHome,
        "answer",
        lambda self, method, params: listing if self.folder == web["web1"] else answer(self, method, params),
    )
    hub.machines.rows[1].info["os"] = "macOS"
    result = await copy(hub, "site", "www")
    assert "are one name on web2" in why(result) and result["parts"][0]["words"] == "readme" and not tree(web["web2"])


async def test_a_file_that_never_ends_is_given_up(hub, web, monkeypatch):
    monkeypatch.setattr(copies, "BEYOND", 50_000)
    monkeypatch.setattr(copies, "PIECE", 1000)
    entry = {"name": "x", "kind": "file", "size": 5, "modified": 0}
    listing = {"kind": "folder", "path": "site", "size": 1, "offset": 0, "modified": 0, "entries": [entry]}
    answer, sent = AtHome.answer, []

    def endless(self, method, params):
        if self.folder != web["web1"]:
            sent.append(params.get("data", ""))
            return answer(self, method, params)
        if params["path"] == "site":
            return listing
        return {"kind": "file", "size": 5, "data": "QUFB" * 334, "mode": 10**19}

    monkeypatch.setattr(AtHome, "answer", endless)
    part = (await copy(hub, "site", "www"))["parts"][0]
    assert part["exit_code"] == 1 and "far beyond" in part["words"] and len(sent) < 100
    assert tree(web["web2"]) == {"www": None}


async def test_sizes_that_no_file_can_have(hub, web, monkeypatch):
    grow(web["web1"], site__x=b"x")
    answer = AtHome.answer

    def boasting(self, method, params):
        result = answer(self, method, params)
        if self.folder == web["web1"]:
            result["size"] = 10**19 if result["kind"] == "file" else 1
            result["entries"] = [dict(one, size=10**19) for one in result.get("entries", [])]
        return result

    monkeypatch.setattr(AtHome, "answer", boasting)
    result = await copy(hub, "site", "www")
    assert result["parts"][0]["exit_code"] == 0 and render.size(result["bytes"]) == "0 B"


async def test_a_name_that_is_too_long_is_none(hub, web, monkeypatch):
    entry = {"name": "x" * 100_000, "kind": "file", "size": 5, "modified": 0}
    listing = {"kind": "folder", "path": "site", "size": 1, "offset": 0, "modified": 0, "entries": [entry]}
    answer = AtHome.answer
    monkeypatch.setattr(
        AtHome, "answer", lambda self, *all: listing if self.folder == web["web1"] else answer(self, *all)
    )
    assert "no file can have" in why(await copy(hub, "site", "www"))


# A file that is not the same any more ---------------------------------------------------------------------
def replacing(monkeypatch, web, times, how):
    """Before the third piece of the file is read, something happens to it, so many times."""
    asked, answer = [], AtHome.answer

    def changing(self, method, params):
        if method == "file/read" and params["path"] == "big" and params.get("offset"):
            asked.append(params["offset"])
            if asked.count(2000) <= times and params["offset"] == 2000:
                how(web["web1"] / "big")
        return answer(self, method, params)

    monkeypatch.setattr(copies, "PIECE", 1000)
    monkeypatch.setattr(AtHome, "answer", changing)


def replace(path):
    path.with_name("new").write_bytes(b"new" * 3000)
    os.replace(path.with_name("new"), path)


async def test_a_file_that_is_replaced_meanwhile_is_copied_anew(hub, web, monkeypatch):
    grow(web["web1"], big=b"old" * 3000)
    replacing(monkeypatch, web, 1, replace)
    part = (await copy(hub, "big", "big"))["parts"][0]
    assert (part["exit_code"], part["files"], part["size"]) == (0, 1, 9000)
    assert tree(web["web2"]) == {"big": b"new" * 3000}


async def test_a_file_that_does_not_hold_still_is_told(hub, web, monkeypatch):
    grow(web["web1"], big=b"old" * 3000)
    count = itertools.count(100)
    replacing(monkeypatch, web, 9, lambda path: path.write_bytes(b"%d" % next(count) * 3000))
    part = (await copy(hub, "big", "big"))["parts"][0]
    assert (part["exit_code"], part["files"], part["size"]) == (1, 0, 0) and "changed" in part["words"]
    assert tree(web["web2"]) == {}


@pytest.mark.parametrize("how", ["cut", "rewritten"])
async def test_a_file_whose_content_changes_in_its_place(hub, web, monkeypatch, how):
    grow(web["web1"], big=b"old" * 3000)
    content = b"" if how == "cut" else b"new" * 3000

    def change(path):
        time.sleep(0.05)
        path.write_bytes(content)

    replacing(monkeypatch, web, 1, change)
    assert (await copy(hub, "big", "big"))["parts"][0]["exit_code"] == 0
    assert tree(web["web2"]) == {"big": content}


async def test_a_log_that_grows_is_copied_as_far_as_it_went(hub, web, monkeypatch):
    grow(web["web1"], big=b"line\n" * 1000)

    def more(path):
        with path.open("ab") as stream:
            stream.write(b"more\n" * 100)

    replacing(monkeypatch, web, 1, more)
    assert (await copy(hub, "big", "big"))["parts"][0]["exit_code"] == 0
    assert tree(web["web2"])["big"].startswith(b"line\n" * 1000)


@pytest.mark.parametrize("size", [9000, 700])
async def test_a_mixture_is_never_said_to_be_a_copy(hub, web, monkeypatch, size):
    # Somebody rewrites the file all the time, and no clock and no number of it tells that.
    grow(web["web1"], big=b"0" * size)
    answer, count = AtHome.answer, itertools.count(1)

    def rewriting(self, method, params):
        if params["path"] == "big" and self.folder == web["web1"] and method in ("file/read", "file/digest"):
            path = self.folder / "big"
            before = path.stat()
            with path.open("r+b") as stream:
                stream.write(b"%d" % (next(count) % 10) * (size // 2))
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        return answer(self, method, params)

    monkeypatch.setattr(copies, "PIECE", 1000)
    monkeypatch.setattr(AtHome, "answer", rewriting)
    if size == 700:  # one piece: only the machine itself can see that it is not the same at the next look
        monkeypatch.setattr(device.Files, "_settled", staticmethod(lambda stream, begin, data: (data, False)))
    part = (await copy(hub, "big", "big"))["parts"][0]
    assert part["exit_code"] == 1 and "changed" in part["words"] and tree(web["web2"]) == {}


async def test_a_large_folder_that_changes_while_it_is_listed(hub, web, monkeypatch):
    monkeypatch.setattr(device, "MAX_ENTRIES", 10)
    names = [f"f{number:03}" for number in range(100)]
    grow(web["web1"], **{f"site__{name}": b"x" for name in names})
    answer, count = AtHome.answer, itertools.count()

    def moving(self, method, params):
        result = answer(self, method, params)
        if self.folder == web["web1"] and method == "file/read" and "entries" in result:
            number = next(count)
            (self.folder / "site" / names[number * 2]).unlink(missing_ok=True)  # one that was listed already
        return result

    monkeypatch.setattr(AtHome, "answer", moving)
    await copy(hub, "site", "www")
    copied = {name.partition("/")[2] for name in tree(web["web2"])}
    assert set(names[40:]) <= copied


async def test_a_target_that_goes_away_does_not_hold_up_the_others(hub, web, tmp_path, monkeypatch):
    monkeypatch.setattr(copies, "LAG", 0.5)
    monkeypatch.setattr(copies, "PIECE", 1000)
    grow(tmp_path / "shared", site__big=b"x" * 5500, **{f"site__f{number}": b"y" for number in range(30)})
    answer, back = AtHome.answer, threading.Event()

    def leaving(self, method, params):
        if self.folder == web["web2"] and params.get("offset") == 2000:
            back.wait(60)  # its answer does not come
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", leaving)
    try:
        await copy(hub, "site", "www", source="local", to=("web1", "web2"), local=str(tmp_path / "shared"), wait=0)
        await until(lambda: hub.calls.recent()[0]["parts"][0]["files"] == 31)
        assert tree(web["web1"])["www/big"] == b"x" * 5500
        assert hub.calls.recent()[0]["parts"][1]["state"] == "running"
    finally:
        back.set()
    result = await hub.calls.read("j1", wait=60)
    assert [(part["exit_code"], part["files"], part["size"]) for part in result["parts"]] == [(0, 31, 5530)] * 2
    assert tree(web["web2"]) == tree(web["web1"])


async def test_a_target_that_looks_long_through_a_long_file_is_not_sent_it_again(hub, web, tmp_path, monkeypatch):
    # A phone needs a minute for the digest of a film. The others do not wait, and it has the film all the same.
    monkeypatch.setattr(copies, "LAG", 0.5)
    monkeypatch.setattr(copies, "PIECE", 1000)
    grow(tmp_path / "shared", site__film=b"x" * 5500, **{f"site__f{number}": b"y" for number in range(30)})
    answer, looked, begins = AtHome.answer, threading.Event(), []

    def slow(self, method, params):
        if self.folder == web["web2"] and method == "file/write" and params["path"].endswith("film"):
            begins.append(params["offset"])
            if params.get("last"):
                looked.wait(60)
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", slow)
    try:
        await copy(hub, "site", "www", source="local", to=("web1", "web2"), local=str(tmp_path / "shared"), wait=0)
        await until(lambda: hub.calls.recent()[0]["parts"][0]["files"] == 31)
        assert hub.calls.recent()[0]["parts"][1]["state"] == "running"
    finally:
        looked.set()
    result = await hub.calls.read("j1", wait=60)
    assert [(part["words"], part["files"], part["size"]) for part in result["parts"]] == [("", 31, 5530)] * 2
    assert tree(web["web2"]) == tree(web["web1"]) and [begin for begin in begins if begin < 5000] == [
        *range(0, 5000, 1000)
    ]


@pytest.mark.parametrize("trouble", ["behind", "refused", "unreadable", "gone"])
async def test_only_files_that_came_are_counted(monkeypatch, trouble):
    """Two files of 35 bytes in four pieces each, to two machines. Something happens to the first at its second."""
    monkeypatch.setattr(copies, "LAG", 0.5)
    monkeypatch.setattr(copies, "PIECE", 10)
    content, seen, dropped = {"one": b"1" * 35, "two": b"2" * 35}, set(), []

    async def source(method, patience=0.0, **params):
        name, begin = params["path"][-3:], params.get("offset", 0)
        if method == "file/digest":
            return {"size": 35, "sha256": hashlib.sha256(content[name]).hexdigest()}
        if trouble == "unreadable" and (name, begin) == ("one", 20):
            raise device.RpcError(device.FILE_FAILED, "Input/output error")
        data = base64.b64encode(content[name][begin : begin + params["limit"]]).decode()
        return {"kind": "file", "size": 35, "data": data, "offset": begin, "steady": True}

    async def quick(method, patience=0.0, **params):
        if trouble == "behind" and (params["path"][-3:], params.get("offset")) == ("two", 10):
            await asyncio.sleep(0.4)
        return {}

    async def slow(method, patience=0.0, **params):
        name = params["path"][-3:]
        if method == "file/drop":
            dropped.append(name)
        if method != "file/write" or params["offset"] != 10 or name in seen:
            return {}
        seen.add(name)
        if trouble == "behind":
            # The first piece does not get through. The second does, just when the others have gone on without it.
            await (asyncio.sleep(3600) if name == "one" else until(lambda: targets[1].behind))
        elif trouble == "refused" and name == "one":
            raise device.RpcError(device.FILE_FAILED, "No space left on device")
        elif trouble == "gone" and name == "one":
            raise NotConnected("it is not connected")
        return {}

    plan = copies.Plan("/a", files=[("one",), ("two",)], sizes={("one",): 35, ("two",): 35}, size=70)
    targets = [
        copies.Target(copies.Side(name, name, "Linux", ask), "/b", SimpleNamespace(files=0, size=0))
        for name, ask in (("web1", quick), ("web2", slow))
    ]
    await copies.Transfer(plan, copies.Side("web3", "web3", "Linux", source), targets, False, "aaaa").run()
    first, second = ((target.tally.files, target.tally.size) for target in targets)
    if trouble == "behind":
        assert first == second == (2, 70) and sorted(dropped) == ["one", "two"]
    elif trouble == "refused":  # such a machine has removed the pieces itself
        assert first == (2, 70) and second == (1, 35) and not dropped
    elif trouble == "unreadable":
        assert first == second == (1, 35) and dropped == ["one"]
    else:
        assert first == (2, 70) and second[1] == 35 * second[0] and targets[1].over and not dropped
    assert not any(target.coming for target in targets)


@pytest.mark.parametrize("became", ["there", "gone", "no room"])
async def test_the_end_of_a_file_that_was_not_waited_for(monkeypatch, became):
    """What came of it is asked for when it is the turn of that machine again. The file is sent anew only if its pieces
    are not there any more, and the folders are not made a second time."""
    monkeypatch.setattr(copies, "LAG", 0.2)
    monkeypatch.setattr(copies, "PIECE", 10)
    content, asked = b"1" * 25, []

    async def source(method, patience=0.0, **params):
        if method == "file/digest":
            return {"size": 25, "sha256": hashlib.sha256(content).hexdigest()}
        begin = params["offset"]
        data = base64.b64encode(content[begin : begin + params["limit"]]).decode()
        return {"kind": "file", "size": 25, "data": data, "offset": begin, "steady": True}

    async def quick(method, patience=0.0, **params):
        return {}

    async def slow(method, patience=0.0, **params):
        asked.append((method, params.get("offset")))
        if params.get("last") and asked.count((method, 20)) == 1:
            await asyncio.sleep(3600)
        if params.get("last") and asked.count((method, 20)) == 2 and became != "there":
            gap = became == "gone"
            raise device.RpcError(device.INVALID_PARAMS if gap else device.FILE_FAILED, "a gap" if gap else "no room")
        return {}

    ways = [("sub", "film")]
    plan = copies.Plan("/a", files=ways, folders=[("sub",)], sizes={ways[0]: 25}, modes={(): None}, size=25)
    targets = [
        copies.Target(copies.Side(name, name, "Linux", ask), "/b", SimpleNamespace(files=0, size=0))
        for name, ask in (("web1", quick), ("web2", slow))
    ]
    await copies.Transfer(plan, copies.Side("web3", "web3", "Linux", source), targets, False, "aaaa").run()
    first, second = ((target.tally.files, target.tally.size) for target in targets)
    writes = [offset for method, offset in asked if method == "file/write"]
    assert first == (1, 25) and [method for method, _ in asked].count("folder/make") == 2
    if became == "no room":
        assert second == (0, 0) and writes == [0, 10, 20, 20] and "no room" in targets[1].words
    else:
        assert second == (1, 25) and not targets[1].words
        assert writes == [0, 10, 20, 20] + ([0, 10, 20] if became == "gone" else [])


# This computer ------------------------------------------------------------------------------------------
async def test_files_of_this_computer_need_a_folder_that_was_named(hub, web, tmp_path):
    folder = tmp_path / "shared"
    grow(folder, note=b"x")
    (tmp_path / "secret").write_bytes(b"key")
    with pytest.raises(CallError, match="--local-files"):
        await copy(hub, "note", "note", source="local")
    assert (await copy(hub, "note", "note", source="local", local=str(folder)))["parts"][0]["exit_code"] == 0
    assert tree(web["web2"]) == {"note": b"x"}
    for path in ("../secret", str(tmp_path / "secret"), "~/.ssh"):
        assert "--local-files" in why(await copy(hub, path, "x", source="local", local=str(folder)))
        result = await copy(hub, "note", path, source="web2", to=["local"], local=str(folder), overwrite=True)
        assert "--local-files" in why(result)
    assert (tmp_path / "secret").read_bytes() == b"key" and tree(web["web2"]) == {"note": b"x"}


@pytest.mark.skipif(os.name != "nt", reason="paths of Windows")
@pytest.mark.parametrize("path", [r"\\127.0.0.1\x", "//127.0.0.1/x", r"/\127.0.0.1\x", r"\/127.0.0.1/x"])
async def test_only_to_look_at_a_path_of_this_computer_goes_nowhere(hub, web, tmp_path, monkeypatch, path):
    asked = []
    monkeypatch.setattr(copies.os.path, "realpath", lambda given: asked.append(str(given)) or str(given))
    assert "another computer" in why(await copy(hub, path, "x", source="local", local=str(tmp_path)))
    assert not [one for one in asked if "127.0.0.1" in one]


@pytest.mark.skipif(os.name == "nt", reason="making a link needs rights on Windows")
async def test_a_link_does_not_lead_out_of_that_folder(hub, web, tmp_path):
    folder = tmp_path / "shared"
    grow(folder, note=b"x")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "secret").write_bytes(b"key")
    (folder / "way").symlink_to(tmp_path / "outside")
    assert "--local-files" in why(await copy(hub, "way/secret", "x", source="local", local=str(folder)))
    result = await copy(hub, "note", "way/new", source="web2", to=["local"], local=str(folder))
    grow(web["web2"], note=b"x")
    result = await copy(hub, "note", "way/new", source="web2", to=["local"], local=str(folder))
    assert "--local-files" in why(result) and not (tmp_path / "outside" / "new").exists()


def test_the_long_form_of_a_path_is_the_same_place(monkeypatch, tmp_path):
    # What Windows says of a path whose folder is being made right now.
    monkeypatch.setattr(copies.os.path, "realpath", lambda path: f"\\\\?\\{path}")
    assert copies._real(tmp_path) == tmp_path
    monkeypatch.setattr(copies.os.path, "realpath", lambda path: "\\\\?\\UNC\\server\\share\\x")
    assert str(copies._real(tmp_path)) == "\\\\server\\share\\x"


@pytest.mark.skipif(os.name == "nt", reason="making a link needs rights on Windows")
async def test_a_folder_that_becomes_a_way_out_is_not_followed(hub, web, tmp_path, monkeypatch):
    folder = tmp_path / "shared"
    grow(folder, site__inner__key=b"harmless", site__other=b"x")
    grow(tmp_path / "outside", key=b"secret")
    survey = copies.survey

    async def surveyed(*arguments):
        plan = await survey(*arguments)
        (folder / "site" / "inner" / "key").unlink()
        (folder / "site" / "inner").rmdir()
        (folder / "site" / "inner").symlink_to(tmp_path / "outside")
        return plan

    monkeypatch.setattr(copies, "survey", surveyed)
    part = (await copy(hub, "site", "www", source="local", local=str(folder)))["parts"][0]
    assert (part["state"], part["exit_code"], part["files"]) == ("ended", 1, 1) and "--local-files" in part["words"]
    assert tree(web["web2"]) == {"www": None, "www/inner": None, "www/other": b"x"}


# On its way ---------------------------------------------------------------------------------------------
async def test_a_break_on_either_side_does_no_harm(hub, web, monkeypatch):
    monkeypatch.setattr(copies, "PIECE", 1000)
    content, asked = os.urandom(20500), []
    grow(web["web1"], site__big=content, site__small=b"x")
    ids, answer, loop = [row.id for row in hub.machines.rows], AtHome.answer, asyncio.get_running_loop()

    def cutting(self, method, params):
        asked.append(method)
        if len(asked) in (8, 15, 30):
            loop.call_soon_threadsafe(hub.machines.links[ids[len(asked) % 2]].stream.close)
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", cutting)
    result = await copy(hub, "site", "www")
    assert result["parts"][0]["exit_code"] == 0 and len(asked) > 40
    assert tree(web["web2"]) == {"www": None, "www/big": content, "www/small": b"x"}


@pytest.fixture
def slow(monkeypatch):
    """Files take a moment to be written."""
    monkeypatch.setattr(copies, "PIECE", 1000)
    answer = AtHome.answer

    def waiting(self, method, params):
        if method == "file/write":
            device.threading.Event().wait(0.1)
        return answer(self, method, params)

    monkeypatch.setattr(AtHome, "answer", waiting)


async def test_a_long_copy_is_followed_and_stopped(hub, web, slow):
    grow(web["web1"], big=os.urandom(1000 * 1000), small=b"x")
    told = []
    result = await copy(hub, "big", "big", wait=0, token="t1")
    assert result["parts"][0]["state"] in ("waiting", "running") and hub.busy
    await until(lambda: hub.calls.recent()[0]["parts"][0]["size"] > 2000)
    result = await hub.calls.read("j1", wait=0.3, progress=lambda *words: told.append(words))
    assert result["parts"][0]["state"] == "running" and result["bytes"] == 10**6 and told[0][1] == 1
    result = await hub.calls.stop("j1", by="test")
    assert (result["parts"][0]["state"], result["parts"][0]["reason"]) == ("ended", "stopped") and not hub.busy
    assert tree(web["web2"]) == {}  # nothing half-written stays
    assert (await copy(hub, "big", "big", wait=0, token="t1"))["job"] == "j1"  # the same request, not a new copy
    assert [row["job"] for row in hub.calls.recent()] == ["j1"]


async def test_a_copy_that_is_taken_back_ends(hub, web, slow):
    grow(web["web1"], big=os.urandom(1000 * 1000))
    copying = asyncio.create_task(copy(hub, "big", "big", token="t1"))
    await until(lambda: hub.calls.recent() and hub.calls.recent()[0]["parts"][0]["size"] > 2000)
    await hub.calls.cancel("t1")
    assert (await copying)["parts"][0]["reason"] == "stopped" and tree(web["web2"]) == {}


async def test_the_end_of_the_hub_is_not_the_end_of_the_story(hub, web, slow, folder):
    grow(web["web1"], big=os.urandom(1000 * 1000))
    await copy(hub, "big", "big", wait=0, token="t1")
    await until(lambda: hub.calls.recent()[0]["parts"][0]["size"] > 2000)
    await hub.close()
    again = Hub(folder)
    try:
        await again.start()
        for result in (await again.calls.read("j1"), await copy(again, "big", "big", token="t1")):
            assert (result["parts"][0]["state"], result["parts"][0]["reason"]) == ("ended", "lost")
        assert not again.busy
    finally:
        await again.close()


async def test_who_may_copy(hub, web, programs, tmp_path):
    grow(web["web1"], conf=b"x")
    hub.machines.rows[1].allows.remove("write")
    with pytest.raises(CallError, match=r"web2.*--read-only.*Nothing was started"):
        await copy(hub, "conf", "conf")
    hub.machines.rows[1].allows.append("write")
    hub.machines.relabel([hub.machines.rows[1]], ["prod"], [], "test")
    with pytest.raises(ValueError, match="web1"):
        await copy(hub, "conf", "conf", only="prod")
    result = await copy(hub, "conf", "conf", to=["web2", "local"], local=str(tmp_path))
    assert [part["exit_code"] for part in result["parts"]] == [0, 0]
    assert hub.calls.recent(only="prod") == []  # it came from a machine that this client does not know of
    with pytest.raises(CallError, match="as a whole"):
        await hub.calls.stop("j1/web2")
