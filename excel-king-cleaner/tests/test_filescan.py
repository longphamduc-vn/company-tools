import os

import pytest

from kingcleaner import filescan
from tests.builders import DOC_HEADER, build_vba_bin, build_xlsb, build_xlsm


def _write(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


def test_xlsb_half_removed_king(tmp_path):
    vba = build_vba_bin([("ThisWorkbook", "document", DOC_HEADER.format("ThisWorkbook")),
                         ("KING", "standard", None)],
                        extra_streams={"VBA/__SRP_0": b"KING.XLS!ck_files auto_open"})
    path = _write(tmp_path, "ems.xlsb", build_xlsb(
        [("Info", "visible", "rId1"), ("KING", "veryHidden", None), ("Done", "hidden", "rId2")], vba))
    rep = filescan.scan_file(path)
    assert rep.fmt == "xlsb"
    assert rep.orphan_sheets == ["KING"]
    assert sorted(f.kind.value for f in rep.findings) == ["king_module", "king_sheet"]
    assert rep.content_is_virus


def test_xlsb_clean(tmp_path):
    vba = build_vba_bin([("Module1", "standard", "Sub WORKING()\r\nEnd Sub\r\n")])
    rep = filescan.scan_file(_write(tmp_path, "ok.xlsb", build_xlsb([("Data", "visible", "rId1")], vba)))
    assert rep.findings == [] and not rep.content_is_virus and rep.orphan_sheets == []


def test_xlsm_defined_names(tmp_path):
    vba = build_vba_bin([("KING", "standard", "Sub auto_open()\r\nEnd Sub\r\n")])
    path = _write(tmp_path, "a.xlsm", build_xlsm(
        [("Data", "visible"), ("KING", "veryHidden")],
        {"Auto_Open": "KING!$A$1", "Total": "Data!$B$1"}, vba))
    rep = filescan.scan_file(path)
    assert rep.fmt == "xlsm"
    assert sorted((f.kind.value, f.target) for f in rep.findings) == [
        ("king_module", "KING"), ("king_name", "Auto_Open"), ("king_sheet", "KING")]


def test_xls_ole_dropper(tmp_path):
    from tests.builders import build_cfb
    from kingcleaner import vba_ole
    inner = vba_ole.CompoundFile(build_vba_bin([("KING", "standard", "Sub ck_files()\r\nEnd Sub\r\n")]))
    streams = {f"_VBA_PROJECT_CUR/{p}": inner.read(p) for p in inner.streams()}
    streams["Workbook"] = b"\0" * 100
    rep = filescan.scan_file(_write(tmp_path, "KING.XLS", build_cfb(streams)))
    assert rep.fmt == "xls"
    assert [f.kind.value for f in rep.findings] == ["dropper_workbook"]
    assert rep.vba.module("KING").source.startswith("Sub ck_files")


def test_corrupt_vba_does_not_crash(tmp_path):
    path = _write(tmp_path, "bad.xlsb", build_xlsb([("Data", "visible", "rId1")], b"not ole at all"))
    rep = filescan.scan_file(path)
    assert rep.vba is None and rep.vba_error


def test_not_excel(tmp_path):
    rep = filescan.scan_file(_write(tmp_path, "x.xlsb", b"hello"))
    assert rep.errors == ["not an Excel workbook"]


@pytest.mark.skipif(not os.environ.get("KINGCLEANER_SAMPLE"), reason="set KINGCLEANER_SAMPLE to a real infected copy")
def test_real_sample():
    rep = filescan.scan_file(os.environ["KINGCLEANER_SAMPLE"])
    assert {f.kind.value for f in rep.findings} >= {"king_module"}


def test_excel4_only_dropper_detected_by_raw_marker(tmp_path):
    from tests.builders import build_cfb
    data = build_cfb({"Workbook": b"\x00\x18" + b"ck_files" + b"\0" * 64})
    rep = filescan.scan_file(_write(tmp_path, "KING.XLS", data))
    assert rep.vba is None and rep.content_is_virus
    clean = filescan.scan_file(_write(tmp_path, "KING2.XLS", build_cfb({"Workbook": b"\0" * 64})))
    assert not clean.content_is_virus
