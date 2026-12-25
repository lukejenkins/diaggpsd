"""``--diag-port tcp-connect:HOST[:PORT]``: dial a DIAG listener on the device.

Two kinds of listener exist. A fan-out (diagbarf) armed the log mask itself and
ignores what a client writes; a plain ``/dev/diag`` relay (``diag_socket_log -l``)
passes commands through and arms nothing. ``Listener`` plays either one on a real
socket with synthetic records.
"""
from __future__ import annotations

import errno
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from diaggpsd import diaggpsd
from test_daemon_live_path import (
    LAT, LON, TOW, daemon, error_lines, free_port, position_frame, wait_for)
from test_nmea_5535 import hdlc

APP = Path(__file__).resolve().parents[1]
LOG_CONFIG, BAD_CMD = 0x73, 0x13
DISABLE, RANGES, SET_MASK = 0, 1, 3


class Listener:
    """A device-side DIAG listener. ``relay``: answers commands, streams only
    what a client armed. Otherwise a fan-out: always streams, ignores writes."""

    def __init__(self, relay: bool, family=socket.AF_INET, host="127.0.0.1"):
        self.relay = relay
        self.commands: list[bytes] = []
        self.armed: set[int] = set()
        self.ever_armed: set[int] = set()
        self.hang_up = threading.Event()
        self._stop = threading.Event()
        self.srv = socket.socket(family, socket.SOCK_STREAM)
        self.srv.bind((host, 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self._stop.set()
        self.srv.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def ops(self) -> list[int]:
        return [struct.unpack_from("<I", c, 4)[0] for c in self.commands if c[0] == LOG_CONFIG]

    def _answer(self, req: bytes) -> bytes:
        if req[0] != LOG_CONFIG:
            return bytes([BAD_CMD]) + req
        op = struct.unpack_from("<I", req, 4)[0]
        reply = struct.pack("<B3xII", LOG_CONFIG, op, 0)
        if op == RANGES:
            return reply + struct.pack("<16I", 0, 0xFFF, *[0] * 9, 0x1FF, *[0] * 4)
        if op == SET_MASK:
            group, bits = struct.unpack_from("<II", req, 8)
            mask = req[16:]
            self.armed -= {c for c in self.armed if c >> 12 == group}
            self.armed |= {group << 12 | b for b in range(bits) if mask[b // 8] >> (b % 8) & 1}
            self.ever_armed |= self.armed
        elif op == DISABLE:
            self.armed.clear()
        return reply

    def _serve(self):
        try:
            conn, _ = self.srv.accept()
        except OSError:
            return
        conn.settimeout(0.05)
        buf, epoch = b"", 0
        with conn:
            while not self._stop.is_set() and not self.hang_up.is_set():
                try:
                    data = conn.recv(65536)
                    if not data:
                        return
                    buf += data
                except TimeoutError:
                    pass
                except OSError:
                    return
                try:
                    while b"\x7e" in buf:
                        esc, buf = buf.split(b"\x7e", 1)
                        req = esc.replace(b"\x7d\x5e", b"\x7e").replace(b"\x7d\x5d", b"\x7d")[:-2]
                        self.commands.append(req)
                        if self.relay:
                            conn.sendall(hdlc(self._answer(req)))
                    if not self.relay or 0x1476 in self.armed:
                        conn.sendall(position_frame(tow=TOW + 1000 * epoch))
                        epoch += 1
                except OSError:
                    return


class Daemon:
    """diaggpsd as a subprocess, with stderr in a file so it cannot fill a pipe."""

    def __init__(self, tmp_path, *argv):
        self.err = tmp_path / "stderr.txt"
        self._fh = open(self.err, "w")
        self.p = subprocess.Popen([sys.executable, "-m", "diaggpsd.diaggpsd", *argv],
                                  stdout=subprocess.PIPE, stderr=self._fh, cwd=str(APP))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait()
        if not self.p.stdout.closed:
            self.p.stdout.close()
        self._fh.close()

    def stop(self) -> int:
        self.p.send_signal(signal.SIGTERM)
        return self.p.wait(20)


# --- the spec ----------------------------------------------------------------

@pytest.mark.parametrize("spec,want", [
    ("tcp-connect:192.0.2.1", ("192.0.2.1", 12399)),
    ("tcp-connect:192.0.2.1:5511", ("192.0.2.1", 5511)),
    ("tcp-connect://192.0.2.1:5511", ("192.0.2.1", 5511)),
    ("tcp-connect:modem.example:5511", ("modem.example", 5511)),
    ("tcp-connect:[2001:db8::1]", ("2001:db8::1", 12399)),
    ("tcp-connect:[2001:db8::1]:5511", ("2001:db8::1", 5511)),
])
def test_parse(spec, want):
    assert diaggpsd.parse_diag_port(spec) == ("tcp-connect", *want)


def test_listening_tcp_mode_is_unchanged():
    assert diaggpsd.parse_diag_port("tcp") == ("tcp", "0.0.0.0", 2500)
    assert diaggpsd.parse_diag_port("tcp:127.0.0.1:2600") == ("tcp", "127.0.0.1", 2600)


@pytest.mark.parametrize("spec", [
    "tcp-connect", "tcp-connect:", "tcp-connect::5511", "tcp-connect:[]:5511",
    "tcp-connect:host:", "tcp-connect:host:x", "tcp-connect:host:0", "tcp-connect:host:65536",
    "tcp-connect:2001:db8::1", "tcp-connect:[2001:db8::1", "tcp-connect:[2001:db8::1]5511",
    "tcp-connect5511",
])
def test_bad_spec_names_the_form(spec):
    with pytest.raises(ValueError, match=r"tcp-connect:HOST\[:PORT\]"):
        diaggpsd.parse_diag_port(spec)


def test_missing_host_exits_2_before_any_output_is_opened(tmp_path):
    rec = tmp_path / "r.jsonl"
    r = daemon("--diag-port", "tcp-connect", "--no-gpsd", "--record", str(rec))
    assert r.returncode == 2 and len(error_lines(r.stderr)) == 1
    assert not rec.exists()


def test_default_is_passive_and_help_says_so():
    assert diaggpsd.default_mask_mode("tcp-connect") == "none"
    text = "".join(diaggpsd.build_arg_parser().format_help().split())   # any wrapping
    assert "tcp-connect:HOST[:PORT]" in text
    assert "Default:noneforudp/udp-listen/broker/tcp-connect,ownotherwise" in text


# --- the connection -------------------------------------------------------------

def test_refused_connection_is_one_clear_line():
    r = daemon("--diag-port", f"tcp-connect:127.0.0.1:{free_port()}", "--no-gpsd")
    assert r.returncode == 1
    errs = error_lines(r.stderr)
    assert len(errs) == 1 and "refused" in errs[0] and "127.0.0.1" in errs[0]


def test_fanout_is_read_without_writing_a_byte(tmp_path):
    with Listener(relay=False) as dev, Daemon(
            tmp_path, "--diag-port", f"tcp-connect:127.0.0.1:{dev.port}", "--no-gpsd",
            "--nmea-out", "-") as d:
        assert d.p.stdout.readline().startswith(b"$GNGGA,")
        assert d.stop() == 0
        assert dev.commands == []


def test_relay_is_armed_streamed_and_disarmed(tmp_path):
    with Listener(relay=True) as dev, Daemon(
            tmp_path, "--diag-port", f"tcp-connect:127.0.0.1:{dev.port}", "--mask", "own",
            "--no-gpsd", "--no-stdout", "--nmea-out", "-") as d:
        assert d.p.stdout.readline().startswith(b"$GNGGA,")
        assert dev.armed == {0x1476}                    # tier 1 arms nothing else
        assert d.stop() == 0
        assert dev.ever_armed == {0x1476} and dev.armed == set()
        assert dev.ops()[-1] == DISABLE


def test_gpsd_client_behind_a_relay_gets_the_fix(tmp_path):
    port = free_port()
    with Listener(relay=True) as dev, Daemon(
            tmp_path, "--diag-port", f"tcp-connect:127.0.0.1:{dev.port}", "--mask", "own",
            "--no-stdout", "--gpsd-host", "127.0.0.1", "--gpsd-port", str(port)) as d:
        assert wait_for(lambda: dev.armed, 20)
        with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
            c.sendall(b'?WATCH={"enable":true,"json":true};\n')
            for line in c.makefile("rb"):
                msg = json.loads(line)
                if msg["class"] == "TPV":
                    break
        assert msg["mode"] == 3
        assert msg["lat"] == pytest.approx(LAT) and msg["lon"] == pytest.approx(LON)
        assert d.stop() == 0


def test_ipv6_literal(tmp_path):
    try:
        dev = Listener(relay=False, family=socket.AF_INET6, host="::1")
    except OSError as exc:
        if exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            pytest.skip("no IPv6 loopback")
        raise
    with dev, Daemon(tmp_path, "--diag-port", f"tcp-connect:[::1]:{dev.port}", "--no-gpsd",
                     "--nmea-out", "-") as d:
        assert d.p.stdout.readline().startswith(b"$GNGGA,"), d.err.read_text()
        assert d.stop() == 0


def test_device_hanging_up_is_one_clear_line(tmp_path):
    with Listener(relay=False) as dev, Daemon(
            tmp_path, "--diag-port", f"tcp-connect:127.0.0.1:{dev.port}", "--no-gpsd",
            "--nmea-out", "-") as d:
        d.p.stdout.readline()
        dev.hang_up.set()
        assert d.p.wait(20) == 1
        assert len(error_lines(d.err.read_text())) == 1


def test_stdout_reader_leaving_disarms_the_modem(tmp_path):
    """``diaggpsd | head -1`` used to die on BrokenPipeError with the mask armed."""
    with Listener(relay=True) as dev, Daemon(
            tmp_path, "--diag-port", f"tcp-connect:127.0.0.1:{dev.port}", "--mask", "own",
            "--no-gpsd") as d:
        assert json.loads(d.p.stdout.readline())["type"] == "Diag0x1476"
        assert dev.armed
        d.p.stdout.close()
        assert d.p.wait(20) == 1
        assert wait_for(lambda: not dev.armed, 2)
        err = d.err.read_text()
        assert "Traceback" not in err and "Exception ignored" not in err


# --- the wrong --mask for the listener --------------------------------------------

def test_passive_on_a_plain_relay_says_what_to_do(monkeypatch, caplog):
    """Nothing ever arrives here, so the warning cannot wait for a frame."""
    monkeypatch.setattr(diaggpsd, "MISSING_CODE_WARN_S", 0.1)
    monkeypatch.setattr(sys, "argv", ["diaggpsd.py", "--no-gpsd", "--no-stdout", "--diag-port"])
    with Listener(relay=True) as dev:
        sys.argv.append(f"tcp-connect:127.0.0.1:{dev.port}")
        threading.Timer(2.5, dev.hang_up.set).start()
        with pytest.raises(SystemExit):
            diaggpsd.main()
        assert dev.commands == []
    assert "No frames of 0x1476" in caplog.text and "--mask own" in caplog.text


def test_own_on_a_fanout_says_what_to_do(monkeypatch, caplog):
    class Deaf:
        no_crc = True

        def _send_recv(self, *a, **k):
            return None

        def subscribe_logs(self, codes):
            raise RuntimeError("Timed out waiting for LOG_CONFIG RETRIEVE_RANGES response")

        def close(self):
            pass
    monkeypatch.setattr(diaggpsd, "open_diag", lambda *a, **k: Deaf())
    monkeypatch.setattr(diaggpsd, "disarm_logs", lambda d, log: None)
    monkeypatch.setattr(sys, "argv", ["diaggpsd.py", "--no-gpsd", "--no-stdout", "--mask", "own",
                                      "--diag-port", "tcp-connect:192.0.2.1"])
    with pytest.raises(SystemExit) as exc:
        diaggpsd.main()
    assert exc.value.code == 1
    assert "--mask none" in caplog.text
