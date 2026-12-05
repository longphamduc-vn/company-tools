import os

import pytest

from kingcleaner import engine as engine_mod
from kingcleaner import signatures as sig
from kingcleaner import vba_ole, xlstart
from tests.builders import build_cfb, build_vba_bin
from tests.fake_excel import FakeApp, FakeWorkbook


def dropper_bytes(with_virus=True):
    src = "Sub ck_files()\r\nEnd Sub\r\n" if with_virus else "Sub Hello()\r\nEnd Sub\r\n"
    name = "KING" if with_virus else "Module1"
    inner = vba_ole.CompoundFile(build_vba_bin([(name, "standard", src)]))
    streams = {f"_VBA_PROJECT_CUR/{p}": inner.read(p) for p in inner.streams()}
    streams["Workbook"] = b"\0" * 64
    return build_cfb(streams)


class Harness:
    def __init__(self, tmp_path):
        self.timers, self.notes, self.gone = [], [], []
        self.qdir = str(tmp_path / "quarantine")
        self.eng = engine_mod.Engine(schedule=lambda d, fn: self.timers.append((d, fn)),
                                     notify=lambda t, w: self.notes.append((t, w)),
                                     on_instance_gone=self.gone.append,
                                     quarantine_dir=self.qdir)

    def run_timers(self):
        while self.timers:
            _, fn = self.timers.pop(0)
            fn()


def test_xlstart_quarantines_real_dropper_and_keeps_lookalike(tmp_path):
    start = tmp_path / "XLSTART"
    start.mkdir()
    (start / "KING.XLS").write_bytes(dropper_bytes(True))
    (start / "king.xlsb").write_bytes(b"not a workbook")     # name matches, no virus content
    (start / "PERSONAL.XLSB").write_bytes(b"x")
    (start / "MARKING.XLS").write_bytes(dropper_bytes(True))  # not a dropper name
    h = Harness(tmp_path)
    h.eng.sweep_xlstart([str(start)])
    assert sorted(os.listdir(start)) == ["MARKING.XLS", "PERSONAL.XLSB", "king.xlsb"]
    q = os.listdir(h.qdir)
    assert len(q) == 1 and q[0].endswith("_KING.XLS.quarantined")
    texts = [t for t, _ in h.notes]
    assert any("Đã cách ly file phát tán virus “KING.XLS”" in t for t in texts)
    assert any("“king.xlsb”" in t and "giữ nguyên" in t for t in texts)
    assert h.eng.stats["files_quarantined"] == 1


