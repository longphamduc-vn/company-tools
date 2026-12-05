"""Remove KING artefacts from workbooks that are OPEN in Excel (via COM).

Works on duck-typed objects (Excel's COM Workbook / Application) so the
logic is testable with fakes. Rules come from :mod:`kingcleaner.signatures`;
nothing outside those findings is ever touched.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator, List, Optional, Tuple

from . import signatures as sig

log = logging.getLogger(__name__)

# VBIDE vbext_ComponentType
_VBEXT_KIND = {1: "standard", 2: "class", 3: "form", 11: "designer", 100: "document"}
XL_SHEET_VISIBLE = -1
VBA_ACCESS_MESSAGE = ("Excel chưa cho phép truy cập VBA — hãy đóng hẳn Excel rồi mở lại "
                      "để Excel KING Cleaner gỡ được module KING")
VBA_LOCKED_MESSAGE = "VBA project đang khóa bằng mật khẩu"
VBA_BUSY_MESSAGE = ("VBA đang bận hoặc đang báo lỗi — hãy đóng hộp thoại VBA (nếu có) "
                    "rồi bấm “Quét ngay” ở icon Excel KING Cleaner")

# Excel error 1004 (0x800A03EC): what VBProject.VBComponents raises when
# "Trust access to the VBA project object model" is off. Any other VBA error
# (e.g. 35012 seen while a VBA run-time error box or break mode is active) is
# a passing state, not a missing permission.
VBA_NOT_TRUSTED = -2146827284
# VBE command bar control "Run > Reset": enabled only while VBA is in break mode.
VBE_RESET_CONTROL_ID = 228
_MSO_CONTROL_BUTTON = 1

# HRESULTs meaning "Excel is busy, try later" (modal dialog, cell edit, ...).
BUSY_HRESULTS = frozenset({
    -2147418111,  # RPC_E_CALL_REJECTED
    -2147417846,  # RPC_E_SERVERCALL_RETRYLATER
    -2146777998,  # VBA_E_IGNORE (0x800AC472)
})
# HRESULTs meaning the Excel process is gone.
GONE_HRESULTS = frozenset({
    -2147023174,  # RPC_S_SERVER_UNAVAILABLE
    -2147417848,  # RPC_E_DISCONNECTED
    -2147023170,  # RPC_S_CALL_FAILED
})


class ExcelBusy(RuntimeError):
    """Excel rejected the call; retry later."""


class ExcelGone(RuntimeError):
    """The Excel process behind the object has exited."""


class VbaBusy(ExcelBusy):
    """The workbook is infected but its VBA project cannot be changed safely right
    now (break mode, a VBA error box, a half-loaded project): nothing was touched."""

    def __init__(self, workbook: str, detail: str):
        super().__init__(f"{workbook}: {detail}")
        self.workbook = workbook
        self.detail = detail


def hresult_of(exc: BaseException) -> Optional[int]:
    hr = getattr(exc, "hresult", None)
    if hr is None and getattr(exc, "args", None):
        hr = exc.args[0] if isinstance(exc.args[0], int) else None
    return hr


def com_scode(exc: BaseException) -> Optional[int]:
    """The specific error of a COM exception: EXCEPINFO.scode when Excel filled it in
    (DISP_E_EXCEPTION wraps the real code), else the HRESULT itself."""
    args = getattr(exc, "args", None) or ()
    if len(args) > 2 and isinstance(args[2], tuple) and len(args[2]) > 5 and args[2][5]:
        return args[2][5]
    return hresult_of(exc)


def classify(exc: BaseException) -> BaseException:
    hr = hresult_of(exc)
    if hr in BUSY_HRESULTS:
        return ExcelBusy(str(exc))
    if hr in GONE_HRESULTS:
        return ExcelGone(str(exc))
    return exc


def _raise_if_transient(exc: BaseException) -> None:
    c = classify(exc)
    if isinstance(c, (ExcelBusy, ExcelGone)):
        raise c from exc


# --------------------------------------------------------------------------
# result & user message
# --------------------------------------------------------------------------

# Excel KING Cleaner never saves for the user (the file may be open read-only, shared, or
# hold edits the user does not want yet): it cleans in memory and asks them to save.
SAVE_PENDING = "pending_user_save"      # normal file: user presses Save
SAVE_NEW_FILE = "new_unsaved_file"      # never saved workbook (no path)
SAVE_READ_ONLY = "read_only"            # opened read-only: user must Save As
SAVE_NOT_NEEDED = "not_needed"
SAVE_CLOSED_DROPPER = "closed_dropper"
SAVE_CLOSED_VIRUS_BOOK = "closed_virus_book"   # unsaved workbook the virus created (only KING sheets)


@dataclass
class LiveResult:
    workbook: str
    full_name: str = ""
    findings: List[sig.Finding] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    leftovers: List[str] = field(default_factory=list)   # harmless remnants Excel will not delete
    vba_error: Optional[str] = None
    save: str = SAVE_NOT_NEEDED
    retry: bool = False          # KING module survived a silent Remove: try again later
    vba_reset: bool = False      # VBA was in break mode and Reset was pressed

    @property
    def infected(self) -> bool:
        return bool(self.findings)

    @property
    def handled(self) -> bool:
        return self.infected and not self.failed

    def message(self) -> Optional[str]:
        """Vietnamese notification text; None when there is nothing to say."""
        if not self.infected:
            return None
        name = self.workbook
        if self.save == SAVE_CLOSED_DROPPER:
            return f"Đã chặn và đóng file phát tán virus “{name}”."
        if self.save == SAVE_CLOSED_VIRUS_BOOK:
            return f"Đã đóng “{name}” — workbook do virus KING tự tạo, không có dữ liệu của bạn."
        if self.failed:
            return (f"Phát hiện virus KING trong “{name}” ({sig.summarize(self.findings)}) "
                    "nhưng chưa gỡ hết: " + "; ".join(self.failed))
        if not self.removed:
            return None   # only a harmless remnant left from an earlier clean-up: nothing new to say
        done = [f for f in self.findings if f"{f.kind.value}:{f.target}" in self.removed]
        what = sig.summarize(done)
        tail = {
            SAVE_PENDING: "Hãy bấm Save (Ctrl+S) để lưu bản đã gỡ.",
            SAVE_NEW_FILE: "Hãy lưu file như bình thường.",
            SAVE_READ_ONLY: "File đang mở chỉ đọc — hãy Save As sang file khác để giữ bản đã gỡ.",
        }.get(self.save, "")
        if self.leftovers:
            tail += " Còn sót bản ghi sheet ẩn KING rỗng (không chứa mã, vô hại)."
        return f"Đã gỡ virus KING khỏi “{name}” ({what}). {tail}".strip()


def decide_save(read_only: bool, path: str) -> str:
    """What to tell the user about saving (Excel KING Cleaner itself never saves)."""
    if not path:
        return SAVE_NEW_FILE
    if read_only:
        return SAVE_READ_ONLY
    return SAVE_PENDING


# --------------------------------------------------------------------------
# reading
# --------------------------------------------------------------------------

def _get(obj, attr, default=None):
    try:
        return getattr(obj, attr)
    except Exception as exc:  # COM property errors
        _raise_if_transient(exc)
        return default


def read_snapshot(wb) -> Tuple[sig.WorkbookSnapshot, Optional[BaseException]]:
    """Snapshot of an open workbook. Returns (snapshot, VBA read error or None)."""
    snap = sig.WorkbookSnapshot(name=_get(wb, "Name", "") or "")
    try:
        for sh in wb.Sheets:
            # A sheet record without a sheet part (EMS case) exposes a Name but its
            # Type cannot be read: treat it as an orphan record.
            has_part = _get(sh, "Type", None) is not None
            snap.sheets.append(sig.SheetInfo(sh.Name, sig.visibility_from_com(_get(sh, "Visible", -1)),
                                             has_part=has_part))
        for nm in wb.Names:
            snap.names.append(sig.NameInfo(_get(nm, "Name", ""), _get(nm, "RefersTo", None)))
    except Exception as exc:
        _raise_if_transient(exc)
        raise

    vba_error = None
    try:
        for comp in wb.VBProject.VBComponents:
            snap.modules.append(sig.ModuleInfo(comp.Name, _VBEXT_KIND.get(int(comp.Type), "other")))
    except Exception as exc:
        _raise_if_transient(exc)
        vba_error = exc
    return snap, vba_error


def _vba_text(exc: Optional[BaseException]) -> Optional[str]:
    return None if exc is None else (str(exc) or exc.__class__.__name__)


def _vba_locked(wb) -> bool:
    return _get(_get(wb, "VBProject"), "Protection", 0) == 1


def modules_from_disk(path: str) -> Optional[List[sig.ModuleInfo]]:
    """Fallback when VBA is not accessible through COM: read the file on disk
    (Excel allows shared reads of open workbooks)."""
    if not path or not os.path.isfile(path):
        return None
    from .filescan import scan_file
    try:
        return scan_file(path).snapshot.modules
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------
# fixing
# --------------------------------------------------------------------------

@contextmanager
def quiet_app(app) -> Iterator[None]:
    """Disable events and alerts for the duration, then restore them."""
    prev = {}
    for prop, value in (("EnableEvents", False), ("DisplayAlerts", False)):
        try:
            prev[prop] = getattr(app, prop)
            setattr(app, prop, value)
        except Exception as exc:
            _raise_if_transient(exc)
    try:
        yield
    finally:
        for prop, value in prev.items():
            try:
                setattr(app, prop, value)
            except Exception:
                log.warning("could not restore Application.%s", prop)


def fix_app_hooks(app) -> List[sig.Finding]:
    """Reset Application.OnSheetActivate & co. that call into the dropper."""
    hooks = {p: _get(app, p, None) for p in sig.APP_HOOK_PROPERTIES}
    findings = sig.evaluate_app_hooks(hooks)
    for f in findings:
        try:
            setattr(app, f.target, "")
            log.info("reset Application.%s (was %r)", f.target, f.detail)
        except Exception as exc:
            _raise_if_transient(exc)
            log.warning("could not reset Application.%s: %s", f.target, exc)
    return findings


def _remove_module(wb, name: str) -> Optional[str]:
    try:
        comps = wb.VBProject.VBComponents
        for comp in comps:
            if comp.Name == name and _VBEXT_KIND.get(int(comp.Type)) == "standard":
                comps.Remove(comp)
                return None
        return None  # already gone
    except Exception as exc:
        _raise_if_transient(exc)
        if _vba_locked(wb):
            return VBA_LOCKED_MESSAGE
        return f"không xóa được module {name} ({_short(exc)})"


def _remove_name(wb, name: str) -> Optional[str]:
    try:
        for nm in wb.Names:
            if nm.Name == name:
                nm.Delete()
                return None
        return None
    except Exception as exc:
        _raise_if_transient(exc)
        return f"không xóa được tên {name} ({_short(exc)})"


def _remove_sheet(wb, name: str) -> Optional[str]:
    target = None
    for sh in wb.Sheets:
        if sh.Name == name:
            target = sh
            break
    if target is None:
        return None
    protected = bool(_get(wb, "ProtectStructure", False))
    try:
        if protected:
            try:
                wb.Unprotect("")
            except Exception as exc:
                _raise_if_transient(exc)
                return "cấu trúc workbook đang khóa bằng mật khẩu"
        target.Visible = XL_SHEET_VISIBLE
        target.Delete()
        return None
    except Exception as exc:
        _raise_if_transient(exc)
        return f"không xóa được sheet {name} ({_short(exc)})"
    finally:
        if protected:
            try:
                wb.Protect("", True)
            except Exception:
                log.warning("could not re-protect workbook structure of %s", _get(wb, "Name"))


def _short(exc: BaseException) -> str:
    text = str(exc)
    return text if len(text) <= 120 else text[:117] + "..."


def _find_reset_control(app):
    """The VBE "Reset" button, or None if it cannot be found."""
    bars = app.VBE.CommandBars
    try:
        ctrl = bars.FindControl(_MSO_CONTROL_BUTTON, VBE_RESET_CONTROL_ID)
        if ctrl is not None:
            return ctrl
    except Exception as exc:
        _raise_if_transient(exc)

    def walk(controls, depth):
        for c in controls:
            if _get(c, "Id", None) == VBE_RESET_CONTROL_ID:
                return c
            if depth < 2:
                sub = _get(c, "Controls", None)
                if sub is not None:
                    found = walk(sub, depth + 1)
                    if found is not None:
                        return found
        return None

    for bar in bars:
        found = walk(_get(bar, "Controls", None) or [], 0)
        if found is not None:
            return found
    return None


def reset_break_mode(app, workbook: str = "") -> Optional[bool]:
    """Leave VBA break mode (the user pressed Debug on a VBA error) by pressing Reset.

    In break mode VBComponents.Remove does nothing and deleting the KING module
    sheet strands the module ("Error accessing file", 0x80004005).
    Returns True if Reset was pressed, False if VBA was idle, None if unknown.
    """
    try:
        ctrl = _find_reset_control(app)
        if ctrl is None:
            log.info("VBE Reset control not found; cannot tell whether VBA is in break mode")
            return None
        if not ctrl.Enabled:
            return False
        ctrl.Execute()
        log.info("VBA was in break mode: pressed %r", _get(ctrl, "Caption", "Reset"))
        if _get(ctrl, "Enabled", False):
            raise VbaBusy(workbook, "VBA vẫn ở chế độ dừng sau khi bấm Reset")
        return True
    except ExcelBusy:
        raise
    except Exception as exc:
        _raise_if_transient(exc)
        log.warning("could not check VBA break mode: %s", exc)
        return None


def _is_virus_created_book(snap: sig.WorkbookSnapshot, path: str) -> bool:
    """A never-saved workbook whose every sheet is KING: what the virus' failed
    ``Modules("KING").Copy`` leaves behind (Book1). It cannot hold user data."""
    return not path and bool(snap.sheets) and all(sig.is_target(s.name) for s in snap.sheets)


def _close_without_saving(wb, app, result: LiveResult, save_state: str) -> bool:
    try:
        with quiet_app(app):
            wb.Close(False)
        result.save = save_state
        result.removed.append(result.workbook)
        return True
    except Exception as exc:
        _raise_if_transient(exc)
        result.failed.append(f"không đóng được “{result.workbook}” ({_short(exc)})")
        return False


def scan_and_fix(wb, on_dropper_closed: Optional[Callable[[str], None]] = None) -> LiveResult:
    """Detect KING artefacts in one open workbook and remove only those.

    Raises ExcelBusy / ExcelGone for the caller to retry or drop, and VbaBusy
    (before touching anything) when the VBA project cannot be changed safely now.
    """
    snap, vba_exc = read_snapshot(wb)
    vba_error = _vba_text(vba_exc)
    full_name = _get(wb, "FullName", "") or ""
    disk = None
    if vba_exc is not None:
        disk = modules_from_disk(full_name)
        if disk is not None:
            snap.modules = disk
    result = LiveResult(workbook=snap.name, full_name=full_name, vba_error=vba_error)
    result.findings = sig.evaluate_workbook(snap)
    if not result.findings:
        return result

    app = _get(wb, "Application")

    if any(f.kind == sig.FindingKind.DROPPER_WORKBOOK for f in result.findings):
        if _close_without_saving(wb, app, result, SAVE_CLOSED_DROPPER) and on_dropper_closed and full_name:
            on_dropper_closed(full_name)
        return result

    if _is_virus_created_book(snap, _get(wb, "Path", "") or ""):
        if _close_without_saving(wb, app, result, SAVE_CLOSED_VIRUS_BOOK):
            log.info("closed virus-created workbook %s (sheets: %s)", snap.name, [s.name for s in snap.sheets])
        return result

    has_module = any(f.kind == sig.FindingKind.KING_MODULE for f in result.findings)
    vba_denied = vba_exc is not None and com_scode(vba_exc) == VBA_NOT_TRUSTED
    vba_locked = vba_exc is not None and not vba_denied and _vba_locked(wb)
    # Without VBA, a KING sheet may still be safe to touch only when the file on disk
    # proves there is no KING module behind it (on real Excel the module sheet looks
    # exactly like an empty orphan record).
    needs_vba = has_module or disk is None
    if needs_vba and vba_exc is not None and not vba_denied and not vba_locked:
        # VBA error box / break mode / project still loading: touching the KING sheet
        # now would strand the module. Leave everything as is and try again later.
        raise VbaBusy(snap.name, vba_error or "VBA error")
    if has_module and vba_exc is None:
        result.vba_reset = bool(reset_break_mode(app, snap.name))

    with quiet_app(app):
        # names first (they point at the sheet), then the sheet, then the module:
        # on real Excel the orphan KING sheet is no longer enumerated once the
        # KING module has been removed.
        order = {sig.FindingKind.KING_NAME: 0, sig.FindingKind.KING_SHEET: 1, sig.FindingKind.KING_MODULE: 2}
        for f in sorted(result.findings, key=lambda f: order.get(f.kind, 9)):
            if f.kind == sig.FindingKind.KING_NAME:
                err = _remove_name(wb, f.target)
            elif f.kind == sig.FindingKind.KING_MODULE:
                if vba_denied:
                    err = VBA_ACCESS_MESSAGE
                elif vba_locked:
                    err = VBA_LOCKED_MESSAGE
                else:
                    err = _remove_module(wb, f.target)
            elif f.kind == sig.FindingKind.KING_SHEET:
                err = _remove_sheet(wb, f.target)
            else:
                continue
            if err and f.kind == sig.FindingKind.KING_SHEET and f.detail == "orphan record":
                log.info("orphan %s could not be deleted (%s); left to verification", f.target, err)
            elif err:
                result.failed.append(err)

    _verify(wb, result)
    if not result.removed:
        return result
    result.save = decide_save(bool(_get(wb, "ReadOnly", False)), _get(wb, "Path", "") or "")
    return result


def _verify(wb, result: LiveResult) -> None:
    """Re-read the workbook: only what is really gone counts as removed."""
    after, vba_error_after = read_snapshot(wb)
    vba_error_after = _vba_text(vba_error_after)
    still = {(f.kind, f.target) for f in sig.evaluate_workbook(after)}
    # a name/sheet can disappear from evaluation once its sheet is gone: check presence directly
    names = {n.name for n in after.names}
    sheets = {s.name: s for s in after.sheets}
    modules = {m.name for m in after.modules}
    for f in result.findings:
        present = {
            sig.FindingKind.KING_NAME: f.target in names,
            sig.FindingKind.KING_SHEET: f.target in sheets,
            # without VBA access the module list is empty: unknown != removed
            sig.FindingKind.KING_MODULE: bool(vba_error_after) or f.target in modules,
        }.get(f.kind, (f.kind, f.target) in still)
        if not present:
            result.removed.append(f"{f.kind.value}:{f.target}")
        elif f.kind == sig.FindingKind.KING_SHEET and not sheets[f.target].has_part:
            result.leftovers.append(f"sheet:{f.target}")
            log.info("orphan sheet record %s left in %s (Excel cannot delete it)", f.target, result.workbook)
        elif not any(f.target in e for e in result.failed):
            result.failed.append(f"{f.target} vẫn còn sau khi gỡ")
            if f.kind == sig.FindingKind.KING_MODULE:
                result.retry = True   # Remove was accepted but deferred by VBA: try again


def list_workbooks(app) -> List[object]:
    """All open workbooks, plus dropper add-ins (add-ins are not enumerated)."""
    books = []
    try:
        books.extend(app.Workbooks)
    except Exception as exc:
        _raise_if_transient(exc)
        raise
    seen = {(_get(b, "Name", "") or "").upper() for b in books}
    for name in sig.DROPPER_FILENAMES:
        if name in seen:
            continue
        try:
            books.append(app.Workbooks(name))
        except Exception as exc:
            _raise_if_transient(exc)
    return books
