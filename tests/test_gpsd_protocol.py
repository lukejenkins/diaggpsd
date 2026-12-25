"""gpsd client commands: framing, WATCH, POLL, DEVICES, malformed input."""
from __future__ import annotations

import dataclasses
import json
import math
import re
import socket
import time

import pytest

from diaggrok.parsers.diag_0x1476 import Diag0x1476
from diaggrok.parsers.diag_0x1477 import Diag0x1477, GpsSv
from diaggpsd.gpsd_server import GpsdServer


def _make(cls, **kw):
    vals = {f.name: 0 for f in dataclasses.fields(cls)
            if f.default is dataclasses.MISSING
            and f.default_factory is dataclasses.MISSING}
    vals.update(kw)
    return cls(**vals)


def _fix(**kw):
    return _make(Diag0x1476, **{
        "pos_source": 8, "gps_week": 2400, "gps_tow_ms": 1000,
        "lat_rad": math.radians(12.3456), "lon_rad": math.radians(-98.7654),
        "alt_m": 100.0, "hdop": 0.9, "vdop": 1.3, "pdop": 1.6, **kw})


def _gps(prn=7):
    return _make(Diag0x1477, svs=[_make(
        GpsSv, sv_id=prn, carrier_noise=4000, azimuth=1.0, elevation=0.5)])


class Client:
    def __init__(self, srv):
        self.s = socket.create_connection(srv._server_sock.getsockname(), timeout=5)
        self.f = self.s.makefile("rb")
        assert self.read()["class"] == "VERSION"

    def send(self, data: bytes):
        self.s.sendall(data)

    def read(self) -> dict:
        line = self.f.readline()
        assert line.endswith(b"\r\n"), line
        return json.loads(line)

    def until(self, cls: str) -> dict:
        for _ in range(50):
            m = self.read()
            if m["class"] == cls:
                return m
        raise AssertionError(cls)

    def close(self):
        self.f.close()
        self.s.close()


@pytest.fixture
def server():
    s = GpsdServer(host="127.0.0.1", port=0)
    s.start()
    yield s
    s.stop()


@pytest.fixture
def client(server):
    c = Client(server)
    yield c
    c.close()


def test_watch_enable_with_semicolon(server, client):
    client.send(b'?WATCH={"enable":true,"json":true};\r\n')
    assert client.until("WATCH")["enable"] is True
    server.push_position(_fix())
    assert client.until("TPV")["mode"] == 3


@pytest.mark.parametrize("line", [
    b'?WATCH={"enable":false};\n', b'?WATCH={"enable":false}\r\n',
    b'?WATCH={"enable":false};'])
def test_watch_disable_stops_the_stream(server, client, line):
    client.send(b'?WATCH={"enable":true};\n')
    client.until("WATCH")
    client.send(line)
    assert client.until("WATCH")["enable"] is False
    server.push_position(_fix())
    client.send(b"?DEVICES;\n")
    assert client.read()["class"] == "DEVICES"      # no TPV came first


def test_several_commands_on_one_line(client):
    client.send(b"?DEVICES;?POLL;\n")
    assert [client.read()["class"], client.read()["class"]] == ["DEVICES", "POLL"]


def test_a_semicolon_ends_a_command_without_a_newline(client):
    client.send(b"?DEVICES;")
    assert client.read()["class"] == "DEVICES"


def test_a_command_may_arrive_in_pieces(client):
    client.send(b"?DEV")
    time.sleep(0.05)
    client.send(b"ICES;\n")
    assert client.read()["class"] == "DEVICES"


def test_a_semicolon_inside_a_json_string_is_not_a_separator(client):
    client.send(b'?WATCH={"device":"a;b\\";c","enable":false};?POLL;\n')
    assert client.read()["class"] == "DEVICES"
    assert client.read() == {"class": "WATCH", "enable": False, "json": True,
                             "nmea": False, "raw": 0, "scaled": False, "timing": False}
    assert client.read()["class"] == "POLL"


