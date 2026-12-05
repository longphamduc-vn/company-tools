import pytest

from kingcleaner import live
from tests.builders import DOC_HEADER, build_vba_bin, build_xlsb
from tests.fake_excel import BUSY, GONE, FakeApp, FakeComError, FakeWorkbook

KING_SHEET = ("KING", 2)          # xlSheetVeryHidden
KING_MODULE = ("KING", 1)         # vbext_ct_StdModule


def infected(app, **kw):
    kw.setdefault("sheets", (("Data", -1), ("WORKING", 0), KING_SHEET))
    kw.setdefault("names", (("Auto_Open", "=KING!$A$1"), ("Total", "=Data!$B$1")))
    kw.setdefault("modules", (("ThisWorkbook", 100), ("Module1", 1), ("WORKING", 1), KING_MODULE))
    return FakeWorkbook(app, "Report.xlsb", **kw)


def test_removes_only_king_parts_and_never_saves():
    app = FakeApp()
    wb = infected(app)
    res = live.scan_and_fix(wb)
    assert res.handled
    assert wb.sheet_names() == ["Data", "WORKING"]
    assert [n.Name for n in wb.Names] == ["Total"]
    assert wb.module_names() == ["ThisWorkbook", "Module1", "WORKING"]
    assert res.save == live.SAVE_PENDING and wb.save_calls == 0
    assert wb.Saved is False                      # Excel will prompt on close if the user forgets
    assert app.EnableEvents is True and app.DisplayAlerts is True
    assert "Đã gỡ virus KING khỏi “Report.xlsb”" in res.message()
    assert "Hãy bấm Save (Ctrl+S)" in res.message()


def test_clean_workbook_untouched():
    app = FakeApp()
    wb = FakeWorkbook(app, "Clean.xlsx", sheets=(("King", -1),), names=(("K", "=King!A1"),),
                      modules=(("Module1", 1),))
    res = live.scan_and_fix(wb)
    assert not res.infected and res.message() is None
    assert wb.save_calls == 0 and wb.sheet_names() == ["King"]


def test_unsaved_user_edits_are_not_saved_for_them():
    app = FakeApp()
    wb = infected(app, saved=False)
    res = live.scan_and_fix(wb)
    assert res.handled and res.save == live.SAVE_PENDING and wb.save_calls == 0


@pytest.mark.parametrize("kw,expected,text", [
    (dict(read_only=True), live.SAVE_READ_ONLY, "Save As sang file khác"),
    (dict(path=""), live.SAVE_NEW_FILE, "Hãy lưu file như bình thường"),
])
def test_save_hint_cases(kw, expected, text):
    wb = infected(FakeApp(), **kw)
    res = live.scan_and_fix(wb)
    assert res.save == expected and wb.save_calls == 0 and res.handled
    assert text in res.message()


def test_ems_like_half_removed_case():
    # Excel may still expose an empty KING module and the very hidden sheet
    wb = FakeWorkbook(FakeApp(), "EMS.xlsb",
                      sheets=(("Info", -1), KING_SHEET, ("Done", 0)),
                      modules=(("ThisWorkbook", 100), ("Sheet1", 100), KING_MODULE))
    res = live.scan_and_fix(wb)
    assert res.handled
    assert wb.sheet_names() == ["Info", "Done"]
    assert wb.module_names() == ["ThisWorkbook", "Sheet1"]


def test_protected_structure_with_empty_password_is_restored():
    wb = infected(FakeApp(), protect_structure=True)
    res = live.scan_and_fix(wb)
    assert res.handled and "KING" not in wb.sheet_names()
    assert wb.ProtectStructure is True


def test_protected_structure_with_password_reports_failure():
    wb = infected(FakeApp(), protect_structure=True)
    wb.protect_password = "secret"
    res = live.scan_and_fix(wb)
    assert not res.handled
    assert "KING" in wb.sheet_names()
    assert "mật khẩu" in res.message()
    assert "KING" not in wb.module_names()          # the rest was still cleaned


