"""End-to-end checks of the gnss_compare report on synthetic captures.

Every capture here is made up: a fixed synthetic point, one DIAG
epoch a second, and a gpsd log shaped like the ones gpsd writes for a
multi-band receiver (several TPV per epoch, SKY reports that carry no ``time``
and fill up group by group).
"""
from __future__ import annotations

import json
import math
import re
from datetime import timedelta

import pytest

from diaggpsd import gnss_compare as gc

LAT = 12.3456
LON = -98.7654
ALT = 150.0
WEEK = 2440
TOW0 = 100_000_000          # ms; Monday 03:46:40 GPS time
M_PER_DEG_LAT = 110_624.0   # at 12.35 N, WGS84
M_PER_DEG_LON = 108_770.0


def _iso(utc):
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def pos(i, source=8, e=0.0, n=0.0, u=0.0, ms=0, tow0=TOW0, week=WEEK, **kw):
    return {"type": "Diag0x1476", "pos_source": source, "gps_week": week,
            "gps_tow_ms": tow0 + i * 1000 + ms,
            "lat_deg": LAT + n / M_PER_DEG_LAT, "lon_deg": LON + e / M_PER_DEG_LON,
            "alt_m": ALT + u, "hdop": 0.9, **kw}


def tpv(i, tow0=TOW0):
    return {"class": "TPV", "mode": 3, "lat": LAT, "lon": LON, "altHAE": ALT,
            "alt": ALT - 20.0, "eph": 5.0,
            "time": _iso(gc.gps_to_utc(WEEK, tow0 + i * 1000))}


def sat(gnssid, svid, az, el, ss=40.0, **kw):
    return {"gnssid": gnssid, "svid": svid, "PRN": svid, "az": az, "el": el,
            "ss": ss, "used": True, **kw}


def sv(sv_id, az, el, cno=40.0):
    return {"sv_id": sv_id, "az_deg": az, "el_deg": el, "cno_db": cno}


def meas(i, svs):
    return {"type": "Diag0x1477", "gps_week": WEEK,
            "gps_milliseconds": TOW0 + i * 1000, "svs": svs}


def dre(i, constellation, svs, seq=1):
    """One OEM DRE report in its constellation's own time scale."""
    ms = TOW0 + i * 1000
    r = {"type": "Diag0x14DE", "constellation": constellation, "seq_num": seq,
         "gps_week": WEEK, "gps_milliseconds": ms, "glo_year": 0, "glo_day": 0,
         "glo_milliseconds": 0, "svs": svs}
    if constellation == "Galileo":
        r["gps_week"] = WEEK - 1024
    elif constellation == "BeiDou":            # BeiDou time is GPS time - 14 s
        r["gps_week"] = WEEK - 1356
        r["gps_milliseconds"] = ms - 14_000
    elif constellation == "GLONASS":
        msk = gc.gps_to_utc(WEEK, ms) + timedelta(hours=3)
        cycle = (msk.year - 1996) // 4
        start = msk.replace(year=1996 + 4 * cycle, month=1, day=1, hour=0,
                            minute=0, second=0, microsecond=0)
        r.update(gps_week=0, gps_milliseconds=0, glo_year=cycle + 1,
                 glo_day=(msk - start).days + 1,
                 glo_milliseconds=(msk.hour * 3600 + msk.minute * 60 + msk.second) * 1000)
    return r


@pytest.fixture
def report(tmp_path, capsys):
    def run(diag, gpsd, *opts, nmea=None):
        d, g = tmp_path / "x_diag.jsonl", tmp_path / "x.jsonl"
        d.write_text("".join(json.dumps(o) + "\n" for o in diag))
        g.write_text("".join(json.dumps(o) + "\n" for o in gpsd))
        opts = list(opts)
        if nmea is not None:
            f = tmp_path / "x_nmea.txt"
            f.write_text("".join(line + "\n" for line in nmea))
            opts += ["--nmea", str(f)]
        rc = gc.main([str(d), str(g), *opts])
        assert not rc
        return capsys.readouterr().out
    return run


