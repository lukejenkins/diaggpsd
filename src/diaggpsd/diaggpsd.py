#!/usr/bin/env python3
"""diaggpsd — DIAG GNSS Daemon

Reads raw GNSS log packets from SDX-series modems via the DIAG
protocol and provides:
  • JSON output on stdout (or --raw-port TCP)
  • gpsd-compatible JSON on TCP port 2947 (TPV + SKY)

Run diag_setup.py first to configure the modem (NV items, OEM DRE, AT
commands). diaggpsd handles log subscription and packet consumption.

Transport modes (--diag-port is required; there is no default, because
/dev/ttyUSB0 can be a different device on every machine):
  --diag-port /dev/ttyUSB0        USB serial
  --diag-port tcp                 Listen for diag_socket_log on 0.0.0.0:2500
  --diag-port tcp:192.168.1.1:2500  Custom host:port for diag_socket_log
  --diag-port tcp-connect:192.168.1.1       Dial a DIAG listener on the device, port 12399
  --diag-port tcp-connect:192.168.1.1:5511 --mask own   ...a plain diag_socket_log -l relay
  --diag-port udp                 Receive UDP broadcast DIAG on 0.0.0.0:2500
  --diag-port udp:0.0.0.0:2500   Custom bind for UDP broadcast
  --diag-port udp-listen          Receive a DGE1-framed UDP stream (diagbarf) on 0.0.0.0:12399
  --diag-port udp-listen:0.0.0.0:12509  Custom bind for the DGE1 stream
  --diag-port broker              Subscribe to a diagbroker on 127.0.0.1:2700
  --diag-port broker:HOST:PORT    Custom diagbroker address
  --diag-port usb:05c6:f622       Raw libusb DIAG interface, auto-probed
  --diag-port usb:05c6:f622:2:a1b2c3d4  ...pinned to interface 2 of the unit with iSerial a1b2c3d4

Quick start:
  python3 diag_setup.py --chipset mdm9607 --diag-port /dev/ttyUSB0 --at-port /dev/ttyUSB2
  python3 diaggpsd.py --diag-port /dev/ttyUSB0 --debug
"""

import argparse
import contextlib
import functools
import io
import json
import logging
import signal
import socket
import sys
import threading
import time
from struct import error as struct_error, pack, unpack_from
import os
# Lazy diaggrok: gnss_packets imports the nine parser modules diaggpsd
# decodes, so the ~1,000-module sweep (about 1.1 s) is skipped. A lookup for any
# other code still triggers the full sweep. The variable is set only for this
# import, so child processes do not inherit it.
_lazy_set = "DIAGGROK_LAZY_PARSERS" not in os.environ
if _lazy_set:
    os.environ["DIAGGROK_LAZY_PARSERS"] = "1"
from . import gnss_packets
if _lazy_set:
    del os.environ["DIAGGROK_LAZY_PARSERS"]
from . import nmea
from diagmunge import DiagClient, DIAG_BAD_CMD_F, DIAG_LOG_CONFIG_F
from diagmunge.framefilter import MULTI_RADIO_WRAPPER_OFFSET, FrameFilter
from diagmunge.transport import BrokerError
from diagmunge import maskstate
from .gnss_packets import (
    PositionReport, GpsMeasurementReport,
    GlonassMeasurementReport, GalileoMeasurementReport,
    OemdreMeasurementReport, OemdreSvPolyReport,
    GalileoE5aMeasurementReport, BeidouB2aMeasurementReport,
    BeidouB2aMeasurementReportV1, HAVE_BDS_B2A,
    parse_outer_frame, dispatch,
)

# Second-band measurement reports routed to gpsd SKY.
SECOND_BAND_REPORTS = (GalileoE5aMeasurementReport, BeidouB2aMeasurementReport,
                       BeidouB2aMeasurementReportV1)


def _json_default(o):
    """Hex-encode raw byte fields (``body_raw``, ``pem``, ...) instead of crashing."""
    if isinstance(o, (bytes, bytearray, memoryview)):
        return bytes(o).hex()
    raise TypeError(f'Object of type {o.__class__.__name__} is not JSON serializable')


def encode_packet(pkt_dict: dict) -> str:
    """Serialise one parsed packet for stdout / --record / --raw-port."""
    return json.dumps(pkt_dict, default=_json_default)