def test_vba_access_denied_falls_back_to_disk_and_reports(tmp_path):
    vba = build_vba_bin([("ThisWorkbook", "document", DOC_HEADER.format("ThisWorkbook")),
                         ("KING", "standard", "Sub ck_files()\r\nEnd Sub\r\n")])
    (tmp_path / "Report.xlsb").write_bytes(build_xlsb([("Data", "visible", "rId1")], vba))
    wb = infected(FakeApp(), path=str(tmp_path), sheets=(("Data", -1),), names=())
    wb.VBProject.denied = True
    res = live.scan_and_fix(wb)
    assert res.vba_error and [f.kind.value for f in res.findings] == ["king_module"]
    assert not res.handled and live.VBA_ACCESS_MESSAGE in res.message()


def test_vba_locked_project():
    wb = infected(FakeApp())
    wb.VBProject.Protection = 1
    wb.VBProject.remove_error = FakeComError(-2146827284, "Project is locked")
    res = live.scan_and_fix(wb)
    assert "VBA project đang khóa bằng mật khẩu" in res.message()


def test_dropper_workbook_is_closed_without_saving():
    app = FakeApp()
    drop = FakeWorkbook(app, "KING.XLS", path=r"C:\Users\u\AppData\Roaming\Microsoft\Excel\XLSTART")
    closed = []
    res = live.scan_and_fix(drop, on_dropper_closed=closed.append)
    assert drop.closed is False and res.save == live.SAVE_CLOSED_DROPPER
    assert closed == [drop.FullName]
    assert "Đã chặn và đóng file phát tán" in res.message()


def test_app_hooks_reset_only_when_pointing_to_dropper():
    app = FakeApp()
    app.OnSheetActivate = "KING.XLS!ck_files"
    app.OnWindow = "Book1.xlsb!MyHandler"
    found = live.fix_app_hooks(app)
    assert [f.target for f in found] == ["OnSheetActivate"]
    assert app.OnSheetActivate == "" and app.OnWindow == "Book1.xlsb!MyHandler"


def test_list_workbooks_includes_hidden_dropper_addin():
    app = FakeApp()
    FakeWorkbook(app, "A.xlsx")
    FakeWorkbook(app, "KING.XLA", addin=True)
    assert [w.Name for w in live.list_workbooks(app)] == ["A.xlsx", "KING.XLA"]


def test_busy_and_gone_are_classified():
    app = FakeApp()
    app.busy_reads = 1
    with pytest.raises(live.ExcelBusy):
        live.list_workbooks(app)
    assert isinstance(live.classify(FakeComError(GONE)), live.ExcelGone)
    assert isinstance(live.classify(FakeComError(BUSY)), live.ExcelBusy)


def test_decide_save():
    assert live.decide_save(False, r"C:\x") == live.SAVE_PENDING
    assert live.decide_save(True, r"C:\x") == live.SAVE_READ_ONLY
    assert live.decide_save(False, "") == live.SAVE_NEW_FILE


def test_orphan_king_sheet_is_a_harmless_leftover_not_a_failure():
    # real-Excel behaviour (probe 2026-12-04): Type unreadable, Delete fails
    wb = FakeWorkbook(FakeApp(), "MDW.xlsb",
                      sheets=(("Sum", 0), ("KING", 2, True), ("Report", -1)),
                      modules=(("ThisWorkbook", 100), KING_MODULE))
    res = live.scan_and_fix(wb)
    assert res.handled and not res.failed
    assert res.removed == ["king_module:KING"]
    assert res.leftovers == ["sheet:KING"]
    assert wb.module_names() == ["ThisWorkbook"]
    assert wb.sheet_names() == ["Sum", "KING", "Report"]
    msg = res.message()
    assert "(module VBA KING)" in msg and "sheet ẩn KING rỗng" in msg and "Ctrl+S" in msg


def test_reopening_cleaned_file_with_only_orphan_is_silent():
    wb = FakeWorkbook(FakeApp(), "MDW.xlsb", sheets=(("Sum", 0), ("KING", 2, True)))
    res = live.scan_and_fix(wb)
    assert res.leftovers == ["sheet:KING"] and res.removed == []
    assert res.message() is None and wb.save_calls == 0


