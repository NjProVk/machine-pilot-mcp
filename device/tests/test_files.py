"""Files of a machine: read from any place, listed, and written whole or not at all."""

import errno
import hashlib
import io
import os
import stat
import subprocess
import sys
import threading
import time

import machine_pilot_device as device
import pytest

LINES = b"".join(b"line %d\n" % number for number in range(1, 1001))


@pytest.fixture
def files(tmp_path, tmp_path_factory, monkeypatch):
    monkeypatch.setattr(device.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return device.Files(tmp_path_factory.mktemp("own") / "pieces")


def left(files):
    """What the program keeps among its own files of those that are on their way."""
    return [path for path in files.folder.glob("*") if path.suffix != ".lock"]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(files, path, data, chunk=1000, identifier="write-0001", **options):
    """As a hub does it: pieces one after the other, the last of them with the digest of the whole."""
    place = 0
    while True:
        piece = data[place : place + chunk]
        last = place + len(piece) >= len(data)
        options_now = dict(options, sha256=sha(data)) if last else options
        answer = files.write(str(path), identifier, place, piece, last, **options_now)
        place += len(piece)
        if last:
            return answer


# Reading ------------------------------------------------------------------------------------------------
def test_a_file_is_read_from_any_byte(files, tmp_path):
    (tmp_path / "log").write_bytes(LINES)
    whole = files.read(str(tmp_path / "log"), 0, 1 << 20)
    assert (whole["kind"], whole["data"], whole["offset"], whole["size"]) == ("file", LINES, 0, len(LINES))
    assert files.read(str(tmp_path / "log"), 5, 4)["data"] == LINES[5:9]
    end = files.read(str(tmp_path / "log"), -7, 100)
    assert (end["offset"], end["data"]) == (len(LINES) - 7, LINES[-7:])
    past = files.read(str(tmp_path / "log"), 1 << 30, 10)
    assert (past["offset"], past["data"]) == (len(LINES), b"")
    assert abs(whole["modified"] - time.time()) < 60
    if os.name != "nt":
        assert whole["mode"] == stat.S_IMODE((tmp_path / "log").stat().st_mode)


@pytest.mark.parametrize(
    ("asked", "first", "begins"),
    [(1, 1, b"line 1\n"), (500, 500, b"line 500\n"), (1000, 1000, b"line 1000\n"), (-1, 1000, b"line 1000\n"),
     (-10, 991, b"line 991\n"), (-5000, 1, b"line 1\n"), (1001, 1001, b""), (9999, 1001, b"")],
)  # fmt: skip
def test_a_file_is_read_from_any_line(files, tmp_path, asked, first, begins):
    (tmp_path / "log").write_bytes(LINES)
    found = files.read(str(tmp_path / "log"), 0, 1 << 20, line=asked)
    assert (found["line"], found["lines"]) == (first, 1000) and found["data"].startswith(begins)
    assert found["data"] == LINES[found["offset"] :]


def test_lines_of_a_file_without_a_last_newline(files, tmp_path):
    (tmp_path / "log").write_bytes(b"one\ntwo")
    assert files.read(str(tmp_path / "log"), 0, 100, line=-1)["data"] == b"two"
    assert files.read(str(tmp_path / "log"), 0, 100, line=1)["lines"] == 2
    (tmp_path / "log").write_bytes(b"")
    empty = files.read(str(tmp_path / "log"), 0, 100, line=1)
    assert (empty["lines"], empty["line"], empty["data"]) == (0, 1, b"")


def test_a_line_far_into_a_big_file_is_found(files, tmp_path):
    (tmp_path / "big").write_bytes(LINES * 2000)  # some 18 MB
    began = time.monotonic()
    found = files.read(str(tmp_path / "big"), 0, 20, line=1500 * 1000 + 7)
    assert found["data"].startswith(b"line 7\n") and found["lines"] == 2000000 and time.monotonic() - began < 5


def test_the_lines_of_a_very_long_file_are_not_counted(files, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "WHOLE", 1000)
    monkeypatch.setattr(device, "BLOCK", 64)  # so that the search goes over many blocks
    (tmp_path / "log").write_bytes(LINES)
    found = files.read(str(tmp_path / "log"), 0, 9, line=500)
    assert (found["data"], found["line"], found["lines"]) == (b"line 500\n", 500, None)
    found = files.read(str(tmp_path / "log"), 0, 1000, line=-2)
    assert (found["data"], found["line"], found["lines"]) == (b"line 999\nline 1000\n", None, None)
    assert files.read(str(tmp_path / "log"), 0, 7, line=-5000)["data"] == b"line 1\n"
    past = files.read(str(tmp_path / "log"), 0, 7, line=5000)
    assert past["data"] == b"" and past["offset"] == past["size"] == len(LINES)
    assert files.read(str(tmp_path / "log"), 0, 7, digest=True)["sha256"] == ""


def test_text_in_utf_16_has_lines_too(files, tmp_path):
    # Windows PowerShell writes it with ">", and some programs their logs.
    for encoding in ("utf-16", "utf-16-be"):
        text = ("\ufeff" if encoding == "utf-16-be" else "") + "перший\r\nдругий\r\n"
        (tmp_path / "log").write_bytes(text.encode(encoding))
        found = files.read(str(tmp_path / "log"), 0, 1000, line=2)
        assert found["data"].decode() == "другий\r\n" and (found["line"], found["lines"]) == (2, 2)
        assert found["size"] == len(text.encode(encoding))
        assert files.read(str(tmp_path / "log"), 0, 1000)["data"] == text.encode(encoding)  # by bytes: as it is


def test_a_digest_is_made_when_it_is_asked_for(files, tmp_path):
    (tmp_path / "file").write_bytes(LINES)
    assert files.read(str(tmp_path / "file"), 0, 0, digest=True)["sha256"] == sha(LINES)
    assert "sha256" not in files.read(str(tmp_path / "file"), 0, 0)


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="there is no /proc here")
def test_a_file_whose_size_is_not_told(files):
    whole = files.read("/proc/self/status", 0, 1 << 20)
    assert whole["data"].startswith(b"Name:") and whole["size"] == len(whole["data"])
    assert files.read("/proc/self/status", 10**6, 100)["data"] == b""
    assert files.read("/proc/self/status", 0, 100, line=2)["line"] == 2


