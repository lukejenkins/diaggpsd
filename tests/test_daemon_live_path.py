"""Live-path behaviour of the daemon loop: what reaches gpsd clients, what a
stalled or vanished reader may do, and how the process starts and stops.

The one invariant behind most of these: however diaggpsd ends, a log mask it
armed is cleared and every output is closed. The DIAG side is a stand-in object
fed synthetic 0x1476 records; signals and sockets are real.
"""
from __future__ import annotations

import errno
import json
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from diaggpsd import diaggpsd
from diaggpsd import gpsd_server
from diaggpsd import nmea
from test_nmea_5535 import hdlc, log_frame

APP = Path(__file__).resolve().parents[1]
LAT = 12.3456                         # synthetic
LON = -98.7654
WEEK, TOW = 2300, 200_000_000
SENTINEL = 599584.9375                # "no DOP this epoch"


def position_record(source=8, tow=TOW, alt=50.0, dop=(1.5, 0.9), lat=LAT, lon=LON) -> bytes:
    """A synthetic version-13 0x1476 record."""
    d = bytearray(2477)
    d[0], d[5] = 13, source
    struct.pack_into("<H", d, 32, WEEK)
    struct.pack_into("<I", d, 34, tow)
    struct.pack_into("<dd", d, 49, math.radians(lat), math.radians(lon))
    struct.pack_into("<6f", d, 65, alt, 0.0, 0.0, 0.0, 0.0, 0.0)
    struct.pack_into("<3f", d, 301, *dop, 1.0)
    d[358:364] = bytes([7, 9, 4, 6, 0, 0])
    return bytes(d)


def position_frame(**kw) -> bytes:
    return hdlc(log_frame(0x1476, position_record(**kw)))


