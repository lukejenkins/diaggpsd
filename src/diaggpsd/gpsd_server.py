"""GpsdServer — gpsd-compatible TCP server on port 2947.

Implements a subset of the gpsd JSON protocol (version 3.14) sufficient
for standard clients such as gpspipe, cgps, and GNSS analysis tools.

Protocol summary:
  On connect  → send VERSION
  ?WATCH=     → send DEVICES and WATCH, start or stop streaming to this client
  ?POLL       → send the latest TPV and SKY, if they are recent
  ?DEVICES    → send the device list (?DEVICE and ?VERSION also answer)
  Push        → send TPV (position) and SKY (satellite view) to all watchers

A push only queues bytes: each client has its own writer thread, so a client
that stops reading cannot hold up the DIAG loop or the other clients. Once its
queue is full it is disconnected.

GPS epoch:  1980-01-06 00:00:00 UTC
Leap seconds: 18 (valid since June 2017; update when a new leap second occurs)

Usage:
    srv = GpsdServer(port=2947)
    srv.start()
    srv.push_position(pos_report)
    srv.push_sky(meas_report)
    srv.stop()
"""

import datetime
import json
import logging
import math
import re
import socket
import threading
import time
from typing import TYPE_CHECKING

from .nmea import is_fix
from .sky import SkyMerger

if TYPE_CHECKING:
    from .gnss_packets import PositionReport

logger = logging.getLogger(__name__)

# GPS epoch and leap seconds for UTC conversion
_GPS_EPOCH = datetime.datetime(1980, 1, 6, 0, 0, 0, tzinfo=datetime.timezone.utc)
_LEAP_SECONDS = 18  # as of June 2017

DEVICE = 'diaggpsd'         # the one device path this server reports

# Longest request kept while waiting for its end. gpsd documents 80 characters;
# real clients send longer WATCH objects.
_MAX_REQUEST = 4096
# Bytes a client may fall behind by, on top of the socket buffers, before it is
# disconnected: minutes of live reports, or a burst of some thousands of them.
_MAX_BACKLOG = 1 << 20

_COMMAND_RE = re.compile(r'\?([A-Z]+)\s*(?:=(.*))?', re.DOTALL)


def _valid_dop(value: float | None) -> float | None:
    """Return *value* if it is a real DOP, else None (0.0 / sentinel = no DOP)."""
    if value is None or not 0.0 < value < 100.0:
        return None
    return value


def _iso(dt: datetime.datetime) -> str:
    return dt.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def _now_iso() -> str:
    return _iso(datetime.datetime.now(datetime.timezone.utc))


def _gps_to_utc_iso(week: int, tow_ms: int) -> str:
    """Convert GPS week + time-of-week (ms) to ISO 8601 UTC string."""
    return _iso(_GPS_EPOCH
                + datetime.timedelta(weeks=week)
                + datetime.timedelta(seconds=tow_ms * 1e-3 - _LEAP_SECONDS))


def _encode(obj: dict) -> bytes:
    return (json.dumps(obj, separators=(',', ':')) + '\r\n').encode()


def _split_commands(buf: bytes) -> tuple[list[str], bytes]:
    """(complete commands, unfinished rest) of the bytes received so far.

    A command ends at a newline, or at a ';' outside a JSON string. One line
    may hold several commands, and the last ';' needs no newline after it.
    """
    commands: list[str] = []
    start = 0
    quoted = escaped = False
    for i, ch in enumerate(buf):
        if ch in b'\r\n' or (ch == 0x3B and not quoted):         # ;
            command = buf[start:i].strip()
            if command:
                commands.append(command.decode(errors='replace'))
            start = i + 1
            quoted = escaped = False
        elif escaped:
            escaped = False
        elif ch == 0x5C and quoted:                              # backslash
            escaped = True
        elif ch == 0x22:                                         # "
            quoted = not quoted
    return commands, buf[start:]