def test_a_piece_that_changes_while_it_is_read_is_read_again(files, tmp_path, monkeypatch):
    # Else it could be half of one version and half of the next.
    path, looks = tmp_path / "conf", []
    path.write_bytes(b"old" * 100)
    settled = device.Files._settled

    def rewriting(stream, begin, data):
        if len(looks) < 1:
            looks.append(data)
            path.write_bytes(b"new" * 100)
        return settled(stream, begin, data)

    monkeypatch.setattr(device.Files, "_settled", staticmethod(rewriting))
    seen = files.read(str(path), 0, 1000, steady=True)
    assert looks == [b"old" * 100] and (seen["data"], seen["steady"]) == (b"new" * 100, True)
    assert "steady" not in files.read(str(path), 0, 1000)


def test_a_file_that_never_holds_still_is_told(files, tmp_path):
    class Restless(io.FileIO):
        def read(self, size=-1):
            self.count = getattr(self, "count", 0) + 1
            return b"%d" % (self.count % 10) * 3

    (tmp_path / "file").write_bytes(b"abc")
    with Restless(str(tmp_path / "file")) as stream:
        data, steady = device.Files._settled(stream, 0, b"abc")
    assert len(data) == 3 and steady is False


def test_a_file_that_somebody_is_writing_is_waited_for(files, tmp_path):
    # Two looks one right after the other would see the same half.
    path = tmp_path / "conf"
    path.write_bytes(b"old" * 1000)

    def rewrite():
        with path.open("r+b") as stream:
            for _ in range(20):
                stream.write(b"new" * 50)
                stream.flush()
                time.sleep(0.01)

    writing = threading.Thread(target=rewrite)
    writing.start()
    time.sleep(0.05)
    seen = files.read(str(path), 0, 10000, steady=True)
    writing.join()
    assert seen["data"] == b"new" * 1000 and seen["steady"] is True


def test_the_digest_of_the_beginning_of_a_file(files, tmp_path):
    (tmp_path / "log").write_bytes(b"line\n" * 1000)
    assert files.digest(str(tmp_path / "log"), 5000) == {"size": 5000, "sha256": sha(b"line\n" * 1000)}
    assert files.digest(str(tmp_path / "log"), 5) == {"size": 5, "sha256": sha(b"line\n")}
    assert files.digest(str(tmp_path / "log"), 9999)["size"] == 5000  # it is shorter now
    with pytest.raises(device.RpcError, match="is not a file"):
        files.digest(str(tmp_path), 5)