class Clock:
    """Stands in for the ``time`` module inside diaggpsd."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class FakeDiag:
    """Plays ``script``: bytes are a chunk, a callable is run (and may raise or
    return bytes). The end of the script is a closed transport."""

    no_crc = False

    def __init__(self, script=()):
        self.script = list(script)
        self.closed = 0
        self.subscribed = []

    def _send_recv(self, opcode, payload, timeout=None):
        return None

    def send(self, opcode, payload):
        pass

    def recv(self, timeout=None):
        raise TimeoutError

    def subscribe_logs(self, codes):
        self.subscribed.append(list(codes))

    def read_raw(self, timeout=None):
        if not self.script:
            raise EOFError
        item = self.script.pop(0)
        return (item() or b"") if callable(item) else item

    def close(self):
        self.closed += 1


@pytest.fixture
def watchdog():
    """Turn a deadlock on the main thread into a failure."""
    def fire(*_):
        raise AssertionError("main() hung")
    old = signal.signal(signal.SIGALRM, fire)
    signal.setitimer(signal.ITIMER_REAL, 10.0)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, old)


@pytest.fixture
def run(monkeypatch, watchdog):
    """``run(diag, *argv)`` -> exit code; ``run.disarmed`` counts mask clears."""
    def _run(diag, *argv):
        monkeypatch.setattr(diaggpsd, "open_diag", lambda *a, **k: diag)
        monkeypatch.setattr(sys, "argv", ["diaggpsd.py", "--diag-port", "tcp", "--no-stdout", *argv])
        with pytest.raises(SystemExit) as exc:
            diaggpsd.main()
        return exc.value.code or 0
    _run.disarmed = []
    monkeypatch.setattr(diaggpsd, "disarm_logs", lambda d, log: _run.disarmed.append(d))
    return _run


def wait_for(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


# --- gpsd TPV: one report per epoch -----------------------------------------

@pytest.fixture
def gpsd(monkeypatch):
    """Replace GpsdServer; collects ('pos'|'sky', report) in push order."""
    log: list = []

    class Fake:
        def __init__(self, host="0.0.0.0", port=2947):
            log.append(("init", (host, port)))

        def start(self):
            pass

        def stop(self):
            log.append(("stop", None))

        def push_position(self, pos):
            log.append(("pos", pos))

        def push_sky(self, meas):
            log.append(("sky", meas))

    monkeypatch.setattr(gpsd_server, "GpsdServer", Fake)
    return log


def multi_source_second(clock, s):
    """One second of a modem that logs four 0x1476: the combined fix twice, a
    Kalman fix with another altitude, and a no-fix record with a stuck time."""
    def at(t, **kw):
        def step():
            clock.now = 1000.0 + s + t
            return position_frame(**kw)
        return step
    tow = TOW + 1000 * s
    return [at(0.0, source=8, tow=tow), at(0.001, source=8, tow=tow),
            at(0.447, source=2, tow=tow + 447, alt=43.0),
            at(0.448, source=4, tow=1_000_000, lat=0.0, lon=0.0, dop=(SENTINEL, SENTINEL))]


def test_gpsd_gets_one_position_per_epoch(monkeypatch, run, gpsd, tmp_path):
    clock = Clock()
    monkeypatch.setattr(diaggpsd, "time", clock)
    rec = tmp_path / "all.jsonl"
    run(FakeDiag([x for s in range(5) for x in multi_source_second(clock, s)]),
        "--record", str(rec))
    got = [(p.pos_source, p.gps_tow_ms, p.alt_m) for k, p in gpsd if k == "pos"]
    assert got == [(8, TOW + 1000 * s, 50.0) for s in range(5)]
    # the raw JSON output stays unfiltered
    assert len(rec.read_text().splitlines()) == 20


def test_rejected_reports_do_not_reach_the_dop_state(monkeypatch, run, gpsd):
    """push_position() caches the DOP that push_sky() sends, so a report the
    gate rejects must not be pushed between a fix and its SKY."""
    clock = Clock()
    monkeypatch.setattr(diaggpsd, "time", clock)
    sky = object.__new__(diaggpsd.GpsMeasurementReport)
    real = diaggpsd.dispatch
    monkeypatch.setattr(diaggpsd, "dispatch",
                        lambda c, t, p: sky if c == 0x1477 else real(c, t, p))
    run(FakeDiag([*multi_source_second(clock, 0), hdlc(log_frame(0x1477, b"\0" * 8))]))
    kinds = [k for k, _ in gpsd if k in ("pos", "sky")]
    assert kinds == ["pos", "sky"]
    assert next(p for k, p in gpsd if k == "pos").hdop == pytest.approx(0.9)


def test_gpsd_still_hears_about_a_lost_fix(monkeypatch, run, gpsd):
    clock = Clock()
    monkeypatch.setattr(diaggpsd, "time", clock)
    steps = multi_source_second(clock, 0) + [
        x for s in (1, 2, 3) for x in multi_source_second(clock, s)[3:]]
    run(FakeDiag(steps))
    assert [p.pos_source for k, p in gpsd if k == "pos"][:2] == [8, 4]


def test_nmea_and_gpsd_gates_are_independent(monkeypatch, run, gpsd, tmp_path):
    """Both outputs see every epoch; one gate shared by both would starve one."""
    clock = Clock()
    monkeypatch.setattr(diaggpsd, "time", clock)
    out = tmp_path / "o.nmea"
    run(FakeDiag([x for s in range(3) for x in multi_source_second(clock, s)]),
        "--nmea-out", f"file:{out}")
    assert out.read_text().count("GGA") == 3
    assert sum(k == "pos" for k, _ in gpsd) == 3


# --- --raw-port fan-out -----------------------------------------------------

@pytest.fixture
def raw():
    s = diaggpsd.RawServer(host="127.0.0.1", port=0)
    s.start()
    yield s
    s.stop()


def raw_client(server, rcvbuf=None):
    n = len(server._clients)
    c = socket.socket()
    if rcvbuf:
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    c.connect(server._server_sock.getsockname())
    c.settimeout(10)
    assert wait_for(lambda: len(server._clients) == n + 1)
    return c


def read_all(sock, into: bytearray):
    try:
        while chunk := sock.recv(65536):
            into += chunk
    except OSError:
        pass


def test_a_stalled_raw_client_is_dropped_and_never_blocks(raw):
    stalled, healthy = raw_client(raw, rcvbuf=4096), raw_client(raw)
    got = bytearray()
    reader = threading.Thread(target=read_all, args=(healthy, got), daemon=True)
    reader.start()
    lines = [json.dumps({"n": i, "pad": "x" * 2000}) for i in range(6000)]    # ~12 MB

    def feed():
        for i, ln in enumerate(lines):
            raw.broadcast(ln)
            if i % 20 == 0:
                time.sleep(0.0005)        # let the healthy reader keep up
    t = threading.Thread(target=feed, daemon=True)
    t.start()
    t.join(20)
    assert not t.is_alive(), "broadcast blocked on a stalled client"
    want = ("\n".join(lines) + "\n").encode()
    assert wait_for(lambda: len(got) == len(want))
    assert bytes(got) == want                    # healthy client lost nothing
    assert len(raw._clients) == 1                # the stalled one is gone
    late = bytearray()
    read_all(stalled, late)
    assert 0 < len(late) < len(want)
    assert want.startswith(bytes(late))          # what it did get has no holes


def test_a_briefly_slow_raw_client_catches_up_with_whole_lines(raw):
    c = raw_client(raw, rcvbuf=4096)
    raw_side = next(iter(raw._clients))
    raw_side.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    lines = [json.dumps({"n": i, "pad": "y" * 3000}) for i in range(30)]   # < the bound
    for ln in lines:
        raw.broadcast(ln)
    assert len(raw._clients) == 1
    got = bytearray()
    threading.Thread(target=read_all, args=(c, got), daemon=True).start()
    end = time.monotonic() + 10
    while got.count(b"\n") < 30 and time.monotonic() < end:
        raw.broadcast('{"tick":1}')              # each broadcast flushes the backlog
        time.sleep(0.01)
    assert [json.loads(x) for x in bytes(got).splitlines()[:30]] == [json.loads(x) for x in lines]


def test_raw_client_that_left_is_forgotten(raw):
    raw_client(raw).close()

    def gone():
        raw.broadcast("{}")
        return not raw._clients
    assert wait_for(gone)


# --- listen addresses ---------------------------------------------------------

def test_listen_address_defaults_are_unchanged():
    a = diaggpsd.build_arg_parser().parse_args(["--diag-port", "tcp"])
    assert (a.gpsd_host, a.raw_host) == ("0.0.0.0", "0.0.0.0")


def test_the_diag_port_has_no_default(monkeypatch, capsys):
    """The old default, /dev/ttyUSB0, was a GNSS receiver another service owned."""
    def never(*args, **kwargs):
        raise AssertionError("opened a transport")
    monkeypatch.setattr(diaggpsd, "open_diag", never)
    monkeypatch.setattr(sys, "argv", ["diaggpsd", "--no-gpsd"])
    with pytest.raises(SystemExit) as exit_:
        diaggpsd.main()
    assert exit_.value.code == 2
    assert "--diag-port" in capsys.readouterr().err


def test_a_locked_diag_port_is_one_line_and_exit_1(monkeypatch, caplog):
    import fcntl
    import os
    pytest.importorskip("serial")
    master, slave = os.openpty()
    try:
        fcntl.flock(slave, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(sys, "argv", ["diaggpsd", "--no-gpsd", "--diag-port",
                                          os.ttyname(slave)])
        with pytest.raises(SystemExit) as exit_:
            diaggpsd.main()
    finally:
        os.close(master)
        os.close(slave)
    assert exit_.value.code == 1
    assert "locked by another program" in caplog.text


def test_listen_addresses_are_passed_on(monkeypatch, run, gpsd):
    seen = {}

    class Raw(diaggpsd.RawServer):
        def start(self):
            super().start()
            seen["raw"] = self._server_sock.getsockname()[0]
    monkeypatch.setattr(diaggpsd, "RawServer", Raw)
    run(FakeDiag(), "--gpsd-host", "127.0.0.1", "--gpsd-port", "29470",
        "--raw-host", "127.0.0.1", "--raw-port", str(free_port()))
    assert gpsd[0] == ("init", ("127.0.0.1", 29470))
    assert seen["raw"] == "127.0.0.1"


def test_raw_host_accepts_ipv6():
    try:
        s = diaggpsd.RawServer(host="::1", port=0)
        s.start()
    except OSError as exc:
        if exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            pytest.skip("no IPv6 loopback")
        raise
    socket.create_connection(s._server_sock.getsockname()[:2], timeout=5).close()
    s.stop()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def busy_port():
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))
        s.listen(1)
        yield s.getsockname()[1]


def daemon(*argv, **kw):
    return subprocess.run([sys.executable, "-m", "diaggpsd.diaggpsd", *argv],
                          capture_output=True, text=True, cwd=str(APP), timeout=60, **kw)


def error_lines(stderr: str) -> list[str]:
    assert "Traceback" not in stderr, stderr
    return [ln for ln in stderr.splitlines() if " ERROR " in ln]


@pytest.mark.parametrize("which", ["gpsd", "raw", "nmea"])
def test_port_in_use_is_one_clear_line(busy_port, which):
    argv = {"gpsd": ["--gpsd-port", str(busy_port)],
            "raw": ["--no-gpsd", "--raw-port", str(busy_port)],
            "nmea": ["--no-gpsd", "--nmea-out", f"tcp:0.0.0.0:{busy_port}"]}[which]
    r = daemon("--diag-port", "udp-listen:127.0.0.1:0", *argv)
    assert r.returncode == 1
    errs = error_lines(r.stderr)
    assert len(errs) == 1 and str(busy_port) in errs[0] and "in use" in errs[0]


def test_port_in_use_closes_what_was_opened(run, busy_port, tmp_path):
    link = tmp_path / "gps0"
    diag = FakeDiag()
    assert run(diag, "--no-gpsd", "--nmea-out", f"pty:{link}", "--raw-port", str(busy_port)) == 1
    assert not link.is_symlink()
    assert diag.subscribed == []


def test_out_of_range_port_is_one_clear_line():
    r = daemon("--diag-port", "udp-listen:127.0.0.1:0", "--no-gpsd", "--raw-port", "70000")
    assert r.returncode == 1 and len(error_lines(r.stderr)) == 1


# --- start-up errors ------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    ["--diag-port", "usb:nonsense"],
    ["--diag-port", "broker", "--mask", "own"],
    ["--nmea-talker", "TOOLONG"],
    ["--nmea-out", "bogus:x"],
    ["--nmea-out", "tcp:notaport"],
])
def test_a_usage_error_touches_no_output_file(run, tmp_path, bad):
    """--rinex-out truncates, so a typo elsewhere must not cost the old file."""
    obs = tmp_path / "keep.obs"
    obs.write_text("earlier session\n")
    assert run(FakeDiag(), "--no-gpsd", "--rinex-out", str(obs), *bad) == 2
    assert obs.read_text() == "earlier session\n"


def test_missing_serial_port_is_one_clear_line():
    r = daemon("--diag-port", "/dev/does-not-exist", "--no-gpsd")
    assert r.returncode == 1
    errs = error_lines(r.stderr)
    assert len(errs) == 1 and "/dev/does-not-exist" in errs[0]


def test_unwritable_record_path_is_one_clear_line(tmp_path):
    r = daemon("--diag-port", "udp-listen:127.0.0.1:0", "--no-gpsd",
               "--record", str(tmp_path / "no" / "dir.jsonl"))
    assert r.returncode == 1 and len(error_lines(r.stderr)) == 1


# --- shutdown -------------------------------------------------------------------

def raises(exc):
    def step():
        raise exc
    return step


@pytest.mark.parametrize("exc", [
    ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
    OSError(errno.EIO, "Input/output error"),
    EOFError()], ids=["reset", "eio", "eof"])
def test_a_lost_transport_disarms_and_exits_nonzero(run, caplog, exc):
    diag = FakeDiag([position_frame(), raises(exc)])
    assert run(diag, "--no-gpsd") == 1
    assert run.disarmed == [diag] and diag.closed == 1
    assert "DIAG transport" in caplog.text


def test_an_unexpected_error_still_disarms(monkeypatch, run, tmp_path):
    diag = FakeDiag([position_frame()])
    monkeypatch.setattr(diaggpsd, "encode_packet", raises_any(RuntimeError("bug")))
    monkeypatch.setattr(diaggpsd, "open_diag", lambda *a, **k: diag)
    monkeypatch.setattr(sys, "argv", ["diaggpsd.py", "--diag-port", "tcp", "--no-gpsd"])
    with pytest.raises(RuntimeError):
        diaggpsd.main()
    assert run.disarmed == [diag] and diag.closed == 1


def raises_any(exc):
    def f(*a, **k):
        raise exc
    return f


@pytest.mark.parametrize("exc", [OSError(errno.EIO, "I/O error"), EOFError("closed")])
def test_transport_lost_while_arming_disarms(run, exc):
    diag = FakeDiag()
    diag.subscribe_logs = raises_any(exc)
    assert run(diag, "--no-gpsd") == 1
    assert run.disarmed == [diag] and diag.closed == 1


def kill(sig):
    return lambda: os.kill(os.getpid(), sig)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_disarms_once_and_exits_zero(run, sig):
    diag = FakeDiag([position_frame(), kill(sig)] + [b""] * 1000)
    assert run(diag, "--no-gpsd") == 0
    assert run.disarmed == [diag] and diag.closed == 1


def test_an_ignored_sighup_stays_ignored(run):
    """nohup starts the process with SIGHUP ignored."""
    old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        diag = FakeDiag([kill(signal.SIGHUP), b"", kill(signal.SIGTERM)] + [b""] * 1000)
        assert run(diag, "--no-gpsd") == 0
        assert len(diag.script) == 1000          # ended by SIGTERM, not before
    finally:
        signal.signal(signal.SIGHUP, old)


def test_signal_handlers_are_put_back(run):
    before = signal.getsignal(signal.SIGTERM)
    run(FakeDiag(), "--no-gpsd")
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_second_signal_does_not_restart_the_shutdown(monkeypatch, run, tmp_path):
    diag = FakeDiag([position_frame(), kill(signal.SIGTERM)] + [b""] * 1000)
    calls = []

    def slow_disarm(d, log):
        calls.append(d)
        if len(calls) < 5:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
    monkeypatch.setattr(diaggpsd, "disarm_logs", slow_disarm)
    link = tmp_path / "gps0"
    assert run(diag, "--no-gpsd", "--nmea-out", f"pty:{link}") == 0
    assert calls == [diag] and diag.closed == 1
    assert not link.is_symlink()


def test_signal_while_a_fanout_lock_is_held_does_not_deadlock(monkeypatch, run):
    """The handler used to run the whole shutdown on top of the interrupted
    frame; RawServer.stop() then waited for the lock broadcast() was holding."""
    class Client:
        def send(self, data):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
            return len(data)
        sendall = send

        def close(self):
            pass

        def __getattr__(self, name):
            return lambda *a, **k: None

    class Raw(diaggpsd.RawServer):
        def start(self):
            super().start()
            add = getattr(self, "_add_client", None) or self._clients.add
            add(Client())
    monkeypatch.setattr(diaggpsd, "RawServer", Raw)
    diag = FakeDiag([position_frame()] + [b""] * 1000)
    assert run(diag, "--no-gpsd", "--raw-host", "127.0.0.1", "--raw-port", str(free_port())) == 0
    assert run.disarmed == [diag]


def test_one_failing_cleanup_step_does_not_skip_the_rest(monkeypatch, run, tmp_path):
    diag = FakeDiag([position_frame()])
    link = tmp_path / "gps0"
    monkeypatch.setattr(diaggpsd, "disarm_logs", raises_any(EOFError("gone")))
    diag.close = raises_any(OSError("close failed"))
    assert run(diag, "--no-gpsd", "--nmea-out", f"pty:{link}") == 1
    assert not link.is_symlink()


def test_masks_are_restored_after_the_disarm_and_before_the_close(monkeypatch, run):
    order = []
    diag = FakeDiag([position_frame()])
    diag.close = lambda: order.append("close")
    monkeypatch.setattr(diaggpsd, "disarm_logs", lambda d, log: order.append("disarm"))
    monkeypatch.setattr(diaggpsd.maskstate, "save_and_zero", lambda d, who: "saved")
    monkeypatch.setattr(diaggpsd.maskstate, "restore",
                        lambda d, saved, who: order.append(("restore", saved)))
    run(diag, "--no-gpsd")
    assert order == ["disarm", ("restore", "saved"), "close"]


def test_disarm_survives_a_transport_that_ends_on_send():
    import logging
    diag = SimpleNamespace(send=raises_any(EOFError("No reconnection within 30s")))
    assert diaggpsd.disarm_logs(diag, logging.getLogger("t"), timeout=0.2) is False


# --- a stream that carries none of the wanted codes -------------------------------

@pytest.mark.parametrize("chunk", [b"", hdlc(log_frame(0xB0C0, b"\0" * 8))],
                         ids=["silent", "other-codes-only"])
def test_missing_codes_are_reported_even_when_nothing_wanted_arrives(
        monkeypatch, run, caplog, chunk):
    clock = Clock()
    monkeypatch.setattr(diaggpsd, "time", clock)

    def tick():
        clock.now += 10.0
        return chunk
    run(FakeDiag([tick] * 10), "--no-gpsd", "--mask", "none")
    assert caplog.text.count("No frames of 0x1476") == 1


# --- F3 / event masks when something goes wrong around them ------------------------

class BrokenStderr:
    """stderr whose reader left: `diaggpsd 2>&1 | head`."""

    def write(self, text):
        raise BrokenPipeError(errno.EPIPE, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(errno.EPIPE, "Broken pipe")


def test_a_broken_stderr_does_not_cut_the_mask_restore_short(monkeypatch, run):
    """The mask helpers print progress to stderr between their steps."""
    done = []

    def save(d, who):
        done.append("F3 zeroed")
        print("saved F3", file=sys.stderr)
        done.append("events zeroed")
        return "saved"

    def restore(d, saved, who):
        done.append("F3 back")
        print("restored F3", file=sys.stderr)
        done.append("events back")

    monkeypatch.setattr(diaggpsd.maskstate, "save_and_zero", save)
    monkeypatch.setattr(diaggpsd.maskstate, "restore", restore)
    monkeypatch.setattr(sys, "stderr", BrokenStderr())
    run(FakeDiag([position_frame()]), "--no-gpsd")
    assert done == ["F3 zeroed", "events zeroed", "F3 back", "events back"]


def test_the_mask_helpers_messages_are_still_logged(monkeypatch, run, caplog):
    monkeypatch.setattr(diaggpsd.maskstate, "save_and_zero",
                        lambda d, who: print("F3 mask left as found", file=sys.stderr))
    monkeypatch.setattr(diaggpsd.maskstate, "restore", lambda d, saved, who: None)
    caplog.set_level("INFO")
    run(FakeDiag([position_frame()]), "--no-gpsd")
    assert "F3 mask left as found" in caplog.text


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_while_the_masks_are_being_saved_still_restores_them(monkeypatch, run, sig):
    order = []

    def save(d, who):
        kill(sig)()
        order.append("zeroed")
        return "saved"
    monkeypatch.setattr(diaggpsd.maskstate, "save_and_zero", save)
    monkeypatch.setattr(diaggpsd.maskstate, "restore",
                        lambda d, saved, who: order.append("restored"))
    diag = FakeDiag([b""] * 1000)
    assert run(diag, "--no-gpsd") == 0
    assert order == ["zeroed", "restored"]
    assert diag.subscribed == [] and run.disarmed == [diag]


def test_disarm_says_when_the_transport_is_gone(caplog):
    import logging
    diag = SimpleNamespace(send=lambda *a: None, recv=raises_any(EOFError("closed")))
    assert diaggpsd.disarm_logs(diag, logging.getLogger("t"), timeout=5.0) is False
    assert "transport closed" in caplog.text and "within" not in caplog.text


def test_out_of_range_diag_port_is_one_clear_line():
    r = daemon("--diag-port", "tcp:127.0.0.1:99999", "--no-gpsd")
    assert r.returncode == 1
    assert len(error_lines(r.stderr)) == 1 and "Traceback" not in r.stderr
