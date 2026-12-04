# RE-KING 2 — Gỡ virus macro KING khỏi Excel

> Đang viết lại từ đầu. Bản cũ (`app_core.py`, `gui.py`, `main.py`, `main_2.py`) đã bị gỡ bỏ.

## Mục tiêu

- `ReKing.exe` (PyInstaller) chạy ở khay hệ thống **khi người dùng mở**; máy không cần Python.
- Khi mở: dọn XLSTART + quét một lần mọi workbook đang mở.
- Sau đó **chỉ theo sự kiện**: `WorkbookOpen` của Excel, cửa sổ Excel mới (`SetWinEventHook`), thay đổi thư mục XLSTART (`ReadDirectoryChangesW`). Không quét định kỳ.
- Gỡ trực tiếp khi file đang mở, **không đóng file người dùng**; chỉ thông báo đã xử lý.
- Chỉ đụng tới thành phần KING (khớp tên chính xác):

| Dấu hiệu | Điều kiện |
|---|---|
| Module VBA | module chuẩn tên đúng `KING` |
| Sheet | tên đúng `KING` **và** `veryHidden` (kể cả bản ghi sheet mồ côi không có part) |
| Defined name | trỏ tới `KING!` (khi sheet KING là của virus hoặc đã mất) |
| Hook ứng dụng | `Application.OnSheetActivate`… chứa `KING.XLS!` / `!ck_files` |
| File phát tán | `KING.XLS/.XLSM/.XLSB/.XLA` |

## Tiến độ

- [x] Bước 0 — `tools/probe_excel.ps1`: kiểm chứng hành vi Excel (cần máy có Excel)
- [x] Bước 1 — lõi phân tích offline, không cần Excel:
  - `reking/vba_ole.py` — đọc OLE + nén/giải nén MS-OVBA, trạng thái module (`ok/empty/missing/corrupt`), dấu vết p-code
  - `reking/xlsb.py` — bản ghi BIFF12 của `workbook.bin` (sheet, trạng thái ẩn, relId, defined names)
  - `reking/signatures.py` — luật nhận diện (thuần logic)
  - `reking/filescan.py` + `python -m reking scan <file>`
- [x] Bước 2 — app khay (chưa kiểm chứng với Excel thật, xem bước 0):
  - `reking/live.py` — gỡ KING trong workbook đang mở qua COM, chính sách lưu
  - `reking/engine.py` — điều phối, thử lại khi Excel bận, gộp/chống lặp thông báo
  - `reking/excel_instances.py` — tìm mọi tiến trình Excel, nghe `WorkbookOpen`
  - `reking/winevents.py` — `SetWinEventHook`: biết khi cửa sổ Excel xuất hiện
  - `reking/xlstart.py` — quét/cách ly/theo dõi XLSTART (`ReadDirectoryChangesW`)
  - `reking/vbom.py` — bật AccessVBOM khi chạy, trả lại giá trị gốc khi thoát (kể cả sau crash)
  - `reking/tray.py`, `reking/app.py` — icon khay, thông báo, vòng lặp sự kiện
- [ ] Bước 3 — sửa offline khi file được nhả khóa (sheet KING mồ côi, VBA hỏng)
- [x] Bước 4 — đóng gói `ReKing.exe` (`build.ps1`)

## Dùng thử

```powershell
cd re-king
pip install pywin32
python -m reking                           # app khay (Thoát: chuột phải icon > Thoát RE-KING)
python -m reking restore-vbom              # trả AccessVBOM về giá trị gốc nếu app bị tắt đột ngột
python -m reking scan "file.xlsb"          # chỉ đọc, không sửa
python -m reking scan "file.xlsb" --json
python -m pytest
```

Mã thoát `1` = có dấu hiệu KING, `0` = sạch.

## Đóng gói ReKing.exe (máy không cần Python)

```powershell
cd re-king
powershell -ExecutionPolicy Bypass -File build.ps1
```

Kết quả: `dist\ReKing\ReKing.exe` (cả thư mục `dist\ReKing` đi cùng nhau) và `dist\ReKing-<version>.zip` để gửi cho người dùng.
Build dùng môi trường ảo riêng `.build_venv`; icon tạo bằng `tools\make_icon.py`.

Người dùng: giải nén zip → chạy `ReKing.exe` → icon khiên xanh hiện ở khay. Exe chưa ký số nên Windows SmartScreen có thể cảnh báo
("More info" → "Run anyway"), hoặc chuột phải file zip → Properties → **Unblock** trước khi giải nén.

## Bước 0 — chạy trên máy có Excel

Đóng hết Excel, rồi:

```powershell
powershell -ExecutionPolicy Bypass -File tools\probe_excel.ps1 -Sample "C:\path\file.xlsb"
```

Script chỉ làm việc trên bản sao trong `%TEMP%\reking_probe`, khóa macro, tạm đổi rồi khôi phục `AccessVBOM`. Gửi lại `%TEMP%\reking_probe\probe_report.json`.

## Chính sách lưu khi đã gỡ

RE-KING **không bao giờ tự lưu** file của người dùng (file có thể đang mở chỉ đọc, đang dùng chung, hoặc có thay đổi người dùng chưa muốn lưu). Phần KING được gỡ trong bộ nhớ, rồi nhắc người dùng:

| Tình trạng workbook | Thông báo |
|---|---|
| File bình thường | "Hãy bấm Save (Ctrl+S) để lưu bản đã gỡ." |
| Mở chỉ đọc | "Hãy Save As sang file khác để giữ bản đã gỡ." |
| File mới chưa lưu | "Hãy lưu file như bình thường." |
| `KING.XLS` (file phát tán) | Đóng không lưu, cách ly file |

Nếu người dùng đóng mà không lưu, lần mở sau RE-KING gỡ lại và nhắc lại.

Nhật ký: `%LOCALAPPDATA%\ReKing\logs\reking.log`. File cách ly: `%LOCALAPPDATA%\ReKing\quarantine\`.

## Lưu ý

File Excel thật không được commit (`.gitignore`). Test dùng file tổng hợp trong `tests/builders.py`; muốn chạy với file thật: `set REKING_SAMPLE=C:\path\copy.xlsb`.