def parse_diag_port(spec: str) -> tuple[str, str, int]:
    """Parse --diag-port value.

    Returns (mode, host, port) where mode is 'serial', 'tcp', 'tcp-connect',
    'udp', 'udp-listen', 'broker' or 'usb'. For 'usb', host is the whole spec (read it
    with parse_usb_spec); a malformed one raises ValueError here, before any
    output is opened.
    """
    if spec == 'usb' or spec.startswith('usb:'):
        parse_usb_spec(spec)
        return 'usb', spec, 0
    if spec.startswith('broker'):
        parts = spec.split(':')
        host = parts[1] if len(parts) > 1 else '127.0.0.1'
        port = int(parts[2]) if len(parts) > 2 else 2700
        return 'broker', host, port
    if spec.startswith('udp-listen'):
        parts = spec.split(':')
        host = parts[1] if len(parts) > 1 else '0.0.0.0'
        port = int(parts[2]) if len(parts) > 2 else 12399
        return 'udp-listen', host, port
    if spec.startswith('tcp-connect'):         # before 'tcp', which it starts with
        return 'tcp-connect', *parse_connect_spec(spec)
    if spec.startswith('tcp'):
        parts = spec.split(':')
        host = parts[1] if len(parts) > 1 else '0.0.0.0'
        port = int(parts[2]) if len(parts) > 2 else 2500
        return 'tcp', host, port
    if spec.startswith('udp'):
        parts = spec.split(':')
        host = parts[1] if len(parts) > 1 else '0.0.0.0'
        port = int(parts[2]) if len(parts) > 2 else 2500
        return 'udp', host, port
    return 'serial', spec, 0


CONNECT_SPEC_FORM = 'tcp-connect:HOST[:PORT]'
CONNECT_DEFAULT_PORT = 12399        # diagbarf's TCP listener


def parse_connect_spec(spec: str) -> tuple[str, int]:
    """Parse ``tcp-connect:HOST[:PORT]`` into (host, port).

    An IPv6 literal goes in brackets. ``tcp-connect://HOST:PORT`` is accepted too.
    """
    def bad(why: str) -> ValueError:
        return ValueError(f"--diag-port {spec!r}: {why}; expected {CONNECT_SPEC_FORM} "
                          "(an IPv6 address in brackets)")
    rest = spec.removeprefix('tcp-connect')
    if rest and not rest.startswith(':'):
        raise bad("unknown transport")
    rest = rest[1:].removeprefix('//')
    if rest.startswith('['):
        host, bracket, tail = rest[1:].partition(']')
        if not bracket or (tail and not tail.startswith(':')):
            raise bad("unbalanced brackets")
        colon, port = tail[:1], tail[1:]
    else:
        host, colon, port = rest.partition(':')
    if not host:
        raise bad("no HOST")
    if not colon:
        return host, CONNECT_DEFAULT_PORT
    if not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
        raise bad(f"bad port {port!r}")
    return host, int(port)


USB_SPEC_FORM = 'usb:VID:PID[:IFACE[:SERIAL]]'


def parse_usb_spec(spec: str) -> tuple[int, int, int | None, str | None]:
    """Parse ``usb:VID:PID[:IFACE[:SERIAL]]`` into (vid, pid, iface, serial).

    VID and PID are hex, with or without ``0x`` (``lsusb`` form). IFACE is a
    decimal interface number; leave it empty (``usb:05c6:f622::SERIAL``) to have
    diagmunge probe for the DIAG interface while still choosing the unit by
    iSerial, which is needed when several units share a VID:PID.
    """
    parts = spec.split(':')
    if parts[0] != 'usb' or not 3 <= len(parts) <= 5:
        raise ValueError(f"--diag-port {spec!r}: expected {USB_SPEC_FORM}")
    try:
        vid, pid = int(parts[1], 16), int(parts[2], 16)
        iface = int(parts[3]) if len(parts) > 3 and parts[3] != '' else None
    except ValueError:
        raise ValueError(f"--diag-port {spec!r}: expected {USB_SPEC_FORM} "
                         "(VID/PID hex, IFACE decimal)") from None
    if not (0 <= vid <= 0xFFFF and 0 <= pid <= 0xFFFF):
        raise ValueError(f"--diag-port {spec!r}: VID and PID are 16-bit ({USB_SPEC_FORM})")
    serial = parts[4] if len(parts) > 4 and parts[4] != '' else None
    return vid, pid, iface, serial


# Shared streams: the device or a fan-out (diagbarf) owns the log mask, so the
# default --mask for these is 'none'. Everything else defaults to 'own'. 'tcp'
# is a diag_socket_log link that dials in to diaggpsd alone, so it stays 'own'.
# A 'tcp-connect' listener can be either kind: a fan-out that armed the mask
# itself, or a plain /dev/diag relay (diag_socket_log -l) that arms nothing.
# Like diaggulp, assume the fan-out: read-only is harmless on a relay (nothing
# arrives, and the missing-code warning says what to do), while a client that
# writes a mask could take it from other readers.
PASSIVE_MODES = frozenset({'udp', 'udp-listen', 'broker', 'tcp-connect'})

