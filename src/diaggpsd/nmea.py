"""NMEA 0183 sentences: GGA, RMC and GSA from a 0x1476 PositionReport,
and opt-in GSV (satellites in view) from the satellite reports.

diaggpsd goal tier 1: live DIAG → basic NMEA location, for modems with no NMEA
service of their own, on low-CPU hosts. GGA, RMC and GSA come from ONE 0x1476 record, so this tier needs a
single log code (``required_codes`` stays ``{0x1476}``). The functions are pure,
and the hot path does no allocation beyond the output strings. GSV (``GsvWriter``)
is tier 2: it needs more log codes, so it is written only on request.

Policy decisions (also in the README):

- **Altitude is HAE, geoid separation 0.0.** 0x1476 reports WGS84 ellipsoidal
  height. GGA wants MSL plus a geoid separation N, and no geoid model ships
  here. So the altitude field carries HAE with N = 0.0. A consumer that rebuilds
  HAE as ``alt + N`` (gpsd's ``altHAE``) gets the right value. The MSL field is
  off by the local geoid height (about −100…+80 m worldwide). Users who need MSL
  should use the modem's own NMEA where it exists.
- **No fix → empty position.** ``pos_source`` 0 (none) or 4 (database / predicted)
  and the cold-start seed (38N 117W) are not satellite fixes. Those epochs give
  GGA quality 0, RMC status ``V`` and GSA fix type 1, with empty
  lat/lon/alt/speed — the same rule as the TPV path.
- **Fix type** is 3D for Kalman/combined fixes (``pos_source`` 2 / 8) and 2D
  otherwise. This matches the gpsd TPV ``mode``.
- **UTC** = GPS week + TOW − 18 leap seconds (since 2017), the same constant
  gpsd_server uses. When the week is unknown (0 or 0xFFFF), time and date are empty.
- **Talker** ``GN`` (multi-constellation). The satellite count is the GPS +
  GLONASS + BeiDou used counts. GSA's PRN list is empty, because 0x1476 carries
  used PRNs only on a few versions.
- A DOP of 0.0 or a sentinel (≥ 100) is "no DOP" and leaves the field empty.
- **One sentence set per epoch** (``EpochGate``): later epochs only,
  from one locked fix source, with a 1.5 s holdover for a lost fix.
"""
from __future__ import annotations

import datetime
import math

LEAP_SECONDS = 18
_GPS_EPOCH = datetime.datetime(1980, 1, 6, tzinfo=datetime.timezone.utc)
MS_TO_KNOTS = 3600.0 / 1852.0       # m/s -> knots (1 kn = 1852 m/h)
SEED_LAT = 38.0          # GNSS-engine cold-start seed, degrees
SEED_LON = -117.0


def checksum(body: str) -> str:
    """XOR of every character between ``$`` and ``*``, as two hex digits."""
    c = 0
    for ch in body.encode("ascii"):
        c ^= ch
    return f"{c:02X}"


def sentence(body: str) -> str:
    """``$BODY*CS\\r\\n``."""
    return f"${body}*{checksum(body)}\r\n"


def _dop(v) -> str:
    if v is None or not 0.0 < v < 100.0:
        return ""
    return f"{v:.1f}"


def _latlon(lat: float, lon: float) -> tuple[str, str, str, str]:
    """``ddmm.mmmmmm`` / ``dddmm.mmmmmm`` with hemispheres."""
    def fmt(v: float, deg_digits: int) -> str:
        a = abs(v)
        d = int(a)
        m = (a - d) * 60.0
        if round(m, 6) >= 60.0:          # 59.9999999 rounding up to 60
            d += 1
            m = 0.0
        return f"{d:0{deg_digits}d}{m:09.6f}"
    return (fmt(lat, 2), "N" if lat >= 0 else "S",
            fmt(lon, 3), "E" if lon >= 0 else "W")


def gps_to_utc(week: int, tow_ms: int) -> datetime.datetime | None:
    if not 0 < week < 0xFFFF:
        return None
    return _GPS_EPOCH + datetime.timedelta(weeks=week, milliseconds=tow_ms - LEAP_SECONDS * 1000)