def section(out, title):
    """The report text from the ``=== title`` line to the next section."""
    m = re.search(rf"^=== {title}.*?(?=^=== |\Z)", out, re.M | re.S)
    assert m, f"no section {title!r} in:\n{out}"
    return m.group(0)


def row(text, label):
    lines = [ln for ln in text.splitlines() if ln.strip().startswith(label)]
    assert len(lines) == 1, f"{label!r}: {lines}"
    return lines[0]


# --- which DIAG fix is scored ----------------------------------------------

def test_combined_fix_is_scored_when_present(report):
    diag = []
    for i in range(20):
        diag += [pos(i, 8, e=1.0), pos(i, 8, e=1.0),       # sent twice a second
                 pos(i, 2, e=8.0, ms=447), pos(0, 4, e=9e4)]
    out = report(diag, [tpv(i) for i in range(20)])
    p = section(out, "Position Comparison")
    assert "Scored DIAG fix: pos_source 8 (combined)" in p
    assert "Matched epochs: 20" in p
    assert "mean: 1.00m" in row(p, "Horizontal distance")
    # one line each for the fixes that exist, the other one unscored
    assert "n=20" in row(p, "pos_source 8") and "E +1.00" in row(p, "pos_source 8")
    assert "scored" in row(p, "pos_source 8")
    assert "E +8.00" in row(p, "pos_source 2") and "scored" not in row(p, "pos_source 2")
    assert "not a satellite fix" in row(p, "pos_source 4")


def test_kalman_fix_is_scored_when_there_is_no_combined_fix(report):
    out = report([pos(i, 2, n=0.5) for i in range(5)], [tpv(i) for i in range(5)])
    p = section(out, "Position Comparison")
    assert "Scored DIAG fix: pos_source 2 (Kalman)" in p
    assert "mean: 0.50m" in row(p, "Horizontal distance")


def test_seed_and_empty_positions_are_never_scored(report):
    diag = [pos(i, 8) for i in range(5)]
    diag += [pos(i, 8, e=5e4, is_cold_start_seed=True) for i in range(5, 8)]
    diag += [{**pos(8, 8), "lat_deg": 0.0, "lon_deg": 0.0}]
    p = section(report(diag, [tpv(i) for i in range(10)]), "Position Comparison")
    assert "Matched epochs: 5" in p and "max: 0.00m" in p


def test_no_scorable_fix_says_so(report):
    out = report([pos(i, 1) for i in range(3)], [tpv(i) for i in range(3)])
    p = section(out, "Position Comparison")
    assert "no pos_source 8 or 2 fix" in p
    assert "n=3" in row(p, "pos_source 1")


# --- antenna topology ------------------------------------------------------

def _two_antennas(n=40):
    """Offset E +3 N -4 U +2, with +-1 m of east and +-2 m of up around it."""
    diag, gpsd = [], []
    for i in range(n):
        s = 1 if i % 2 else -1
        diag += [pos(i, 8, e=3.0 + s, n=-4.0, u=2.0 + 2 * s),
                 meas(i, [sv(5, 100.0, 20.0, 35.0), sv(9, 200.0, 80.0, 20.0)])]
        gpsd += [tpv(i), {"class": "SKY", "satellites": [
            sat(0, 5, 100.0, 20.0, 40.0), sat(0, 9, 200.0, 80.0, 45.0)]}]
    return diag, gpsd


def test_separate_antennas_report_offset_and_scatter(report):
    p = section(report(*_two_antennas(), "--antenna", "separate"), "Position Comparison")
    line = row(p, "Mean offset")
    assert "E +3.00" in line and "N -4.00" in line and "U +2.00" in line
    line = row(p, "Scatter about it")
    assert "horizontal 1.00m" in line and "up 2.00m" in line
    assert "PASS" not in p


