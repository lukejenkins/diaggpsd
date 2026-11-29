"""diaggpsd must import against a diaggrok without the 0x1C5F parser.

The BeiDou B2a report (0x1C5F) is decoded by a diaggrok parser that a public
diaggrok release may not ship. The shim's import of it is therefore optional:
without it, diaggpsd still imports, does not arm 0x1C5F, B2a stays out of the
SKY report, and the aliases diaggpsd uses in isinstance() checks resolve to
placeholders no decoded record can match.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys

import pytest

from diaggpsd import gnss_packets as _shim

_MOD = "diaggrok.parsers.diag_0x1c5f"
# The shim's import name differs between the source tree and an installed
# package, so take it from the module rather than spelling it.
_SHIM = _shim.__name__
_HAVE_PARSER = importlib.util.find_spec(_MOD) is not None


def _reimport_shim(monkeypatch):
    monkeypatch.delitem(sys.modules, _SHIM, raising=False)
    return importlib.import_module(_SHIM)


def test_flag_matches_whether_the_parser_is_installed():
    assert _shim.HAVE_BDS_B2A is _HAVE_PARSER


@pytest.mark.skipif(not _HAVE_PARSER, reason="this diaggrok has no 0x1C5F parser")
def test_aliases_are_the_real_parser_classes_when_present():
    assert _shim.BeidouB2aMeasurementReport.__module__ == _MOD
    assert _shim.BeidouB2aMeasurementReportV1.__module__ == _MOD


def test_shim_imports_without_the_0x1c5f_parser(monkeypatch):
    # A None entry makes `import diaggrok.parsers.diag_0x1c5f` raise
    # ModuleNotFoundError naming that module, as a missing file would.
    monkeypatch.setitem(sys.modules, _MOD, None)
    g = _reimport_shim(monkeypatch)

    assert g.HAVE_BDS_B2A is False
    for alias in (g.BeidouB2aMeasurementReport, g.BeidouB2aMeasurementReportV1):
        assert isinstance(alias, type)
        assert not isinstance(object(), alias)
    # The other second-band report is unaffected.
    assert g.GalileoE5aMeasurementReport.__name__ == "Diag0x1C60"


def test_other_import_failures_still_raise(monkeypatch):
    """Only the missing 0x1C5F module is tolerated, not a broken dependency."""
    monkeypatch.setitem(sys.modules, "diaggrok.parsers.diag_0x1c60", None)
    with pytest.raises(ModuleNotFoundError):
        _reimport_shim(monkeypatch)


def test_sky_codes_arm_0x1c5f_only_with_its_parser():
    from diaggpsd import diaggpsd as _d
    mod = getattr(_d, "SKY_CODES", None) and _d
    if mod is None:  # installed package: the daemon is a submodule
        mod = importlib.import_module(_d.__name__ + ".diaggpsd")
    assert (0x1C5F in mod.SKY_CODES) is _HAVE_PARSER
    assert 0x1C60 in mod.SKY_CODES
