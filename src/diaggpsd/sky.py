"""Satellites in view: DIAG measurement reports -> gpsd-style satellite entries.

Pure functions plus one small merger, shared by the output writers (gpsd SKY,
NMEA GSV). An entry is a dict with gpsd's names and numbering:

    PRN     GPS 1-32, SBAS 33-64, GLONASS 65-96, Galileo 301+, BeiDou 401+
    gnssid  0 GPS, 1 SBAS, 2 Galileo, 3 BeiDou, 6 GLONASS
    svid    the number inside the constellation (SBAS 120+, GLONASS slot)
    sigid   gpsd's signal number; left out for the first-band signal (0)
    az, el  degrees; left out while the receiver does not know the direction
    ss      C/N0 in dB-Hz
    used    tracked and usable (see ``_l1_entry``)
    freqid  GLONASS only: frequency slot + 7, so 0-13

One satellite's L1 and second-band entries share (gnssid, svid). PRN, gnssid and
svid match recorded gpsd 3.27 output for LG290P and u-blox receivers. sigid is
gpsd's documented (u-blox) table; for Galileo its LG290P output differs from it.
"""
from __future__ import annotations

import math
import time

from .gnss_packets import GlonassMeasurementReport
from .gnss_packets import GpsMeasurementReport
from .gnss_packets import OemdreMeasurementReport

GNSSID_GPS = 0
GNSSID_SBAS = 1
GNSSID_GALILEO = 2
GNSSID_BEIDOU = 3
GNSSID_GLONASS = 6

# DIAG sv_id range -> (gnssid, sv_id - svid, PRN - sv_id). These ids are the only
# safe key: the order of the 0x14DE blocks changes with the build and with the
# enabled constellations (GLONASS comes first on SDX20, second or third on SDX55;
# BeiDou and Galileo both occur in block 4). SBAS comes in two forms: 33-64, or on
# older chipsets the real PRN from 120. That range stops at 151, because PRN 65
# and up are GLONASS.
_SV_ID_RANGES = (
    (1, 32, GNSSID_GPS, 0, 0),
    (33, 64, GNSSID_SBAS, -87, 0),
    (65, 96, GNSSID_GLONASS, 64, 0),
    (120, 151, GNSSID_SBAS, 0, -87),
    (201, 237, GNSSID_BEIDOU, 200, 200),
    (301, 336, GNSSID_GALILEO, 300, 0),
)

# 0x14DE sends one block per constellation, then, in the longer cycles, blocks
# that look reserved for a second band. No capture checked fills those, and the parser
# takes its band from the sv_id alone, so it would call a filled one L1. They
# are skipped: seq_max -> number of L1 blocks, 5 (all constellations) otherwise.
_OEMDRE_L1_BLOCKS = {7: 4, 8: 4}
_OEMDRE_L1_BLOCKS_MAX = 5

# Second-band reports. sigid is gpsd's u-blox 9/10 numbering:
# Galileo 4 = E5aQ, BeiDou 7 = B2ap, the pilot components. 0x1C5F is grounded
# against the B2a pilot (RTCM MSM7 cell '5P'); the firmware's E5a print does
# not name a component, and the pilot is what a receiver tracks, so 0x1C60 is
# labelled E5aQ. Keyed by class name because 0x1C5F may be missing from an
# older diaggrok. Value: (gnssid, sigid, PRN - svid).
_SECOND_BAND = {
    'Diag0x1C60': (GNSSID_GALILEO, 4, 300),
    'Diag0x1C5F': (GNSSID_BEIDOU, 7, 400),
    'Diag0x1C5Fv0901': (GNSSID_BEIDOU, 7, 400),
}

_NOT_USABLE = 1 << 13       # measurement_status: measurement not usable


def _add_direction(sat: dict, az_deg: float, el_deg: float) -> None:
    """Set az / el, unless the direction is unknown (logged as az 0, el -90)."""
    if math.isfinite(az_deg) and math.isfinite(el_deg) and el_deg > -89.9:
        sat['az'] = round(az_deg % 360.0, 1) % 360.0
        sat['el'] = round(el_deg, 1)