def test_separate_antennas_gate_direction_but_not_cno(report):
    diag, gpsd = _two_antennas()
    diag += [dre(i, "GPS", [sv(5, 100.0, 20.0, 35.0)]) for i in range(40)]
    out = report(diag, gpsd, "--antenna", "separate")
    for title in ("SV Comparison", "OEM DRE Multi-Constellation"):
        s = section(out, title)
        assert row(s, "Azimuth (el≤75°)").endswith("YES")
        assert row(s, "Elevation (°)").endswith("YES")
        assert row(s, "C/N0 (dB)").rstrip().endswith("info")
        assert re.search(r"^\s+15-30°? \|\s+40 \|\s+-5\.0", s, re.M), s
    sv_part = section(out, "SV Comparison")
    assert re.search(r"^\s+75-90°? \|\s+40 \|\s+-25\.0", sv_part, re.M), sv_part


def test_separate_antennas_do_not_gate_msm7_cno(report, tmp_path):
    diag, gpsd = _two_antennas()
    (tmp_path / "x.pyrtcm.jsonl").write_text("")   # not picked up: name differs
    msm = {"class": "RTCM3", "subtype": "MSM7", "type": 1077,
           "MaskSat": 1 << (64 - 5), "MaskSig": 1 << (32 - 2), "MaskCell": 1,
           "sat": [{}], "sig": [{"cnr": 640}]}
    gpsd += [{**msm, "tow": TOW0 + i * 1000} for i in range(40)]
    assert "PASS (P95 < 3dB): NO" in section(report(diag, gpsd), "MSM7")
    s = section(report(diag, gpsd, "--antenna", "separate"), "MSM7")
    assert "PASS" not in s and "information only" in s


def test_shared_is_the_default_and_keeps_its_gates(report):
    diag, gpsd = _two_antennas()
    out = report(diag, gpsd)
    assert out == report(diag, gpsd, "--antenna", "shared")
    assert "PASS horizontal (mean<5m): NO" in out      # 5.0-something metres
    assert row(section(out, "SV Comparison"), "C/N0 (dB)").endswith("NO")
    assert "Mean offset" not in out


# --- same-receiver check ---------------------------------------------------

def _dm(v, width):
    a = abs(v)
    return f"{int(a):0{width}d}{(a - int(a)) * 60:09.6f}"


def gga(i, talker="GP", quality=1, e=0.0, msl=ALT + 20.0, sep=-20.0, stamp=True,
        tow0=TOW0, bad=False):
    utc = gc.gps_to_utc(WEEK, tow0 + i * 1000)
    if quality:
        body = (f"{talker}GGA,{utc:%H%M%S}.00,{_dm(LAT, 2)},N,"
                f"{_dm(LON + e / M_PER_DEG_LON, 3)},W,{quality},10,0.9,"
                f"{msl:.1f},M,{'' if sep is None else format(sep, '.1f')},M,,")
    else:
        body = f"{talker}GGA,,,,,,0,,,,,,,,"
    ck = 0
    for c in body.encode():
        ck ^= c
    line = f"${body}*{ck ^ (1 if bad else 0):02X}"
    return f"{utc.isoformat()} {line}" if stamp else line


@pytest.mark.parametrize("stamp", [True, False])
def test_same_receiver_check_matches_by_time(report, stamp):
    diag = [pos(i, 8, u=0.5) for i in range(10)] + [pos(i, 2, e=1.0, ms=447) for i in range(10)]
    lines = [gga(i, stamp=stamp) for i in range(8)]       # two epochs without NMEA
    lines += ["$GPRMC,junk", "not nmea", gga(8, quality=0, stamp=stamp),
              gga(9, bad=True, e=500.0, stamp=stamp)]
    s = section(report(diag, [tpv(0)], nmea=lines), "Same-Receiver Check")
    r8, r2 = row(s, "pos_source 8"), row(s, "pos_source 2")
    assert "n=8" in r8 and "scored" in r8
    assert "horizontal mean 0.00m max 0.00m" in r8
    assert "vertical mean +0.50m max 0.50m" in r8
    assert "horizontal mean 1.00m" in r2 and "scored" not in r2
    assert "8 GGA fixes" in s and "1 without a fix" in s and "1 with a bad checksum" in s