def test_locked_xlstart_file_is_retried(tmp_path, monkeypatch):
    start = tmp_path / "XLSTART"
    start.mkdir()
    f = start / "KING.XLS"
    f.write_bytes(dropper_bytes(True))
    real = xlstart.scan_file
    calls = {"n": 0}

    def flaky(path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("used by another process")
        return real(path)

    monkeypatch.setattr(xlstart, "scan_file", flaky)
    h = Harness(tmp_path)
    h.eng.on_xlstart_file(str(f))
    assert h.notes == [] and len(h.timers) == 1
    h.run_timers()
    assert not f.exists() and len(os.listdir(h.qdir)) == 1


def test_scan_instance_fixes_all_books_and_hooks(tmp_path):
    app = FakeApp()
    app.OnSheetActivate = "KING.XLS!ck_files"
    a = FakeWorkbook(app, "A.xlsb", sheets=(("Data", -1), ("KING", 2)), modules=(("KING", 1),))
    b = FakeWorkbook(app, "B.xlsx")
    h = Harness(tmp_path)
    results = h.eng.scan_instance(1234, app)
    assert [r.workbook for r in results] == ["A.xlsb", "B.xlsx"]
    assert a.sheet_names() == ["Data"] and b.save_calls == 0
    assert app.OnSheetActivate == ""
    # only the real outcome is announced; clearing the hooks is not a fix by itself
    assert len(h.notes) == 1 and "Đã gỡ virus KING" in h.notes[0][0]
    # re-scanning the same state does not repeat notifications
    h.eng.scan_instance(1234, app)
    assert len(h.notes) == 1


def test_dropper_closed_then_quarantined(tmp_path):
    start = tmp_path / "XLSTART"
    start.mkdir()
    (start / "KING.XLS").write_bytes(dropper_bytes(True))
    app = FakeApp()
    drop = FakeWorkbook(app, "KING.XLS", path=str(start))
    h = Harness(tmp_path)
    h.eng.on_workbook(1, drop)
    assert drop.closed is False
    assert not (start / "KING.XLS").exists()


def test_busy_excel_is_retried_with_backoff(tmp_path):
    app = FakeApp()
    FakeWorkbook(app, "A.xlsb", sheets=(("KING", 2), ("Data", -1)))
    app.busy_reads = 2
    h = Harness(tmp_path)
    h.eng.scan_instance(1, app)
    assert [d for d, _ in h.timers] == [engine_mod.RETRY_DELAYS[0]]
    h.run_timers()   # 2nd attempt still busy -> schedules 3rd, which succeeds
    assert app.Workbooks[0].sheet_names() == ["Data"]


def test_gone_instance_is_dropped(tmp_path):
    app = FakeApp()
    from tests.fake_excel import GONE, FakeComError

    class Dead:
        def __getattr__(self, item):
            raise FakeComError(GONE, "RPC server unavailable")

    h = Harness(tmp_path)
    h.eng.on_workbook(77, Dead())
    assert h.gone == [77]


def test_candidate_dirs_dedup(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    dirs = xlstart.candidate_dirs([str(tmp_path / "Microsoft" / "Excel" / "XLSTART"), ""])
    assert dirs.count(str(tmp_path / "Microsoft" / "Excel" / "XLSTART")) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows registry")
def test_vbom_enable_restore_roundtrip(tmp_path):
    import winreg
    from kingcleaner import vbom
    root = r"Software\KingCleanerTest\Office"
    sec = rf"{root}\16.0\Excel\Security"
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, sec) as k:
            winreg.SetValueEx(k, "AccessVBOM", 0, winreg.REG_DWORD, 0)
        winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, rf"{root}\15.0\Excel\Security").Close()
        state = str(tmp_path / "state.json")
        originals = vbom.enable(root, state)
        assert originals == {"16.0": 0, "15.0": "missing"}
        assert vbom._read(sec) == 1
        # simulated crash + restart: originals must not be overwritten by the 1s we wrote
        assert vbom.enable(root, state) == {"16.0": 0, "15.0": "missing"}
        vbom.restore(root, state)
        assert vbom._read(sec) == 0
        assert vbom._read(rf"{root}\15.0\Excel\Security") is None
        assert not os.path.exists(state)
    finally:
        for sub in (r"16.0\Excel\Security", r"16.0\Excel", "16.0", r"15.0\Excel\Security", r"15.0\Excel", "15.0"):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf"{root}\{sub}")
            except OSError:
                pass
        for k in (root, r"Software\KingCleanerTest"):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, k)
            except OSError:
                pass


def test_reopened_unsaved_file_is_announced_again(tmp_path):
    # user closed without saving -> next open removes KING again -> must be told again
    h = Harness(tmp_path)
    for _ in range(2):
        app = FakeApp()
        wb = FakeWorkbook(app, "A.xlsb", sheets=(("Data", -1), ("KING", 2)), modules=(("KING", 1),))
        h.eng.on_workbook(1, wb)
        assert wb.save_calls == 0
    assert len(h.notes) == 2


def test_vbom_adopts_state_left_by_old_name(tmp_path, monkeypatch):
    from kingcleaner import vbom
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    legacy = tmp_path / "ReKing" / "vbom_state.json"
    legacy.parent.mkdir()
    legacy.write_text('{"16.0": 0}', encoding="utf-8")
    vbom._adopt_legacy_state(vbom.state_file())
    assert not legacy.exists()
    assert vbom.load_state() == {"16.0": 0}


def test_vba_busy_is_retried_until_free(tmp_path):
    from tests.fake_excel import VBA_35012, vba_dispatch_error
    app = FakeApp()
    wb = FakeWorkbook(app, "P.xlsb", sheets=(("S", -1), ("KING", 2, "module_sheet")),
                      modules=(("KING", 1),))
    wb.VBProject.read_error = vba_dispatch_error(VBA_35012)
    h = Harness(tmp_path)
    assert h.eng.on_workbook(1, wb) is None
    assert len(h.timers) == 1 and h.notes == []
    wb.VBProject.read_error = None            # the user closed the VBA box
    h.run_timers()
    assert wb.sheet_names() == ["S"] and wb.module_names() == []
    assert len(h.notes) == 1 and "Đã gỡ virus KING" in h.notes[0][0]