def is_fix(pos) -> bool:
    if pos.pos_source in (0, 4):
        return False
    seed = getattr(pos, "is_cold_start_seed", False)
    if callable(seed):
        seed = seed()
    if seed:
        return False
    lat = math.degrees(pos.lat_rad)
    lon = math.degrees(pos.lon_rad)
    if not (math.isfinite(lat) and math.isfinite(lon)) or (lat == 0.0 and lon == 0.0):
        return False
    return abs(lat) <= 90.0 and abs(lon) <= 180.0


def sats_used(pos) -> int:
    n = 0
    for name in ("num_gps_svs", "num_glo_svs", "num_bds_svs"):
        v = getattr(pos, name, 0) or 0
        if 0 < v < 64:
            n += v
    return min(n, 99)


def from_position(pos, talker: str = "GN") -> list[str]:
    """GGA, RMC and GSA sentences for one PositionReport."""
    t = gps_to_utc(pos.gps_week, pos.gps_tow_ms)
    hhmmss = t.strftime("%H%M%S") + f".{t.microsecond // 10000:02d}" if t else ""
    ddmmyy = t.strftime("%d%m%y") if t else ""
    fix = is_fix(pos)
    mode3d = pos.pos_source in (2, 8)
    hdop, vdop, pdop = _dop(pos.hdop), _dop(pos.vdop), _dop(pos.pdop)
    nsat = sats_used(pos)

    if fix:
        la, ns, lo, ew = _latlon(math.degrees(pos.lat_rad), math.degrees(pos.lon_rad))
        alt = f"{pos.alt_m:.1f}" if math.isfinite(pos.alt_m) else ""
        sep = "0.0" if alt else ""
        speed = math.hypot(pos.vel_e, pos.vel_n)
        sog = f"{speed * MS_TO_KNOTS:.2f}" if math.isfinite(speed) else ""
        trk = math.degrees(pos.heading_rad) % 360.0 if math.isfinite(pos.heading_rad) else None
        cog = f"{round(trk, 1) % 360.0:.1f}" if trk is not None else ""
        gga_q, rmc_s, rmc_m, gsa_t = "1", "A", "A", "3" if mode3d else "2"
    else:
        la = ns = lo = ew = alt = sep = sog = cog = ""
        gga_q, rmc_s, rmc_m, gsa_t = "0", "V", "N", "1"
    hdop_gga = hdop if fix else ""

    gga = (f"{talker}GGA,{hhmmss},{la},{ns},{lo},{ew},{gga_q},{nsat:02d},{hdop_gga},"
           f"{alt},{'M' if alt else ''},{sep},{'M' if sep else ''},,")
    rmc = f"{talker}RMC,{hhmmss},{rmc_s},{la},{ns},{lo},{ew},{sog},{cog},{ddmmyy},,,{rmc_m}"
    gsa = f"{talker}GSA,A,{gsa_t}," + "," * 12 + (
        f"{pdop},{hdop},{vdop}" if fix else ",,")
    return [sentence(gga), sentence(rmc), sentence(gsa)]


_RANK = {8: 3, 2: 2, 1: 1}     # pos_source preference: combined > Kalman > WLS


class EpochGate:
    """Pass one 0x1476 report per epoch, from one solution source.

    A modem can emit several 0x1476 per second. The RM500Q-AE sends the combined
    fix (pos_source 8) twice, byte-identical; a Kalman fix (2) 447 ms later with
    a different altitude; and a pos_source-4 record whose TOW is stuck hours in
    the past. Written as-is, that is a duplicate GGA, a jittering altitude and a
    false "no fix" with a wrong time, every second. While the last emitted
    report is younger than ``hold_s``, a report passes only if its epoch
    (week, TOW) is later than the last one, and while a fix is locked, only a
    fix from that same ``pos_source`` passes. A stuck TOW can sit ahead of the
    live one as easily as behind it, so a no-fix report never outranks a fresh
    fix by its time alone. A better-ranked fix source (``_RANK``: combined 8
    first, the one the modem's own GGA matches) takes the lock at once, so the
    output does not depend on which record happened to arrive first. Once ``hold_s`` passes with nothing emitted, the next
    report passes regardless, so a stream with no fix still heartbeats and a
    lost fix is reported. ``now`` is a monotonic time in seconds.
    """

    def __init__(self, hold_s: float = 1.5):
        self.hold_s = hold_s
        self._key: tuple[int, int] | None = None
        self._source: int | None = None      # locked fix source; None after a no-fix
        self._at = -math.inf

    def accept(self, pos, now: float) -> bool:
        week = pos.gps_week if 0 < pos.gps_week < 0xFFFF else 0
        key = (week, pos.gps_tow_ms)
        fix = is_fix(pos)
        if now - self._at < self.hold_s:
            if self._key is not None and key <= self._key:
                return False
            if self._source is not None and not (
                    fix and (pos.pos_source == self._source
                             or _RANK.get(pos.pos_source, 0) > _RANK.get(self._source, 0))):
                return False
        self._key, self._at = key, now
        self._source = pos.pos_source if fix else None
        return True


