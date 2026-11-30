import os
import shutil
import stat
import threading
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    psutil = None
    HAS_PSUTIL = False

try:
    import pythoncom
    import win32com.client
    import win32gui
    HAS_PYWIN32 = True
except ImportError:
    pythoncom = None
    win32com = None
    win32gui = None
    HAS_PYWIN32 = False

try:
    import openpyxl
    HAS_OPENPYXL = True
except ImportError:
    openpyxl = None
    HAS_OPENPYXL = False

try:
    import pyxlsb
    HAS_PYXLSB = True
except ImportError:
    pyxlsb = None
    HAS_PYXLSB = False


DEFAULT_VIRUS_FILES = ["KING.XLS", "KING.XLSM", "KING.XLSB", "KING.XLA"]
DEFAULT_TARGET = "KING"
XL_SHEET_VISIBLE = -1  # xlSheetVisible


def check_environment() -> Dict[str, bool]:
    """Return availability status of optional/required dependencies."""
    return {
        "pywin32": HAS_PYWIN32,
        "psutil": HAS_PSUTIL,
        "openpyxl": HAS_OPENPYXL,
        "pyxlsb": HAS_PYXLSB,
    }


def count_excel_processes() -> int:
    """Return number of running EXCEL.EXE processes."""
    if not HAS_PSUTIL:
        return 0
    count = 0
    for proc in psutil.process_iter(["name"]):
        try:
            name = proc.info.get("name")
            if name and name.upper() == "EXCEL.EXE":
                count += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return count


def close_all_excel(log_fn: Callable[[str, str], None]) -> int:
    """Terminate all running EXCEL.EXE processes."""
    if not HAS_PSUTIL:
        log_fn("ERROR", "Thiếu thư viện 'psutil'. Hãy chạy: pip install -r requirements.txt")
        return 0

    killed = 0
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = proc.info.get("name")
            if name and name.upper() == "EXCEL.EXE":
                proc.kill()
                killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    if killed:
        log_fn("CLOSED", f"Đã đóng {killed} tiến trình Excel (EXCEL.EXE).")
        time.sleep(1.0)
    else:
        log_fn("INFO", "Không có tiến trình Excel nào đang chạy.")
    return killed


def get_startup_paths(app=None) -> List[str]:
    """Collect all Excel XLSTART directories on the system."""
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

    if app is not None:
        for prop in ["StartupPath", "AltStartupPath"]:
            try:
                p = getattr(app, prop, "")
                if p and os.path.exists(p):
                    paths.append(p)
            except Exception:
                pass

    # Deduplicate preserving normalized paths
    seen = set()
    unique = []
    for p in paths:
        norm = os.path.normcase(os.path.abspath(p))
        if norm not in seen:
            seen.add(norm)
            unique.append(p)
    return unique