def test_a_folder_is_paged_by_name(files, tmp_path):
    # What is added or removed between two pages must not hide a file that nobody touched.
    names = ["f%02d" % number for number in range(10)]
    for name in names:
        (tmp_path / name).write_bytes(b"")
    first = files.read(str(tmp_path), 0, 4)
    for name in ("f01", "f02"):
        (tmp_path / name).unlink()
    (tmp_path / "a-new-one").write_bytes(b"")
    second = files.read(str(tmp_path), 0, 4, after=first["next"])
    third = files.read(str(tmp_path), 0, 4, after=second["next"])
    found = [entry["name"] for page in (first, second, third) for entry in page["entries"]]
    assert found == names and "next" not in third
    with pytest.raises(device.RpcError) as refused:
        files.read(str(tmp_path), after="nonsense")
    assert refused.value.code == device.INVALID_PARAMS


@pytest.mark.skipif(os.name != "nt", reason="paths of Windows")
@pytest.mark.parametrize(
    "path",
    [
        r"\\127.0.0.1\none\x",
        "//127.0.0.1/none/x",
        r"/\127.0.0.1/none/x",
        r"\\?\UNC\127.0.0.1\none\x",
        r"\??\C:\x",
        r"\\.\pipe\x",
    ],
)
def test_a_path_does_not_lead_to_another_computer(files, path):
    # Windows would go there at once, and introduce the user to whoever answers.
    for ask in (
        lambda: files.read(path),
        lambda: files.make_folder(path),
        lambda: files.write(path, "write-0001", 0, b"", True, sha256=sha(b"")),
    ):
        with pytest.raises(device.RpcError, match="a command can") as refused:
            ask()
        assert refused.value.code == device.INVALID_PARAMS


def test_a_path_begins_at_home(files, tmp_path):
    (tmp_path / "notes").write_bytes(b"x")
    for path in ("notes", "~/notes", str(tmp_path / "notes")):
        assert files.read(path, 0, 10)["path"] == str(tmp_path / "notes")


def test_a_folder_is_its_list(files, tmp_path):
    folder = tmp_path / "дім"
    folder.mkdir()
    for name in ("b.txt", "a.txt", "C.txt"):
        (folder / name).write_bytes(b"12345")
    (folder / "sub").mkdir()
    listed = files.read(str(folder), 0, 100)
    assert listed["kind"] == "folder" and listed["size"] == 4
    assert [(entry["name"], entry["kind"]) for entry in listed["entries"]] == [
        ("a.txt", "file"), ("b.txt", "file"), ("C.txt", "file"), ("sub", "folder")]  # fmt: skip
    assert listed["entries"][0]["size"] == 5 and listed["entries"][0]["modified"] > 0
    part = files.read(str(folder), 1, 2)
    assert (part["offset"], [entry["name"] for entry in part["entries"]]) == (1, ["b.txt", "C.txt"])
    assert files.read(str(folder), 0, 2, line=2) == part and files.read(str(folder), 0, 2, line=-3) == part


@pytest.mark.skipif(os.name == "nt", reason="making a link needs rights on Windows")
def test_links_are_shown_as_links(files, tmp_path):
    (tmp_path / "real").write_bytes(b"x")
    (tmp_path / "link").symlink_to("real")
    (tmp_path / "broken").symlink_to("nowhere")
    os.mkfifo(str(tmp_path / "pipe"))
    kinds = {entry["name"]: entry["kind"] for entry in files.read(str(tmp_path), 0, 100)["entries"]}
    assert kinds == {"real": "file", "link": "link", "broken": "link", "pipe": "other"}
    assert files.read(str(tmp_path / "link"), 0, 10)["data"] == b"x"
    with pytest.raises(device.RpcError, match="not a file"):  # reading it would wait for ever
        files.read(str(tmp_path / "pipe"), 0, 10)


@pytest.mark.skipif(os.name != "nt", reason="junctions are of Windows")
def test_a_junction_is_a_link(files, tmp_path):
    folder = tmp_path / "folder"
    (folder / "real").mkdir(parents=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(folder / "way"), str(folder / "real")], check=True)
    kinds = {entry["name"]: entry["kind"] for entry in files.read(str(folder), 0, 100)["entries"]}
    assert kinds == {"real": "folder", "way": "link"}