# --- Log codes per output ---
# Arm, and decode, only what the enabled outputs consume. Subscribing to every
# registered diaggrok code (~1,060) and testing each packet against that set
# was most of diaggpsd's 37 % of a core on a max-mask stream.
TPV_CODES = frozenset({0x1476})                          # PositionReport
# gpsd SKY sources: L1 GPS / GLONASS / OEM DRE, plus the second-band reports
# 0x1C60 Galileo E5a and 0x1C5F BeiDou B2a. A modem without a band
# simply never sends its code; the missing-code warning names it once. 0x1C5F
# is armed only when this diaggrok ships its parser: arming a code we
# cannot decode would cost mask bandwidth for records that are then dropped.
SKY_CODES = frozenset({0x1477, 0x1480, 0x14DE, 0x1C60}
                      | ({0x1C5F} if HAVE_BDS_B2A else set()))
RINEX_CODES = frozenset({0x1476, 0x1477, 0x1480, 0x1886, 0x14DE})
# The JSON stream (stdout / --record / --raw-port) carries every GNSS report
# diaggpsd decodes: the above plus clock, SV health and SV poly.
# ⛔ NOT 0x14D8: it is LOG_TEMPERATURE_MONITOR_LOG, the thermal log,
# once misread as "ME position fix". Armed here it streamed thermal readings as
# lat/lon 0.0 "fixes" (MR1100, MW513U), and on a GNSS-silent part it was the
# only code that arrived.
NOT_GNSS_CODES = frozenset({0x14D8})
JSON_CODES = TPV_CODES | SKY_CODES | RINEX_CODES | frozenset(
    {0x1478, 0x147B, 0x14E1})

# A shared stream whose owner did not arm a required code gets one warning
# after this long (spec §5), then diaggpsd keeps running.
MISSING_CODE_WARN_S = 30.0


def required_codes(*, gpsd: bool, json_out: bool, rinex: bool,
                   nmea_gsv: bool = False) -> frozenset[int]:
    """Log codes the enabled outputs consume.

    The gpsd server needs TPV and SKY; the JSON stream needs every GNSS report;
    RINEX needs position and the measurement reports; NMEA GSV needs the SKY
    sources. Always includes 0x1476: with every output off diaggpsd still
    tracks position, and basic NMEA needs nothing else.
    """
    codes = set(TPV_CODES)
    if gpsd:
        codes |= TPV_CODES | SKY_CODES
    if nmea_gsv:
        codes |= SKY_CODES
    if json_out:
        codes |= JSON_CODES
    if rinex:
        codes |= RINEX_CODES
    return frozenset(codes)


def broker_declaration(codes) -> dict:
    """The diagbroker SUB declaration: exactly the codes the enabled
    outputs consume, so the broker arms (and forwards) nothing more."""
    return {"name": "diaggpsd", "log_codes": sorted(codes)}


def default_mask_mode(mode: str) -> str:
    """'none' for shared streams, 'own' for a port diaggpsd reads alone."""
    return 'none' if mode in PASSIVE_MODES else 'own'


def log_frames(diag, ff: FrameFilter, after_read=None):
    """Yield ``payload`` (bytes after the 0x10 opcode) of each wanted LOG frame.

    Reads the raw stream and lets ``ff`` reject unwanted frames from their
    first bytes, so only wanted frames pay unescape + CRC. A 0x98 multi-radio
    wrapper's inner LOG frame is unwrapped. ``after_read`` is called about once
    a second or more, even when nothing wanted arrives. Raises EOFError at end
    of stream.
    """
    while True:
        chunk = diag.read_raw(timeout=1.0)
        for m in ff.feed(chunk) if chunk else ():
            frame = m.frame
            if m.peek.inner_opcode is not None:
                frame = frame[MULTI_RADIO_WRAPPER_OFFSET[frame[0]]:]
            yield frame[1:]
        if after_read is not None:
            after_read()

# LOG_CONFIG operation 0 clears every log group in one command.
LOG_CFG_DISABLE = 0
DISARM_TIMEOUT_S = 10.0
DISARM_RECOVERY_HINT = (
    "the modem may still have log masks armed. If the next DIAG client "
    "cannot subscribe, power-cycle the modem (AT+CFUN=1,1) and then send a "
    "zero log mask.")


def _disable_reply_status(opcode: int, body: bytes) -> int | None:
    """Status of a LOG_CONFIG DISABLE reply; None if the frame is not one."""
    if opcode != DIAG_LOG_CONFIG_F or len(body) < 11:
        return None
    operation, status = unpack_from('<3xII', body)
    return status if operation == LOG_CFG_DISABLE else None