class VirusGuardEngine:
    """Multi-instance Excel macro virus scanner & real-time guard."""

    def __init__(self, log_fn: Callable[[str, str], None]):
        self.log = log_fn
        self.target = DEFAULT_TARGET
        self.virus_files = list(DEFAULT_VIRUS_FILES)
        self.warned_wbs = set()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def configure(self, target_keyword: str, extra_files: Optional[List[str]] = None):
        kw = (target_keyword or DEFAULT_TARGET).strip().upper()
        self.target = kw
        base_files = [f"{kw}.XLS", f"{kw}.XLSM", f"{kw}.XLSB", f"{kw}.XLA"]
        if extra_files:
            base_files.extend([f.strip().upper() for f in extra_files if f.strip()])
        self.virus_files = list(dict.fromkeys(base_files))

    def remove_file(self, path: str) -> bool:
        if not os.path.exists(path):
            return False
        try:
            os.chmod(path, stat.S_IWRITE)
            os.remove(path)
            self.log("REMOVED", f"Đã xóa file virus: {path}")
            return True
        except Exception as e:
            self.log("WARNING", f"File đang bị khóa {path}: {e}")
            return False

    def clean_startup(self, app=None) -> int:
        removed_count = 0
        for folder in get_startup_paths(app):
            if not os.path.exists(folder):
                continue
            try:
                for fn in os.listdir(folder):
                    upper_fn = fn.upper()
                    if upper_fn in self.virus_files or (self.target and self.target in upper_fn):
                        if self.remove_file(os.path.join(folder, fn)):
                            removed_count += 1
            except Exception as e:
                self.log("WARNING", f"Không thể quét thư mục {folder}: {e}")
        return removed_count

    def get_excel_apps(self) -> List[Tuple[object, int]]:
        if not HAS_PYWIN32:
            return []

        apps: List[Tuple[object, int]] = []
        seen_hwnds = set()
        hwnds: List[int] = []

        def enum_cb(hwnd, _):
            try:
                if win32gui.GetClassName(hwnd) == "XLMAIN":
                    hwnds.append(hwnd)
            except Exception:
                pass

        win32gui.EnumWindows(enum_cb, None)

        for h in hwnds:
            try:
                desk = win32gui.FindWindowEx(h, 0, "XLDESK", None)
                ex7 = win32gui.FindWindowEx(desk, 0, "EXCEL7", None) if desk else 0
                if ex7:
                    # SendMessageTimeout returns (result_code, lresult) in pywin32
                    _, lres = win32gui.SendMessageTimeout(ex7, 0x003D, 0, -16, 2, 1000)
                    obj = pythoncom.ObjectFromLresult(lres, pythoncom.IID_IDispatch, 0)
                    app = win32com.client.Dispatch(obj).Application
                    app_hwnd = getattr(app, "Hwnd", h)
                    if app_hwnd not in seen_hwnds:
                        seen_hwnds.add(app_hwnd)
                        apps.append((app, h))
            except Exception:
                pass

        if not apps:
            try:
                app = win32com.client.GetActiveObject("Excel.Application")
                apps.append((app, getattr(app, "Hwnd", 0)))
            except Exception:
                pass

        return apps

    def block_events(self, app):
        for ev in ["OnSheetActivate", "OnSheetDeactivate", "OnWindow", "OnDoubleClick"]:
            try:
                val = getattr(app, ev, "")
                if val and self.target in str(val).upper():
                    setattr(app, ev, "")
                    self.log("BLOCKED", f"Đã vô hiệu hóa sự kiện: {ev}")
            except Exception:
                pass

    def is_virus_dropper_wb(self, wb) -> bool:
        try:
            sheet_names = [sh.Name.upper() for sh in wb.Sheets]
            if wb.Path == "" and self.target in sheet_names:
                return True
        except Exception:
            pass
        return False

    def neutralize_dropper(self, wb):
        """Wipe all Excel 4.0 macro formulas and defined names inside dropper workbook."""
        wiped = False
        wb_name = "Unknown"
        try:
            wb_name = wb.Name
            for nm in list(wb.Names):
                try:
                    nm.Delete()
                    wiped = True
                except Exception:
                    pass

            for sh in list(wb.Sheets):
                if sh.Name.upper() == self.target:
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

            try:
                wb.Unprotect("")
                wb.Saved = True
                wb.Close(SaveChanges=False)
                self.log("NEUTRALIZED", f"Đã đóng workbook phát tán virus: {wb_name}")
                return
            except Exception:
                pass

            if wiped:
                self.log("CLEANED", f"Đã xóa sạch macro & tên định nghĩa trong '{wb_name}'.")
        except Exception as e:
            self.log("ERROR", f"Lỗi vô hiệu hóa dropper ({wb_name}): {e}")

    def try_save_clean(self, wb):
        name = wb.Name
        try:
            if not wb.ReadOnly and not wb.Path.lower().startswith("http"):
                prev_alerts = wb.Application.DisplayAlerts
                try:
                    wb.Application.DisplayAlerts = False
                    wb.Save()
                finally:
                    wb.Application.DisplayAlerts = prev_alerts
                self.log("SAVED", f"Đã lưu file sạch: {name}")
                return
        except Exception:
            pass

        if name not in self.warned_wbs:
            self.warned_wbs.add(name)
            self.log("WARNING", f"'{name}' đã được làm sạch trên RAM (không thể ghi đè file đang khóa/Read-Only).")

    def clean_wb(self, wb):
        name = wb.Name
        dirty = False

        # 1. Wipe & remove hidden Excel 4.0 Macro Sheet
        try:
            for sh in list(wb.Sheets):
                if sh.Name.upper() == self.target:
                    self.log("DETECTED", f"Phát hiện Macro sheet '{sh.Name}' trong: {name}")
                    try:
                        sh.Unprotect("")
                        sh.Cells.Clear()
                    except Exception:
                        pass
                    try:
                        wb.Unprotect("")
                        if wb.Sheets.Count == 1:
                            wb.Sheets.Add()
                        prev_alerts = wb.Application.DisplayAlerts
                        try:
                            wb.Application.DisplayAlerts = False
                            sh.Visible = XL_SHEET_VISIBLE
                            sh.Delete()
                        finally:
                            wb.Application.DisplayAlerts = prev_alerts
                        self.log("CLEANED", f"Đã xóa sheet '{sh.Name}' trong: {name}")
                    except Exception:
                        self.log("CLEANED", f"Đã xóa sạch ô macro trong sheet '{sh.Name}' của {name}")
                    dirty = True
        except Exception:
            pass

        # 2. Clean VBA Project
        try:
            vba = wb.VBProject
            for comp in list(vba.VBComponents):
                if comp.Name.upper() == self.target:
                    self.log("DETECTED", f"Phát hiện VBA module '{comp.Name}' trong: {name}")
                    try:
                        cm = comp.CodeModule
                        if cm.CountOfLines > 0:
                            cm.DeleteLines(1, cm.CountOfLines)
                            dirty = True
                    except Exception:
                        pass
                    try:
                        vba.VBComponents.Remove(comp)
                        self.log("CLEANED", f"Đã xóa module '{comp.Name}' khỏi: {name}")
                        dirty = True
                    except Exception:
                        self.log("CLEANED", f"Đã xóa code bên trong '{comp.Name}'")
                else:
                    try:
                        cm = comp.CodeModule
                        cnt = cm.CountOfLines
                        if cnt > 0 and self.target in cm.Lines(1, cnt).upper():
                            for i in range(cnt, 0, -1):
                                if self.target in cm.Lines(i, 1).upper():
                                    cm.DeleteLines(i, 1)
                                    self.log("CLEANED", f"Đã xóa dòng {i} chứa '{self.target}' trong {comp.Name}")
                                    dirty = True
                    except Exception:
                        pass
        except Exception as e:
            if "800a03ec" in str(e).lower() or "programmatic" in str(e).lower():
                self.log("WARNING", "Hãy bật 'Trust access to the VBA project object model' trong Excel Trust Center!")

        if dirty:
            self.try_save_clean(wb)

    def run_scan_once(self):
        """Run a single scan pass across XLSTART and all open Excel instances."""
        if not HAS_PYWIN32:
            self.clean_startup()
            self.log("WARNING", "Thiếu pywin32 - chỉ dọn được thư mục XLSTART, không quét được Excel đang mở.")
            return

        apps = self.get_excel_apps()
        if not apps:
            self.clean_startup()
            return

        for app, _hwnd in apps:
            self.clean_startup(app)
            prev_ev = True
            try:
                prev_ev = app.EnableEvents
                app.EnableEvents = False
                self.block_events(app)

                for wb in list(app.Workbooks):
                    if wb.Name.startswith("~$"):
                        continue

                    if wb.Name.upper() in self.virus_files or self.is_virus_dropper_wb(wb):
                        path = wb.FullName
                        self.neutralize_dropper(wb)
                        if path and os.path.exists(path):
                            self.remove_file(path)
                        continue

                    self.clean_wb(wb)
            except Exception as e:
                self.log("ERROR", f"Lỗi khi quét Excel instance: {e}")
            finally:
                try:
                    app.EnableEvents = prev_ev
                except Exception:
                    pass

    def start_guard(self, interval: float = 1.5):
        if self.is_running:
            return
        self._stop_event.clear()

        def _worker():
            if HAS_PYWIN32:
                pythoncom.CoInitialize()
            try:
                self.log("INFO", f"Đã bật bảo vệ Real-time (Target: {self.target}, chu kỳ {interval}s).")
                self.clean_startup()
                while not self._stop_event.is_set():
                    self.run_scan_once()
                    self._stop_event.wait(interval)
            finally:
                if HAS_PYWIN32:
                    pythoncom.CoUninitialize()
                self.log("INFO", "Đã dừng bảo vệ Real-time.")

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()

    def stop_guard(self):
        self._stop_event.set()