@pytest.mark.skipif(sys.platform != "linux", reason="only here a name can be any bytes")
def test_a_name_that_is_not_text_can_be_told(files, tmp_path):
    with open(os.fsencode(str(tmp_path)) + b"/caf\xe9", "wb"):
        pass
    entry = files.read(str(tmp_path), 0, 100)["entries"][0]
    assert (entry["name"], entry["kind"]) == ("caf\ufffd", "other")  # by that name nobody finds it
    device.encode(entry)


@pytest.mark.parametrize("path", ["nowhere", "nowhere/deeper", "\x00", "", "\ud800", 7])
def test_a_file_that_is_not_there(files, path):
    with pytest.raises(device.RpcError) as refused:
        files.read(path, 0, 10)
    assert refused.value.code in (device.NO_SUCH_FILE, device.INVALID_PARAMS)


# Writing ------------------------------------------------------------------------------------------------
def test_a_file_is_written_in_pieces_and_appears_whole(files, tmp_path):
    target = tmp_path / "new" / "deeper" / "file.txt"
    files.write(str(target), "write-0001", 0, LINES[:1000], False)
    assert not target.exists() and target.parent.exists()
    answer = write(files, target, LINES)
    assert answer == {"path": str(target), "size": len(LINES), "result": "created"}
    assert target.read_bytes() == LINES and [path.name for path in target.parent.iterdir()] == ["file.txt"]
    assert write(files, target, b"other", identifier="write-0002")["result"] == "replaced"
    assert target.read_bytes() == b"other"
    assert write(files, target, b"other", identifier="write-0004")["result"] == "same"
    assert [path.name for path in target.parent.iterdir()] == ["file.txt"]
    assert write(files, tmp_path / "empty", b"", identifier="write-0003")["size"] == 0


def test_a_piece_or_an_end_that_comes_twice_does_no_harm(files, tmp_path):
    # The connection broke, and the hub does not know what arrived.
    target = tmp_path / "file"
    files.write(str(target), "write-0001", 0, b"abc", False)
    files.write(str(target), "write-0001", 0, b"abc", False)
    for _ in range(2):
        answer = files.write(str(target), "write-0001", 3, b"def", True, sha256=sha(b"abcdef"))
        assert answer["size"] == 6 and target.read_bytes() == b"abcdef"
    with pytest.raises(device.RpcError, match="gap") as refused:
        files.write(str(target), "write-0002", 5, b"x", False)
    assert refused.value.code == device.INVALID_PARAMS


def test_an_end_that_another_process_has_reached_first(files, tmp_path, monkeypatch):
    # The connection of a server broke. The old program there is still at the last piece when the new one gets it again.
    target, content = tmp_path / "file", b"abcdef"
    old = device.Files(files.folder)
    old.write(str(target), "write-0001", 0, content[:3], False)
    digest = device._digest

    def slowly(path):
        monkeypatch.setattr(device, "_digest", digest)
        assert old.write(str(target), "write-0001", 3, content[3:], True, sha256=sha(content))["result"] == "created"
        return digest(path)

    monkeypatch.setattr(device, "_digest", slowly)
    answer = files.write(str(target), "write-0001", 3, content[3:], True, sha256=sha(content))
    assert answer["result"] == "same" and target.read_bytes() == content
    assert not left(files)


def test_what_arrived_damaged_is_not_put_in_place(files, tmp_path):
    (tmp_path / "file").write_bytes(b"old")
    with pytest.raises(device.RpcError, match="damaged"):
        files.write(str(tmp_path / "file"), "write-0001", 0, b"new", True, sha256=sha(b"other"))
    assert (tmp_path / "file").read_bytes() == b"old" and len(list(tmp_path.iterdir())) == 1


def test_a_file_that_changed_since_it_was_read_is_left_alone(files, tmp_path):
    target = tmp_path / "file"
    target.write_bytes(b"old")
    for _ in range(2):  # the second time as when the answer to the first was lost
        assert write(files, target, b"new", if_sha256=sha(b"old"))["size"] == 3
    with pytest.raises(device.RpcError) as refused:
        write(files, target, b"newer", identifier="write-0002", if_sha256=sha(b"old"))
    assert refused.value.code == device.CHANGED and target.read_bytes() == b"new"
    with pytest.raises(device.RpcError) as refused:
        write(files, tmp_path / "gone", b"x", identifier="write-0003", if_sha256=sha(b"old"))
    assert refused.value.code == device.CHANGED