def disarm_logs(diag, log: logging.Logger,
                timeout: float = DISARM_TIMEOUT_S) -> bool:
    """Clear every log mask on the modem, waiting at most ``timeout`` seconds.

    A failed subscribe can leave the masks armed with the stream backed up
    behind them. Sending a zero mask per group then waits behind the
    backlog for each ack. DISABLE is one command: once the modem acts on it,
    no new logs are queued, and the log frames read here while waiting for
    the ack drain the backlog. When the modem rejects DISABLE, fall back to
    zero masks. Returns True when the modem confirmed the masks are clear.
    """
    try:
        diag.send(DIAG_LOG_CONFIG_F, pack('<3xI', LOG_CFG_DISABLE))
    except (OSError, EOFError) as exc:
        log.warning(f"Could not send LOG_CONFIG DISABLE ({exc}); {DISARM_RECOVERY_HINT}")
        return False
    deadline = time.monotonic() + timeout
    drained = 0
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            opcode, body = diag.recv(timeout=remaining)
        except TimeoutError:
            break
        except (EOFError, OSError) as exc:
            log.warning(f"The transport closed before the LOG_CONFIG DISABLE ack ({exc}); "
                        f"{DISARM_RECOVERY_HINT}")
            return False
        if opcode == DIAG_BAD_CMD_F and body[:1] == bytes([DIAG_LOG_CONFIG_F]):
            log.info("Modem rejected LOG_CONFIG DISABLE; clearing masks per group")
            try:
                diag.subscribe_logs([])
                return True
            except Exception as exc:
                log.warning(f"Zero-mask disarm failed ({exc}); {DISARM_RECOVERY_HINT}")
                return False
        status = _disable_reply_status(opcode, body)
        if status is None:
            drained += 1
            continue
        if status == 0:
            log.info(f"Log masks cleared (drained {drained} queued frame(s))")
            return True
        log.warning(f"LOG_CONFIG DISABLE returned status {status}; {DISARM_RECOVERY_HINT}")
        return False
    log.warning(f"No LOG_CONFIG DISABLE ack within {timeout:.0f} s "
                f"(drained {drained} frame(s)); {DISARM_RECOVERY_HINT}")
    return False


def open_diag(mode: str, host: str, port: int, serial_path: str,
              codes=frozenset()) -> DiagClient:
    """Open the DIAG transport selected by parse_diag_port()."""
    log = logging.getLogger('diaggpsd')
    if mode == 'broker':
        log.info(f"diagbroker mode: subscribing to {host}:{port}")
        return DiagClient.from_tcp_client(host, port, broker_sub=broker_declaration(codes))
    if mode == 'udp-listen':
        log.info(f"DGE1 UDP listen mode: listening on {host}:{port}")
        return DiagClient.from_udp_listen(host=host, port=port)
    if mode == 'udp':
        log.info(f"UDP broadcast mode: listening on {host}:{port}")
        return DiagClient.from_udp_broadcast(host=host, port=port)
    if mode == 'tcp':
        log.info(f"TCP mode: waiting for diag_socket_log on {host}:{port}")
        return DiagClient.from_tcp_server(host=host, port=port)
    if mode == 'tcp-connect':
        log.info(f"TCP connect mode: dialing the DIAG listener on {host}:{port}")
        if ':' in host:     # from_tcp_client() opens an IPv4 socket
            from diagmunge.transport import _TcpTransport
            conn = socket.create_connection((host, port))
            return DiagClient(_TcpTransport(conn), no_crc=True)
        return DiagClient.from_tcp_client(host, port)
    if mode == 'usb':
        vid, pid, iface, serial = parse_usb_spec(serial_path)
        log.info(f"libusb mode: {vid:04x}:{pid:04x} iface "
                 f"{'auto (probed)' if iface is None else iface}"
                 f"{f' serial {serial}' if serial else ''}")
        return DiagClient.from_libusb(vid, pid, iface, serial=serial)
    log.info(f"Serial mode: opening {serial_path}")
    return DiagClient.from_serial(port=serial_path)