class ExcelRepairEngine:
    """Repair tools for corrupted Excel files (.xlsb, .xlsm, .xlsx)."""

    def __init__(self, log_fn: Callable[[str, str], None]):
        self.log = log_fn

    def inspect_file(self, file_path: str) -> Dict[str, object]:
        """Inspect an Excel file offline and return diagnostic info."""
        abs_path = os.path.abspath(file_path)
        if not os.path.exists(abs_path):
            raise FileNotFoundError(f"Không tìm thấy file: {abs_path}")

        ext = os.path.splitext(abs_path)[1].lower()
        info = {
            "path": abs_path,
            "ext": ext,
            "size_kb": round(os.path.getsize(abs_path) / 1024, 2),
            "is_zip": zipfile.is_zipfile(abs_path),
            "has_vba": False,
            "vba_size": 0,
            "has_calc_chain": False,
            "sheets": [],
            "hidden_sheets": [],
            "suspicious_names": [],
            "read_only": not os.access(abs_path, os.W_OK),
        }

        if info["is_zip"]:
            with zipfile.ZipFile(abs_path, "r") as zf:
                for zitem in zf.infolist():
                    low = zitem.filename.lower()
                    if low == "xl/vbaproject.bin":
                        info["has_vba"] = True
                        info["vba_size"] = zitem.file_size
                    elif low == "xl/calcchain.xml":
                        info["has_calc_chain"] = True

        if ext in (".xlsx", ".xlsm") and HAS_OPENPYXL:
            try:
                wb = openpyxl.load_workbook(abs_path, read_only=False, keep_vba=(ext == ".xlsm"))
                for sh in wb.worksheets:
                    info["sheets"].append(sh.title)
                    if sh.sheet_state != "visible":
                        info["hidden_sheets"].append(f"{sh.title} ({sh.sheet_state})")
                for dn in wb.defined_names.values():
                    if "KING" in dn.name.upper() or "AUTO_OPEN" in dn.name.upper():
                        info["suspicious_names"].append(dn.name)
                wb.close()
            except Exception as e:
                self.log("WARNING", f"openpyxl không đọc được chi tiết sheet (có thể file bị lỗi cấu trúc): {e}")
        elif ext == ".xlsb" and HAS_PYXLSB:
            try:
                with pyxlsb.open_workbook(abs_path) as wb:
                    info["sheets"] = list(wb.sheets)
            except Exception as e:
                self.log("WARNING", f"pyxlsb không đọc được chi tiết sheet: {e}")

        return info

    def _make_backup(self, abs_path: str) -> str:
        folder = os.path.dirname(abs_path)
        base, ext = os.path.splitext(os.path.basename(abs_path))
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(folder, f"{base}_BACKUP_{ts}{ext}")
        shutil.copy2(abs_path, backup_path)
        self.log("BACKUP", f"Đã sao lưu file gốc: {os.path.basename(backup_path)}")
        return backup_path

    def generate_fresh_vba_bin(self, temp_dir: str) -> Optional[bytes]:
        """Create a brand-new, uncorrupted xl/vbaProject.bin via a clean blank workbook."""
        if not HAS_PYWIN32:
            self.log("ERROR", "Thiếu pywin32 để tạo vbaProject.bin mới qua Excel COM.")
            return None

        donor_xlsb = os.path.join(temp_dir, "_donor_clean.xlsb")
        if os.path.exists(donor_xlsb):
            os.remove(donor_xlsb)

        pythoncom.CoInitialize()
        excel = None
        try:
            excel = win32com.client.DispatchEx("Excel.Application")
            excel.Visible = False
            excel.DisplayAlerts = False
            excel.EnableEvents = False
            excel.AutomationSecurity = 3  # Disable all macros

            wb = excel.Workbooks.Add()
            try:
                mod = wb.VBProject.VBComponents.Add(1)  # vbext_ct_StdModule
                mod.Name = "CleanModule"
                mod.CodeModule.AddFromString("' Clean VBA Project\n")
            except Exception:
                self.log("WARNING", "Trust access to VBA đang tắt; tạo VBA container tối thiểu.")

            wb.SaveAs(Filename=donor_xlsb, FileFormat=50)  # 50 = .xlsb
            wb.Close(SaveChanges=False)
        except Exception as e:
            self.log("ERROR", f"Không thể khởi tạo Excel COM: {e}")
        finally:
            if excel is not None:
                try:
                    excel.Quit()
                except Exception:
                    pass
            pythoncom.CoUninitialize()
            close_all_excel(self.log)

        fresh_bin = None
        if os.path.exists(donor_xlsb):
            with zipfile.ZipFile(donor_xlsb, "r") as zf:
                for name in zf.namelist():
                    if name.lower() == "xl/vbaproject.bin":
                        fresh_bin = zf.read(name)
                        break
            try:
                os.remove(donor_xlsb)
            except Exception:
                pass

        if fresh_bin:
            self.log("GENERATED", f"Đã tạo vbaProject.bin sạch mới ({len(fresh_bin)} bytes).")
        else:
            self.log("ERROR", "Không tạo được vbaProject.bin mới. Hãy bật 'Trust access to the VBA project object model' trong Excel!")
        return fresh_bin

    def replace_vba_project(self, src_path: str) -> Optional[str]:
        """Replace corrupted xl/vbaProject.bin in .xlsb / .xlsm with a fresh clean container."""
        abs_path = os.path.abspath(src_path)
        if not os.path.exists(abs_path):
            self.log("ERROR", f"Không tìm thấy file: {abs_path}")
            return None

        if not zipfile.is_zipfile(abs_path):
            self.log("ERROR", "File không phải định dạng ZIP/OOXML (.xlsb, .xlsm). Định dạng .xls cũ không hỗ trợ thay vbaProject.bin trực tiếp.")
            return None

        folder = os.path.dirname(abs_path)
        base, ext = os.path.splitext(os.path.basename(abs_path))
        rebuilt_path = os.path.join(folder, f"{base}_NEW_VBA{ext}")

        self._make_backup(abs_path)
        close_all_excel(self.log)

        fresh_vba_bytes = self.generate_fresh_vba_bin(folder)
        if not fresh_vba_bytes:
            return None

        replaced = False
        with zipfile.ZipFile(abs_path, "r") as zin, zipfile.ZipFile(rebuilt_path, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                low = item.filename.lower()
                if low == "xl/vbaproject.bin":
                    zout.writestr(item.filename, fresh_vba_bytes)
                    replaced = True
                    self.log("REPLACED", "Đã xóa xl/vbaProject.bin lỗi và nạp bản mới sạch.")
                elif low == "xl/calcchain.xml":
                    # Drop calcChain.xml so Excel rebuilds calculation chain cleanly
                    self.log("CLEANED", "Đã loại bỏ xl/calcChain.xml để Excel tự tính lại công thức.")
                else:
                    zout.writestr(item, zin.read(item.filename))

            if not replaced:
                zout.writestr("xl/vbaProject.bin", fresh_vba_bytes)
                self.log("INJECTED", "Đã thêm xl/vbaProject.bin sạch vào file.")

        self.log("SUCCESS", f"Hoàn tất! File đã sửa: {rebuilt_path}")
        return rebuilt_path

    def strip_macros_and_fix_xml(self, src_path: str) -> Optional[str]:
        """Offline repair: remove vbaProject.bin, calcChain.xml, and clean XML definedNames/macro references."""
        abs_path = os.path.abspath(src_path)
        if not os.path.exists(abs_path):
            self.log("ERROR", f"Không tìm thấy file: {abs_path}")
            return None

        if not zipfile.is_zipfile(abs_path):
            self.log("ERROR", "File không phải định dạng .xlsx / .xlsm / .xlsb.")
            return None

        folder = os.path.dirname(abs_path)
        base, ext = os.path.splitext(os.path.basename(abs_path))
        out_path = os.path.join(folder, f"{base}_REPAIRED{ext}")

        self._make_backup(abs_path)

        removed_items = []
        with zipfile.ZipFile(abs_path, "r") as zin, zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                low = item.filename.lower()
                if low in ("xl/vbaproject.bin", "xl/calcchain.xml"):
                    removed_items.append(item.filename)
                    continue

                data = zin.read(item.filename)
                if low == "xl/workbook.xml" and ext in (".xlsx", ".xlsm"):
                    data = self._clean_workbook_xml(data)

                zout.writestr(item, data)

        if removed_items:
            self.log("CLEANED", f"Đã loại bỏ khỏi archive: {', '.join(removed_items)}")
        self.log("SUCCESS", f"Đã tạo file sửa lỗi offline: {out_path}")
        return out_path

    def _clean_workbook_xml(self, xml_bytes: bytes) -> bytes:
        """Remove suspicious definedNames (KING, Auto_Open) from xl/workbook.xml."""
        try:
            root = ET.fromstring(xml_bytes)
            ns_end = root.tag.find("}")
            ns = root.tag[:ns_end + 1] if ns_end != -1 else ""
            if ns:
                ET.register_namespace("", ns[1:-1])

            dn_container = root.find(f"{ns}definedNames")
            if dn_container is not None:
                to_remove = []
                for dn in dn_container:
                    name_attr = (dn.attrib.get("name") or "").upper()
                    text_val = (dn.text or "").upper()
                    if "KING" in name_attr or "AUTO_OPEN" in name_attr or "KING" in text_val:
                        to_remove.append(dn)
                        self.log("CLEANED", f"Đã xóa DefinedName độc hại trong XML: {dn.attrib.get('name')}")
                for dn in to_remove:
                    dn_container.remove(dn)

            return ET.tostring(root, encoding="utf-8", xml_declaration=True)
        except Exception as e:
            self.log("WARNING", f"Không thể phân tích workbook.xml: {e}")
            return xml_bytes

    def unhide_all_sheets_and_clean_king(self, src_path: str, target_kw: str = "KING") -> Optional[str]:
        """For .xlsx/.xlsm: unhide all sheets, remove KING sheet & suspicious defined names."""
        if not HAS_OPENPYXL:
            self.log("ERROR", "Thiếu thư viện openpyxl.")
            return None

        abs_path = os.path.abspath(src_path)
        ext = os.path.splitext(abs_path)[1].lower()
        if ext not in (".xlsx", ".xlsm"):
            self.log("ERROR", "Chức năng mở sheet ẩn offline chỉ hỗ trợ .xlsx và .xlsm.")
            return None

        folder = os.path.dirname(abs_path)
        base, _ = os.path.splitext(os.path.basename(abs_path))
        out_path = os.path.join(folder, f"{base}_UNHIDDEN{ext}")

        self._make_backup(abs_path)

        wb = openpyxl.load_workbook(abs_path, keep_vba=(ext == ".xlsm"))
        kw = (target_kw or "KING").strip().upper()
        changed = False

        for sh in list(wb.worksheets):
            if kw and sh.title.upper() == kw and len(wb.worksheets) > 1:
                wb.remove(sh)
                self.log("CLEANED", f"Đã xóa sheet virus '{sh.title}'.")
                changed = True
            elif sh.sheet_state != "visible":
                sh.sheet_state = "visible"
                self.log("CLEANED", f"Đã hiện lại sheet ẩn: '{sh.title}'.")
                changed = True

        for name in list(wb.defined_names.keys()):
            if (kw and kw in name.upper()) or "AUTO_OPEN" in name.upper():
                del wb.defined_names[name]
                self.log("CLEANED", f"Đã xóa Defined Name: '{name}'.")
                changed = True

        wb.save(out_path)
        wb.close()
        if not changed:
            self.log("INFO", "Không thấy sheet ẩn hay tên độc hại, đã lưu bản sao sạch.")
        self.log("SUCCESS", f"Hoàn tất! File đầu ra: {out_path}")
        return out_path

    def remove_readonly_and_zone(self, src_path: str):
        """Remove read-only attribute and Windows Zone.Identifier alternate data stream."""
        abs_path = os.path.abspath(src_path)
        if not os.path.exists(abs_path):
            self.log("ERROR", f"Không tìm thấy file: {abs_path}")
            return
        try:
            os.chmod(abs_path, stat.S_IWRITE)
            self.log("CLEANED", f"Đã bỏ thuộc tính Read-Only: {os.path.basename(abs_path)}")
        except Exception as e:
            self.log("WARNING", f"Không thể bỏ Read-Only: {e}")

        zone_ads = abs_path + ":Zone.Identifier"
        if os.path.exists(zone_ads):
            try:
                os.remove(zone_ads)
                self.log("CLEANED", "Đã bỏ khóa bảo mật tải từ Internet (Zone.Identifier).")
            except Exception as e:
                self.log("WARNING", f"Không thể xóa Zone.Identifier: {e}")