# ---------------------------------------------------------------------------
# GSV, satellites in view (opt-in: --nmea-gsv)
# ---------------------------------------------------------------------------

# (gnssid, sigid) of a sky.py entry -> talker, satellite number - svid, NMEA
# signal ID (NMEA 0183 v4.11). SBAS goes under GP as 33-64, GLONASS is 65-96.
# BeiDou uses GB, the talker v4.11 assigns; BD is the older, unofficial one.
# The order here is the output order: every first-band group, then the second.
_GSV_SIGNALS = {
    (0, 0): ("GP", 0, "1"),        # GPS L1 C/A
    (1, 0): ("GP", -87, "1"),      # SBAS L1
    (6, 0): ("GL", 64, "1"),       # GLONASS L1OF
    (2, 0): ("GA", 0, "7"),        # Galileo E1
    (3, 0): ("GB", 0, "1"),        # BeiDou B1I
    (2, 4): ("GA", 0, "1"),        # Galileo E5a
    (3, 7): ("GB", 0, "5"),        # BeiDou B2a
}
_GSV_MAX_SATS = 36                 # the sentence count is one digit: 9 x 4


def _gsv_satellite(number: int, sat: dict) -> str:
    """``,NN,EE,AAA,CC``. A field is empty when its value is unknown: C/N0 for a
    satellite that is not tracked, both angles below the horizon (the elevation
    field has no sign)."""
    el = az = cn0 = ""
    if "az" in sat and 0 <= (deg := round(sat["el"])) <= 90:
        el, az = f"{deg:02d}", f"{round(sat['az']) % 360:03d}"
    if sat["ss"] > 0:
        cn0 = f"{min(round(sat['ss']), 99):02d}"
    return f",{number:02d},{el},{az},{cn0}"