class RawServer:
    """Simple TCP server that broadcasts JSON lines to all connected clients.

    broadcast() never waits for a client. What a client's socket will not take
    is kept for it, in order, up to MAX_BACKLOG bytes; a client further behind
    than that is dropped. So a client sees every line since it connected, or
    loses the connection, never a line with a hole in it.
    """

    MAX_BACKLOG = 256 * 1024

    def __init__(self, host: str = '0.0.0.0', port: int = 0):
        self._host = host
        self._port = port
        self._server_sock: socket.socket | None = None
        self._clients: dict[socket.socket, bytearray] = {}    # socket -> unsent bytes
        self._lock = threading.Lock()
        self._running = False

    def start(self) -> None:
        self._server_sock = socket.socket(
            socket.AF_INET6 if ':' in self._host else socket.AF_INET, socket.SOCK_STREAM)
        self._server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_sock.bind((self._host, self._port))
        self._server_sock.listen(8)
        self._server_sock.settimeout(1.0)
        self._running = True
        t = threading.Thread(target=self._accept_loop, daemon=True, name='raw-accept')
        t.start()
        actual = self._server_sock.getsockname()
        logging.getLogger(__name__).info(f"Raw JSON server on {actual[0]}:{actual[1]}")

    def stop(self) -> None:
        self._running = False
        if self._server_sock:
            try:
                self._server_sock.close()
            except Exception:
                pass
        with self._lock:
            for sock in list(self._clients):
                self._drop(sock)

    def _add_client(self, conn: socket.socket) -> None:
        conn.setblocking(False)
        with self._lock:
            self._clients[conn] = bytearray()

    def _drop(self, sock: socket.socket) -> None:
        """Forget and close one client. Call with the lock held."""
        self._clients.pop(sock, None)
        try:
            sock.close()
        except Exception:
            pass

    def _accept_loop(self) -> None:
        while self._running:
            try:
                conn, _ = self._server_sock.accept()
                self._add_client(conn)
            except socket.timeout:
                continue
            except OSError:
                break

    def broadcast(self, line: str) -> None:
        data = (line.strip() + '\n').encode()
        with self._lock:
            for sock, backlog in list(self._clients.items()):
                backlog += data
                try:
                    del backlog[:sock.send(backlog)]
                except BlockingIOError:
                    pass
                except OSError:
                    self._drop(sock)
                    continue
                if len(backlog) > self.MAX_BACKLOG:
                    logging.getLogger(__name__).warning(
                        "Raw JSON client is not reading; dropped it")
                    self._drop(sock)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        '--diag-port', required=True, metavar='PATH_OR_tcp',
        help='DIAG transport (required): serial path, tcp[:host[:port]], '
             'tcp-connect:HOST[:PORT], udp[:host[:port]], '
             'udp-listen[:host[:port]], broker[:host[:port]] or '
             'usb:VID:PID[:IFACE[:SERIAL]] for a raw libusb DIAG interface',
    )
    p.add_argument(
        '--gpsd-port', type=int, default=2947, metavar='PORT',
        help='gpsd-compatible server port (default: 2947)',
    )
    p.add_argument(
        '--gpsd-host', default='0.0.0.0', metavar='ADDR',
        help='Address the gpsd server listens on (default: 0.0.0.0, every '
             'interface; 127.0.0.1 = this machine only)',
    )
    p.add_argument(
        '--no-gpsd', action='store_true',
        help='Disable the gpsd server',
    )
    p.add_argument(
        '--raw-port', type=int, default=0, metavar='PORT',
        help='Enable JSON-over-TCP raw output on this port (0 = disabled)',
    )
    p.add_argument(
        '--raw-host', default='0.0.0.0', metavar='ADDR',
        help='Address the --raw-port server listens on (default: 0.0.0.0)',
    )
    p.add_argument(
        '--no-stdout', action='store_true',
        help='Suppress JSON output on stdout',
    )
    p.add_argument(
        '--record', metavar='PATH',
        help='Record all parsed packets to a JSONL file (appends)',
    )
    # --- RINEX live-mode output (Phase 2) ---
    p.add_argument(
        '--rinex-out', metavar='PATH',
        help='Also write a RINEX 3.04 observation file to PATH live as packets stream',
    )
    p.add_argument(
        '--rinex-marker-name', default='DIAGGPSD', metavar='NAME',
        help='RINEX MARKER NAME header value (default: DIAGGPSD)',
    )
    p.add_argument(
        '--rinex-receiver', default='', metavar='TYPE',
        help="RINEX REC # / TYPE / VERS receiver-type value (e.g. 'LM960')",
    )
    p.add_argument(
        '--rinex-antenna', default='', metavar='TYPE',
        help='RINEX ANT # / TYPE antenna-type value',
    )
    p.add_argument(
        '--mask', choices=('own', 'none'), default=None,
        help="Log mask ownership. own = arm only the codes the enabled "
             "outputs need and clear them on exit. none = never write a mask; "
             "another process owns it. Default: none for udp / udp-listen / "
             "broker / tcp-connect, own otherwise. A tcp-connect listener that "
             "is a plain diag_socket_log -l relay arms nothing itself: use own.",
    )
    p.add_argument(
        '--nmea-out', action='append', default=[], metavar='TARGET',
        help="Basic NMEA (GGA, RMC, GSA) from 0x1476, goal tier 1. "
             "TARGET: '-' (stdout; turns JSON stdout off), file:PATH, "
             "tcp:[HOST:]PORT (gpsd tcp://), pty:LINK (gpsd -n LINK). Repeatable. "
             "Altitude is HAE with geoid separation 0.0 (see nmea.py).",
    )
    p.add_argument(
        '--nmea-talker', default='GN', metavar='XX',
        help='NMEA talker ID (default: GN)',
    )
    p.add_argument(
        '--nmea-gsv', action='store_true',
        help='Also write GSV (satellites in view) to --nmea-out, one group per '
             'constellation and signal. Off by default: it needs the satellite '
             'log codes, not just 0x1476, and more CPU.',
    )
    p.add_argument(
        '--debug', action='store_true',
        help='Enable DEBUG logging',
    )
    return p