def test_removed_claims_are_verified():
    # Delete "succeeds" but the sheet is still there -> must not be reported as removed
    wb = infected(FakeApp())
    king = [s for s in wb.Sheets if s.Name == "KING"][0]
    king.Delete = lambda: None
    res = live.scan_and_fix(wb)
    assert "king_sheet:KING" not in res.removed
    assert any("KING vẫn còn" in f for f in res.failed)


def test_vba_denied_module_not_counted_as_removed(tmp_path):
    wb = infected(FakeApp(), sheets=(("Data", -1),), names=())
    wb.VBProject.denied = True
    res = live.scan_and_fix(wb)
    assert all(not r.startswith("king_module") for r in res.removed)


def test_ems_module_sheet_is_deleted_first_and_takes_the_module_with_it():
    # behaviour observed on real Excel 16 with a copy of the EMS file (probe 2026-12-04)
    wb = FakeWorkbook(FakeApp(), "Sample.xlsb",
                      sheets=(("Sheet1", 0), ("KING", 2, "module_sheet"), ("Info", -1)),
                      modules=(("KING", 1), ("ThisWorkbook", 100), ("Sheet1", 100)))
    res = live.scan_and_fix(wb)
    assert res.handled and not res.leftovers and not res.failed
    assert sorted(res.removed) == ["king_module:KING", "king_sheet:KING"]
    assert wb.sheet_names() == ["Sheet1", "Info"] and wb.hidden_sheets == []
    assert wb.module_names() == ["ThisWorkbook", "Sheet1"]
    assert res.save == live.SAVE_PENDING and wb.save_calls == 0


def test_module_first_order_would_strand_the_module_sheet():
    # documents WHY the order matters: removing the module first hides the sheet for good
    wb = FakeWorkbook(FakeApp(), "Sample.xlsb",
                      sheets=(("Sheet1", 0), ("KING", 2, "module_sheet")),
                      modules=(("KING", 1),))
    wb.VBProject.VBComponents.Remove(wb.VBProject.VBComponents[0])
    assert wb.sheet_names() == ["Sheet1"] and [s.Name for s in wb.hidden_sheets] == ["KING"]


# ---------------------------------------------------------------------------
# VBA not ready (real-Excel log 2026-12-05: the virus' run-time error box, then
# break mode after the user pressed Debug)
# ---------------------------------------------------------------------------

def ems_like(app, **kw):
    kw.setdefault("sheets", (("Sheet1", -1), ("KING", 2, "module_sheet")))
    kw.setdefault("modules", (("ThisWorkbook", 100), ("Module1", 1), ("KING", 1)))
    return FakeWorkbook(app, "Pre-purchase.xlsb", **kw)


def test_vba_error_35012_touches_nothing_and_asks_for_retry():
    from tests.fake_excel import VBA_35012, vba_dispatch_error
    wb = ems_like(FakeApp())
    wb.VBProject.read_error = vba_dispatch_error(VBA_35012)
    with pytest.raises(live.VbaBusy) as exc:
        live.scan_and_fix(wb)
    assert exc.value.workbook == "Pre-purchase.xlsb"
    # the KING sheet must NOT be deleted while the module cannot be: that strands it
    assert "KING" in wb.sheet_names() and "KING" in wb.module_names()
    assert wb.stranded_modules == []


def test_real_trust_denied_error_still_reports_vba_access_message(tmp_path):
    from tests.fake_excel import vba_dispatch_error
    vba = build_vba_bin([("ThisWorkbook", "document", DOC_HEADER.format("ThisWorkbook")),
                         ("KING", "standard", "Sub ck_files()\r\nEnd Sub\r\n")])
    (tmp_path / "Report.xlsb").write_bytes(build_xlsb([("Data", "visible", "rId1")], vba))
    wb = infected(FakeApp(), path=str(tmp_path), sheets=(("Data", -1),), names=())
    wb.VBProject.read_error = vba_dispatch_error(live.VBA_NOT_TRUSTED)
    res = live.scan_and_fix(wb)
    assert [f.kind.value for f in res.findings] == ["king_module"]
    assert live.VBA_ACCESS_MESSAGE in res.message()


