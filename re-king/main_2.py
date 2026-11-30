import os
import shutil
import time
import zipfile
from datetime import datetime
import psutil
import win32com.client

TARGET_FILE = "Tee.xlsb"

def log(lvl, msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [{lvl}] {msg}")

def close_all_excel():
    killed = 0
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if proc.info["name"] and proc.info["name"].upper() == "EXCEL.EXE":
                proc.kill()
                killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if killed:
        log("CLOSED", f"Terminated {killed} Excel process(es).")
        time.sleep(1.0)

def generate_fresh_vba_bin(temp_dir):
    """Create a brand-new, uncorrupted xl/vbaProject.bin via a clean blank workbook."""
    donor_xlsb = os.path.join(temp_dir, "_donor_clean.xlsb")
    if os.path.exists(donor_xlsb):
        os.remove(donor_xlsb)

    excel = None
    try:
        excel = win32com.client.DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        excel.EnableEvents = False
        excel.AutomationSecurity = 3  # Disable all macros

        wb = excel.Workbooks.Add()
        # Add an empty standard module so Excel generates a valid vbaProject.bin
        try:
            mod = wb.VBProject.VBComponents.Add(1)  # 1 = vbext_ct_StdModule
            mod.Name = "CleanModule"
            mod.CodeModule.AddFromString("' Clean VBA Project\n")
        except Exception:
            log("WARNING", "Trust access to VBA is off; creating minimal VBA container.")

        # FileFormat = 50 (.xlsb)
        wb.SaveAs(Filename=donor_xlsb, FileFormat=50)
        wb.Close(SaveChanges=False)
    finally:
        if excel:
            try:
                excel.Quit()
            except Exception:
                pass
        close_all_excel()

    # Extract xl/vbaProject.bin from the fresh donor workbook
    fresh_bin = None
    if os.path.exists(donor_xlsb):
        with zipfile.ZipFile(donor_xlsb, "r") as zf:
            for name in zf.namelist():
                if name.lower() == "xl/vbaproject.bin":
                    fresh_bin = zf.read(name)
                    break
        os.remove(donor_xlsb)

    if fresh_bin:
        log("GENERATED", f"Created brand-new vbaProject.bin ({len(fresh_bin)} bytes).")
    else:
        log("ERROR", "Failed to generate fresh vbaProject.bin. Ensure 'Trust access to VBA' is enabled.")
    return fresh_bin

def replace_vba_project(src_path):
    abs_path = os.path.abspath(src_path)
    if not os.path.exists(abs_path):
        log("ERROR", f"File not found: {abs_path}")
        return

    folder = os.path.dirname(abs_path)
    base, ext = os.path.splitext(os.path.basename(abs_path))
    backup_path = os.path.join(folder, f"{base}_BACKUP{ext}")
    rebuilt_path = os.path.join(folder, f"{base}_NEW_VBA{ext}")

    shutil.copy2(abs_path, backup_path)
    log("BACKUP", f"Saved backup: {os.path.basename(backup_path)}")

    fresh_vba_bytes = generate_fresh_vba_bin(folder)
    if not fresh_vba_bytes:
        return

    replaced = False
    with zipfile.ZipFile(abs_path, "r") as zin, zipfile.ZipFile(rebuilt_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            if item.filename.lower() == "xl/vbaproject.bin":
                # Delete old corrupt vbaProject.bin and write the fresh one
                zout.writestr(item.filename, fresh_vba_bytes)
                replaced = True
                log("REPLACED", "Deleted old corrupt xl/vbaProject.bin and injected fresh binary.")
            else:
                zout.writestr(item, zin.read(item.filename))

        # If original archive didn't have vbaProject.bin, append the fresh one
        if not replaced:
            zout.writestr("xl/vbaProject.bin", fresh_vba_bytes)
            log("INJECTED", "Added fresh xl/vbaProject.bin to archive.")

    log("SUCCESS", f"File ready with clean VBA container & all original sheets/styles: {rebuilt_path}")

if __name__ == "__main__":
    print("=" * 65)
    log("INFO", "VBA PROJECT REBUILDER (DELETE & REPLACE vbaProject.bin)")
    print("=" * 65)
    close_all_excel()
    replace_vba_project(TARGET_FILE)
    log("DONE", "Process finished.")