def _fail(log: logging.Logger, message: str, code: int = 1):
    """One error line, then exit. main() closes whatever is open by then."""
    log.error(message)
    raise SystemExit(code)


class _Signals:
    """What a stop signal does: unwind the main thread, except inside hold(),
    where it waits for the end of the block, and after done(), where it does
    nothing."""

    def __init__(self):
        self._held = self._pending = self._done = False

    def __call__(self, signum, frame) -> None:
        if self._done:
            return
        if self._held:
            self._pending = True
            return
        raise SystemExit(0)

    def done(self) -> None:
        self._done = True

    @contextlib.contextmanager
    def hold(self):
        self._held = True
        try:
            yield
        finally:
            self._held = False
        if self._pending:
            raise SystemExit(0)


def _mask_step(log: logging.Logger, step, *args):
    """Run a maskstate function with its stderr messages sent to the log.

    It prints between its steps. With stderr gone (``2>&1 | head``) such a print
    would raise and leave the rest of the masks unrestored; logging does not.
    """
    out = io.StringIO()
    try:
        with contextlib.redirect_stderr(out):
            return step(*args, who="diaggpsd")
    finally:
        for line in out.getvalue().splitlines():
            log.info(line.removeprefix("diaggpsd: "))


def _silence_stdout() -> None:
    """Point a broken stdout at /dev/null, so the flush at exit cannot fail too."""
    try:
        fd = os.open(os.devnull, os.O_WRONLY)
        os.dup2(fd, sys.stdout.fileno())
        os.close(fd)
    except (OSError, ValueError, AttributeError):
        pass


def main() -> None:
    args = build_arg_parser().parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )
    log = logging.getLogger('diaggpsd')

    # (name, function) per opened resource, run in reverse order on the way out,
    # so the modem's masks are cleared first.
    cleanups: list = []

    # A signal only unwinds the main thread; the cleanup runs once, below, with
    # no frame (and no lock) of the interrupted code still active. A signal
    # that arrives during the cleanup changes nothing.
    on_signal = _Signals()

    old_handlers = {}
    for name in ('SIGINT', 'SIGTERM', 'SIGHUP'):      # Windows has no SIGHUP
        sig = getattr(signal, name, None)
        if sig is None or (name == 'SIGHUP' and signal.getsignal(sig) == signal.SIG_IGN):
            continue                                  # nohup: keep ignoring it
        old_handlers[sig] = signal.signal(sig, on_signal)

    try:
        _run(args, log, cleanups, on_signal)
    except BrokenPipeError:
        _silence_stdout()
        _fail(log, "The reader of an output went away; stopping")
    except OSError as exc:       # a full disk under --record, for example
        log.debug("Traceback:", exc_info=True)
        _fail(log, f"Stopping: {exc}")
    finally:
        on_signal.done()
        log.info("Shutting down ...")
        for name, step in reversed(cleanups):
            try:
                step()
            except Exception as exc:   # the other steps must still run
                log.warning(f"Shutdown: {name} failed: {exc}")
        for sig, old in old_handlers.items():
            signal.signal(sig, old)