def test_vba_busy_gives_up_with_clear_message(tmp_path):
    from tests.fake_excel import VBA_35012, vba_dispatch_error
    app = FakeApp()
    wb = FakeWorkbook(app, "P.xlsb", sheets=(("S", -1), ("KING", 2, "module_sheet")),
                      modules=(("KING", 1),))
    wb.VBProject.read_error = vba_dispatch_error(VBA_35012)
    h = Harness(tmp_path)
    h.eng.on_workbook(1, wb)
    h.run_timers()
    assert len(h.notes) == 1
    text, warn = h.notes[0]
    assert warn and "“P.xlsb”" in text and "Quét ngay" in text
    assert "chưa cho phép truy cập VBA" not in text
    assert "KING" in wb.sheet_names()


def test_hooks_are_disarmed_when_a_workbook_opens(tmp_path):
    app = FakeApp()
    app.OnSheetActivate = r"'C:\x\Pre-purchase.xlsb'!ck_files"
    app.OnSheetDeactivate = r"'C:\x\Pre-purchase.xlsb'!ck_files"
    wb = FakeWorkbook(app, "Pre-purchase.xlsb", sheets=(("S", -1), ("KING", 2, "module_sheet")),
                      modules=(("KING", 1),))
    h = Harness(tmp_path)
    h.eng.on_workbook(1, wb)
    assert app.OnSheetActivate == "" and app.OnSheetDeactivate == ""
    assert not any("vô hiệu" in t for t, _ in h.notes)


def test_deferred_module_removal_is_retried(tmp_path):
    app = FakeApp()
    app.break_mode = True
    wb = FakeWorkbook(app, "R.xlsb", sheets=(("S", -1),), modules=(("KING", 1),))
    h = Harness(tmp_path)
    h.eng.on_workbook(1, wb)
    assert len(h.timers) == 1 and h.notes == []
    app.break_mode = False                            # the user pressed Reset
    h.run_timers()
    assert wb.module_names() == []
    assert len(h.notes) == 1 and "Đã gỡ virus KING" in h.notes[0][0]


def test_one_retry_chain_per_workbook(tmp_path):
    from tests.fake_excel import VBA_35012, vba_dispatch_error
    app = FakeApp()
    wb = FakeWorkbook(app, "P.xlsb", sheets=(("S", -1), ("KING", 2, "module_sheet")),
                      modules=(("KING", 1),))
    wb.VBProject.read_error = vba_dispatch_error(VBA_35012)
    h = Harness(tmp_path)
    h.eng.on_workbook(1, wb)          # WorkbookOpen
    h.eng.on_workbook(1, wb)          # rescan after End, same workbook
    h.eng.scan_instance(1, app)       # manual scan
    assert len(h.timers) == 1


def test_block_auto_macros_only_changes_enable_all(tmp_path):
    import winreg
    from kingcleaner import vbom
    root = r"Software\KingCleanerTest2\Office"
    vers = {"16.0": 1, "15.0": 3, "14.0": None}     # enable all / signed only / not set
    try:
        for ver, val in vers.items():
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, rf"{root}\{ver}\Excel\Security") as k:
                if val is not None:
                    winreg.SetValueEx(k, "VBAWarnings", 0, winreg.REG_DWORD, val)
        state = str(tmp_path / "macro.json")
        nopolicy = r"Software\KingCleanerTest2\NoPolicy"
        assert vbom.block_auto_macros(root, state, nopolicy) == {"16.0": 1}
        sec = lambda v: rf"{root}\{v}\Excel\Security"  # noqa: E731
        assert vbom._read(sec("16.0"), "VBAWarnings") == 2
        assert vbom._read(sec("15.0"), "VBAWarnings") == 3
        assert vbom._read(sec("14.0"), "VBAWarnings") is None
        # crash + restart: the original 1 is kept, not the 2 we wrote
        assert vbom.block_auto_macros(root, state, nopolicy) == {"16.0": 1}
        vbom.restore_macros(root, state)
        assert vbom._read(sec("16.0"), "VBAWarnings") == 1
        assert vbom._read(sec("15.0"), "VBAWarnings") == 3
        assert not os.path.exists(state)
    finally:
        for ver in vers:
            for sub in (r"Excel\Security", "Excel", ""):
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf"{root}\{ver}\{sub}".rstrip("\\"))
                except OSError:
                    pass
        for k in (root, r"Software\KingCleanerTest2"):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, k)
            except OSError:
                pass