@pytest.mark.parametrize("bad", [
    b"?WATCH=5;\n", b"?WATCH=[1];\n", b'?WATCH={"enable:false};\n', b"?WATCH=;\n",
    b"?WATCH=" + b"[" * 3000 + b";\n", b"?FOO;\n", b"hello\n"])
def test_bad_requests_get_an_error_and_do_not_subscribe(server, client, bad):
    client.send(bad)
    assert client.read()["class"] == "ERROR"
    server.push_position(_fix())
    client.send(b"?DEVICES;\n")                      # the connection still works
    assert client.read()["class"] == "DEVICES"


def test_an_endless_line_is_cut_off(client):
    try:
        for _ in range(64):
            client.send(b"x" * 4096)
        client.s.settimeout(5)
        while client.s.recv(4096):
            pass
    except (ConnectionResetError, BrokenPipeError):
        pass


def test_version_command(client):
    client.send(b"?VERSION;\n")
    assert client.read()["class"] == "VERSION"


# --- POLL / DEVICES ---------------------------------------------------------

def test_poll_before_any_report_is_inactive(client):
    client.send(b"?POLL;\n")
    p = client.read()
    assert (p["active"], p["tpv"], p["sky"]) == (0, [], [])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", p["time"])


def test_poll_returns_the_latest_tpv_and_sky(server, client):
    server.push_position(_fix(gps_tow_ms=1000))
    server.push_position(_fix(gps_tow_ms=2000))
    server.push_sky(_gps(7))
    client.send(b"?POLL;\n")
    p = client.read()
    assert p["active"] == 1
    assert len(p["tpv"]) == len(p["sky"]) == 1
    assert p["tpv"][0]["class"] == "TPV" and p["tpv"][0]["time"].endswith("44.000Z")
    assert p["tpv"][0]["lat"] == pytest.approx(12.3456)
    assert [s["PRN"] for s in p["sky"][0]["satellites"]] == [7]


def test_poll_does_not_report_old_data_as_fresh(server, client):
    clk = [100.0]
    server._clock = lambda: clk[0]
    server.push_position(_fix())
    server.push_sky(_gps())
    clk[0] += server.FRESH_S + 0.1
    client.send(b"?POLL;?DEVICES;\n")
    p = client.read()
    assert (p["active"], p["tpv"], p["sky"]) == (0, [], [])
    assert "activated" not in client.read()["devices"][0]


def test_poll_with_a_sky_but_no_position_says_mode_0(server, client):
    server.push_sky(_gps())
    client.send(b"?POLL;\n")
    p = client.read()
    assert p["active"] == 1
    assert p["tpv"] == [{"class": "TPV", "device": "diaggpsd", "mode": 0}]


def test_devices_reports_activation(server, client):
    client.send(b"?DEVICES;\n")
    assert client.read()["devices"] == [{"class": "DEVICE", "path": "diaggpsd"}]
    server.push_position(_fix())
    client.send(b"?DEVICES;?DEVICE;\n")
    dev = client.read()["devices"][0]
    assert re.match(r"\d{4}-\d\d-\d\dT", dev["activated"])
    assert client.read() == dev


def test_reports_name_the_device(server, client):
    client.send(b"?WATCH={};\n")
    client.until("WATCH")
    server.push_position(_fix())
    server.push_sky(_gps())
    assert client.until("TPV")["device"] == "diaggpsd"
    assert client.until("SKY")["device"] == "diaggpsd"


@pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6")
def test_an_ipv6_listen_address():
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
    except OSError:
        pytest.skip("no IPv6 loopback")
    s = GpsdServer(host="::1", port=0)
    s.start()
    try:
        with socket.create_connection(s._server_sock.getsockname()[:2], timeout=5) as c:
            assert b'"VERSION"' in c.recv(4096)
    finally:
        s.stop()
