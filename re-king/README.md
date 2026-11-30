# RE-KING — Công Cụ Xử Lý Virus Macro & Sửa Lỗi Excel

Công cụ chuyên dụng trên Windows giúp phát hiện, vô hiệu hóa virus macro Excel (mặc định nhắm vào họ `KING`: `KING.XLS`, `KING.XLSM`, `KING.XLSB`, `KING.XLA`), dọn dẹp thư mục khởi động `XLSTART` và sửa chữa các file Excel bị hỏng cấu trúc hoặc lỗi VBA.

---

## ✨ Tính Năng Chính

### 1. Diệt Virus Macro & Bảo Vệ Real-time
- **Bảo vệ Real-time đa tiến trình Excel**: Theo dõi các tiến trình `EXCEL.EXE` đang chạy qua COM, chặn sự kiện tự kích hoạt và vô hiệu hóa workbook phát tán virus ngay khi mở.
- **Quét ngay 1 lần**: Kiểm tra toàn bộ các cửa sổ/workbook Excel đang mở mà không cần bật chế độ chạy nền.
- **Dọn thư mục `XLSTART`**: Tự động dò tìm và xóa các file virus trong các đường dẫn `XLSTART` của người dùng và Microsoft Office.
- **Tùy biến mục tiêu nhận diện**: Cho phép thay đổi từ khóa mục tiêu (mặc định `KING`) và bổ sung danh sách tên file độc hại cần quét.
- **Đóng nhanh toàn bộ Excel**: Dừng toàn bộ tiến trình `EXCEL.EXE` đang chạy khi cần giải phóng khóa file trước khi sửa.

### 2. Sửa Lỗi File Excel (`.xlsb`, `.xlsm`, `.xlsx`)
Mọi thao tác sửa file đều tự động tạo bản sao lưu dạng `<tên_file>_BACKUP_<YYYYMMDD_HHMMSS>.<ext>` trước khi ghi đè:
1. **Kiểm tra cấu trúc file**: Phân tích file offline (dung lượng, `xl/vbaProject.bin`, `xl/calcChain.xml`, danh sách sheet, sheet bị ẩn, `defined names` đáng ngờ, trạng thái Read-Only).
2. **Thay thế `vbaProject.bin` mới**: Tạo `vbaProject.bin` sạch thông qua Excel COM để thay thế phần VBA bị hỏng trong `.xlsb` / `.xlsm` (yêu cầu đóng Excel trước và bật *Trust access to the VBA project object model*).
3. **Xóa bỏ VBA/Macro & sửa lỗi XML (Offline)**: Gỡ bỏ `vbaProject.bin`, `calcChain.xml` và các định nghĩa tên độc hại mà không cần mở Excel.
4. **Hiện tất cả Sheet ẩn & xóa sheet/tên `KING`**: Chuyển các sheet `hidden` / `veryHidden` về trạng thái hiển thị bình thường trong `.xlsx` / `.xlsm` và dọn thành phần chứa từ khóa mục tiêu.
5. **Bỏ Read-Only & mở khóa tải về (`Zone.Identifier`)**: Gỡ thuộc tính chỉ đọc và chặn Protected View đối với file tải từ Internet/mạng nội bộ.

---

## 📋 Yêu Cầu Hệ Thống

- **Hệ điều hành**: Windows
- **Python**: 3.10 trở lên (khuyến nghị 3.12)
- **Microsoft Excel**: Cần thiết cho chế độ Bảo vệ Real-time và chức năng thay thế `vbaProject.bin` qua COM.
- **Thư viện Python** (`requirements.txt`):
  - `pywin32>=306`
  - `psutil>=5.9.0`
  - `openpyxl>=3.1.0`
  - `pyxlsb>=1.0.10`

---

## 🚀 Cài Đặt & Sử Dụng

### Cài đặt thư viện
```powershell
cd re-king
pip install -r requirements.txt
```

### Chạy giao diện đồ họa (GUI - Khuyến nghị)
```powershell
python gui.py
```

### Chạy bằng dòng lệnh (CLI)
- Quét và dọn virus macro theo thời gian thực qua console:
  ```powershell
  python main.py
  ```
- Script thay thế `vbaProject.bin` cho file Excel bị lỗi VBA:
  ```powershell
  python main_2.py
  ```

---

## 🧪 Chạy Kiểm Thử (Tests)

```powershell
cd re-king
pytest test_app_core.py
```

---

## 📦 Đóng Gói Thành File Thực Thi (`.exe`)

Sử dụng `PyInstaller` trong môi trường build riêng để xuất ra file `dist\ReKing.exe` chạy độc lập không cần cài Python:

```powershell
cd re-king

python -m venv .build_venv
.\.build_venv\Scripts\python.exe -m pip install --upgrade pip
.\.build_venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller

.\.build_venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onefile --windowed --name "ReKing" gui.py
```

File sau khi build nằm tại: `re-king\dist\ReKing.exe`.

---

## 📁 Cấu Trúc Thư Mục

```text
re-king/
├── app_core.py         # Lõi xử lý: VirusGuardEngine, ExcelRepairEngine, tiện ích XLSTART & tiến trình Excel
├── gui.py              # Giao diện Tkinter (2 tab: Diệt Virus Macro & Sửa Lỗi File Excel + Activity Log)
├── main.py             # Phiên bản CLI quét & bảo vệ macro virus theo vòng lặp
├── main_2.py           # Script độc lập thay thế xl/vbaProject.bin
├── test_app_core.py    # Unit tests cho các chức năng sửa lỗi và vô hiệu hóa dropper
├── requirements.txt    # Danh sách thư viện phụ thuộc
└── README.md           # Tài liệu hướng dẫn dự án
```
