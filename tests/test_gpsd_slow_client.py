"""A client that stops reading must not hold up the DIAG loop or other clients."""
from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from diaggpsd import gpsd_server
from diaggpsd.gpsd_server import GpsdServer


@pytest.fixture
def server():
    s = GpsdServer(host="127.0.0.1", port=0)
    s.start()
    yield s
    s.stop()


def _watch(server, rcvbuf=None):
    s = socket.socket()
    if rcvbuf:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    s.settimeout(10)
    s.connect(server._server_sock.getsockname())
    s.sendall(b'?WATCH={"enable":true};\n')
    buf = b""
    while b'"WATCH"' not in buf or not buf.endswith(b"\r\n"):
        buf += s.recv(4096)
    return s


BIG = {"class": "SKY", "satellites": ["x" * 100] * 400}       # about 41 kB


def test_a_stalled_client_never_blocks_the_loop(server):
    stalled = _watch(server, rcvbuf=4096)
    done = threading.Event()
    worst = [0.0]

    def loop():
        for _ in range(1500):                                  # about 60 MB
            t = time.perf_counter()
            server._push_to_watchers(BIG)
            worst[0] = max(worst[0], time.perf_counter() - t)
        done.set()

    threading.Thread(target=loop, daemon=True).start()
    try:
        assert done.wait(20), "a client that does not read blocked the push loop"
        # Generous: a loaded test host can preempt us, but no send() may wait.
        assert worst[0] < 0.5
        deadline = time.monotonic() + 5
        while server._watchers and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not server._watchers, "the stalled client was not dropped"
    finally:
        stalled.close()


def test_a_healthy_client_gets_everything_next_to_a_stalled_one(server):
    stalled = _watch(server, rcvbuf=4096)
    good = _watch(server)
    got = []

    def reader():
        with good.makefile("rb") as f:
            for line in f:
                got.append(json.loads(line)["n"])
                if got[-1] == 999:
                    return

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    for n in range(1000):
        server._push_to_watchers({**BIG, "n": n})
        time.sleep(0.0005)
    t.join(20)
    assert got == list(range(1000))
    stalled.close()
    good.close()


def test_replies_and_pushes_do_not_interleave(server, monkeypatch):
    monkeypatch.setattr(gpsd_server, "_MAX_BACKLOG", 1 << 30)    # not under test here
    c = _watch(server, rcvbuf=4096)
    huge = {"class": "SKY", "pad": "x" * 6_000_000}     # more than a socket buffer
    pusher = threading.Thread(
        target=lambda: [server._push_to_watchers(huge) for _ in range(4)], daemon=True)
    pusher.start()
    time.sleep(0.1)                                     # a push is part-way out
    c.sendall(b"?DEVICES;" * 20 + b"\n")
    kinds = []
    with c.makefile("rb") as f:
        for _ in range(24):
            kinds.append(json.loads(f.readline())["class"])     # fails on a torn line
    pusher.join(10)
    c.close()
    assert sorted(kinds) == ["DEVICES"] * 20 + ["SKY"] * 4


def test_a_reply_survives_a_half_closed_request(server):
    # printf '?DEVICES;\n' | nc HOST 2947
    with socket.create_connection(server._server_sock.getsockname(), timeout=5) as s:
        s.sendall(b"?DEVICES;\n")
        s.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := s.recv(4096):
            data += chunk
    assert [json.loads(x)["class"] for x in data.splitlines()] == ["VERSION", "DEVICES"]


def test_stop_disconnects_every_client(server):
    a = _watch(server)
    b = socket.create_connection(server._server_sock.getsockname(), timeout=5)
    assert b.recv(4096)
    server.stop()
    a.settimeout(5)
    assert a.recv(4096) == b"" and b.recv(4096) == b""
    a.close()
    b.close()


def test_a_reading_client_survives_a_burst(server):
    """A stream that catches up after a pause pushes thousands of messages at
    once. A client that reads must get them all, not be taken for a stalled one."""
    c = _watch(server)
    got = []

    def reader():
        with c.makefile("rb") as f:
            for line in f:
                got.append(json.loads(line)["n"])
                if got[-1] == 2999:
                    return

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    for n in range(3000):
        server._push_to_watchers({"class": "TPV", "n": n, "pad": "x" * 200})
    t.join(20)
    assert got == list(range(3000))
    c.close()


def test_many_requests_in_one_write_are_all_answered(server):
    c = _watch(server)
    c.sendall(b"?VERSION;" * 2000)
    with c.makefile("rb") as f:
        replies = [json.loads(f.readline())["class"] for _ in range(2000)]
    assert set(replies) == {"VERSION"}
    c.close()


def test_the_writer_sends_everything_queued_at_once():
    """One send per message falls behind a busy loop and looks like a stall."""
    first_send, release = threading.Event(), threading.Event()
    sends = []

    class Sock:
        def sendall(self, data):
            sends.append(data)
            if len(sends) == 1:
                first_send.set()
                release.wait(10)

        def shutdown(self, how):
            pass

        def close(self):
            pass

    client = gpsd_server._Client(Sock(), "t")
    client.send(b"0\n")
    assert first_send.wait(10)
    for n in range(1, 500):
        client.send(b"%d\n" % n)
    release.set()
    client.close()
    assert len(sends) == 2
    assert b"".join(sends).split() == [b"%d" % n for n in range(500)]
