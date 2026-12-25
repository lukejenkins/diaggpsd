"""NMEA output sinks: whole sentences for a slow reader, and safe start-up."""
from __future__ import annotations

import math
import os
import re
import socket
import sys
from types import SimpleNamespace

import pytest

from diaggpsd import nmea

LINE = re.compile(rb"\$[^$*\r\n]*\*[0-9A-F]{2}\r\n")


def epoch(n: int) -> str:
    return "".join(nmea.sentence(f"GPTXT,{n:05d},{i}," + "x" * 60) for i in range(8))


def assert_whole_lines(data: bytes) -> int:
    lines = data.splitlines(keepends=True)
    if lines and not lines[-1].endswith(b"\n"):
        lines.pop()                       # the read simply stopped mid-line
    assert [x for x in lines if not LINE.fullmatch(x)] == []
    return len(lines)


def test_a_pty_reader_that_pauses_never_sees_a_torn_sentence(tmp_path):
    sink = nmea.PtySink(str(tmp_path / "gps0"))
    fd = os.open(sink.slave_name, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    got = b""

    def drain():
        nonlocal got
        while True:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                return
            got += chunk

    try:
        for n in range(200):              # far more than a pty buffers
            sink.write(epoch(n))
        for n in range(200, 260):         # the reader is back
            drain()
            sink.write(epoch(n))
        drain()
    finally:
        os.close(fd)
        sink.close()
    assert assert_whole_lines(got) > 60 * 8 - 1
    assert b"GPTXT,00259,7," in got, "the newest sentences were lost"


def test_a_tcp_reader_that_pauses_never_sees_a_torn_sentence():
    sink = nmea.TcpSink("127.0.0.1", 0)
    c = socket.socket()
    c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    c.connect(("127.0.0.1", sink.port))
    try:
        while not sink.clients:
            pass
        next(iter(sink.clients)).setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        for n in range(400):
            sink.write(epoch(n))
        c.settimeout(0.05)
        got = b""
        for n in range(400, 460):
            try:
                while True:
                    got += c.recv(65536)
            except TimeoutError:
                pass
            sink.write(epoch(n))
        try:
            while True:
                got += c.recv(65536)
        except TimeoutError:
            pass
    finally:
        c.close()
        sink.close()
    assert assert_whole_lines(got) > 60
    assert b"GPTXT,00459,7," in got


def test_pty_link_never_replaces_a_regular_file(tmp_path):
    precious = tmp_path / "notes.txt"
    precious.write_text("keep me")
    with pytest.raises(OSError):
        nmea.open_sink(f"pty:{precious}")
    assert precious.read_text() == "keep me"


def test_pty_link_replaces_a_stale_link(tmp_path):
    link = tmp_path / "gps0"
    link.symlink_to("/dev/pts/gone")
    sink = nmea.open_sink(f"pty:{link}")
    assert os.readlink(link) == sink.slave_name
    sink.close()


def test_closed_stdout_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    with pytest.raises(OSError, match="stdout is closed"):
        nmea.open_sink("-")


@pytest.mark.parametrize("deg,want", [(359.97, "0.0"), (359.94, "359.9"), (0.0, "0.0"), (-90.0, "270.0")])
def test_course_stays_below_360(deg, want):
    pos = SimpleNamespace(gps_week=2300, gps_tow_ms=200_000_000, pos_source=8,
                          lat_rad=0.2, lon_rad=-0.3, alt_m=1.0, vel_e=1.0, vel_n=1.0,
                          heading_rad=math.radians(deg), hdop=1.0, vdop=1.0, pdop=1.0)
    assert nmea.from_position(pos)[1].split(",")[8] == want


def test_a_half_sent_epoch_is_finished_before_anything_new():
    """The send takes ``room`` bytes, then would block."""
    out = bytearray()
    room = 0

    def send(piece):
        nonlocal room
        if not room:
            raise BlockingIOError
        n = min(room, len(piece))
        out.extend(piece[:n])
        room -= n
        return n

    tail = b""
    for n, room in enumerate([1000, 100, 0, 30, 10_000, 10_000, 0, 10_000]):
        tail = nmea._send_whole(send, tail, epoch(n).encode())
    assert tail == b""
    assert_whole_lines(bytes(out))
    seen = [int(x) for x in re.findall(rb"GPTXT,(\d{5}),7,", out)]
    assert seen == [0, 1, 4, 5, 7]       # 2, 3 and 6 were dropped whole, not sent late
