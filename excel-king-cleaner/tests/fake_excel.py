"""Tiny stand-ins for Excel COM objects (Workbook, Application, VBProject...)."""

from __future__ import annotations

from typing import List, Optional


class FakeComError(Exception):
    def __init__(self, hresult: int, text: str = "com error"):
        super().__init__(hresult, text)
        self.hresult = hresult


BUSY = -2147418111
GONE = -2147023174
VBA_35012 = -2146793276   # seen on real Excel while the virus' VBA error box / break mode was up


def vba_dispatch_error(scode: int) -> FakeComError:
    """What pywin32 raises for DISP_E_EXCEPTION: the real code sits in EXCEPINFO."""
    err = FakeComError(-2147352567, "Exception occurred.")
    err.args = (-2147352567, "Exception occurred.", (0, None, None, None, 0, scode), None)
    return err


class FakeControl:
    """VBE Run > Reset button: enabled only in break mode."""

    def __init__(self, app, id_=228):
        self.app, self.Id, self.Caption = app, id_, "&Reset"
        self.stuck = False       # Reset does not leave break mode

    @property
    def Enabled(self):  # noqa: N802
        return self.app.break_mode

    def Execute(self):  # noqa: N802
        self.app.reset_presses += 1
        if not self.stuck:
            self.app.break_mode = False


class FakeCommandBars:
    def __init__(self, app):
        self.reset = FakeControl(app)

    def FindControl(self, type_=None, id_=None):  # noqa: N802
        return self.reset if id_ == 228 else None

    def __iter__(self):
        return iter(())


class FakeVBE:
    def __init__(self, app):
        self.CommandBars = FakeCommandBars(app)


class FakeComponent:
    def __init__(self, name: str, type_: int = 1, code: str = ""):
        self.Name, self.Type, self.code = name, type_, code


class FakeComponents(list):
    def __init__(self, items, project):
        super().__init__(items)
        self._project = project

    def Remove(self, comp):  # noqa: N802
        if self._project.remove_error:
            raise self._project.remove_error
        if self._project.wb.Application.break_mode:
            return   # real Excel: accepted without error, but nothing is removed
        self.remove(comp)
        # real Excel: once the module is gone its module sheet is no longer
        # enumerated (and cannot be deleted any more), yet it is saved back
        for sh in [s for s in self._project.wb.Sheets if s.phantom == "module_sheet" and s.Name == comp.Name]:
            self._project.wb.hidden_sheets.append(sh)
            self._project.wb.Sheets.remove(sh)
        self._project.wb.Saved = False


class FakeVBProject:
    def __init__(self, wb, comps: List[FakeComponent], protection: int = 0):
        self.wb = wb
        self._comps = FakeComponents(comps, self)
        self.Protection = protection
        self.denied = False
        self.read_error: Optional[Exception] = None
        self.remove_error: Optional[Exception] = None

    @property
    def VBComponents(self):  # noqa: N802
        if self.denied:
            raise FakeComError(-2146827284, "Programmatic access to Visual Basic Project is not trusted")
        if self.read_error:
            raise self.read_error
        return self._comps


class FakeSheet:
    """phantom=True mimics the orphan KING record seen on real Excel: Name and
    Visible work, Type raises, Delete fails."""

    def __init__(self, wb, name: str, visible: int = -1, phantom: bool = False):
        self.wb, self.Name, self.Visible, self.phantom = wb, name, visible, phantom

    @property
    def Type(self):  # noqa: N802
        if self.phantom:
            raise FakeComError(-2147352567, "Unable to get the Type property")
        return -4167   # xlWorksheet

    def Delete(self):  # noqa: N802
        if self.phantom == "module_sheet":
            # real Excel (probe 2026-12-04, Sample.xlsb): the orphan KING record is an
            # Excel 5 module sheet; deleting it also removes the KING VBA module
            self.wb.Sheets.remove(self)
            if self.wb.Application.break_mode:
                # the module stays, now without its sheet: "Error accessing file"
                self.wb.stranded_modules.append(self.Name)
            else:
                comps = self.wb.VBProject._comps
                for c in [c for c in comps if c.Name == self.Name]:
                    list.remove(comps, c)
            self.wb.Saved = False
            return
        if self.phantom:
            raise FakeComError(-2146827284, "Delete method of Worksheet class failed")
        if self.wb.ProtectStructure:
            raise FakeComError(-2146827284, "workbook is protected")
        self.wb.Sheets.remove(self)
        self.wb.Saved = False


