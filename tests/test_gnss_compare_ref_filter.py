"""gnss_compare_ref_filter scores the same DIAG fix as gnss_compare."""
from __future__ import annotations

import json

from diaggpsd import gnss_compare_ref_filter as rf
from diaggpsd.gnss_compare import gps_to_utc

LAT = 12.3456
LON = -98.7654
WEEK, TOW0 = 2440, 100_000_000


def _capture(tmp_path, sources):
    """Five seconds of capture. ``sources`` maps pos_source -> degrees north."""
    d = tmp_path / "cap"
    d.mkdir()
    diag, ref = [], []
    for i in range(5):
        for src, dlat in sources:
            diag.append({"type": "Diag0x1476", "pos_source": src, "gps_week": WEEK,
                         "gps_tow_ms": TOW0 + i * 1000, "lat_deg": LAT + dlat,
                         "lon_deg": LON, "alt_m": 100.0})
        t = gps_to_utc(WEEK, TOW0 + i * 1000).strftime("%Y-%m-%dT%H:%M:%SZ")
        ref += [{"class": "TPV", "mode": 3, "time": t, "lat": LAT, "lon": LON},
                {"class": "SKY", "satellites": [
                    {"gnssid": g, "svid": s, "used": True} for g in (0, 6) for s in range(5)]}]
    (d / "em7511_diag_parsed.jsonl").write_text("".join(json.dumps(o) + "\n" for o in diag))
    (d / "em7511_lg290p_gpsd.jsonl").write_text("".join(json.dumps(o) + "\n" for o in ref))
    return d


def test_combined_fix_wins_and_duplicates_count_once(tmp_path):
    r = rf.evaluate_capture("a", _capture(tmp_path, [(8, 0.0), (8, 0.0), (2, 1e-3)]))
    assert (r.epochs_total, r.epochs_kept, r.pos_source) == (5, 5, 8)
    assert r.max_horizontal < 0.01


def test_kalman_fix_is_the_fallback(tmp_path):
    r = rf.evaluate_capture("a", _capture(tmp_path, [(2, 0.0), (1, 1e-3)]))
    assert (r.epochs_kept, r.pos_source) == (5, 2)
    assert r.max_horizontal < 0.01


def test_table_names_the_scored_fix(tmp_path):
    r = rf.evaluate_capture("cap-a", _capture(tmp_path, [(8, 0.0)]))
    empty = rf.CaptureResult("cap-b")
    md = rf.render_markdown([r, empty])
    assert "| cap-a | pos_source 8 (combined) | 5 |" in md
    assert "| cap-b | none | 0 |" in md


def test_captures_scored_on_different_fixes_are_flagged(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "y").mkdir()
    a = rf.evaluate_capture("a", _capture(tmp_path / "x", [(8, 0.0)]))
    b = rf.evaluate_capture("b", _capture(tmp_path / "y", [(2, 0.0)]))
    assert "different DIAG fixes" in rf.render_markdown([a, b])
    assert "different DIAG fixes" not in rf.render_markdown([a, a])