class GsvWriter:
    """GSV sentences from ``sky.py`` satellite entries.

    One group per talker and signal. A signal prints nothing until it has had a
    satellite. From then on it always prints: with no satellite left, one
    sentence with a count of 00, so a reader that keeps a list per talker
    clears it.
    """

    def __init__(self):
        self._seen: set[tuple[str, str]] = set()

    def sentences(self, sats: list[dict]) -> list[str]:
        groups: dict[tuple[str, str], list[tuple[int, dict]]] = {}
        for sat in sats:
            signal = _GSV_SIGNALS.get((sat["gnssid"], sat.get("sigid", 0)))
            if signal is not None:
                talker, base, signal_id = signal
                groups.setdefault((talker, signal_id), []).append((sat["svid"] + base, sat))
        self._seen.update(groups)
        out = []
        for key in dict.fromkeys((t, s) for t, _, s in _GSV_SIGNALS.values()):
            if key not in self._seen:
                continue
            talker, signal_id = key
            group = sorted(groups.get(key, ()), key=lambda e: e[0])[:_GSV_MAX_SATS]
            total = max(1, (len(group) + 3) // 4)
            for i in range(total):
                body = "".join(_gsv_satellite(*e) for e in group[4 * i:4 * i + 4])
                out.append(sentence(
                    f"{talker}GSV,{total},{i + 1},{len(group):02d}{body},{signal_id}"))
        return out


# ---------------------------------------------------------------------------
# Output sinks: never block the DIAG loop (a stalled reader loses sentences)
# ---------------------------------------------------------------------------

import errno  # noqa: E402
import os  # noqa: E402
import socket  # noqa: E402
import threading  # noqa: E402


def _send_whole(send, tail: bytes, data: bytes) -> bytes:
    """Offer ``data`` to a non-blocking ``send``; return what it must finish first
    next time. New data is dropped while an earlier piece is unsent, and a piece
    that went out half is kept, so a reader that pauses loses whole sentences
    and never sees a torn one."""
    for piece in (tail, data):
        if not piece:
            continue
        try:
            n = send(piece)
        except BlockingIOError:
            n = 0
        if n < len(piece):
            return piece[n:] if n or piece is tail else b""
    return b""


class StreamSink:
    """stdout or a file (``file:PATH``, appended)."""

    def __init__(self, fh, close: bool = False):
        self.fh = fh
        self._close = close

    def write(self, text: str) -> None:
        self.fh.write(text)
        self.fh.flush()

    def close(self) -> None:
        if self._close:
            self.fh.close()


class TcpSink:
    """``tcp:[HOST:]PORT`` — a listener that fans the sentences out to every
    client (gpsd can read it: ``gpsd tcp://HOST:PORT``). A client that cannot
    keep up loses sentences; it never stalls the loop. Binds 127.0.0.1 unless
    a host is given."""

    def __init__(self, host: str, port: int):
        self.srv = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((host, port))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        self.clients: dict[socket.socket, bytes] = {}     # -> unsent rest of a sentence
        self.lock = threading.Lock()
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._stop:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            c.setblocking(False)
            with self.lock:
                self.clients[c] = b""

    def write(self, text: str) -> None:
        data = text.encode("ascii")
        with self.lock:
            dead = []
            for c, tail in self.clients.items():
                try:
                    self.clients[c] = _send_whole(c.send, tail, data)
                except OSError:
                    dead.append(c)
            for c in dead:
                del self.clients[c]
                c.close()

    def close(self) -> None:
        self._stop = True
        self.srv.close()
        with self.lock:
            for c in self.clients:
                c.close()
            self.clients.clear()


class PtySink:
    """``pty:LINK`` — a pseudo-terminal, with LINK symlinked to its slave so
    gpsd can open it as an NMEA device (``gpsd -n LINK``). Writes go to the
    master. With no reader, the pty buffer fills and later sentences are dropped.
    An existing symlink at LINK is replaced; anything else there is an error."""

    def __init__(self, link: str):
        import tty
        if os.path.lexists(link) and not os.path.islink(link):
            raise FileExistsError(errno.EEXIST, "exists and is not a symlink", link)
        self._tail = b""
        self.master, slave = os.openpty()
        tty.setraw(slave)
        self.slave_name = os.ttyname(slave)
        self._slave = slave            # held open so a reader can come and go
        os.set_blocking(self.master, False)
        self.link = link
        try:
            os.unlink(link)
        except FileNotFoundError:
            pass
        os.symlink(self.slave_name, link)

    def write(self, text: str) -> None:
        self._tail = _send_whole(lambda b: os.write(self.master, b),
                                 self._tail, text.encode("ascii"))

    def close(self) -> None:
        try:
            if os.path.islink(self.link) and os.readlink(self.link) == self.slave_name:
                os.unlink(self.link)
        except OSError:
            pass
        os.close(self.master)
        os.close(self._slave)


def open_sink(spec: str):
    """``-`` | ``file:PATH`` | ``tcp:[HOST:]PORT`` | ``pty:LINK``."""
    import sys
    if spec == "-":
        if sys.stdout is None:
            raise OSError("stdout is closed")
        return StreamSink(sys.stdout)
    if spec.startswith("file:"):
        return StreamSink(open(spec[5:], "a", encoding="ascii"), close=True)
    if spec.startswith("tcp:"):
        host, _, port = spec[4:].rpartition(":")
        return TcpSink(host.strip("[]") or "127.0.0.1", int(port))
    if spec.startswith("pty:"):
        return PtySink(spec[4:])
    raise ValueError(f"bad --nmea-out {spec!r} (- | file:PATH | tcp:[HOST:]PORT | pty:LINK)")
