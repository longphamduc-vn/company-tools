# Mail Rule Studio ✉🌳

Ứng dụng nội bộ **100% cục bộ (không dùng Cloud API / Internet / xin quyền IT)** giúp tạo, quản lý và chia sẻ bộ quy tắc phân loại email theo mô hình **Tree-as-Rule** (cây thư mục chính là cây rule), hỗ trợ trực tiếp **Microsoft Outlook Classic** (tài khoản IMAP / POP3 / Exchange + nhiều file `.pst`) và quản lý vòng đời Store theo năm.

## Tính năng chính

1. **Tree-as-Rule (Cây thư mục chính là Cây Rule)**:
   - Cấu trúc trực quan theo đúng tổ chức công việc (`team 1 → part 1 → _rule: [nguoi_1, nguoi_2]` và `part 2`).
   - Hỗ trợ linh hoạt cả **gom chung vào thư mục** (Kiểu 1) lẫn **tách thư mục con theo từng người** (Kiểu 2) trong cùng một cây.
   - Chọn nguồn mail ở cột 1: **mọi hộp thư và file PST đang mở trong Outlook**, từng thư mục (cây mở / thu gọn bằng ▸ ▾), kèm thư mục con (**Include subfolders**) hoặc **All folders** (trừ thư đã gửi). Nhiều thư mục được đọc nền, mail hiện dần. Chỉ để xem và tạo rule; không di chuyển mail.
   - Ô tìm mail nhận cả **danh sách**: ngăn cách bằng `;` hoặc `,`, hay dán thẳng một cột từ Excel. Mail khớp bất kỳ mục nào sẽ hiện; **Select all** để kéo tất cả vào thư mục.
   - Kéo-thả 1 hoặc nhiều email (hoặc file `.eml` / `.msg`) vào thư mục → **thêm ngay rule theo người gửi**. Bấm **Other conditions...** trên thông báo để đổi sang domain, tiêu đề, người nhận hoặc thư mục con, kèm số lượng mail Inbox sẽ khớp.
   - Kéo chip rule giữa các thư mục để chuyển phân công trong 1 giây; kéo thư mục để tái cấu trúc cây. Sửa cây không phải chờ Outlook: app dùng lại dữ liệu đọc gần nhất, bấm Refresh để đọc mail mới.
   - Nút **A→Z** hiển thị thư mục theo tên (1, 2, 10...). Chỉ đổi cách hiển thị; thứ tự trong YAML giữ nguyên vì nó quyết định thư mục nào thắng khi cùng mức ưu tiên.
2. **Lưu & Chia sẻ cấu hình bằng YAML 2 lớp**:
   - File YAML gọn gàng, hỗ trợ cú pháp ngắn (`- nguoi_1@company.com`, `- "@vendor.com"`) lẫn điều kiện kết hợp (`all`, `any`, `except`, `$variables`, `{{ME}}`).
   - **Export toàn bộ hoặc từng nhánh** (tự động ẩn email cá nhân thành `{{ME}}`).
   - **Import có Diff Preview** & tự tạo thư mục còn thiếu trên Store hiện tại.
   - **Đồng bộ 2 lớp**: gắn file `team-rules.yaml` dùng chung (LAN/Git/SharePoint) kết hợp `personal-rules.yaml` (`overrides`) mà không mất tùy chỉnh cá nhân khi team cập nhật.
3. **Quản lý Vòng đời File Store (`.pst`) cho Outlook Classic**:
   - Theo dõi dung lượng thực tế và sức khỏe từng file `.pst` đang gắn trong Outlook.
   - Thiết lập **mỗi năm 1 file `.pst`** (`Mail_2027_01.pst`) — tự động gợi ý & **1-Click tách thêm file mới** (`Mail_2027_02.pst`) khi file gần đầy dung lượng hoặc gặp lỗi (Emergency Failover), tự tạo/mount `.pst` Unicode, tự dựng lại 100% cây thư mục từ YAML và đổi PST đích. Sau đó bấm **Apply to Outlook** để rule trong Outlook trỏ sang file mới.
   - **Quét & Cứu từ các Store cũ**: quét cây thư mục từ file `.pst` cũ ra YAML; dùng lại làm cây thư mục rule.
   - **Tự tạo PST khi chưa có:** nếu chưa có PST đích (hoặc đích đang là hộp thư), app mở PST của năm nay nếu file đã có, còn không thì tạo mới. Thư mục mặc định là `D:\MailArchive`. Đổi thư mục hoặc tắt được trong Settings. PST đã chọn mà mất file, hoặc sang năm mới, thì app chỉ nhắc.