def _run(args: argparse.Namespace, log: logging.Logger, cleanups: list,
         signals: _Signals) -> None:
    """Open everything, then loop until the transport ends or a signal arrives.

    Leaves only by an exception. Each opened resource adds its undo step to
    ``cleanups`` for main() to run.
    """
    # --- Usage errors first, before an output is opened (--rinex-out truncates) ---
    if len(args.nmea_talker) != 2 or not args.nmea_talker.isalpha():
        _fail(log, f"--nmea-talker must be two letters, not {args.nmea_talker!r}", 2)
    if args.nmea_gsv and not args.nmea_out:
        _fail(log, "--nmea-gsv needs --nmea-out", 2)
    try:
        mode, net_host, net_port = parse_diag_port(args.diag_port)
    except ValueError as exc:
        _fail(log, str(exc), 2)
    mask_mode = args.mask or default_mask_mode(mode)
    if mode == 'broker' and mask_mode == 'own':
        _fail(log, "--mask own with --diag-port broker: the broker owns the mask; "
                   "diaggpsd declares its codes in the SUB line instead", 2)
    if '-' in args.nmea_out and not args.no_stdout:
        log.info("--nmea-out -: NMEA on stdout, so JSON stdout is off")
        args.no_stdout = True
    codes = required_codes(gpsd=not args.no_gpsd,
                           json_out=not args.no_stdout or bool(args.record)
                           or bool(args.raw_port),
                           rinex=bool(args.rinex_out),
                           nmea_gsv=args.nmea_gsv)

    # --- Listeners, then files ---
    gpsd_server = None
    if not args.no_gpsd:
        from .gpsd_server import GpsdServer
        gpsd_server = GpsdServer(host=args.gpsd_host.strip('[]'), port=args.gpsd_port)
        cleanups.append(("gpsd server", gpsd_server.stop))
        try:
            gpsd_server.start()
        except (OSError, OverflowError) as exc:
            _fail(log, f"gpsd server: cannot listen on {args.gpsd_host}:{args.gpsd_port}: "
                       f"{exc} (--gpsd-port picks another port, --no-gpsd turns it off)")

    raw_server = None
    if args.raw_port:
        raw_server = RawServer(host=args.raw_host.strip('[]'), port=args.raw_port)
        cleanups.append(("raw JSON server", raw_server.stop))
        try:
            raw_server.start()
        except (OSError, OverflowError) as exc:
            _fail(log, f"--raw-port: cannot listen on {args.raw_host}:{args.raw_port}: {exc}")

    nmea_sinks = []
    for spec in args.nmea_out:
        try:
            sink = nmea.open_sink(spec)
        except (ValueError, OverflowError) as exc:
            _fail(log, f"--nmea-out {spec}: {exc}", 2)
        except OSError as exc:
            _fail(log, f"--nmea-out {spec}: {exc}")
        nmea_sinks.append(sink)
        cleanups.append((f"NMEA output {spec}", sink.close))
        log.info(f"NMEA output: {spec}")

    record_file = None
    if args.record:
        record_file = open(args.record, 'a')
        cleanups.append(("--record file", record_file.close))
        log.info(f"Recording to {args.record}")

    rinex_writer = None
    if args.rinex_out:
        from .rinex_writer import LiveRinexWriter, RinexHeaderConfig
        rinex_file = open(args.rinex_out, 'w')
        cleanups.append(("--rinex-out file", rinex_file.close))
        rinex_writer = LiveRinexWriter(
            rinex_file,
            config=RinexHeaderConfig(
                marker_name=args.rinex_marker_name,
                receiver_type=args.rinex_receiver,
                antenna_type=args.rinex_antenna,
            ),
        )

        def finish_rinex() -> None:
            rinex_writer.close()
            log.info(f"RINEX epochs written: {rinex_writer.epochs_written}")
        cleanups.append(("RINEX writer", finish_rinex))
        log.info(f"RINEX 3.04 obs output: {args.rinex_out}")

    # --- DIAG transport ---
    try:
        diag = open_diag(mode, net_host, net_port, args.diag_port, codes)
    except BrokerError as exc:
        _fail(log, f"diagbroker {net_host}:{net_port}: {exc}", 2)
    except (OSError, OverflowError, RuntimeError, ValueError, ImportError) as exc:
        log.debug("Traceback:", exc_info=True)
        _fail(log, f"Cannot open --diag-port {args.diag_port}: {exc}")
    cleanups.append(("DIAG transport", diag.close))

    # --- DIAG configuration (only when diaggpsd owns the mask) ---
    code_list = ', '.join(f'0x{c:04X}' for c in sorted(codes))
    if mask_mode == 'own':
        # From here on the modem's masks may differ from how they were found.
        cleanups.append(("log mask disarm", functools.partial(disarm_logs, diag, log)))
        try:
            # Quiet F3 and events that an earlier tool left armed; both are put
            # back on exit. A mask that cannot be read is left alone.
            # A signal waits until the restore step is registered.
            with signals.hold():
                saved_masks = _mask_step(log, maskstate.save_and_zero, diag)
                # Undone after the log disarm, so the F3 / event restore
                # readbacks do not queue behind a GNSS log stream.
                cleanups.insert(-1, ("F3/event mask restore", functools.partial(
                    _mask_step, log, maskstate.restore, diag, saved_masks)))
            log.info(f"Subscribing to {len(codes)} GNSS log code(s): {code_list}")
            diag.subscribe_logs(sorted(codes))
        except (RuntimeError, AssertionError, struct_error, OSError, EOFError) as exc:
            # Groups acked before the failure stay armed; main() disarms.
            hint = (". If this listener arms the mask itself (diagbarf), use --mask none"
                    if mode == 'tcp-connect' else "")
            _fail(log, f"Log subscription failed: {exc}{hint}")
    else:
        log.info(f"--mask none: not writing a log mask; using {code_list} "
                 "from whatever the stream owner armed")

    log.info("Listening for GNSS packets ...")
    # Non-LOG opcodes and unwanted log codes never leave the filter, so the
    # loop below sees only frames it will decode.
    ff = FrameFilter(log_codes=codes, verify_crc=not diag.no_crc)
    seen: set[int] = set()
    warn_at = time.monotonic() + MISSING_CODE_WARN_S if mask_mode == 'none' else None

    def warn_missing() -> None:
        """Say once which needed codes never came. Runs between reads, so it
        also speaks up on a stream that carries nothing at all."""
        nonlocal warn_at
        if warn_at is None or time.monotonic() < warn_at:
            return
        warn_at = None
        missing = sorted(codes - seen)
        if missing:
            log.warning(
                "No frames of %s in %.0f s: the stream owner's mask "
                "may not include them, or this modem does not emit "
                "them%s", ', '.join(f'0x{c:04X}' for c in missing), MISSING_CODE_WARN_S,
                ". A plain diag_socket_log -l relay arms nothing itself: use "
                "--mask own" if mode == 'tcp-connect' else "")

    frames = log_frames(diag, ff, warn_missing if warn_at is not None else None)
    # Tier 1 (NMEA only) must not pay for JSON it never emits.
    need_json = (not args.no_stdout or record_file is not None
                 or raw_server is not None or rinex_writer is not None)
    # One gate per output: a modem can log several 0x1476 per epoch.
    nmea_gate = nmea.EpochGate()
    gpsd_gate = nmea.EpochGate()
    nmea_sky = gsv_writer = None
    if args.nmea_gsv:
        from .sky import SkyMerger
        nmea_sky = SkyMerger(clock=time.monotonic)
        gsv_writer = nmea.GsvWriter()

    # --- Main loop ---
    while True:
        try:
            payload = next(frames)
        except EOFError:
            _fail(log, "DIAG transport closed")
        except OSError as exc:
            _fail(log, f"DIAG transport failed: {exc}")

        # Parse outer frame (lenient in UDP mode — QMDL2 framing has slight length mismatches)
        try:
            pending_msgs, log_type, log_time, log_payload = parse_outer_frame(
                payload, lenient=(mode == 'udp'))
        except ValueError as exc:
            log.debug(f"Malformed outer frame: {exc}")
            continue

        if pending_msgs > 0:
            log.debug(f"{pending_msgs} pending messages in modem queue")

        if warn_at is not None:
            seen.add(log_type)

        # Dispatch to correct parser
        try:
            packet = dispatch(log_type, log_time, log_payload)
        except (ValueError, Exception) as exc:
            log.debug(f"Parse error for log_type=0x{log_type:04x}: {exc}")
            continue

        if packet is None:
            continue

        # --- Output routing ---
        if isinstance(packet, PositionReport):
            now = time.monotonic()
            if nmea_sinks and nmea_gate.accept(packet, now):
                text = ''.join(nmea.from_position(packet, args.nmea_talker))
                if nmea_sky is not None:
                    text += ''.join(gsv_writer.sentences(nmea_sky.current()))
                for sink in nmea_sinks:
                    sink.write(text)
            # push_position() also caches the DOP for SKY, so a report the
            # gate rejects must not reach it.
            if gpsd_server is not None and gpsd_gate.accept(packet, now):
                gpsd_server.push_position(packet)
        else:
            if nmea_sky is not None:
                nmea_sky.update(packet)      # ignores reports without satellites
            if gpsd_server is None:
                pass
            elif isinstance(packet, (GpsMeasurementReport, GlonassMeasurementReport)):
                gpsd_server.push_sky(packet)
            elif isinstance(packet, OemdreMeasurementReport) and packet.svs:
                gpsd_server.push_sky(packet)
            elif (isinstance(packet, SECOND_BAND_REPORTS)
                  and packet.inner_records):
                gpsd_server.push_sky(packet)

        if not need_json:
            continue
        pkt_dict = packet.to_dict()
        try:
            json_line = encode_packet(pkt_dict)
        except (TypeError, ValueError) as exc:
            # One unserialisable packet must not end the capture.
            log.debug(f"Unserialisable packet log_type=0x{log_type:04x}: {exc}")
            continue

        if not args.no_stdout:
            print(json_line, flush=True)

        if record_file is not None:
            record_file.write(json_line + '\n')
            record_file.flush()

        if raw_server is not None:
            raw_server.broadcast(json_line)

        if rinex_writer is not None:
            rinex_writer.feed(pkt_dict)


if __name__ == '__main__':
    main()