def test_whoever_has_to_wait_too_long_for_another_writer_loses_nothing(files, tmp_path, monkeypatch):
    files.write(str(tmp_path / "file"), "write-0001", 0, b"abc", False)
    with monkeypatch.context() as patch:
        patch.setattr(device.FileLock, "acquire", lambda self, **_: False)
        with pytest.raises(device.RpcError) as refused:
            files.write(str(tmp_path / "file"), "write-0001", 3, b"def", True, sha256=sha(b"abcdef"))
    assert refused.value.code == device.BUSY  # so the hub asks again
    told = files.write(str(tmp_path / "file"), "write-0001", 3, b"def", True, sha256=sha(b"abcdef"))
    assert told["result"] == "created" and (tmp_path / "file").read_bytes() == b"abcdef"


def test_two_who_edit_a_file_at_once_do_not_undo_each_other(files, tmp_path, monkeypatch):
    # Both have read the same content. Over ssh each hub has a program of its own there.
    target, other = tmp_path / "file", device.Files(files.folder)
    target.write_bytes(b"old")
    put, results, second = device.Files._put, {}, []

    def edit(program, identifier, content):
        try:
            told = program.write(str(target), identifier, 0, content, True, sha256=sha(content), if_sha256=sha(b"old"))
            results[content] = told["result"]
        except device.RpcError as exc:
            results[content] = exc.code

    def slowly(self, *arguments):
        if not second:
            second.append(threading.Thread(target=edit, args=(other, "write-0002", b"second")))
            second[0].start()
            time.sleep(0.3)
        return put(self, *arguments)

    monkeypatch.setattr(device.Files, "_put", slowly)
    edit(files, "write-0001", b"first")
    second[0].join(20)
    assert results == {b"first": "replaced", b"second": device.CHANGED} and target.read_bytes() == b"first"


def test_a_file_is_replaced_only_when_that_was_asked(files, tmp_path):
    (tmp_path / "file").write_bytes(b"old")
    with pytest.raises(device.RpcError) as refused:
        write(files, tmp_path / "file", b"new", overwrite=False)
    assert refused.value.code == device.EXISTS and (tmp_path / "file").read_bytes() == b"old"
    with pytest.raises(device.RpcError):  # already the first piece is refused
        files.write(str(tmp_path / "file"), "write-0002", 0, b"n", False, overwrite=False)
    assert write(files, tmp_path / "file", b"old", overwrite=False)["result"] == "same"
    assert len(list(tmp_path.iterdir())) == 1  # and nothing half-written stays
    (tmp_path / "folder").mkdir()
    with pytest.raises(device.RpcError, match="folder"):
        write(files, tmp_path / "folder", b"new")


@pytest.mark.skipif(os.name == "nt", reason="modes and links of POSIX")
def test_a_replaced_file_keeps_its_mode_and_its_link(files, tmp_path):
    real = tmp_path / "real"
    real.write_bytes(b"old")
    real.chmod(0o640)
    (tmp_path / "link").symlink_to("real")
    write(files, tmp_path / "link", b"new")
    assert (tmp_path / "link").is_symlink() and real.read_bytes() == b"new"
    assert stat.S_IMODE(real.stat().st_mode) == 0o640
    write(files, tmp_path / "script", b"#!/bin/sh\n", identifier="write-0002", mode=0o755)
    assert os.access(str(tmp_path / "script"), os.X_OK)
    write(files, tmp_path / "bits", b"x", identifier="write-0003", mode=0o6777)
    assert not (tmp_path / "bits").stat().st_mode & (stat.S_ISUID | stat.S_ISGID)


def test_a_file_with_two_names_stays_one_file(files, tmp_path):
    (tmp_path / "one").write_bytes(b"old and longer")
    os.link(str(tmp_path / "one"), str(tmp_path / "two"))
    assert write(files, tmp_path / "one", b"new")["result"] == "replaced"
    assert (tmp_path / "two").read_bytes() == b"new" and len(list(tmp_path.iterdir())) == 2


