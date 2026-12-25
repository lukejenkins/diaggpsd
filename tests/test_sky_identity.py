"""Satellite identity in the sky view.

The expected numbering is what real gpsd 3.27 prints: GPS PRN 1-32; SBAS gnssid 1
with PRN 33-64 and svid = PRN + 87 (u-blox recordings show 44 / 131, 46 / 133 and
48 / 135); Galileo PRN 301+; BeiDou PRN 401+; GLONASS PRN 65-96 with svid = slot
and freqid = frequency slot + 7. Every record here is synthetic.
"""
from __future__ import annotations

import dataclasses
import math

import pytest

from diaggrok.parsers.diag_0x1477 import Diag0x1477, GpsSv
from diaggrok.parsers.diag_0x1480 import Diag0x1480, GloSv
from diaggrok.parsers.diag_0x14de import Diag0x14DE, OemdreSv
from diaggrok.parsers.diag_0x1c60 import Diag0x1C60
from diaggpsd import sky

NOT_USABLE = 1 << 13


def _make(cls, **kw):
    """A record with every required field zero except those given."""
    vals = {f.name: 0 for f in dataclasses.fields(cls)
            if f.default is dataclasses.MISSING
            and f.default_factory is dataclasses.MISSING}
    vals.update(kw)
    return cls(**vals)


def _sv(cls, sv_id, az=120.0, el=30.0, cn0=40.0, **kw):
    return _make(cls, sv_id=sv_id, azimuth=math.radians(az),
                 elevation=math.radians(el), carrier_noise=round(cn0 * 100), **kw)


def _oem(seq, *svs, seq_max=9):
    return _make(Diag0x14DE, version=2, seq_num=seq, seq_max=seq_max, svs=list(svs))


def _ids(result):
    return [(s["gnssid"], s["svid"], s["PRN"]) for s in result[1]]


@pytest.mark.parametrize("sv_id,gnssid,svid,prn", [
    (1, 0, 1, 1), (32, 0, 32, 32),
    (44, 1, 131, 44), (48, 1, 135, 48),
    (65, 6, 1, 65), (88, 6, 24, 88),
    (201, 3, 1, 401), (237, 3, 37, 437),
    (301, 2, 1, 301), (336, 2, 36, 336),
])
def test_oemdre_identity_comes_from_the_sv_id(sv_id, gnssid, svid, prn):
    key, sats = sky.satellites(_oem(1, _sv(OemdreSv, sv_id)))
    assert (sats[0]["gnssid"], sats[0]["svid"], sats[0]["PRN"]) == (gnssid, svid, prn)
    assert key == (gnssid, None)
    assert "sigid" not in sats[0]


# The block order differs between builds; each row is a layout seen in captures.
@pytest.mark.parametrize("seq_max,order", [
    (2, (5, 70)),                          # GPS, GLONASS
    (3, (70, 5, 44)),                      # GLONASS, GPS, SBAS
    (3, (5, 44, 70)),                      # GPS, SBAS, GLONASS
    (4, (5, 44, 70, 212)),
    (5, (5, 44, 70, 212, 310)),
    (7, (5, 44, 70, 310)),                 # Galileo in block 4 ...
    (7, (5, 44, 70, 212)),                 # ... or BeiDou
    (9, (5, 44, 70, 212, 310)),            # BeiDou in block 4, Galileo in 5
])
def test_block_order_does_not_matter(seq_max, order):
    want = {5: 0, 44: 1, 70: 6, 212: 3, 310: 2}
    for seq, sv_id in enumerate(order, 1):
        key, sats = sky.satellites(_oem(seq, _sv(OemdreSv, sv_id), seq_max=seq_max))
        assert key[0] == sats[0]["gnssid"] == want[sv_id]


@pytest.mark.parametrize("seq,seq_max", [(5, 7), (7, 7), (5, 8), (6, 9), (9, 9)])
def test_ungrounded_second_band_blocks_are_skipped(seq, seq_max):
    # The trailing blocks of the long layouts are second-band candidates. No
    # capture fills them and the parser would call the band L1, so a filled one
    # must not replace that constellation's L1 satellites.
    assert sky.satellites(_oem(seq, _sv(OemdreSv, 5), seq_max=seq_max)) is None


def test_ids_that_name_no_satellite_are_left_out():
    # 255 is a GLONASS signal whose slot is not known yet.
    r = sky.satellites(_oem(3, _sv(OemdreSv, 70), _sv(OemdreSv, 255), _sv(OemdreSv, 0)))
    assert _ids(r) == [(6, 6, 70)]
    r = sky.satellites(_make(Diag0x1480, svs=[_sv(GloSv, 255), _sv(GloSv, 70)]))
    assert _ids(r) == [(6, 6, 70)]


def test_an_empty_oemdre_block_names_no_constellation():
    assert sky.satellites(_oem(3)) is None
    assert sky.satellites(_oem(3, _sv(OemdreSv, 255))) is None


def test_an_empty_single_constellation_report_clears_that_constellation():
    assert sky.satellites(_make(Diag0x1477, svs=[])) == ((0, None), [])
    assert sky.satellites(_make(Diag0x1480, svs=[])) == ((6, None), [])


def test_other_reports_carry_no_satellites():
    assert sky.satellites(object()) is None


def test_gps_and_glonass_reports():
    key, (g,) = sky.satellites(_make(Diag0x1477, svs=[_sv(GpsSv, 17, cn0=43.0)]))
    assert key == (0, None)
    assert g == {"PRN": 17, "gnssid": 0, "svid": 17, "az": 120.0, "el": 30.0,
                 "ss": 43.0, "used": True}
    key, (r,) = sky.satellites(_make(
        Diag0x1480, svs=[_sv(GloSv, 86, cn0=33.0, frequency_index=-3)]))
    assert key == (6, None)
    assert r == {"PRN": 86, "gnssid": 6, "svid": 22, "az": 120.0, "el": 30.0,
                 "ss": 33.0, "used": True, "freqid": 4}


