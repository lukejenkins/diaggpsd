"""diaggpsd does not arm or stream 0x14D8, the thermal log.

0x14D8 is LOG_TEMPERATURE_MONITOR_LOG. It sat in diaggpsd's JSON
code set under its old "ME position fix" name, so diaggpsd armed it and streamed
thermal readings as GNSS records: lat/lon 0.0 "fixes" on an MR1100 whose GNSS
engine never started, and the only code that arrived on a TCL MW513U.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from diaggpsd import diaggpsd  # noqa: E402


@pytest.mark.parametrize("gpsd", [False, True])
@pytest.mark.parametrize("json_out", [False, True])
@pytest.mark.parametrize("rinex", [False, True])
def test_no_output_combination_arms_0x14d8(gpsd, json_out, rinex):
    codes = diaggpsd.required_codes(gpsd=gpsd, json_out=json_out, rinex=rinex)
    assert 0x14D8 not in codes
    assert 0x14D8 not in diaggpsd.broker_declaration(codes)["log_codes"]


def test_no_code_set_carries_a_known_non_gnss_code():
    for name in ("TPV_CODES", "SKY_CODES", "RINEX_CODES", "JSON_CODES"):
        assert not getattr(diaggpsd, name) & diaggpsd.NOT_GNSS_CODES, name


def test_the_json_stream_still_carries_the_real_gnss_extras():
    assert {0x1478, 0x147B, 0x14E1} <= diaggpsd.JSON_CODES