def test_same_receiver_check_prefers_the_combined_talkers(report):
    lines = []
    for i in range(5):
        lines += [gga(i, "GA", e=30.0), gga(i, "GP"), gga(i, "GB", e=30.0)]
    s = section(report([pos(i) for i in range(5)], [tpv(0)], nmea=lines), "Same-Receiver")
    assert "n=5, horizontal mean 0.00m max 0.00m" in row(s, "pos_source 8")


def test_same_receiver_check_without_geoid_separation_skips_vertical(report):
    s = section(report([pos(i) for i in range(5)], [tpv(0)],
                       nmea=[gga(i, sep=None) for i in range(5)]), "Same-Receiver")
    assert "vertical n/a" in row(s, "pos_source 8")


@pytest.mark.parametrize("week", [WEEK, WEEK - 1024])
def test_same_receiver_check_across_utc_midnight_and_week_rollover(report, week):
    tow0 = 86_400_000 + 18_000 - 5_000         # five seconds before 00:00 UTC
    s = section(report([pos(i, tow0=tow0, week=week) for i in range(10)], [tpv(0)],
                       nmea=[gga(i, tow0=tow0) for i in range(10)]), "Same-Receiver")
    assert "n=10" in row(s, "pos_source 8")


def test_same_receiver_check_works_without_reference_fixes(report):
    s = section(report([pos(i) for i in range(3)], [], nmea=[gga(i) for i in range(3)]),
                "Same-Receiver")
    assert "n=3" in row(s, "pos_source 8")