def test_break_mode_is_reset_before_removing():
    app = FakeApp()
    app.break_mode = True
    wb = ems_like(app)
    res = live.scan_and_fix(wb)
    assert app.reset_presses == 1 and res.vba_reset
    assert res.handled and not res.retry
    assert wb.sheet_names() == ["Sheet1"]
    assert wb.module_names() == ["ThisWorkbook", "Module1"]
    assert wb.stranded_modules == []


def test_break_mode_that_will_not_reset_touches_nothing():
    app = FakeApp()
    app.break_mode = True
    app.VBE.CommandBars.reset.stuck = True
    wb = ems_like(app)
    with pytest.raises(live.VbaBusy):
        live.scan_and_fix(wb)
    assert "KING" in wb.sheet_names() and wb.stranded_modules == []


def test_idle_vba_is_not_reset():
    app = FakeApp()
    wb = ems_like(app)
    res = live.scan_and_fix(wb)
    assert app.reset_presses == 0 and not res.vba_reset and res.handled


def test_silently_deferred_remove_asks_for_retry():
    # Reset control not found and VBA still in break mode: Remove is a no-op
    app = FakeApp()
    app.break_mode = True
    app.VBE.CommandBars.FindControl = lambda *a: None
    wb = infected(app)
    res = live.scan_and_fix(wb)
    assert res.retry and "KING" in wb.module_names()
    assert any("KING vẫn còn" in f for f in res.failed)


def test_workbook_created_by_the_virus_is_closed_without_saving():
    app = FakeApp()
    book1 = FakeWorkbook(app, "Book1", path="", sheets=(("KING", 2, True),), modules=())
    res = live.scan_and_fix(book1)
    assert book1.closed is False and res.save == live.SAVE_CLOSED_VIRUS_BOOK
    assert "do virus KING tự tạo" in res.message()


@pytest.mark.parametrize("kw", [
    dict(path="", sheets=(("Sheet1", -1), ("KING", 2, True))),       # user may have typed in Sheet1
    dict(path=r"C:\data", sheets=(("KING", 2, True),)),               # a saved file: never closed
])
def test_other_workbooks_with_king_sheet_are_not_closed(kw):
    app = FakeApp()
    wb = FakeWorkbook(app, "Book2", modules=(), **kw)
    res = live.scan_and_fix(wb)
    assert wb.closed is None and res.save != live.SAVE_CLOSED_VIRUS_BOOK


def test_com_scode_reads_excepinfo():
    from tests.fake_excel import VBA_35012, vba_dispatch_error
    assert live.com_scode(vba_dispatch_error(VBA_35012)) == VBA_35012
    assert live.com_scode(FakeComError(BUSY)) == BUSY


def test_orphan_only_leftover_does_not_wait_for_vba(tmp_path):
    # the file on disk proves there is no KING module left: no need to wait for VBA
    from tests.fake_excel import VBA_35012, vba_dispatch_error
    vba = build_vba_bin([("ThisWorkbook", "document", DOC_HEADER.format("ThisWorkbook"))])
    (tmp_path / "MDW.xlsb").write_bytes(build_xlsb([("Sum", "visible", "rId1")], vba))
    wb = FakeWorkbook(FakeApp(), "MDW.xlsb", path=str(tmp_path), sheets=(("Sum", 0), ("KING", 2, True)))
    wb.VBProject.read_error = vba_dispatch_error(VBA_35012)
    res = live.scan_and_fix(wb)
    assert res.leftovers == ["sheet:KING"] and res.message() is None


def test_unknown_module_state_waits_for_vba():
    # VBA unreadable and no file on disk: the KING record may be a module sheet -> wait
    from tests.fake_excel import VBA_35012, vba_dispatch_error
    wb = FakeWorkbook(FakeApp(), "New.xlsb", path=r"C:\nowhere", sheets=(("Sum", -1), ("KING", 2, True)))
    wb.VBProject.read_error = vba_dispatch_error(VBA_35012)
    with pytest.raises(live.VbaBusy):
        live.scan_and_fix(wb)
