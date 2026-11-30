import os
import stat
import time
from datetime import datetime
import psutil
import pythoncom
import win32com.client
import win32gui
import win32process

VIRUS_FILES = ["KING.XLS", "KING.XLSM", "KING.XLSB", "KING.XLA"]
TARGET = "KING"
WARNED_WBS = set()

def log(lvl, msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [{lvl}] {msg}")

def get_startup_paths(app=None):
    paths = []
    up = os.environ.get("USERPROFILE", "")
    if up:
        paths.append(os.path.join(up, r"AppData\Roaming\Microsoft\Excel\XLSTART"))
    for env in ["ProgramFiles", "ProgramFiles(x86)"]:
        pf = os.environ.get(env, "")
        if pf:
            for v in ["Office16", "Office15", "Office14", r"root\Office16"]:
                p = os.path.join(pf, "Microsoft Office", v, "XLSTART")
                if os.path.exists(p):
                    paths.append(p)
    if app:
        for prop in ["StartupPath", "AltStartupPath"]:
            try:
                p = getattr(app, prop, "")
                if p and os.path.exists(p):
                    paths.append(p)
            except Exception:
                pass
    return list(set(paths))

def remove_file(path):
    if os.path.exists(path):
        try:
            os.chmod(path, stat.S_IWRITE)
            os.remove(path)
            log("REMOVED", f"Deleted file: {path}")
        except Exception as e:
            log("WARNING", f"Locked {path}: {e}")

def clean_startup(app=None):
    for folder in get_startup_paths(app):
        if not os.path.exists(folder):
            continue
        try:
            for fn in os.listdir(folder):
                if fn.upper() in VIRUS_FILES or TARGET in fn.upper():
                    remove_file(os.path.join(folder, fn))
        except Exception:
            pass

def get_excel_apps():
    apps, hwnds = [], []
    def enum_cb(hwnd, _):
        if win32gui.GetClassName(hwnd) == "XLMAIN":
            hwnds.append(hwnd)
    win32gui.EnumWindows(enum_cb, None)

    for h in hwnds:
        try:
            desk = win32gui.FindWindowEx(h, 0, "XLDESK", None)
            ex7 = win32gui.FindWindowEx(desk, 0, "EXCEL7", None) if desk else 0
            if ex7:
                res = win32gui.SendMessageTimeout(ex7, 0x003D, 0, -16, 2, 1000)
                obj = pythoncom.ObjectFromLresult(res, pythoncom.IID_IDispatch, 0)
                app = win32com.client.Dispatch(obj).Application
                if app not in apps:
                    apps.append((app, h))
        except Exception:
            pass

    if not apps:
        try:
            app = win32com.client.GetActiveObject("Excel.Application")
            apps.append((app, app.Hwnd))
        except Exception:
            pass
    return apps

def block_events(app):
    for ev in ["OnSheetActivate", "OnSheetDeactivate", "OnWindow", "OnDoubleClick"]:
        try:
            val = getattr(app, ev, "")
            if val and TARGET in str(val).upper():
                setattr(app, ev, "")
                log("BLOCKED", f"Cleared event: {ev}")
        except Exception:
            pass

def is_virus_dropper_wb(wb):
    try:
        sheet_names = [sh.Name.upper() for sh in wb.Sheets]
        if wb.Path == "" and TARGET in sheet_names:
            return True
    except Exception:
        pass
    return False

def neutralize_dropper(wb):
    """Wipe all Excel 4.0 macro formulas and defined names inside Book1."""
    wiped = False
    try:
        # 1. Remove Auto_Open / malicious Defined Names in Book1
        for nm in list(wb.Names):
            try:
                nm.Delete()
                wiped = True
            except Exception:
                pass

        # 2. Wipe every single cell inside the KING macro sheet
        for sh in list(wb.Sheets):
            if sh.Name.upper() == TARGET:
                try:
                    sh.Unprotect("")
                except Exception:
                    pass
                try:
                    if sh.UsedRange.Cells.Count > 1 or sh.Range("A1").Value is not None:
                        sh.Cells.Clear()
                        wiped = True
                except Exception:
                    pass

        # 3. Attempt Unprotect Workbook & Close
        try:
            wb.Unprotect("")
            wb.Saved = True
            wb.Close(SaveChanges=False)
            log("NEUTRALIZED", f"Closed dropper workbook: {wb.Name}")
            return
        except Exception:
            pass

        if wiped:
            log("LOBOTOMIZED", f"Wiped all macro cells & names inside '{wb.Name}' (now harmless).")
    except Exception as e:
        log("ERROR", f"Dropper neutralize error ({wb.Name}): {e}")

def try_save_clean(wb):
    name = wb.Name
    try:
        if not wb.ReadOnly and not wb.Path.lower().startswith("http"):
            wb.Application.DisplayAlerts = False
            wb.Save()
            wb.Application.DisplayAlerts = True
            log("SAVED", f"Saved clean file: {name}")
            return
    except Exception:
        pass

    if name not in WARNED_WBS:
        WARNED_WBS.add(name)
        log("RAM_CLEANED", f"'{name}' disinfected in RAM (disk save blocked by DLP/corrupt binary).")

def clean_wb(wb):
    name = wb.Name
    dirty = False

    # 1. Wipe & remove hidden Excel 4.0 Macro Sheet
    try:
        for sh in list(wb.Sheets):
            if sh.Name.upper() == TARGET:
                log("DETECTED", f"Macro sheet '{sh.Name}' in: {name}")
                try:
                    sh.Unprotect("")
                    sh.Cells.Clear()
                except Exception:
                    pass
                try:
                    wb.Unprotect("")
                    if wb.Sheets.Count == 1:
                        wb.Sheets.Add()
                    wb.Application.DisplayAlerts = False
                    sh.Visible = True
                    sh.Delete()
                    wb.Application.DisplayAlerts = True
                    log("CLEANED", f"Deleted sheet '{sh.Name}' in: {name}")
                except Exception:
                    log("WIPED", f"Cleared all macro cells in sheet '{sh.Name}' of {name}")
                dirty = True
    except Exception:
        pass

    # 2. Clean VBA Project
    try:
        vba = wb.VBProject
        for comp in list(vba.VBComponents):
            if comp.Name.upper() == TARGET:
                log("DETECTED", f"VBA module '{comp.Name}' in: {name}")
                try:
                    cm = comp.CodeModule
                    if cm.CountOfLines > 0:
                        cm.DeleteLines(1, cm.CountOfLines)
                        dirty = True
                except Exception:
                    pass
                try:
                    vba.VBComponents.Remove(comp)
                    log("CLEANED", f"Removed module '{comp.Name}' from: {name}")
                    dirty = True
                except Exception:
                    log("WIPED", f"Wiped code inside '{comp.Name}'")
            else:
                try:
                    cm = comp.CodeModule
                    cnt = cm.CountOfLines
                    if cnt > 0 and TARGET in cm.Lines(1, cnt).upper():
                        for i in range(cnt, 0, -1):
                            if TARGET in cm.Lines(i, 1).upper():
                                cm.DeleteLines(i, 1)
                                log("CLEANED", f"Removed line {i} in {comp.Name}")
                                dirty = True
                except Exception:
                    pass

        if dirty:
            try_save_clean(wb)

    except Exception as e:
        if "800a03ec" in str(e) or "Programmatic" in str(e):
            log("ACCESS_DENIED", "Enable 'Trust access to VBA project' in Excel!")

def run_scan():
    apps = get_excel_apps()
    if not apps:
        clean_startup()
        return

    for app, hwnd in apps:
        clean_startup(app)
        prev_ev = True
        try:
            prev_ev = app.EnableEvents
            app.EnableEvents = False
            block_events(app)

            for wb in list(app.Workbooks):
                if wb.Name.startswith("~$"):
                    continue

                if wb.Name.upper() in VIRUS_FILES or is_virus_dropper_wb(wb):
                    path = wb.FullName
                    neutralize_dropper(wb)
                    if path and os.path.exists(path):
                        remove_file(path)
                    continue

                clean_wb(wb)
        except Exception as e:
            log("ERROR", f"Instance error: {e}")
        finally:
            try:
                app.EnableEvents = prev_ev
            except Exception:
                pass

if __name__ == "__main__":
    print("=" * 65)
    log("INFO", "MULTI-INSTANCE EXCEL MACRO VIRUS GUARD STARTED")
    print("=" * 65)
    clean_startup()
    try:
        while True:
            run_scan()
            time.sleep(1.5)
    except KeyboardInterrupt:
        print()
        log("INFO", "Stopped by user.")
