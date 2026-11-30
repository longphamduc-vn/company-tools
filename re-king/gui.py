import os
import queue
import threading
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, scrolledtext, ttk

from app_core import (
    DEFAULT_TARGET,
    ExcelRepairEngine,
    VirusGuardEngine,
    check_environment,
    close_all_excel,
    count_excel_processes,
    get_startup_paths,
)


LOG_COLORS = {
    "INFO": "#1f2937",
    "DETECTED": "#b45309",
    "WARNING": "#d97706",
    "ERROR": "#dc2626",
    "REMOVED": "#059669",
    "CLEANED": "#059669",
    "NEUTRALIZED": "#059669",
    "BLOCKED": "#0284c7",
    "SAVED": "#2563eb",
    "REPLACED": "#059669",
    "GENERATED": "#0284c7",
    "INJECTED": "#059669",
    "BACKUP": "#6b7280",
    "CLOSED": "#7c3aed",
    "SUCCESS": "#15803d",
}


class ReKingApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("RE-KING — Diệt Virus Macro & Sửa Lỗi Excel")
        self.root.geometry("900x680")
        self.root.minsize(800, 580)

        self.log_queue: queue.Queue = queue.Queue()
        self.guard = VirusGuardEngine(self.enqueue_log)
        self.repair = ExcelRepairEngine(self.enqueue_log)

        self._build_styles()
        self._build_ui()

        self._poll_log_queue()
        self._refresh_status()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        env = check_environment()
        missing = [k for k, v in env.items() if not v]
        if missing:
            self.enqueue_log(
                "WARNING",
                f"Thiếu thư viện: {', '.join(missing)}. Chạy 'pip install -r requirements.txt' để dùng đầy đủ tính năng.",
            )
        else:
            self.enqueue_log("INFO", "Môi trường sẵn sàng. Tất cả thư viện đã được cài đặt.")

    def _build_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Header.TLabel", font=("Segoe UI", 13, "bold"))
        style.configure("SubHeader.TLabel", font=("Segoe UI", 9))
        style.configure("Status.TLabel", font=("Segoe UI", 9, "bold"))
        style.configure("Accent.TButton", font=("Segoe UI", 9, "bold"))

    def _build_ui(self):
        # Top Header
        header = ttk.Frame(self.root, padding=(12, 10, 12, 6))
        header.pack(fill=tk.X)

        title_box = ttk.Frame(header)
        title_box.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(title_box, text="RE-KING — Công Cụ Xử Lý Virus Macro & Sửa Lỗi Excel", style="Header.TLabel").pack(anchor=tk.W)
        ttk.Label(title_box, text="Bảo vệ đa tiến trình Excel, dọn XLSTART, thay thế vbaProject.bin & sửa lỗi file", style="SubHeader.TLabel").pack(anchor=tk.W)

        status_box = ttk.Frame(header)
        status_box.pack(side=tk.RIGHT)
        self.lbl_excel_count = ttk.Label(status_box, text="Excel đang chạy: 0", style="Status.TLabel")
        self.lbl_excel_count.pack(anchor=tk.E)
        self.lbl_env_status = ttk.Label(status_box, text="Kiểm tra thư viện...", style="SubHeader.TLabel")
        self.lbl_env_status.pack(anchor=tk.E)

        # Notebook Tabs
        notebook = ttk.Notebook(self.root, padding=(10, 4))
        notebook.pack(fill=tk.BOTH, expand=False)

        tab_virus = ttk.Frame(notebook, padding=10)
        tab_repair = ttk.Frame(notebook, padding=10)
        notebook.add(tab_virus, text="  1. Diệt Virus Macro  ")
        notebook.add(tab_repair, text="  2. Sửa Lỗi File Excel  ")

        self._build_virus_tab(tab_virus)
        self._build_repair_tab(tab_repair)

        # Activity Log Panel
        log_frame = ttk.LabelFrame(self.root, text="Nhật ký hoạt động (Activity Log)", padding=8)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 10))

        log_toolbar = ttk.Frame(log_frame)
        log_toolbar.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(log_toolbar, text="Xóa nhật ký", command=self._clear_log).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(log_toolbar, text="Lưu nhật ký...", command=self._save_log).pack(side=tk.RIGHT)

        self.txt_log = scrolledtext.ScrolledText(
            log_frame,
            height=12,
            font=("Consolas", 9),
            state=tk.DISABLED,
            wrap=tk.WORD,
            background="#f9fafb",
        )
        self.txt_log.pack(fill=tk.BOTH, expand=True)
        for lvl, color in LOG_COLORS.items():
            self.txt_log.tag_config(lvl, foreground=color)

    def _build_virus_tab(self, parent: ttk.Frame):
        # Config Frame
        cfg_frame = ttk.LabelFrame(parent, text="Cấu hình nhận diện Virus", padding=8)
        cfg_frame.pack(fill=tk.X, pady=(0, 8))

        row1 = ttk.Frame(cfg_frame)
        row1.pack(fill=tk.X, pady=2)
        ttk.Label(row1, text="Từ khóa mục tiêu (Sheet/Module/File):", width=32).pack(side=tk.LEFT)
        self.var_target = tk.StringVar(value=DEFAULT_TARGET)
        ttk.Entry(row1, textvariable=self.var_target, width=25).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Label(row1, text="(Mặc định: KING -> quét KING.XLS, KING.XLSM, KING.XLSB, KING.XLA)").pack(side=tk.LEFT)

        row2 = ttk.Frame(cfg_frame)
        row2.pack(fill=tk.X, pady=2)
        ttk.Label(row2, text="Tên file bổ sung (cách nhau dấu phẩy):", width=32).pack(side=tk.LEFT)
        self.var_extra_files = tk.StringVar(value="")
        ttk.Entry(row2, textvariable=self.var_extra_files, width=50).pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Action Buttons
        btn_frame = ttk.Frame(parent)
        btn_frame.pack(fill=tk.X, pady=(0, 8))

        self.btn_toggle_guard = ttk.Button(
            btn_frame,
            text="Bật Bảo Vệ Real-time",
            style="Accent.TButton",
            command=self._toggle_guard,
        )
        self.btn_toggle_guard.pack(side=tk.LEFT, padx=(0, 6))

        ttk.Button(btn_frame, text="Quét Ngay 1 Lần", command=self._scan_once).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_frame, text="Dọn Thư Mục XLSTART", command=self._clean_startup_only).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_frame, text="Đóng Tất Cả Excel", command=self._kill_excel).pack(side=tk.RIGHT)

        # XLSTART Paths Preview
        xl_frame = ttk.LabelFrame(parent, text="Các thư mục XLSTART được giám sát", padding=6)
        xl_frame.pack(fill=tk.X)
        paths_text = "\n".join(get_startup_paths()) or "(Không tìm thấy thư mục XLSTART)"
        lbl_paths = ttk.Label(xl_frame, text=paths_text, font=("Consolas", 8), justify=tk.LEFT)
        lbl_paths.pack(anchor=tk.W)

    def _build_repair_tab(self, parent: ttk.Frame):
        # File Picker
        file_frame = ttk.LabelFrame(parent, text="Chọn file Excel cần kiểm tra / sửa lỗi", padding=8)
        file_frame.pack(fill=tk.X, pady=(0, 8))

        self.var_repair_file = tk.StringVar()
        ttk.Entry(file_frame, textvariable=self.var_repair_file).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(file_frame, text="Chọn File...", command=self._browse_repair_file).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(file_frame, text="Kiểm Tra File", command=self._inspect_file).pack(side=tk.LEFT)

        # Inspection Summary
        info_frame = ttk.LabelFrame(parent, text="Thông tin cấu trúc file", padding=8)
        info_frame.pack(fill=tk.X, pady=(0, 8))
        self.var_file_info = tk.StringVar(value="Chưa chọn file. Nhấn 'Chọn File...' và 'Kiểm Tra File' để xem chi tiết.")
        ttk.Label(info_frame, textvariable=self.var_file_info, justify=tk.LEFT, wraplength=820).pack(anchor=tk.W)

        # Repair Actions
        act_frame = ttk.LabelFrame(parent, text="Chức năng sửa lỗi (Tự động tạo file _BACKUP trước khi sửa)", padding=8)
        act_frame.pack(fill=tk.X)

        row_a = ttk.Frame(act_frame)
        row_a.pack(fill=tk.X, pady=3)
        ttk.Button(
            row_a,
            text="1. Thay thế vbaProject.bin mới (Sửa lỗi corrupt VBA)",
            command=self._run_replace_vba,
            width=48,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(row_a, text="Dành cho .xlsb / .xlsm bị hỏng VBA (Cần đóng Excel & bật Trust VBA)").pack(side=tk.LEFT)

        row_b = ttk.Frame(act_frame)
        row_b.pack(fill=tk.X, pady=3)
        ttk.Button(
            row_b,
            text="2. Xóa bỏ VBA/Macro & sửa lỗi XML (Offline)",
            command=self._run_strip_macros,
            width=48,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(row_b, text="Xóa vbaProject.bin, calcChain.xml & tên độc hại (Không cần Excel)").pack(side=tk.LEFT)

        row_c = ttk.Frame(act_frame)
        row_c.pack(fill=tk.X, pady=3)
        ttk.Button(
            row_c,
            text="3. Hiện tất cả Sheet ẩn & xóa sheet/tên KING",
            command=self._run_unhide_sheets,
            width=48,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(row_c, text="Mở khóa sheet ẩn / veryHidden trong .xlsx / .xlsm").pack(side=tk.LEFT)

        row_d = ttk.Frame(act_frame)
        row_d.pack(fill=tk.X, pady=3)
        ttk.Button(
            row_d,
            text="4. Bỏ Read-Only & mở khóa tải về (Zone.Identifier)",
            command=self._run_unblock_file,
            width=48,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(row_d, text="Khắc phục lỗi không lưu được file hoặc bị Protected View").pack(side=tk.LEFT)

    # --- Logging ---
    def enqueue_log(self, lvl: str, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_queue.put((ts, lvl, msg))

    def _poll_log_queue(self):
        try:
            while True:
                ts, lvl, msg = self.log_queue.get_nowait()
                self.txt_log.configure(state=tk.NORMAL)
                self.txt_log.insert(tk.END, f"[{ts}] [{lvl}] {msg}\n", lvl)
                self.txt_log.see(tk.END)
                self.txt_log.configure(state=tk.DISABLED)
        except queue.Empty:
            pass
        self.root.after(150, self._poll_log_queue)

    def _clear_log(self):
        self.txt_log.configure(state=tk.NORMAL)
        self.txt_log.delete("1.0", tk.END)
        self.txt_log.configure(state=tk.DISABLED)

    def _save_log(self):
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
            initialfile=f"re_king_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt",
        )
        if path:
            content = self.txt_log.get("1.0", tk.END)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            self.enqueue_log("SAVED", f"Đã lưu nhật ký: {path}")

    # --- Status Refresh ---
    def _refresh_status(self):
        cnt = count_excel_processes()
        self.lbl_excel_count.configure(text=f"Excel đang chạy: {cnt}")
        env = check_environment()
        ok_count = sum(1 for v in env.values() if v)
        self.lbl_env_status.configure(text=f"Thư viện: {ok_count}/{len(env)} sẵn sàng")

        if self.guard.is_running:
            self.btn_toggle_guard.configure(text="Dừng Bảo Vệ Real-time")
        else:
            self.btn_toggle_guard.configure(text="Bật Bảo Vệ Real-time")

        self.root.after(2000, self._refresh_status)

    # --- Virus Tab Actions ---
    def _apply_guard_config(self):
        extra = [x.strip() for x in self.var_extra_files.get().split(",") if x.strip()]
        self.guard.configure(self.var_target.get(), extra)

    def _toggle_guard(self):
        if self.guard.is_running:
            self.guard.stop_guard()
            self.btn_toggle_guard.configure(text="Bật Bảo Vệ Real-time")
        else:
            self._apply_guard_config()
            self.guard.start_guard(interval=1.5)
            self.btn_toggle_guard.configure(text="Dừng Bảo Vệ Real-time")

    def _scan_once(self):
        self._apply_guard_config()
        has_win32 = check_environment()["pywin32"]

        def _task():
            if has_win32:
                import pythoncom
                pythoncom.CoInitialize()
            try:
                self.enqueue_log("INFO", "Bắt đầu quét virus 1 lần...")
                self.guard.run_scan_once()
                self.enqueue_log("INFO", "Hoàn tất quét 1 lần.")
            finally:
                if has_win32:
                    import pythoncom
                    pythoncom.CoUninitialize()
        threading.Thread(target=_task, daemon=True).start()

    def _clean_startup_only(self):
        self._apply_guard_config()
        removed = self.guard.clean_startup()
        self.enqueue_log("INFO", f"Đã quét xong XLSTART (Đã xóa {removed} file).")

    def _kill_excel(self):
        cnt = count_excel_processes()
        if cnt == 0:
            self.enqueue_log("INFO", "Không có tiến trình EXCEL.EXE nào đang chạy.")
            return
        if messagebox.askyesno(
            "Xác nhận đóng Excel",
            f"Hiện có {cnt} tiến trình Excel đang chạy.\nĐóng cưỡng bức có thể làm mất dữ liệu chưa lưu. Tiếp tục?",
        ):
            close_all_excel(self.enqueue_log)

    # --- Repair Tab Actions ---
    def _browse_repair_file(self):
        path = filedialog.askopenfilename(
            title="Chọn file Excel",
            filetypes=[
                ("Excel Files", "*.xlsb *.xlsm *.xlsx *.xls"),
                ("All Files", "*.*"),
            ],
        )
        if path:
            self.var_repair_file.set(path)
            self._inspect_file()

    def _get_selected_repair_file(self) -> str:
        path = self.var_repair_file.get().strip()
        if not path or not os.path.exists(path):
            messagebox.showwarning("Thiếu file", "Vui lòng chọn một file Excel hợp lệ trước.")
            return ""
        return path

    def _inspect_file(self):
        path = self._get_selected_repair_file()
        if not path:
            return
        try:
            info = self.repair.inspect_file(path)
            summary = (
                f"File: {os.path.basename(info['path'])} ({info['size_kb']} KB) | "
                f"Định dạng ZIP/OOXML: {'Có' if info['is_zip'] else 'Không'} | "
                f"Read-Only: {'Có' if info['read_only'] else 'Không'}\n"
                f"VBA (vbaProject.bin): {'Có (' + str(info['vba_size']) + ' bytes)' if info['has_vba'] else 'Không'} | "
                f"calcChain.xml: {'Có' if info['has_calc_chain'] else 'Không'}\n"
                f"Sheets ({len(info['sheets'])}): {', '.join(info['sheets'][:12])}"
                + ("..." if len(info["sheets"]) > 12 else "")
            )
            if info["hidden_sheets"]:
                summary += f"\nSheet ẩn: {', '.join(info['hidden_sheets'])}"
            if info["suspicious_names"]:
                summary += f"\nDefined Names đáng ngờ: {', '.join(info['suspicious_names'])}"
            self.var_file_info.set(summary)
            self.enqueue_log("INFO", f"Đã kiểm tra file: {os.path.basename(path)}")
        except Exception as e:
            self.enqueue_log("ERROR", f"Lỗi kiểm tra file: {e}")

    def _run_replace_vba(self):
        path = self._get_selected_repair_file()
        if not path:
            return
        if not messagebox.askyesno(
            "Xác nhận",
            "Thao tác này sẽ đóng tất cả tiến trình Excel đang mở, tạo bản sao lưu và thay thế vbaProject.bin mới.\nTiếp tục?",
        ):
            return
        threading.Thread(target=lambda: self.repair.replace_vba_project(path), daemon=True).start()

    def _run_strip_macros(self):
        path = self._get_selected_repair_file()
        if not path:
            return
        threading.Thread(target=lambda: self.repair.strip_macros_and_fix_xml(path), daemon=True).start()

    def _run_unhide_sheets(self):
        path = self._get_selected_repair_file()
        if not path:
            return
        kw = self.var_target.get().strip() or DEFAULT_TARGET
        threading.Thread(target=lambda: self.repair.unhide_all_sheets_and_clean_king(path, kw), daemon=True).start()

    def _run_unblock_file(self):
        path = self._get_selected_repair_file()
        if not path:
            return
        self.repair.remove_readonly_and_zone(path)

    def _on_close(self):
        if self.guard.is_running:
            self.guard.stop_guard()
        self.root.destroy()


def main():
    root = tk.Tk()
    ReKingApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