4. **Quản lý rule của Outlook (Apply to Outlook)**:
   - YAML là bản gốc; app ghi **một chiều** sang Outlook khi bấm **Apply to Outlook**. Outlook tự chạy rule khi có mail mới.
   - App chỉ đọc và sửa rule có tiền tố `[MRS:`. Rule bạn tự tạo trong Outlook không hiển thị và không bị sửa; rule của app được xếp phía trên.
   - Mỗi thư mục có trạng thái: đã áp dụng, chưa áp dụng, bị sửa trong Outlook, không hỗ trợ.
   - Xem trước thay đổi, sao lưu vào `data/rule-backups` (giữ 20 bản gần nhất), và không lưu gì nếu có rule không tạo được.
   - Outlook không hỗ trợ: regex, loại file đính kèm, "không có file đính kèm", đánh dấu đã đọc. Rule cũ dùng các điều kiện này **vẫn được giữ trong YAML** nhưng không chạy; tab **Preview** liệt kê chúng kèm lý do để bạn thay bằng điều kiện khác.
   - Chuyển rule sang thư mục khác chỉ đổi rule; mail đã phân loại vẫn nằm ở thư mục cũ.
   - **Match Preview** cho xem mail nào trong Inbox khớp rule nào, không di chuyển mail.
   - **Run on existing mail** nhờ Outlook chạy rule trên mail cũ; thao tác này **không hoàn tác được** trong app.
5. **Tách mail theo năm gửi (Split by Year)**:
   - Mail được xếp vào đúng thư mục theo rule của bạn; mail không khớp rule nào giữ thư mục cũ. Có thể tắt, hoặc sắp lại ngay trong một file đã tách trước đó.
   - Chỉ chạy khi bạn yêu cầu: quét, xem số mail từng năm, chọn PST đích rồi xác nhận. Có tiến độ, nút dừng và Undo.
   - Sau khi quét, app tự chọn PST có năm trong tên cho từng năm, hoặc đề xuất file mới. Mail của năm trùng với tên file nguồn vẫn ở trong file đó. Bạn vẫn đổi được từng năm.
   - Chỉ tạo file PST mới khi bạn xác nhận chuyển hoặc bấm tạo; việc này không làm đổi PST đang dùng.
   - **Mail chuyển vào PST sẽ rời máy chủ** và chỉ còn trên máy này. Hãy sao lưu các file PST.
6. **Dọn dẹp (Clean Up)**:
   - Xem số mail, dung lượng, mail cũ nhất và mới nhất của từng thư mục trong một file PST hoặc hộp thư.
   - Xóa thư mục rỗng trong các PST lưu trữ, chỉ khi bạn chọn và xác nhận. Mỗi thư mục được kiểm tra lại ngay trước khi xóa. Không xóa mail.
   - Tìm mail trùng trong một PST lưu trữ (giống Message-ID, tiêu đề và giờ gửi). Giữ lại một bản, chuyển bản thừa vào thư mục `_Cleanup` của chính file đó, có Undo. Không xóa mail.
   - Hộp thư, PST đang nhận mail, thư mục mặc định của Outlook và thư mục có trong cây rule chỉ được xem.
   - Tìm các file PST rỗng đang mở trong Outlook. Khi bạn chọn và xác nhận, app kiểm tra lại, đóng file trong Outlook rồi chuyển vào Thùng rác (Recycle Bin).
7. **Chế độ Sandbox Offline**: thử các tính năng mà không cần Outlook.

## Cách cài đặt & khởi chạy

### 1. Cài đặt thư viện
```powershell
cd mail-rule-studio
py -3.12 -m pip install -r requirements.txt
```

### 2. Chạy ứng dụng
- **Chạy thật với Outlook Classic trên Windows (dữ liệu sạch tại `data/`, KHÔNG có dữ liệu mẫu)**:
  - Kích đúp `run_app.bat` hoặc chạy:
    ```powershell
    py -3.12 main.py
    ```
- **Chạy thử chế độ Sandbox Demo (dữ liệu mẫu tách riêng tại `data_sandbox/`, không ảnh hưởng dữ liệu thật)**:
  - Kích đúp `run_demo.bat` hoặc chạy:
    ```powershell
    py -3.12 main.py --demo
    ```
- **Linux / WSL** (tự động chạy chế độ Sandbox):
  ```bash
  ./run_app.sh
  ```

Ứng dụng sẽ khởi chạy Local Web App tại `http://127.0.0.1:8765` (kèm session token bảo mật cục bộ) và tự mở trên trình duyệt.

## Chạy kiểm thử tự động
```powershell
py -3.12 -m pytest tests -v
```