class _Client:
    """One connection. Everything sent goes through a bounded queue that a
    writer thread empties, so send() never waits and messages never mix."""

    def __init__(self, sock: socket.socket, name: str):
        self.sock = sock
        self.name = name
        self._cond = threading.Condition()
        self._queue: list[bytes] = []
        self._queued = 0            # bytes in _queue
        self._finishing = False     # no more input: send what is queued, then end
        self._dead = False
        self._writer = threading.Thread(target=self._write_loop, daemon=True,
                                        name=f'gpsd-writer-{name}')
        self._writer.start()

    def send(self, data: bytes) -> None:
        """Queue one whole message. Disconnects a client that is too far behind."""
        with self._cond:
            if self._dead:
                return
            # One message always fits, whatever its size.
            if not self._queue or self._queued + len(data) <= _MAX_BACKLOG:
                self._queue.append(data)
                self._queued += len(data)
                self._cond.notify()
                return
        logger.warning(f"gpsd client {self.name} is not reading; disconnecting it")
        self.disconnect()

    def _write_loop(self) -> None:
        while True:
            with self._cond:
                while not (self._queue or self._dead or self._finishing):
                    self._cond.wait()
                if self._dead or not self._queue:
                    return
                # Everything at once: a send per message would fall behind a
                # busy DIAG loop and make a client that does read look stalled.
                data = b''.join(self._queue)
                self._queue.clear()
                self._queued = 0
            try:
                self.sock.sendall(data)
            except OSError:
                self.disconnect()
                return

    def disconnect(self) -> None:
        """Drop the connection now. Wakes both threads; close() frees the socket."""
        with self._cond:
            self._dead = True
            self._queue.clear()
            self._queued = 0
            self._cond.notify()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self) -> None:
        """Send what is queued, then close. Only the reading thread calls this,
        so the socket is never closed under a thread that still uses it."""
        with self._cond:
            self._finishing = True
            self._cond.notify()
        self._writer.join(timeout=2.0)
        self.disconnect()
        self._writer.join(timeout=2.0)
        self.sock.close()