def test_a_disk_that_fills_up_while_a_file_is_written_over(files, tmp_path, monkeypatch):
    target = tmp_path / "file"
    target.write_bytes(b"old")
    os.link(str(target), str(tmp_path / "other name"))  # so it is written over and not replaced

    def full(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(device, "_reserve", full)  # there is no room for it: that is known before anything is lost
    with pytest.raises(device.RpcError, match="No space left"):
        write(files, target, LINES, identifier="write-0001")
    assert target.read_bytes() == b"old" and not left(files)
    monkeypatch.undo()
    monkeypatch.setattr(device.shutil, "copyfileobj", full)  # it is gone in the middle of the work all the same
    with pytest.raises(device.RpcError, match=r"damaged now.*whole in") as refused:
        write(files, target, LINES, identifier="write-0002")
    device.Files(files.folder)
    kept = str(refused.value).rpartition(" whole in ")[2]
    with open(kept, "rb") as stream:
        assert stream.read() == LINES


def test_room_for_a_longer_file_is_taken_before_it_is_written(tmp_path):
    with open(str(tmp_path / "file"), "w+b") as stream:
        stream.write(b"old")
        device._reserve(stream, 3, 100000)
        stream.seek(0)
        assert stream.read(3) == b"old" and os.fstat(stream.fileno()).st_size == 100000


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid") or os.getuid() == 0, reason="needs a common user")
def test_a_file_in_a_folder_where_nothing_can_be_created(files, tmp_path):
    folder = tmp_path / "etc"
    folder.mkdir()
    (folder / "conf").write_bytes(b"old and longer")
    folder.chmod(0o500)
    try:
        assert write(files, folder / "conf", b"new" * 1000)["result"] == "replaced"
        assert (folder / "conf").read_bytes() == b"new" * 1000 and not left(files)
        with pytest.raises(device.RpcError, match="ermission"):
            write(files, folder / "other", b"new", identifier="write-0002")
    finally:
        folder.chmod(0o700)


def test_a_read_only_file_is_left_alone(files, tmp_path):
    if hasattr(os, "getuid") and os.getuid() == 0:
        pytest.skip("root may write everything")
    (tmp_path / "file").write_bytes(b"old")
    (tmp_path / "file").chmod(stat.S_IREAD)
    with pytest.raises(device.RpcError) as refused:
        write(files, tmp_path / "file", b"new")
    assert refused.value.code == device.FILE_FAILED and (tmp_path / "file").read_bytes() == b"old"
    (tmp_path / "file").chmod(stat.S_IREAD | stat.S_IWRITE)
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.skipif(os.name != "nt", reason="rights as Windows has them")
def test_a_replaced_file_keeps_its_rights(files, tmp_path):
    # sshd of Windows does not take a key file whose rights are not exactly those it wants.
    target = tmp_path / "administrators_authorized_keys"
    target.write_bytes(b"old")
    user = os.environ["USERNAME"]
    subprocess.run(["icacls", str(target), "/inheritance:r", "/grant", user + ":F"], check=True, capture_output=True)

    def rights():
        return subprocess.run(["icacls", str(target)], check=True, capture_output=True).stdout

    before = rights()
    assert write(files, target, b"new")["result"] == "replaced"
    assert rights() == before and target.read_bytes() == b"new" and len(list(tmp_path.iterdir())) == 1


@pytest.mark.skipif(os.name != "nt", reason="only Windows locks files that are open")
def test_a_file_that_another_program_holds(files, tmp_path):
    (tmp_path / "file").write_bytes(b"old and longer")
    with open(str(tmp_path / "file"), "rb"):  # Python shares what it opens for writing, but not for replacing
        assert write(files, tmp_path / "file", b"new")["result"] == "replaced"
    assert (tmp_path / "file").read_bytes() == b"new" and len(list(tmp_path.iterdir())) == 1


def test_forgotten_pieces_are_cleared_away(files, tmp_path, monkeypatch):
    one, two, old = tmp_path / "one", tmp_path / "two", time.time() - 2 * 86400
    for folder in (one, two):
        files.write(str(folder / "file"), "write-" + folder.name + "-1", 0, b"abc", False)
    forgotten, fresh = next(one.iterdir()), next(two.iterdir())
    os.utime(str(forgotten), (old, old))
    device.Files(files.folder)  # when the program starts, and wherever the file was to go
    assert not forgotten.exists() and fresh.exists() and len(left(files)) == 1
    os.utime(str(fresh), (old, old))
    monkeypatch.setattr(device, "SWEEP_EVERY", 0)  # a program may run for months
    files.write(str(one / "file"), "write-three-1", 0, b"abc", False)
    assert not fresh.exists() and len(left(files)) == 1
    files.drop(str(one / "file"), "write-three-1")  # the hub gave up
    assert not list(one.iterdir()) and not left(files)


@pytest.mark.parametrize("identifier", ["write-one-1", "write-long-1"])
def test_nothing_stays_of_a_file_whose_writing_was_killed(files, tmp_path, monkeypatch, identifier):
    # Such as by a power cut, however small the file is.
    def killed(*_):
        raise KeyboardInterrupt

    if "long" in identifier:
        files.write(str(tmp_path / "file"), identifier, 0, b"", False)
    monkeypatch.setattr(files, "_put", killed)
    with pytest.raises(KeyboardInterrupt):
        files.write(str(tmp_path / "file"), identifier, 0, b"abc", True, sha256=sha(b"abc"))
    piece, old = next(tmp_path.iterdir()), time.time() - 2 * 86400
    os.utime(str(piece), (old, old))
    device.Files(files.folder)
    assert not list(tmp_path.iterdir()) and not left(files)


def test_a_damaged_note_removes_nothing_but_itself(files, tmp_path):
    (tmp_path / "mine").write_bytes(b"x")
    kept, old = files.folder, time.time() - 2 * 86400
    kept.mkdir()
    for name, content in (("write-0001.at", str(tmp_path / "mine").encode()), ("write-0002.at", b"\xff\xfe\x00")):
        (kept / name).write_bytes(content)
        os.utime(str(kept / name), (old, old))
    os.utime(str(tmp_path / "mine"), (old, old))
    device.Files(kept)
    files.remove("0001")
    assert (tmp_path / "mine").exists() and not list(kept.iterdir())


def test_a_file_that_comes_at_once_leaves_no_note(files, tmp_path):
    write(files, tmp_path / "file", b"x")
    assert [path.name for path in tmp_path.iterdir()] == ["file"]
    write(files, tmp_path / "long", LINES, identifier="write-0002")
    assert not left(files)


@pytest.mark.parametrize("identifier", ["", "../../x", "a" * 65, "UPPER-0001", None])
def test_the_name_of_a_write_is_only_ever_a_name(files, tmp_path, identifier):
    with pytest.raises(device.RpcError) as refused:
        files.write(str(tmp_path / "file"), identifier, 0, b"x", True, sha256=sha(b"x"))
    assert refused.value.code == device.INVALID_PARAMS and list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="modes of POSIX")