def test_missing_nmea_file_is_a_usage_error(tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        gc.main(["a", "b", "--nmea", str(tmp_path / "nope")])
    assert e.value.code == 2 and "nope" in capsys.readouterr().err


def test_time_index_takes_the_nearest_item_and_the_first_of_equals():
    t0 = gc.gps_to_utc(WEEK, TOW0)
    at = lambda s: t0 + timedelta(seconds=s)
    idx = gc.TimeIndex([(at(10), "c"), (at(0), "a"), (at(0), "b")])
    assert idx.nearest(at(0.4)) == ("a", pytest.approx(0.4))
    assert idx.nearest(at(9.5))[0] == "c"
    assert idx.nearest(at(5)) == (None, math.inf)
    assert gc.TimeIndex([]).nearest(t0) == (None, math.inf)


# --- reference SKY epochs --------------------------------------------------


def test_untimed_sky_takes_the_time_of_the_fix_before_it(report):
    """gpsd writes many TPV per epoch and SKY without ``time``. Pairing the
    n-th SKY with the n-th TPV put the reference sky minutes out."""
    n, diag, gpsd = 60, [], []
    for i in range(n):
        diag += [pos(i), meas(i, [sv(5, 40.0 + 0.5 * i, 30.0)]),
                 dre(i, "GLONASS", [sv(82, 300.0 - 0.5 * i, 60.0)])]
        full = [sat(0, 5, 40.0 + 0.5 * i, 30.0), sat(6, 18, 300.0 - 0.5 * i, 60.0)]
        gpsd += [tpv(i)] * 7
        gpsd += [{"class": "SKY"}, {"class": "SKY", "satellites": full[:1]},
                 tpv(i), {"class": "SKY", "satellites": full}]
    out = report(diag, gpsd)
    s = section(out, "SV Comparison")
    assert "Matched epochs: 60" in s
    assert "|   0.00   0.00   0.00   0.00 |" in row(s, "Azimuth (el≤75°)")
    s = section(out, "OEM DRE")
    assert "GLONASS: 60 reports, 60 time-matched, 60 SV comparisons" in s
    assert "|   0.00   0.00   0.00   0.00 |" in row(s, "Azimuth (el≤75°)")


def test_sky_with_its_own_time_keeps_it(report):
    gpsd = [tpv(0)] + [{"class": "SKY", "time": tpv(i)["time"],
                        "satellites": [sat(0, 5, 40.0 + i, 30.0)]} for i in range(9)]
    s = section(report([meas(i, [sv(5, 40.0 + i, 30.0)]) for i in range(9)], gpsd),
                "SV Comparison")
    assert "|   0.00   0.00   0.00   0.00 |" in row(s, "Azimuth (el≤75°)")


# --- satellite numbering ---------------------------------------------------

SKY_ALL = [sat(0, 5, 10.0, 30.0), sat(6, 5, 50.0, 30.0), sat(2, 5, 90.0, 30.0),
           sat(3, 5, 130.0, 30.0)]
SVS = {"GPS": sv(5, 10.0, 30.0), "GLONASS": sv(69, 50.0, 30.0),
       "Galileo": sv(305, 90.0, 30.0), "BeiDou": sv(205, 130.0, 30.0)}


def _sky_epochs(sats, n=10):
    out = []
    for i in range(n):
        out += [tpv(i), {"class": "SKY", "satellites": sats}]
    return out


@pytest.mark.parametrize("order", [("GPS", "GLONASS", "Galileo", "BeiDou"),
                                   ("GLONASS", "GPS", "BeiDou", "Galileo")])
def test_block_order_does_not_set_the_constellation(report, order):
    diag = [dre(i, c, [SVS[c]], seq) for i in range(10) for seq, c in enumerate(order, 1)]
    s = section(report(diag, _sky_epochs(SKY_ALL)), "OEM DRE")
    for c in order:
        assert f"{c}: 10 reports, 10 time-matched, 10 SV comparisons" in s
    assert s.count("|   0.00   0.00   0.00   0.00 | YES") == 12     # az, el, C/N0 x 4


def test_satellite_ids_override_a_wrong_constellation_label(report):
    """A log written with the block order taken as fixed calls BeiDou Galileo."""
    diag = [{**dre(i, "BeiDou", [SVS["BeiDou"]], 4), "constellation": "Galileo"}
            for i in range(10)]
    out = report(diag, _sky_epochs(SKY_ALL))
    assert "BeiDou: 10 reports, 10 time-matched, 10 SV comparisons" in out
    assert "Galileo:" not in section(out, "OEM DRE")


def test_reference_prn_ranges_without_svid(report):
    sats = [{k: v for k, v in s.items() if k != "svid"} for s in SKY_ALL]
    for s, prn in zip(sats, (5, 69, 305, 405)):
        s["PRN"] = prn
    diag = [dre(i, c, [SVS[c]]) for i in range(5) for c in SVS]
    s = section(report(diag, _sky_epochs(sats)), "OEM DRE")
    for c in SVS:
        assert f"{c}: 5 reports, 5 time-matched, 5 SV comparisons" in s


def test_empty_slots_are_not_counted_as_glonass(report):
    empty = {**dre(0, "GPS", []), "constellation": "GLONASS", "gps_week": 0,
             "gps_milliseconds": 0}
    diag = [r for i in range(4) for r in (dre(i, "GLONASS", [SVS["GLONASS"]]), empty, empty)]
    out = report(diag, _sky_epochs(SKY_ALL))
    assert "GLONASS: 4 reports, 4 time-matched" in out
    assert "unused slots: 8" in section(out, "Data Loaded")


def test_beidou_reports_match_the_same_second(report):
    """BeiDou reports carry BeiDou time, 14 s behind GPS time."""
    diag, gpsd = [], []
    for i in range(40):
        diag.append(dre(i, "BeiDou", [sv(205, 40.0 + i, 30.0)]))
        gpsd += [tpv(i), {"class": "SKY", "satellites": [sat(3, 5, 40.0 + i, 30.0)]}]
    s = section(report(diag, gpsd), "OEM DRE")
    assert "40 time-matched" in s
    assert "|   0.00   0.00   0.00   0.00 |" in row(s, "Azimuth (el≤75°)")


def test_beidou_msm7_still_matches_in_beidou_time(tmp_path, capsys):
    d, g = tmp_path / "x_diag.jsonl", tmp_path / "x.gpsd.jsonl"
    d.write_text("".join(json.dumps(dre(i, "BeiDou", [sv(205, 130.0, 30.0, 30.0 + i)])) + "\n"
                         for i in range(20)))
    g.write_text("".join(json.dumps(o) + "\n" for o in _sky_epochs(SKY_ALL, 20)))
    (tmp_path / "x.pyrtcm.jsonl").write_text("".join(json.dumps(
        {"identity": "1127", "DF427": TOW0 + i * 1000 - 14_000, "NCell": 1,
         "CELLPRN_01": "005", "CELLSIG_01": "2I", "DF408_01": 30.0 + i}) + "\n"
        for i in range(20)))
    gc.main([str(d), str(g)])
    s = section(capsys.readouterr().out, "MSM7")
    assert "BeiDou L1 vs MSM7: 20 comparisons" in s and "Mean |error|: 0.00 dB" in s


# --- signal band -----------------------------------------------------------

def test_cno_is_compared_on_the_first_band(report):
    """One SKY entry per band: the last one must not stand in for L1 / E1."""
    sky = [sat(0, 5, 10.0, 30.0, 40.0), sat(0, 5, 10.0, 30.0, 25.0, sigid=7),
           sat(6, 5, 50.0, 30.0, 40.0), sat(6, 5, 50.0, 30.0, 25.0, sigid=2),
           sat(2, 5, 90.0, 30.0, 25.0, sigid=3), sat(2, 5, 90.0, 30.0, 40.0, sigid=4),
           sat(2, 5, 90.0, 30.0, 25.0, sigid=8),
           sat(3, 5, 130.0, 30.0, 40.0), sat(3, 5, 130.0, 30.0, 25.0, sigid=7)]
    diag = [dre(i, c, [SVS[c]]) for i in range(5) for c in SVS]
    s = section(report(diag, _sky_epochs(sky)), "OEM DRE")
    assert s.count("C/N0 (dB) |   0.00   0.00   0.00   0.00 | YES") == 4, s


def test_other_band_only_gives_direction_but_no_cno(report):
    sky = [sat(0, 5, 10.0, 30.0, 25.0, sigid=7), sat(0, 6, 20.0, 40.0, 40.0)]
    diag = [meas(i, [sv(5, 10.0, 30.0), sv(6, 20.0, 40.0)]) for i in range(5)]
    s = section(report(diag, _sky_epochs(sky)), "SV Comparison")
    assert "Total SV comparisons: 10" in s
    assert "|   0.00   0.00   0.00   0.00 |" in row(s, "C/N0 (dB)")


@pytest.mark.parametrize("diag_cno, ref_ss", [(0.0, 40.0), (30.0, 0.0)])
def test_untracked_signal_has_no_cno_to_compare(report, diag_cno, ref_ss):
    sky = [sat(0, 5, 10.0, 30.0, ref_ss), sat(0, 6, 20.0, 40.0, 40.0)]
    svs = [sv(5, 10.0, 30.0, diag_cno), sv(6, 20.0, 40.0)]
    out = report([r for i in range(5) for r in (meas(i, svs), dre(i, "GPS", svs))],
                 _sky_epochs(sky))
    for title in ("SV Comparison", "OEM DRE"):
        s = section(out, title)
        assert "|   0.00   0.00   0.00   0.00 |" in row(s, "C/N0 (dB)")
        assert "10" in row(s, "Total SV comp" if title[0] == "S" else "GPS:")


# --- local offsets ---------------------------------------------------------

@pytest.mark.parametrize("lat", [0.0, 12.3456, -60.0])
def test_enu_offset_agrees_with_the_great_circle_distance(lat):
    e, n = gc.enu_offset_m(lat, LON, lat + 1e-4, LON + 1e-4)
    assert e > 0 and n > 0
    assert math.hypot(e, n) == pytest.approx(
        gc.haversine_m(lat, LON, lat + 1e-4, LON + 1e-4), rel=0.007)


def test_enu_offset_across_the_date_line():
    e, _ = gc.enu_offset_m(0.0, 179.99999, 0.0, -179.99999)
    assert e == pytest.approx(2.226, abs=0.01)
