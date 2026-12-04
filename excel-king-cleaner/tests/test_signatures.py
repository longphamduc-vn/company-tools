import pytest

from kingcleaner import signatures as sig
from kingcleaner.signatures import FindingKind, ModuleInfo, NameInfo, SheetInfo, WorkbookSnapshot


def kinds(findings):
    return sorted((f.kind.value, f.target) for f in findings)


def test_clean_workbook_has_no_findings():
    snap = WorkbookSnapshot("Report.xlsb",
                            sheets=[SheetInfo("Data"), SheetInfo("Calc", sig.HIDDEN)],
                            names=[NameInfo("Total", "=Data!$A$1")],
                            modules=[ModuleInfo("Module1"), ModuleInfo("ThisWorkbook", "document")])
    assert sig.evaluate_workbook(snap) == []


def test_infected_workbook_all_artefacts():
    snap = WorkbookSnapshot("Report.xlsb",
                            sheets=[SheetInfo("Data"), SheetInfo("KING", sig.VERY_HIDDEN)],
                            names=[NameInfo("Auto_Open", "=KING!$A$1"), NameInfo("Total", "=Data!A1")],
                            modules=[ModuleInfo("KING"), ModuleInfo("Module1")])
    assert kinds(sig.evaluate_workbook(snap)) == [
        ("king_module", "KING"), ("king_name", "Auto_Open"), ("king_sheet", "KING")]


def test_half_removed_case_like_ems_file():
    snap = WorkbookSnapshot("EMS.xlsb",
                            sheets=[SheetInfo("Info"), SheetInfo("KING", sig.VERY_HIDDEN, has_part=False)],
                            modules=[ModuleInfo("KING", status="empty"), ModuleInfo("Sheet1", "document")])
    found = sig.evaluate_workbook(snap)
    assert kinds(found) == [("king_module", "KING"), ("king_sheet", "KING")]
    assert {f.detail for f in found} == {"empty", "orphan record"}


@pytest.mark.parametrize("name", ["WORKING", "Marking", "KING2", "KINGDOM", "Parking"])
def test_lookalike_names_are_never_flagged(name):
    snap = WorkbookSnapshot("x.xlsb",
                            sheets=[SheetInfo(name, sig.VERY_HIDDEN)],
                            modules=[ModuleInfo(name)],
                            names=[NameInfo(name, f"={name}!A1")])
    assert sig.evaluate_workbook(snap) == []


def test_user_visible_king_sheet_and_its_names_are_kept():
    snap = WorkbookSnapshot("Chess.xlsx",
                            sheets=[SheetInfo("King"), SheetInfo("Queen")],
                            names=[NameInfo("KingScore", "=King!$B$2")])
    assert sig.evaluate_workbook(snap) == []


def test_dangling_name_to_deleted_king_sheet_is_flagged():
    snap = WorkbookSnapshot("x.xlsb", sheets=[SheetInfo("Data")],
                            names=[NameInfo("Auto_Open", "='KING'!$A$1")])
    assert kinds(sig.evaluate_workbook(snap)) == [("king_name", "Auto_Open")]


def test_document_or_class_module_named_king_is_not_removed():
    snap = WorkbookSnapshot("x.xlsb", modules=[ModuleInfo("KING", "class"), ModuleInfo("King", "document")])
    assert sig.evaluate_workbook(snap) == []


@pytest.mark.parametrize("name", ["KING.XLS", "king.xlsb", r"C:\X\XLSTART\KING.XLA", "KING.XLSM"])
def test_dropper_workbook(name):
    assert kinds(sig.evaluate_workbook(WorkbookSnapshot(name))) == [("dropper_workbook", name)]


@pytest.mark.parametrize("name", ["MARKING.XLS", "KING.XLSX", "KING2.XLS", "Book1.xlsb"])
def test_not_dropper(name):
    assert not sig.is_dropper_filename(name)


@pytest.mark.parametrize("value,flag", [
    ("KING.XLS!ck_files", True),
    ("'KING.XLS'!ck_files", True),
    (r"C:\Users\a\AppData\Roaming\Microsoft\Excel\XLSTART\KING.XLS!x", True),
    ("Book1.xlsb!ck_files", True),
    ("MARKING.XLS!Macro1", False),
    ("Book1.xlsb!OnSheetChange", False),
    ("", False),
    (None, False),
])
def test_app_hooks(value, flag):
    assert bool(sig.evaluate_app_hooks({"OnSheetActivate": value})) is flag


@pytest.mark.parametrize("formula,flag", [
    ("=KING!$A$1", True), ("='KING'!A1", True), ("=SUM(KING!A1:A3)", True),
    ("=MARKING!A1", False), ("=WORKING!A1", False), ("=Data!A1", False), ("=\"KING!\"", False),
])
def test_king_sheet_reference(formula, flag):
    assert sig.refers_to_king_sheet(formula) is flag


def test_xlstart_decision():
    assert sig.xlstart_decision("KING.XLS", True) is sig.XlstartAction.QUARANTINE
    assert sig.xlstart_decision("KING.XLS", False) is sig.XlstartAction.REPORT
    assert sig.xlstart_decision("PERSONAL.XLSB", True) is sig.XlstartAction.IGNORE


def test_summarize_vietnamese():
    text = sig.summarize([sig.Finding(FindingKind.KING_MODULE, "KING"),
                          sig.Finding(FindingKind.KING_SHEET, "KING")])
    assert text == "module VBA KING, sheet ẩn KING"