class GpsdServer:
    """Threaded gpsd-compatible TCP server."""

    VERSION_MSG = {
        'class': 'VERSION',
        'release': '0.1',
        'rev': 'diaggpsd-0.1',
        'proto_major': 3,
        'proto_minor': 14,
    }

    # A POLL reply carries a TPV or SKY only up to this age, and the device
    # counts as active only this long after its last report (reports are 1 Hz).
    FRESH_S = 5.0

    # How long a band stays in the SKY after its last report; see SkyMerger.
    SKY_SOURCE_TTL_S = 2.5

    def __init__(self, host: str = '0.0.0.0', port: int = 2947):
        self._host = host
        self._port = port
        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._running = False

        self._clients: set[_Client] = set()
        self._watchers: set[_Client] = set()
        self._clients_lock = threading.Lock()       # guards both sets

        # Last known DOP values (updated from PositionReport); None = no DOP
        self._hdop: float | None = None
        self._vdop: float | None = None
        self._pdop: float | None = None

        self._clock = time.monotonic
        self._sky = SkyMerger(ttl_s=self.SKY_SOURCE_TTL_S, clock=lambda: self._clock())

        # Latest (clock, message) of each kind, for ?POLL, and the UTC time the
        # current run of reports began. Written by the DIAG loop, read by the
        # client threads; each is replaced whole.
        self._last_tpv: tuple[float, dict] | None = None
        self._last_sky: tuple[float, dict] | None = None
        self._activated = ''

    def start(self) -> None:
        """Start the server in a background accept thread."""
        family = socket.AF_INET6 if ':' in self._host else socket.AF_INET
        self._server_sock = socket.socket(family, socket.SOCK_STREAM)
        self._server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_sock.bind((self._host, self._port))
        self._server_sock.listen(8)
        self._server_sock.settimeout(1.0)
        self._running = True
        self._accept_thread = threading.Thread(
            target=self._accept_loop, daemon=True, name='gpsd-accept')
        self._accept_thread.start()
        logger.info(f"gpsd server listening on {self._host}:{self._port}")

    def stop(self) -> None:
        """Stop the server and close all connections."""
        self._running = False
        if self._server_sock:
            try:
                self._server_sock.close()
            except Exception:
                pass
        with self._clients_lock:
            clients = list(self._clients)
            self._watchers.clear()
        for client in clients:
            client.disconnect()

    def _accept_loop(self) -> None:
        while self._running:
            try:
                conn, addr = self._server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            logger.debug(f"gpsd client connected from {addr}")
            conn.settimeout(None)
            client = _Client(conn, f'{addr[0]}:{addr[1]}')
            with self._clients_lock:
                self._clients.add(client)
            t = threading.Thread(
                target=self._client_handler, args=(client,),
                daemon=True, name=f'gpsd-client-{addr[1]}')
            t.start()

    def _client_handler(self, client: _Client) -> None:
        """Read one client's commands until it disconnects."""
        client.send(_encode(self.VERSION_MSG))
        buf = b''
        try:
            while chunk := client.sock.recv(4096):
                commands, buf = _split_commands(buf + chunk)
                for command in commands:
                    self._handle_command(client, command)
                if len(buf) > _MAX_REQUEST:
                    logger.debug(f"gpsd client {client.name}: request too long")
                    break
        except OSError:
            pass
        finally:
            with self._clients_lock:
                self._clients.discard(client)
                self._watchers.discard(client)
            client.close()
            logger.debug(f"gpsd client {client.name} disconnected")

    def _handle_command(self, client: _Client, command: str) -> None:
        """Process a single gpsd client command (without its ';')."""
        def reply(obj: dict) -> None:
            client.send(_encode(obj))

        m = _COMMAND_RE.fullmatch(command)
        name = m[1] if m else None
        args: object = {}
        if m and m[2] is not None:
            try:
                args = json.loads(m[2])
            except (ValueError, RecursionError):
                args = None
        if not isinstance(args, dict):
            reply({'class': 'ERROR', 'message': f'Invalid argument to ?{name}'})
        elif name == 'WATCH':
            enable = bool(args.get('enable', True))
            if not enable:      # before the reply, so that no report follows it
                with self._clients_lock:
                    self._watchers.discard(client)
            reply(self._devices())
            reply({
                'class': 'WATCH',
                'enable': enable,
                'json': True,
                'nmea': False,
                'raw': 0,
                'scaled': False,
                'timing': False,
            })
            if enable:
                with self._clients_lock:
                    self._watchers.add(client)
        elif name == 'DEVICES':
            reply(self._devices())
        elif name == 'DEVICE':
            reply(self._devices()['devices'][0])
        elif name == 'POLL':
            reply(self._poll())
        elif name == 'VERSION':
            reply(self.VERSION_MSG)
        else:
            reply({'class': 'ERROR',
                   'message': f"Unrecognized request '{command[:80]}'"})

    # --- state for ?POLL and ?DEVICES ---

    def _fresh(self, last: tuple[float, dict] | None) -> dict | None:
        """The message of a (clock, message) pair, or None if missing or old."""
        if last is None or self._clock() - last[0] > self.FRESH_S:
            return None
        return last[1]

    def _is_active(self) -> bool:
        return (self._fresh(self._last_tpv) or self._fresh(self._last_sky)) is not None

    def _note_report(self) -> None:
        """Call before storing a report: stamps the start of a run of reports."""
        if not self._is_active():
            self._activated = _now_iso()

    def _devices(self) -> dict:
        device = {'class': 'DEVICE', 'path': DEVICE}
        if self._is_active():
            device['activated'] = self._activated
        return {'class': 'DEVICES', 'devices': [device]}

    def _poll(self) -> dict:
        tpv, sky = self._fresh(self._last_tpv), self._fresh(self._last_sky)
        active = (tpv or sky) is not None
        if active and tpv is None:
            tpv = {'class': 'TPV', 'device': DEVICE, 'mode': 0}     # 0 = unknown
        return {
            'class': 'POLL',
            'time': _now_iso(),
            'active': int(active),
            'tpv': [tpv] if tpv else [],
            'sky': [sky] if sky else [],
        }

    def _push_to_watchers(self, obj: dict) -> None:
        """Queue a JSON object for every current watcher. Never blocks."""
        with self._clients_lock:
            watchers = list(self._watchers)
        if watchers:
            data = _encode(obj)
            for client in watchers:
                client.send(data)

    # --- Public push API ---

    def push_position(self, pos: 'PositionReport') -> None:
        """Convert a PositionReport to a TPV message and push to all watchers.

        Also updates the internally cached DOP values used by push_sky().
        Values the record does not have are left out: gpsd clients treat a
        missing field as unknown. There is no epv (vertical error in metres),
        because 0x1476 has no grounded vertical uncertainty.
        """
        # Cache DOP for SKY messages. 0.0 and the 599584.9375 / 500.0 sentinels
        # mean "no DOP this epoch" (same window as Diag0x1476.to_dict).
        self._hdop = _valid_dop(pos.hdop)
        self._vdop = _valid_dop(pos.vdop)
        self._pdop = _valid_dop(pos.pdop)

        tpv: dict = {'class': 'TPV', 'device': DEVICE, 'mode': 1}
        # pos_source: 0=None 1=WLS 2=Kalman 3=Injected 4=DB(prediction) 8=combined.
        # 0 and 4 are not satellite fixes: a pos_source=4 epoch carries the
        # engine's prediction / cold-start seed (38N 117W) and must not be
        # published as a fix. An RM520N-GL-AP with no antenna emitted a
        # mode-2 TPV at the Nevada seed.
        if is_fix(pos):
            has_alt = math.isfinite(pos.alt_m)
            tpv['mode'] = 3 if pos.pos_source in (2, 8) and has_alt else 2
            tpv['lat'] = math.degrees(pos.lat_rad)
            tpv['lon'] = math.degrees(pos.lon_rad)
            if has_alt:
                tpv['alt'] = tpv['altHAE'] = pos.alt_m
            speed = math.hypot(pos.vel_e, pos.vel_n)
            if math.isfinite(speed):
                tpv['speed'] = speed
            if math.isfinite(pos.vel_u):
                tpv['climb'] = pos.vel_u
            if abs(pos.heading_rad) <= 2 * math.pi:     # -999 = no heading
                track = math.degrees(pos.heading_rad) % 360.0
                # A tiny negative angle comes out of the modulo as 360.0.
                tpv['track'] = track if track < 360.0 else 0.0

        # gps_week 0xFFFF = week unknown (rendered as year 3236 otherwise)
        if 0 < pos.gps_week < 0xFFFF:
            try:
                tpv['time'] = _gps_to_utc_iso(pos.gps_week, pos.gps_tow_ms)
            except Exception:
                pass

        self._note_report()
        self._last_tpv = (self._clock(), tpv)
        self._push_to_watchers(tpv)

    def push_sky(self, meas) -> None:
        """Merge a measurement report into the sky view and push one SKY.

        Accepts GpsMeasurementReport, GlonassMeasurementReport,
        OemdreMeasurementReport, and the second-band reports 0x1C60 (Galileo
        E5a) and 0x1C5F (BeiDou B2a, both versions). Uses DOP values from the
        most recent push_position() call.

        The SKY carries every source reported within SKY_SOURCE_TTL_S, so the
        L1 and second-band entries for one satellite appear side by side,
        told apart by ``sigid`` as in gpsd's own multi-band output. See sky.py
        for the numbering and the meaning of ``used``.
        """
        satellites = self._sky.update(meas)
        if satellites is None:
            return
        sky: dict = {'class': 'SKY', 'device': DEVICE}
        for key, val in (('hdop', self._hdop), ('vdop', self._vdop),
                         ('pdop', self._pdop)):
            if val is not None:
                sky[key] = val
        sky['satellites'] = satellites

        self._note_report()
        self._last_sky = (self._clock(), sky)
        self._push_to_watchers(sky)
