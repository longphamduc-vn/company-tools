# Excel KING Cleaner — Gỡ virus macro KING khỏi Excel

> Đang viết lại từ đầu. Bản cũ (`app_core.py`, `gui.py`, `main.py`, `main_2.py`) đã bị gỡ bỏ.

## Mục tiêu

- `KingCleaner.exe` (PyInstaller) chạy ở khay hệ thống **khi người dùng mở**; máy không cần Python.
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
| Workbook do virus tạo | chưa lưu lần nào (không có đường dẫn) **và** mọi sheet đều là `KING` → đóng không lưu |

Trong lúc chạy, tool đổi hai thiết lập Trust Center của Excel (HKCU) và trả lại giá trị gốc khi thoát; nếu tool bị crash
thì lần chạy sau hoặc `KingCleaner.exe restore-vbom` sẽ trả lại:

- `AccessVBOM` = 1 — cho phép gỡ module KING qua COM.
- `VBAWarnings` 1 → 2 (Enable all macros → Disable with notification) — để virus không tự chạy khi mở file: mã virus đã chạy
  thì VBA không gỡ được nữa (Excel thật, 05/12). Mức chặt hơn (2/3/4) giữ nguyên. Excel đang mở cần mở lại để áp dụng;
  file nằm trong Trusted Locations / Trusted Documents vẫn chạy macro như cũ.

Khi VBA chưa sẵn sàng, tool **không đụng gì** cho tới khi gỡ được an toàn: xóa sheet KING mà module KING còn kẹt
sẽ làm hỏng project ("Error accessing file", `80004005`).

- Hộp lỗi của virus `Run-time error '1004': Copy method of Module class failed` → tự bấm **End**, rồi quét lại.
- Hộp `An error occurred while loading 'KING'` → tự bấm **Yes**.
- VBA báo lỗi khi đọc (vd. `35012`) hoặc `Remove` không có tác dụng (VBA đang dừng sau khi bấm Debug) → thử lại thưa dần
  trong ~4 phút (mỗi workbook một chuỗi), sau đó báo người dùng bấm Reset (■) trong VBA rồi "Quét ngay".
  Tool **không** tự bấm Reset: trạng thái nút Reset đọc từ bên ngoài không đáng tin (Excel thật, 05/12).
- Hook `OnSheetActivate`/`OnSheetDeactivate` của virus được xóa mỗi lần quét, nhưng đó chỉ là **tạm chặn**: module KING còn
  thì virus tự cài lại. Vì vậy tool không báo "đã vô hiệu hóa"; chỉ báo khi module KING đã thật sự được gỡ.

## Tiến độ

- [x] Bước 0 — `tools/probe_excel.ps1`: kiểm chứng hành vi Excel (cần máy có Excel)
- [x] Bước 1 — lõi phân tích offline, không cần Excel:
  - `kingcleaner/vba_ole.py` — đọc OLE + nén/giải nén MS-OVBA, trạng thái module (`ok/empty/missing/corrupt`), dấu vết p-code
  - `kingcleaner/xlsb.py` — bản ghi BIFF12 của `workbook.bin` (sheet, trạng thái ẩn, relId, defined names)
  - `kingcleaner/signatures.py` — luật nhận diện (thuần logic)
  - `kingcleaner/filescan.py` + `python -m kingcleaner scan <file>`
- [x] Bước 2 — app khay (chưa kiểm chứng với Excel thật, xem bước 0):
  - `kingcleaner/live.py` — gỡ KING trong workbook đang mở qua COM, chính sách lưu
  - `kingcleaner/engine.py` — điều phối, thử lại khi Excel bận, gộp/chống lặp thông báo
  - `kingcleaner/excel_instances.py` — tìm mọi tiến trình Excel, nghe `WorkbookOpen`
  - `kingcleaner/winevents.py` — `SetWinEventHook`: biết khi cửa sổ Excel xuất hiện
  - `kingcleaner/xlstart.py` — quét/cách ly/theo dõi XLSTART (`ReadDirectoryChangesW`)
  - `kingcleaner/vbom.py` — bật AccessVBOM khi chạy, trả lại giá trị gốc khi thoát (kể cả sau crash)
  - `kingcleaner/tray.py`, `kingcleaner/app.py` — icon khay, thông báo, vòng lặp sự kiện
- [ ] Bước 3 — sửa offline khi file được nhả khóa (sheet KING mồ côi, VBA hỏng)
- [x] Bước 4 — đóng gói `KingCleaner.exe` (`build.ps1`)

## Dùng thử

```powershell
cd excel-king-cleaner
pip install pywin32
python -m kingcleaner                           # app khay (Thoát: chuột phải icon > Thoát Excel KING Cleaner)
python -m kingcleaner restore-vbom              # trả AccessVBOM về giá trị gốc nếu app bị tắt đột ngột
python -m kingcleaner scan "file.xlsb"          # chỉ đọc, không sửa
python -m kingcleaner scan "file.xlsb" --json
python -m pytest
```

Mã thoát `1` = có dấu hiệu KING, `0` = sạch.

## Đóng gói KingCleaner.exe (máy không cần Python)

```powershell
cd excel-king-cleaner
powershell -ExecutionPolicy Bypass -File build.ps1
```

Kết quả: một file duy nhất `dist\KingCleaner.exe` để gửi cho người dùng.
Build dùng môi trường ảo riêng `.build_venv`; icon tạo bằng `tools\make_icon.py`.

Người dùng: chạy `KingCleaner.exe` → icon khiên xanh hiện ở khay. Exe chưa ký số nên Windows SmartScreen có thể cảnh báo
("More info" → "Run anyway"), hoặc chuột phải file exe → Properties → **Unblock**.

## Bước 0 — chạy trên máy có Excel

Đóng hết Excel, rồi:

```powershell
powershell -ExecutionPolicy Bypass -File tools\probe_excel.ps1 -Sample "C:\path\file.xlsb"
```

Script chỉ làm việc trên bản sao trong `%TEMP%\kingcleaner_probe`, khóa macro, tạm đổi rồi khôi phục `AccessVBOM`. Gửi lại `%TEMP%\kingcleaner_probe\probe_report.json`.

## Chính sách lưu khi đã gỡ

Excel KING Cleaner **không bao giờ tự lưu** file của người dùng (file có thể đang mở chỉ đọc, đang dùng chung, hoặc có thay đổi người dùng chưa muốn lưu). Phần KING được gỡ trong bộ nhớ, rồi nhắc người dùng:

| Tình trạng workbook | Thông báo |
|---|---|
| File bình thường | "Hãy bấm Save (Ctrl+S) để lưu bản đã gỡ." |
| Mở chỉ đọc | "Hãy Save As sang file khác để giữ bản đã gỡ." |
| File mới chưa lưu | "Hãy lưu file như bình thường." |
| `KING.XLS` (file phát tán) | Đóng không lưu, cách ly file |

Nếu người dùng đóng mà không lưu, lần mở sau Excel KING Cleaner gỡ lại và nhắc lại.

Nhật ký: `%LOCALAPPDATA%\KingCleaner\logs\kingcleaner.log`. File cách ly: `%LOCALAPPDATA%\KingCleaner\quarantine\`.

## Lưu ý

File Excel thật không được commit (`.gitignore`). Test dùng file tổng hợp trong `tests/builders.py`; muốn chạy với file thật: `set KINGCLEANER_SAMPLE=C:\path\copy.xlsb`.

---

## 👤 Tác giả

**phamduclong04**
