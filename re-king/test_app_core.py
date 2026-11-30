import os
import zipfile
from unittest.mock import MagicMock

import openpyxl
from openpyxl.workbook.defined_name import DefinedName

from app_core import ExcelRepairEngine, VirusGuardEngine


def make_logger():
    logs = []
    def _log(lvl, msg):
        logs.append((lvl, msg))
    return logs, _log


def test_strip_macros_and_fix_xml(tmp_path):
    logs, log_fn = make_logger()
    engine = ExcelRepairEngine(log_fn)

    src = tmp_path / "infected.xlsm"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data"
    ws["A1"] = "Hello"
    wb.defined_names.add(DefinedName("Auto_Open", attr_text="KING!$A$1"))
    wb.defined_names.add(DefinedName("NormalName", attr_text="Data!$A$1"))
    wb.save(src)
    wb.close()

    # Inject fake vbaProject.bin and calcChain.xml into the zip
    with zipfile.ZipFile(src, "a") as zf:
        zf.writestr("xl/vbaProject.bin", b"CORRUPT_VBA")
        zf.writestr("xl/calcChain.xml", b"<calcChain/>")

    info = engine.inspect_file(str(src))
    assert info["has_vba"] is True
    assert info["has_calc_chain"] is True
    assert "Auto_Open" in info["suspicious_names"]

    out = engine.strip_macros_and_fix_xml(str(src))
    assert out is not None and os.path.exists(out)

    with zipfile.ZipFile(out, "r") as zf:
        names = [n.lower() for n in zf.namelist()]
        assert "xl/vbaproject.bin" not in names
        assert "xl/calcchain.xml" not in names
        wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
        assert "Auto_Open" not in wb_xml
        assert "NormalName" in wb_xml


def test_unhide_all_sheets_and_clean_king(tmp_path):
    logs, log_fn = make_logger()
    engine = ExcelRepairEngine(log_fn)

    src = tmp_path / "hidden.xlsx"
    wb = openpyxl.Workbook()
    ws_main = wb.active
    ws_main.title = "Main"
    ws_secret = wb.create_sheet("Secret")
    ws_secret.sheet_state = "veryHidden"
    ws_king = wb.create_sheet("KING")
    ws_king.sheet_state = "hidden"
    wb.defined_names.add(DefinedName("KING_EXEC", attr_text="KING!$A$1"))
    wb.save(src)
    wb.close()

    out = engine.unhide_all_sheets_and_clean_king(str(src), "KING")
    assert out is not None and os.path.exists(out)

    wb_out = openpyxl.load_workbook(out)
    assert "KING" not in wb_out.sheetnames
    assert "Secret" in wb_out.sheetnames
    assert wb_out["Secret"].sheet_state == "visible"
    assert "KING_EXEC" not in wb_out.defined_names
    wb_out.close()


def test_virus_guard_neutralize_dropper_reads_name_before_close():
    logs, log_fn = make_logger()
    guard = VirusGuardEngine(log_fn)

    wb = MagicMock()
    wb.Name = "Book1"
    wb.Names = []
    wb.Sheets = []

    def close_side_effect(SaveChanges=False):
        # Simulate COM disconnection after Close()
        type(wb).Name = property(lambda self: (_ for _ in ()).throw(RuntimeError("Disconnected")))

    wb.Close.side_effect = close_side_effect
    guard.neutralize_dropper(wb)

    assert any(lvl == "NEUTRALIZED" and "Book1" in msg for lvl, msg in logs)
    assert not any(lvl == "ERROR" for lvl, _ in logs)
