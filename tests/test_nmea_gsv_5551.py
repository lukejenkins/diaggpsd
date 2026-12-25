"""Opt-in NMEA GSV, satellites in view (``--nmea-gsv``).

Without the option nothing may change: same bytes, same armed codes, no
satellite work. With it, each accepted epoch ends with one GSV group per
constellation and signal. The groups are read back with a strict parser that
shares no code with nmea.py. All records are synthetic.
"""
from __future__ import annotations

import re
import struct

import pytest

from diaggpsd import diaggpsd
from diaggpsd import gpsd_server
from diaggpsd import nmea
from diaggpsd import sky
from diaggpsd.gnss_packets import dispatch
from test_daemon_live_path import (  # noqa: F401  (run and watchdog are fixtures)
    TOW, Clock, FakeDiag, position_frame, position_record, run, watchdog)
from test_nmea_5535 import hdlc, log_frame

GPS, SBAS, GAL, BDS, GLO = 0, 1, 2, 3, 6


def sat(gnssid, svid, az=120.0, el=30.0, ss=40.0, **kw):
    s = {"PRN": 0, "gnssid": gnssid, "svid": svid, "ss": ss, "used": True, **kw}
    if az is not None:
        s.update(az=az, el=el)
    return s


def parse_gsv(sentences: list[str]) -> list[tuple[str, str, list[tuple[str, ...]]]]:
    """Strict NMEA 0183 v4.11 GSV reader -> [(talker, signal, [(id, el, az, cn0)])]."""
    groups, want = [], None           # want: (talker, signal, total, next number, in view)
    for s in sentences:
        assert len(s) <= 82, s
        m = re.fullmatch(r"\$(G[PLAB])GSV,([^*]*)\*([0-9A-F]{2})\r\n", s)
        assert m, s
        cs = 0
        for ch in s[1:s.index("*")]:
            cs ^= ord(ch)
        assert int(m[3], 16) == cs, s
        f = m[2].split(",")
        assert (len(f) - 4) % 4 == 0 and len(f) <= 20, s
        total, number, in_view, signal = int(f[0]), int(f[1]), f[2], f[-1]
        assert re.fullmatch(r"[1-9]", f[0]) and re.fullmatch(r"[1-9]", f[1])
        assert re.fullmatch(r"\d\d", in_view) and re.fullmatch(r"[1-9A-F]", signal)
        if number == 1:
            assert want is None, f"group {want} was not finished"
            groups.append((m[1], signal, []))
        else:
            assert want == (m[1], signal, total, number, in_view), s
        sats = [tuple(f[i:i + 4]) for i in range(3, len(f) - 1, 4)]
        for num, el, az, cn0 in sats:
            assert re.fullmatch(r"\d\d", num) and num != "00", s
            assert re.fullmatch(r"[0-8]\d|90|", el), s
            assert re.fullmatch(r"[0-2]\d\d|3[0-5]\d|", az), s
            assert re.fullmatch(r"\d\d|", cn0), s
        groups[-1][2].extend(sats)
        if number < total:
            assert len(sats) == 4, s
            want = (m[1], signal, total, number + 1, in_view)
        else:
            assert len(groups[-1][2]) == int(in_view), s
            assert total == max(1, (int(in_view) + 3) // 4), s
            want = None
    assert want is None, "last group was not finished"
    keys = [g[:2] for g in groups]
    assert len(keys) == len(set(keys)), "a signal has two groups"
    return groups


def gsv(*sats):
    return parse_gsv(nmea.GsvWriter().sentences(list(sats)))


# --- sentences --------------------------------------------------------------

def test_the_exact_sentence():
    out = nmea.GsvWriter().sentences([sat(GPS, 5, az=170.2, el=14.6, ss=26.4)])
    assert [s.split("*")[0] for s in out] == ["$GPGSV,1,1,01,05,15,170,26,1"]
    parse_gsv(out)


@pytest.mark.parametrize("entry,talker,number,signal", [
    (sat(GPS, 7), "GP", "07", "1"),                  # L1 C/A
    (sat(SBAS, 131), "GP", "44", "1"),               # SBAS: id - 87
    (sat(GLO, 1), "GL", "65", "1"),                  # L1OF, slot + 64
    (sat(GLO, 24), "GL", "88", "1"),
    (sat(GAL, 36), "GA", "36", "7"),                 # E1
    (sat(GAL, 36, sigid=4), "GA", "36", "1"),        # E5a
    (sat(BDS, 37), "GB", "37", "1"),                 # B1I
    (sat(BDS, 37, sigid=7), "GB", "37", "5"),        # B2a
])
def test_talker_number_and_signal_id(entry, talker, number, signal):
    assert gsv(entry) == [(talker, signal, [(number, "30", "120", "40")])]


@pytest.mark.parametrize("entry", [sat(5, 193), sat(GPS, 3, sigid=3)])
def test_a_signal_without_an_agreed_id_is_left_out(entry):
    assert gsv(entry) == []


def test_gps_and_sbas_share_one_group():
    ((talker, signal, sats),) = gsv(sat(SBAS, 133), sat(GPS, 9), sat(GPS, 2))
    assert (talker, signal, [s[0] for s in sats]) == ("GP", "1", ["02", "09", "46"])


@pytest.mark.parametrize("n,sentences", [(1, 1), (3, 1), (4, 1), (5, 2), (8, 2), (9, 3), (12, 3)])
def test_four_satellites_per_sentence(n, sentences):
    out = nmea.GsvWriter().sentences([sat(GPS, i + 1) for i in range(n)])
    assert len(out) == sentences
    assert len(parse_gsv(out)[0][2]) == n


def test_a_group_stops_at_the_nine_sentences_the_count_field_allows():
    ((_, _, sats),) = gsv(*(sat(GPS, i + 1) for i in range(32)),
                          *(sat(SBAS, i + 120) for i in range(10)))
    assert len(sats) == 36


def test_each_signal_has_its_own_group_in_a_fixed_order():
    entries = [sat(BDS, 21, sigid=7), sat(GAL, 4, sigid=4), sat(BDS, 21), sat(GAL, 4),
               sat(GLO, 3), sat(GPS, 1)]
    want = [("GP", "1"), ("GL", "1"), ("GA", "7"), ("GB", "1"), ("GA", "1"), ("GB", "5")]
    assert [g[:2] for g in gsv(*entries)] == want
    assert [g[:2] for g in gsv(*reversed(entries))] == want


@pytest.mark.parametrize("az,el,want", [
    (359.4, 45.0, ("45", "359")), (359.5, 45.0, ("45", "000")), (359.6, 45.0, ("45", "000")),
    (0.0, 0.0, ("00", "000")), (7.0, 5.0, ("05", "007")), (10.0, 90.0, ("90", "010")),
    (10.0, -0.4, ("00", "010")),
    (10.0, -3.0, ("", "")),                          # the field has no sign
    (None, None, ("", "")),
])
def test_direction(az, el, want):
    ((_, _, ((_, got_el, got_az, _),)),) = gsv(sat(GPS, 1, az=az, el=el))
    assert (got_el, got_az) == want


@pytest.mark.parametrize("ss,want", [
    (0.0, ""), (-1.0, ""), (0.3, "00"), (7.2, "07"), (41.6, "42"), (99.4, "99"), (120.0, "99")])
def test_cn0(ss, want):
    assert gsv(sat(GPS, 1, ss=ss))[0][2][0][3] == want


def test_an_empty_constellation_prints_a_zero_count_once_it_has_been_seen():
    w = nmea.GsvWriter()
    assert w.sentences([]) == []                     # nothing known yet, nothing claimed
    assert [g[:2] for g in parse_gsv(w.sentences([sat(GPS, 1), sat(GLO, 2)]))] == [
        ("GP", "1"), ("GL", "1")]
    for _ in range(2):                               # and it keeps saying so
        out = w.sentences([sat(GPS, 1)])
        assert out[1].startswith("$GLGSV,1,1,00,1*")
        assert parse_gsv(out)[1] == ("GL", "1", [])
    assert [g[2] for g in parse_gsv(w.sentences([]))] == [[], []]


# --- the daemon -------------------------------------------------------------

def gps_frame(*svs) -> bytes:
    """A synthetic 0x1477 record from (id, az, el, C/N0) rows."""
    d = struct.pack("<BIHIffffB", 0, 0, 2300, TOW, 0.0, 0.0, 0.0, 0.0, len(svs))
    for num, az, el, cn0 in svs:
        rad = 3.141592653589793 / 180
        d += struct.pack("<BBBBHBHhBHIffffIBIffiHffBI", num, 5, 1, 1, 0, 1, round(cn0 * 100),
                         0, 20, 1, 0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0, az * rad, el * rad,
                         0, 0, 0.0, 0.0, 0, 0)
    return hdlc(log_frame(0x1477, d))


SKY_A = gps_frame((5, 170.0, 15.0, 26.0), (13, 359.7, 78.0, 41.0))


@pytest.fixture
def fake_time(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(diaggpsd, "time", clock)
    return clock


def outputs(run, tmp_path, script, *argv):
    """(exit code, armed codes, NMEA text) of one daemon run."""
    out = tmp_path / "out.nmea"
    diag = FakeDiag(script)
    diag.subscribe_logs = lambda codes: diag.subscribed.append(list(codes))
    run(diag, "--mask", "own", "--no-gpsd", "--nmea-out", f"file:{out}", *argv)
    return diag.subscribed, out.read_bytes().decode("ascii")


def basic(tow) -> str:
    return "".join(nmea.from_position(dispatch(0x1476, 0, position_record(tow=tow))))


def test_without_the_option_nothing_changes(monkeypatch, run, tmp_path, fake_time):  # noqa: F811
    def never(*a, **k):
        raise AssertionError("satellite work without --nmea-gsv")
    monkeypatch.setattr(sky, "SkyMerger", never)
    monkeypatch.setattr(nmea, "GsvWriter", never, raising=False)
    decoded = []
    monkeypatch.setattr(diaggpsd, "dispatch",
                        lambda code, *a: decoded.append(code) or dispatch(code, *a))
    armed, text = outputs(run, tmp_path, [
        SKY_A + position_frame(tow=TOW), SKY_A + position_frame(tow=TOW + 1000)])
    assert armed == [[0x1476]]
    assert decoded == [0x1476, 0x1476]               # the 0x1477 frames are not even decoded
    assert text == basic(TOW) + basic(TOW + 1000)


def test_with_the_option_the_groups_follow_each_accepted_epoch(run, tmp_path, fake_time):  # noqa: F811
    armed, text = outputs(run, tmp_path, [
        SKY_A + position_frame(tow=TOW),
        position_frame(tow=TOW),                                  # same epoch: gated
        position_frame(tow=TOW + 447, source=2),                  # other solution: gated
        gps_frame((6, 46.0, 41.0, 35.0)) + position_frame(tow=TOW + 1000)], "--nmea-gsv")
    assert armed == [sorted({0x1476} | diaggpsd.SKY_CODES)]
    first, second = basic(TOW), basic(TOW + 1000)
    assert text.startswith(first)
    gsv1, rest = text[len(first):].split(second)
    assert parse_gsv(gsv1.splitlines(keepends=True)) == [
        ("GP", "1", [("05", "15", "170", "26"), ("13", "78", "000", "41")])]
    assert parse_gsv(rest.splitlines(keepends=True)) == [
        ("GP", "1", [("06", "41", "046", "35")])]


def test_satellites_age_out_when_the_reports_stop(run, tmp_path, fake_time):  # noqa: F811
    def later():
        fake_time.now += 5.0
        return position_frame(tow=TOW + 5000)
    _, text = outputs(run, tmp_path, [SKY_A + position_frame(), later], "--nmea-gsv")
    tail = text[text.index(basic(TOW + 5000)) + len(basic(TOW + 5000)):]
    assert parse_gsv([tail]) == [("GP", "1", [])]


def test_no_satellite_report_yet_means_no_gsv(run, tmp_path, fake_time):  # noqa: F811
    _, text = outputs(run, tmp_path, [position_frame()], "--nmea-gsv")
    assert text == basic(TOW)


def test_a_no_fix_epoch_still_lists_the_satellites(run, tmp_path, fake_time):  # noqa: F811
    _, text = outputs(run, tmp_path, [SKY_A + position_frame(source=0)], "--nmea-gsv")
    lines = text.splitlines(keepends=True)
    assert lines[0].split(",")[6] == "0" and len(lines) == 4
    assert len(parse_gsv(lines[3:])[0][2]) == 2


@pytest.mark.parametrize("flags", [[], ["--nmea-gsv"]])
def test_the_gpsd_sky_is_fed_with_and_without_the_option(monkeypatch, run, tmp_path, flags):  # noqa: F811
    got = []
    monkeypatch.setattr(gpsd_server.GpsdServer, "push_sky", lambda self, meas: got.append(meas))
    run(FakeDiag([SKY_A + position_frame()]), "--mask", "none", "--gpsd-host", "127.0.0.1",
        "--gpsd-port", "0", "--nmea-out", f"file:{tmp_path / 'n'}", *flags)
    assert [sv.sv_id for m in got for sv in m.svs] == [5, 13]


def test_gsv_needs_an_nmea_output(run, caplog):  # noqa: F811
    diag = FakeDiag()
    assert run(diag, "--no-gpsd", "--nmea-gsv") == 2
    assert "--nmea-gsv needs --nmea-out" in caplog.text
    assert not diag.closed                           # refused before the port was opened


def test_required_codes():
    kw = dict(gpsd=False, json_out=False, rinex=False)
    assert diaggpsd.required_codes(**kw) == {0x1476}
    assert diaggpsd.required_codes(**kw, nmea_gsv=True) == {0x1476} | diaggpsd.SKY_CODES