def _l1_entry(sv, cn0_db_hz: float, slot: int | None) -> dict | None:
    """One satellite of 0x1477 / 0x1480 / 0x14DE, or None if its id names none.

    None covers GLONASS 255: a signal whose orbital slot is not known yet.

    ``used`` means tracked with the not-usable bit clear. SBAS is always
    ``used: false``: no report says whether it is part of the solution.
    """
    for low, high, gnssid, svid_base, prn_base in _SV_ID_RANGES:
        if low <= sv.sv_id <= high:
            break
    else:
        return None
    sat = {'PRN': sv.sv_id + prn_base, 'gnssid': gnssid, 'svid': sv.sv_id - svid_base}
    _add_direction(sat, math.degrees(sv.azimuth), math.degrees(sv.elevation))
    sat['ss'] = round(cn0_db_hz, 1)
    sat['used'] = (gnssid != GNSSID_SBAS and sv.carrier_noise > 0
                   and not sv.measurement_status & _NOT_USABLE)
    if gnssid == GNSSID_GLONASS and slot is not None and -7 <= slot <= 6:
        sat['freqid'] = slot + 7
    return sat


def _second_band(meas, gnssid: int, sigid: int, prn_base: int) -> list[dict]:
    """Entries of 0x1C60 / 0x1C5F. Always ``used: false``: whether the engine
    puts E5a / B2a into its fix is not decoded, and the L1 entry already
    carries that satellite's usage."""
    sats = []
    for sv in meas.inner_records:
        if not 1 <= sv.prn <= 63:
            continue  # empty or padding slot
        sat = {'PRN': prn_base + sv.prn, 'gnssid': gnssid, 'svid': sv.prn,
               'sigid': sigid, 'ss': round(sv.cno_db_hz, 1), 'used': False}
        if hasattr(sv, 'azimuth_deg'):     # 0x1C5F v0x01 logs degrees
            _add_direction(sat, sv.azimuth_deg, sv.elevation_deg)
        else:
            _add_direction(sat, math.degrees(sv.azimuth_rad),
                           math.degrees(sv.elevation_rad))
        sats.append(sat)
    return sats


def satellites(meas) -> tuple[tuple[int, int | None], list[dict]] | None:
    """(source key, satellite entries) of one report, or None if it says nothing.

    The key is (gnssid, sigid), with sigid None for L1. Two reports of the same
    signal (0x1477 and the 0x14DE GPS block) have the same key, so the newer
    one replaces the older.
    """
    band = _SECOND_BAND.get(type(meas).__name__)
    if band is not None:
        return band[:2], _second_band(meas, *band)

    if isinstance(meas, OemdreMeasurementReport):
        if not meas.svs or meas.seq_num > _OEMDRE_L1_BLOCKS.get(
                meas.seq_max, _OEMDRE_L1_BLOCKS_MAX):
            return None
        sats = [s for sv in meas.svs
                if (s := _l1_entry(sv, sv.carrier_noise * sv.cno_divisor,
                                   sv.glo_frequency_index))]
        # The block says which constellation it is only through its satellites.
        return ((sats[0]['gnssid'], None), sats) if sats else None

    # Both single-constellation reports log C/N0 in 0.01 dB-Hz.
    if isinstance(meas, GpsMeasurementReport):
        gnssid = GNSSID_GPS
    elif isinstance(meas, GlonassMeasurementReport):
        gnssid = GNSSID_GLONASS
    else:
        return None
    return (gnssid, None), [
        s for sv in meas.svs
        if (s := _l1_entry(sv, sv.carrier_noise * 0.01,
                           getattr(sv, 'frequency_index', None)))]


class SkyMerger:
    """The whole sky, merged from reports that each carry one signal.

    A gpsd client (and an NMEA GSV set) treats every sky message as complete,
    while the modem sends one report per constellation and band. So
    each update returns the union of the sources seen within ``ttl_s``. Every
    measurement report is 1 Hz: 2.5 s rides out one dropped epoch and still
    clears a band the receiver stops logging. Not thread-safe.
    """

    def __init__(self, ttl_s: float = 2.5, clock=time.monotonic):
        self.ttl_s = ttl_s
        self._clock = clock
        self._sources: dict[tuple[int, int | None], tuple[float, list[dict]]] = {}

    def update(self, meas) -> list[dict] | None:
        """Take one report; the merged sky, or None if it changed nothing."""
        source = satellites(meas)
        if source is None:
            return None
        key, sats = source
        self._sources[key] = (self._clock(), sats)
        return self.current()

    def current(self) -> list[dict]:
        """The satellites of every source that is not older than ``ttl_s``."""
        now = self._clock()
        self._sources = {k: v for k, v in self._sources.items()
                         if now - v[0] <= self.ttl_s}
        return [s for _, sats in self._sources.values() for s in sats]
