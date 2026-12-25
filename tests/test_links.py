"""The link to a machine when the machine, or the line to it, is slow, silent or frozen."""

import asyncio
import contextlib
import json
import socket
import sys
import time

import machine_pilot_device as device
import pytest
from bench import paired, until

from machine_pilot.hub import links
from machine_pilot.hub.links import Link, LinkLost, NoAnswer, Stream

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(links, "PING_EVERY", 0.2)
    monkeypatch.setattr(links, "SILENCE", 1.0)
    monkeypatch.setattr(links, "SLOWEST", 2_000_000)


class Peer:
    """A machine that takes and gives bytes as slowly as a test wants."""

    def __init__(self):
        self.awake, self.speaking = asyncio.Event(), asyncio.Lock()
        self.awake.set()  # cleared: it reads nothing more
        self.asked, self.dumb = [], set()  # methods that it never answers
        self.per_second = 0  # bytes that it reads; 0 for as fast as they come
        self.big = 0  # an answer to `big` has so many bytes, and goes out as slowly as it reads

    async def serve(self, reader, writer):
        try:
            while True:
                line = b""
                while not line.endswith(b"\n"):
                    await self.awake.wait()
                    if self.per_second:
                        await asyncio.sleep(0.02)
                    data = await reader.read(max(1, self.per_second // 50) if self.per_second else 65536)
                    if not data:
                        return
                    line += data
                for one in line.splitlines():
                    asyncio.create_task(self._answer(writer, json.loads(one)))  # noqa: RUF006
        except (OSError, ValueError):
            pass

    async def _answer(self, writer, message):
        self.asked.append(message["method"])
        if message["method"] in self.dumb:
            return
        result = {"data": "x" * self.big} if message["method"] == "big" else {}
        line = device.encode({"jsonrpc": "2.0", "id": message["id"], "result": result})
        step = max(1, self.per_second // 50) if self.per_second else len(line)
        with contextlib.suppress(OSError):
            await self._say(writer, line, step)

    async def _say(self, writer, line, step):
        async with self.speaking:
            for place in range(0, len(line), step):
                writer.write(line[place : place + step])
                await writer.drain()
                if self.per_second:
                    await asyncio.sleep(0.02)


@pytest.fixture
async def peer():
    return Peer()


@pytest.fixture
async def link(peer):
    """A link to that machine, over sockets with little room, so that what is not read soon stays here."""
    listening = socket.socket()
    listening.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
    listening.bind(("127.0.0.1", 0))
    listening.listen(1)
    server = await asyncio.start_server(peer.serve, sock=listening, limit=8192)
    raw = socket.socket()
    raw.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
    raw.setblocking(False)
    await asyncio.get_running_loop().sock_connect(raw, listening.getsockname())
    made = Link(Stream(*await asyncio.open_connection(sock=raw), "127.0.0.1"))
    serving = asyncio.create_task(made.serve())
    yield made
    made.close("the test is over")
    peer.awake.set()
    await asyncio.wait({serving}, timeout=5)
    server.close()


async def test_a_machine_that_falls_silent_is_noticed(link, peer):
    assert await link.ask("ping") == {}
    peer.awake.clear()  # its system still takes what is sent, and nobody there reads it
    began = time.monotonic()
    await until(lambda: link.why, 30)
    assert "silent" in link.why and time.monotonic() - began < 20


async def test_what_the_system_has_taken_may_still_be_on_its_way(peer, monkeypatch):
    # Nothing waits here any more, and nothing comes back before the machine has read all that.
    monkeypatch.setattr(links, "SLOWEST", 200_000)
    peer.per_second = 400_000
    server = await asyncio.start_server(peer.serve, "127.0.0.1", 0, limit=8192)
    raw = socket.create_connection(server.sockets[0].getsockname())
    raw.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4_000_000)
    raw.setblocking(False)
    link = Link(Stream(*await asyncio.open_connection(sock=raw), "127.0.0.1"))
    serving = asyncio.create_task(link.serve())
    assert await link.ask("file/write", patience=20, data="x" * 1_200_000) == {} and not link.why
    link.close("the test is over")
    await asyncio.wait({serving}, timeout=5)
    server.close()


async def test_a_machine_that_freezes_is_noticed_while_much_is_sent(link, peer):
    assert await link.ask("ping") == {}
    peer.awake.clear()
    began = time.monotonic()
    with pytest.raises(LinkLost, match="silent"):
        await link.ask("file/write", data="x" * 4_000_000)
    assert time.monotonic() - began < 25 and link.why
    with pytest.raises(LinkLost):
        await link.ask("ping")


async def test_a_slow_line_is_not_a_dead_one(link, peer):
    peer.per_second = 400_000  # so this takes three times as long as a dead machine is waited for
    began = time.monotonic()
    for _ in range(8):
        assert await link.ask("file/write", patience=2.0, data="x" * 150_000) == {}
    assert time.monotonic() - began > 2 and not link.why


@pytest.mark.skipif(
    sys.platform in ("win32", "darwin"),
    reason="these take much of a message at once and do not tell how far it has come",
)
async def test_the_time_for_an_answer_begins_when_the_question_has_left(link, peer):
    peer.per_second = 400_000
    assert await link.ask("file/write", patience=1.0, data="x" * 1_200_000) == {} and not link.why


async def test_a_long_answer_takes_its_time(link, peer):
    peer.per_second, peer.big = 400_000, 1_200_000
    answer = await link.ask("big", patience=1.0)
    assert len(answer["data"]) == 1_200_000 and not link.why


async def test_a_request_that_is_never_answered_does_not_end_the_others(link, peer):
    # Such as a file on a disk of the network that does not come.
    peer.dumb.add("file/read")
    with pytest.raises(NoAnswer, match="did not answer"):
        await link.ask("file/read", patience=0.5)
    assert not link.why and await link.ask("job/list") == {}
    await until(lambda: peer.asked.count("ping") >= 3)
    assert not link.why


async def test_what_is_small_does_not_wait_for_all_that_is_large(link, peer):
    peer.per_second = 1_000_000
    large = [asyncio.create_task(link.ask("file/write", data="x" * 500_000)) for _ in range(6)]
    await asyncio.sleep(0.1)
    await link.ask("job/stop")
    assert peer.asked.index("job/stop") < len(large)  # after what was on its way, and before the rest
    await asyncio.gather(*large)


async def test_a_machine_that_does_not_read_does_not_fill_the_memory(link, peer):
    peer.awake.clear()
    asking = [asyncio.create_task(link.ask("file/write", data="x" * 1_000_000)) for _ in range(20)]
    await asyncio.sleep(0.4)
    assert link.stream.unsent < 2_500_000
    assert all(isinstance(one, LinkLost) for one in await asyncio.gather(*asking, return_exceptions=True))


async def test_a_link_that_is_not_needed_is_closed(peer, link):
    link._idle = 0.6
    await link.ask("job/list")
    await until(lambda: link.why, 5)
    assert "nobody needed" in link.why


async def test_a_machine_that_comes_back_is_served_though_its_old_connection_is_frozen(
    hub, programs, monkeypatch, tmp_path
):
    monkeypatch.setattr(links, "SILENCE", 60.0)
    program, row = await paired(hub, programs, "web1")
    old = hub.machines.links[row.id]
    stuck = asyncio.Event()

    async def nowhere(*_, **__):
        await stuck.wait()

    monkeypatch.setattr(old.stream, "tell", nowhere)  # what is said to it does not leave any more
    home = device.make_private(tmp_path / "web1-again" / "device")
    program.device.pairing.save(home / "pairing.json")
    programs("web1-again", present=False).serve()
    await until(lambda: hub.machines.links[row.id] is not old)
    result = await hub.calls.run("echo hello", ["web1"], wait=20)
    assert result["parts"][0]["exit_code"] == 0
    stuck.set()