def test_a_folder_that_others_may_not_enter_stays_one(files, tmp_path):
    (tmp_path / "private").mkdir(mode=0o700)
    assert files.read(str(tmp_path / "private"))["mode"] == 0o700
    assert next(one for one in files.read(str(tmp_path))["entries"] if one["name"] == "private")["mode"] == 0o700
    files.make_folder(str(tmp_path / "copy"), 0o700)
    files.make_folder(str(tmp_path / "strict"), 0o500)
    assert stat.S_IMODE((tmp_path / "copy").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "strict").stat().st_mode) == 0o700  # something is still to go into it
    files.make_folder(str(tmp_path / "copy"), 0o755)
    assert stat.S_IMODE((tmp_path / "copy").stat().st_mode) == 0o700  # it was there already


def test_folders_are_made(files, tmp_path, monkeypatch):
    made = files.make_folder(str(tmp_path / "a" / "b"))
    assert made == {"path": str(tmp_path / "a" / "b"), "created": True}
    assert files.make_folder(str(tmp_path / "a" / "b"))["created"] is False
    (tmp_path / "file").write_bytes(b"x")
    with pytest.raises(device.RpcError) as refused:
        files.make_folder(str(tmp_path / "file"))
    assert refused.value.code == device.EXISTS
    with pytest.raises(device.RpcError) as refused:
        files.make_folder(str(tmp_path / "file" / "inner" / "more"))
    assert refused.value.code == device.EXISTS and "inner" not in str(refused.value)
    monkeypatch.setattr(os.path, "lexists", lambda path: False)  # whatever was in the way has gone at this moment
    with pytest.raises(device.RpcError, match="not a folder"):
        files.make_folder(str(tmp_path / "file"))
