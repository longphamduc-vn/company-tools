import pytest

from kingcleaner import xlsb
from tests.builders import build_workbook_bin


@pytest.mark.parametrize("rtype", [0, 39, 127, 128, 156, 1000, 16383])
@pytest.mark.parametrize("size", [0, 1, 127, 128, 20000])
def test_record_roundtrip(rtype, size):
    payload = bytes(range(256)) * (size // 256) + bytes(range(size % 256))
    recs = list(xlsb.iter_records(xlsb.encode_record(rtype, payload) + xlsb.encode_record(1, b"z")))
    assert recs[0][:2] == (rtype, payload)
    assert recs[1][:2] == (1, b"z")


def test_truncated_record_raises():
    data = xlsb.encode_record(156, b"x" * 50)[:-1]
    with pytest.raises(xlsb.XlsbFormatError):
        list(xlsb.iter_records(data))


def test_parse_workbook_bin_sheets_names_codename():
    data = build_workbook_bin(
        [("Sheet1", "hidden", "rId1"), ("KING", "veryHidden", None), ("Data", "visible", "rId2")],
        names=[("_FilterDatabase", 2), ("Auto_Open", -1)])
    wb = xlsb.parse_workbook_bin(data)
    assert [(s.name, s.state, s.rel_id) for s in wb.sheets] == [
        ("Sheet1", "hidden", "rId1"), ("KING", "veryHidden", None), ("Data", "visible", "rId2")]
    assert [(n.name, n.sheet_index, n.hidden) for n in wb.names] == [
        ("_FilterDatabase", 2, True), ("Auto_Open", -1, True)]
    assert wb.code_name == "ThisWorkbook"


def test_unicode_sheet_names():
    wb = xlsb.parse_workbook_bin(build_workbook_bin([("Báo giá", "visible", "rId1")]))
    assert wb.sheets[0].name == "Báo giá"