def test_a_frequency_slot_out_of_range_is_left_out():
    r = sky.satellites(_make(Diag0x1480, svs=[
        _sv(GloSv, 70, frequency_index=-7), _sv(GloSv, 71, frequency_index=6),
        _sv(GloSv, 72, frequency_index=-8), _sv(GloSv, 73, frequency_index=127)]))
    assert [s.get("freqid") for s in r[1]] == [0, 13, None, None]


def test_cn0_has_one_decimal():
    r = sky.satellites(_make(Diag0x1477, svs=[_sv(GpsSv, 1, cn0=43.27)]))
    assert r[1][0]["ss"] == 43.3


def test_oemdre_and_single_constellation_reports_agree():
    a = sky.satellites(_make(Diag0x1480, svs=[_sv(GloSv, 87, frequency_index=3)]))
    b = sky.satellites(_oem(3, _sv(OemdreSv, 87, glo_frequency_index=3)))
    assert a == b
    assert a[1][0]["freqid"] == 10
    a = sky.satellites(_make(Diag0x1477, svs=[_sv(GpsSv, 9)]))
    b = sky.satellites(_oem(1, _sv(OemdreSv, 9)))
    assert a == b


@pytest.mark.parametrize("az,el", [
    (0.0, -90.0), (float("nan"), 10.0), (10.0, float("nan")), (float("inf"), 0.0)])
def test_unknown_direction_is_omitted(az, el):
    for meas in (_oem(1, _sv(OemdreSv, 9, az=az, el=el)),
                 _make(Diag0x1477, svs=[_sv(GpsSv, 9, az=az, el=el)])):
        (s,) = sky.satellites(meas)[1]
        assert "az" not in s and "el" not in s
        assert s["PRN"] == 9 and s["used"] is True


def test_azimuth_is_in_0_360():
    r = sky.satellites(_oem(1, _sv(OemdreSv, 1, az=-10.0), _sv(OemdreSv, 2, az=359.98)))
    assert [s["az"] for s in r[1]] == [350.0, 0.0]


def test_used_flag():
    r = sky.satellites(_oem(
        1, _sv(OemdreSv, 1), _sv(OemdreSv, 2, cn0=0.0),
        _sv(OemdreSv, 3, measurement_status=NOT_USABLE)))
    assert [s["used"] for s in r[1]] == [True, False, False]
    # No report says whether SBAS is part of the solution.
    assert sky.satellites(_oem(2, _sv(OemdreSv, 44)))[1][0]["used"] is False


# --- merging ----------------------------------------------------------------

class _Clock:
    t = 100.0

    def __call__(self):
        return self.t


@dataclasses.dataclass
class _E5aSv:
    prn: int
    azimuth_rad: float = 1.0
    elevation_rad: float = 0.5
    cno_db_hz: float = 38.0


def _e5a(*prns):
    m = object.__new__(Diag0x1C60)
    m.inner_records = [_E5aSv(p) for p in prns]
    return m


def test_l1_and_second_band_entries_share_gnssid_and_svid():
    m = sky.SkyMerger(clock=_Clock())
    m.update(_oem(5, _sv(OemdreSv, 311)))
    sats = m.update(_e5a(11))
    assert len(sats) == 2
    assert {(s["gnssid"], s["svid"], s["PRN"]) for s in sats} == {(2, 11, 311)}
    assert [s.get("sigid") for s in sats] == [None, 4]


def test_newer_report_of_the_same_signal_replaces_the_older():
    m = sky.SkyMerger(clock=_Clock())
    m.update(_make(Diag0x1477, svs=[_sv(GpsSv, 3)]))
    assert _ids((0, m.update(_oem(1, _sv(OemdreSv, 5))))) == [(0, 5, 5)]


def test_a_full_oemdre_cycle_keeps_every_constellation():
    m = sky.SkyMerger(clock=_Clock())
    for seq, sv_id in enumerate((5, 44, 70, 212, 310), 1):
        m.update(_oem(seq, _sv(OemdreSv, sv_id)))
    assert m.update(_oem(6)) is None        # empty tail block: nothing changes
    assert {s["gnssid"] for s in m.current()} == {0, 1, 2, 3, 6}


def test_a_source_ages_out_of_update_and_current():
    clk = _Clock()
    m = sky.SkyMerger(ttl_s=2.5, clock=clk)
    m.update(_make(Diag0x1480, svs=[_sv(GloSv, 70)]))
    clk.t += 2.0
    assert len(m.update(_make(Diag0x1477, svs=[_sv(GpsSv, 3)]))) == 2
    clk.t += 1.0
    assert [s["PRN"] for s in m.current()] == [3]
    clk.t += 2.0
    assert m.current() == []


def test_a_report_with_no_sky_information_changes_nothing():
    m = sky.SkyMerger(clock=_Clock())
    assert m.update(object()) is None
    assert m.current() == []


def test_sbas_under_its_real_prn():
    """Older chipsets log SBAS in 0x1477 as 120-151, not as 33-64."""
    old = _ids(sky.satellites(_make(Diag0x1477, svs=[_sv(GpsSv, 133)])))
    new = _ids(sky.satellites(_make(Diag0x1477, svs=[_sv(GpsSv, 46)])))
    assert old == new
    # 152 and up would land on the GLONASS numbers
    assert sky.satellites(_make(Diag0x1477, svs=[_sv(GpsSv, 152)]))[1] == []
