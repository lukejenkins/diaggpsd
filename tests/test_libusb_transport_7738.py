"""diaggpsd over a raw libusb DIAG interface: ``--diag-port usb:VID:PID[:IFACE[:SERIAL]]``.

Class-C Orbic RC400Ls (``05c6:f622`` mode 21) expose DIAG only as bulk endpoints on a
vendor interface, with no host serial driver bound, so ``/modem-survey-gnss``'s
``diaggpsd_compat`` step could only be deferred on them. The transport itself is
diagmunge's ``DiagClient.from_libusb``: it probes for the DIAG interface when
none is given and picks one unit by iSerial when several share a VID:PID.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from diaggpsd import diaggpsd

APP = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("spec, want", [
    ("usb:05c6:f622", (0x05C6, 0xF622, None, None)),
    ("usb:0x05c6:0xF622", (0x05C6, 0xF622, None, None)),
    ("usb:05c6:f622:2", (0x05C6, 0xF622, 2, None)),
    ("usb:05c6:f622:2:a1b2c3d4", (0x05C6, 0xF622, 2, "a1b2c3d4")),
    # empty iface = let from_libusb probe, but still pick the unit by iSerial
    ("usb:05c6:f622::a1b2c3d4", (0x05C6, 0xF622, None, "a1b2c3d4")),
])
def test_parse_usb_spec(spec, want):
    assert diaggpsd.parse_usb_spec(spec) == want


@pytest.mark.parametrize("spec", [
    "usb", "usb:", "usb:05c6", "usb:zz:f622", "usb:05c6:f622:x", "usb:05c6:f622:2:abc:extra",
    "usb:105c6:f622",
])
def test_parse_usb_spec_rejects_malformed(spec):
    with pytest.raises(ValueError):
        diaggpsd.parse_usb_spec(spec)


def test_parse_diag_port_routes_usb_and_leaves_serial_paths_alone():
    assert diaggpsd.parse_diag_port("usb:05c6:f622")[0] == "usb"
    assert diaggpsd.parse_diag_port("/dev/ttyUSB0") == ("serial", "/dev/ttyUSB0", 0)
    assert diaggpsd.parse_diag_port("udp")[0] == "udp"


def test_usb_owns_the_mask():
    # A libusb claim is exclusive, like a tty: nothing else arms this modem's mask.
    assert diaggpsd.default_mask_mode("usb") == "own"


def test_open_diag_hands_the_spec_to_from_libusb(monkeypatch):
    calls = []

    def fake_from_libusb(vid, pid, iface=None, **kw):
        calls.append((vid, pid, iface, kw.get("serial")))
        return "client"

    monkeypatch.setattr(diaggpsd.DiagClient, "from_libusb", staticmethod(fake_from_libusb))
    spec = "usb:05c6:f622::a1b2c3d4"
    assert diaggpsd.open_diag("usb", spec, 0, spec) == "client"
    assert calls == [(0x05C6, 0xF622, None, "a1b2c3d4")]


def test_cli_rejects_a_malformed_usb_spec():
    r = subprocess.run([sys.executable, "-m", "diaggpsd.diaggpsd", "--diag-port", "usb:05c6",
                        "--no-gpsd"], capture_output=True, text=True, cwd=str(APP), timeout=60)
    assert r.returncode == 2, r.stderr
    assert "usb:VID:PID" in r.stderr