class FakeName:
    def __init__(self, wb, name: str, refers_to: str):
        self.wb, self.Name, self.RefersTo = wb, name, refers_to

    def Delete(self):  # noqa: N802
        self.wb.Names.remove(self)
        self.wb.Saved = False


class FakeWorkbooks(list):
    def __call__(self, name):
        for wb in self:
            if wb.Name.upper() == name.upper():
                return wb
        for wb in self.hidden_addins:
            if wb.Name.upper() == name.upper():
                return wb
        raise FakeComError(-2147352565, "Subscript out of range")

    hidden_addins: list = []


class FakeApp:
    def __init__(self):
        self.busy_reads = 0
        self.break_mode = False
        self.reset_presses = 0
        self.VBE = FakeVBE(self)
        self.EnableEvents = True
        self.DisplayAlerts = True
        self.StartupPath = ""
        self.AltStartupPath = ""
        for p in ("OnSheetActivate", "OnSheetDeactivate", "OnWindow", "OnDoubleClick",
                  "OnEntry", "OnCalculate", "OnData"):
            setattr(self, p, "")
        self.Workbooks = FakeWorkbooks()
        self.Workbooks.hidden_addins = []

    def __getattribute__(self, item):
        if item == "Workbooks" and object.__getattribute__(self, "busy_reads") > 0:
            self.busy_reads -= 1
            raise FakeComError(BUSY, "Call was rejected by callee")
        return object.__getattribute__(self, item)


class FakeWorkbook:
    def __init__(self, app: FakeApp, name: str, path: str = r"C:\data",
                 sheets=(("Data", -1),), names=(), modules=(("ThisWorkbook", 100),),
                 saved: bool = True, read_only: bool = False, protect_structure: bool = False,
                 addin: bool = False):
        self.Application = app
        self.Name = name
        self.Path = path
        self.FullName = f"{path}\\{name}" if path else name
        self.Saved = saved
        self.ReadOnly = read_only
        self.ProtectStructure = protect_structure
        self.protect_password: Optional[str] = None
        self.Sheets = [FakeSheet(self, *spec) for spec in sheets]
        self.hidden_sheets = []   # module sheets Excel stopped enumerating but will save
        self.stranded_modules = []   # module sheet deleted while VBA was in break mode
        self.Names = [FakeName(self, n, r) for n, r in names]
        self.VBProject = FakeVBProject(self, [FakeComponent(n, t) for n, t in modules])
        self.save_calls = 0
        self.save_saw_events = None
        self.closed = None
        (app.Workbooks.hidden_addins if addin else app.Workbooks).append(self)

    def Save(self):  # noqa: N802
        self.save_calls += 1
        self.save_saw_events = self.Application.EnableEvents
        self.Saved = True

    def Close(self, save_changes):  # noqa: N802
        self.closed = save_changes
        for coll in (self.Application.Workbooks, self.Application.Workbooks.hidden_addins):
            if self in coll:
                coll.remove(self)

    def Unprotect(self, password=""):  # noqa: N802
        if self.protect_password:
            raise FakeComError(-2146827284, "wrong password")
        self.ProtectStructure = False

    def Protect(self, password="", structure=True):  # noqa: N802
        self.ProtectStructure = bool(structure)

    # helpers for assertions
    def sheet_names(self):
        return [s.Name for s in self.Sheets]

    def module_names(self):
        return [c.Name for c in self.VBProject._comps]
