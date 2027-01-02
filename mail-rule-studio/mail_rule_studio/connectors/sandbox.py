"""Offline Sandbox connector simulating Outlook Classic (IMAP Inbox + multiple PST Stores)."""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from ..core.models import (
    ActionConfig,
    FolderStat,
    MailAttachmentInfo,
    MailDetail,
    MailHeader,
    MailMessage,
    StoreHealthInfo,
)
from ..core.outlook_rules import SandboxRulesMixin
from ..core.yaml_store import normalize_folder_path
from .base import MailConnector


def _default_demo_mails() -> list[MailMessage]:
    now = datetime.now()

    def ts(hours_ago: int) -> str:
        return (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M")

    return [
        MailMessage(
            entry_id="sb_001",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[Part 1] Cập nhật bản vẽ cơ khí Rev 3",
            sender_name="Nguyễn Văn Một (nguoi_1)",
            sender_email="nguoi_1@company.com",
            to=["nguyenvana@company.com", "team1@company.com"],
            received_at=ts(1),
            body_preview="Gửi anh bản vẽ mới nhất của cụm Part 1 để kiểm tra trước khi chốt khuôn.",
            has_attachment=True,
            attachments=["Part1_Rev3.pdf", "BOM_Part1.xlsx"],
        ),
        MailMessage(
            entry_id="sb_002",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="RE: [Part 1] Lịch test dây chuyền sáng thứ 5",
            sender_name="Trần Thị Hai (nguoi_2)",
            sender_email="nguoi_2@company.com",
            to=["nguyenvana@company.com"],
            cc=["team1@company.com"],
            received_at=ts(2),
            body_preview="Xác nhận 8h30 sáng thứ 5 anh em Part 1 tập trung tại xưởng 2.",
        ),
        MailMessage(
            entry_id="sb_003",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="Báo cáo tiến độ lắp đặt Part 2 tuần 1",
            sender_name="Lê Văn Ba (nguoi_3)",
            sender_email="nguoi_3@company.com",
            to=["nguyenvana@company.com"],
            received_at=ts(3),
            body_preview="Tiến độ Part 2 đạt 85%, còn thiếu cảm biến áp suất từ nhà cung cấp.",
            has_attachment=True,
            attachments=["Progress_Part2.xlsx"],
        ),
        MailMessage(
            entry_id="sb_004",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="Nhật ký kiểm tra riêng hạng mục Part 2",
            sender_name="Phạm Minh Bốn (nguoi_4)",
            sender_email="nguoi_4@company.com",
            to=["nguyenvana@company.com"],
            received_at=ts(4),
            body_preview="Em gửi riêng checklist nghiệm thu các điểm hàn của Part 2.",
        ),
        MailMessage(
            entry_id="sb_005",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[Part 1] Báo giá PLC S7-1500 & HMI",
            sender_name="Siemens Sales VN",
            sender_email="sales.vn@siemens.com",
            to=["nguyenvana@company.com"],
            received_at=ts(5),
            body_preview="Đính kèm bảng báo giá thiết bị tự động hóa cho gói Part 1.",
            has_attachment=True,
            attachments=["Quote_S7_1500.pdf"],
        ),
        MailMessage(
            entry_id="sb_006",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[Part 1] [Draft] Nháp báo giá chưa duyệt",
            sender_name="Siemens Sales VN",
            sender_email="sales.vn@siemens.com",
            to=["nguyenvana@company.com"],
            received_at=ts(6),
            body_preview="Bản nháp nội bộ, chưa chính thức.",
            has_attachment=True,
            attachments=["Draft_Quote.pdf"],
        ),
        MailMessage(
            entry_id="sb_007",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[ALARM] Line 2 Temp High > 85C",
            sender_name="SCADA Monitor",
            sender_email="alert@scada.local",
            to=["ops-alerts@company.com"],
            received_at=ts(7),
            body_preview="Cảnh báo nhiệt độ lò số 2 vượt ngưỡng an toàn trong 120 giây.",
        ),
        MailMessage(
            entry_id="sb_008",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[WARN] MES Sync Latency 4200ms",
            sender_name="MES Watchdog",
            sender_email="report@mes.local",
            to=["ops-alerts@company.com"],
            received_at=ts(8),
            body_preview="Độ trễ đồng bộ dữ liệu SCADA -> MES cao hơn bình thường.",
        ),
        MailMessage(
            entry_id="sb_009",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="Yêu cầu chốt kế hoạch ngân sách quý 1",
            sender_name="Trưởng phòng Kỹ thuật",
            sender_email="manager@company.com",
            to=["nguyenvana@company.com"],
            received_at=ts(9),
            body_preview="Chiều nay 15h họp nhanh chốt ngân sách bảo trì máy móc.",
        ),
        # Unmatched emails ready for Drag-and-Drop demos!
        MailMessage(
            entry_id="sb_010",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[Part 2] Xác nhận giao hàng cảm biến Omron",
            sender_name="Nguyễn Lan (Kinh doanh)",
            sender_email="lan.nguyen@omron-partner.vn",
            to=["nguyenvana@company.com"],
            received_at=ts(10),
            body_preview="Lô cảm biến cho Part 2 sẽ giao vào sáng thứ 6 tại kho B.",
            has_attachment=True,
            attachments=["DeliveryNote_042.pdf"],
        ),
        MailMessage(
            entry_id="sb_011",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[Part 2] Hóa đơn VAT lô cảm biến Omron",
            sender_name="Kế toán Omron Partner",
            sender_email="billing@omron-partner.vn",
            to=["nguyenvana@company.com"],
            received_at=ts(11),
            body_preview="Gửi hóa đơn điện tử kèm chứng từ CO/CQ.",
            has_attachment=True,
            attachments=["VAT_Invoice_042.pdf"],
        ),
        MailMessage(
            entry_id="sb_012",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[HR] Thông báo lịch khám sức khỏe định kỳ",
            sender_name="Phòng Nhân sự",
            sender_email="hr@company.com",
            to=["all-staff@company.com"],
            received_at=ts(14),
            body_preview="Lịch khám sức khỏe năm nay tổ chức vào tuần thứ 3 của tháng.",
        ),
        MailMessage(
            entry_id="sb_013",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[IT] Bảo trì máy chủ File Server cuối tuần",
            sender_name="IT Helpdesk",
            sender_email="it-support@company.com",
            to=["all-staff@company.com"],
            received_at=ts(18),
            body_preview="Hệ thống ổ mạng chung tạm ngưng từ 22h thứ 7 đến 2h sáng Chủ nhật.",
        ),
        MailMessage(
            entry_id="sb_014",
            store_id="store_imap_main",
            store_name="nguyenvana@company.com (IMAP)",
            folder_path="Inbox",
            subject="[QA] Kết quả kiểm tra độ rung trục chính",
            sender_name="Hoàng Anh (QA)",
            sender_email="anh.hoang@company.com",
            to=["nguyenvana@company.com", "team1@company.com"],
            received_at=ts(22),
            body_preview="Kết quả đo đạt chuẩn ISO 10816, đính kèm bảng số liệu chi tiết.",
            has_attachment=True,
            attachments=["Vibration_Report.xlsx"],
        ),
        # Historical emails already archived inside Active PST (Mail_2027_01)
        MailMessage(
            entry_id="pst_hist_001",
            store_id="store_pst_2027_01",
            store_name="Mail_2027_01",
            folder_path="team 1/part 1",
            subject="[Part 1] Chốt kích thước vỏ tủ tuần trước",
            sender_name="Nguyễn Văn Một (nguoi_1)",
            sender_email="nguoi_1@company.com",
            to=["nguyenvana@company.com"],
            received_at=ts(72),
            body_preview="Mail cũ của nguoi_1 đã được phân loại sẵn vào team 1/part 1 trên Mail_2027_01.",
            is_read=True,
        ),
        MailMessage(
            entry_id="pst_hist_002",
            store_id="store_pst_2027_01",
            store_name="Mail_2027_01",
            folder_path="team 1/part 1",
            subject="[Part 1] Bảng tính tải nhiệt cụm motor",
            sender_name="Nguyễn Văn Một (nguoi_1)",
            sender_email="nguoi_1@company.com",
            to=["nguyenvana@company.com"],
            received_at=ts(240),
            body_preview="Mail cũ hơn (10 ngày trước) của nguoi_1 trong team 1/part 1 — dùng test lọc theo ngày.",
            has_attachment=True,
            attachments=["Thermal_Calc.xlsx"],
            is_read=True,
        ),
        MailMessage(
            entry_id="pst_hist_003",
            store_id="store_pst_2027_01",
            store_name="Mail_2027_01",
            folder_path="team 1/part 1",
            subject="[Part 1] Biên bản họp đầu tháng",
            sender_name="Trần Thị Hai (nguoi_2)",
            sender_email="nguoi_2@company.com",
            to=["nguyenvana@company.com"],
            received_at=ts(96),
            body_preview="Mail cũ của nguoi_2 — phải ở lại team 1/part 1 khi chỉ di chuyển nguoi_1.",
            is_read=True,
        ),
        MailMessage(
            entry_id="pst_hist_004",
            store_id="store_pst_2027_01",
            store_name="Mail_2027_01",
            folder_path="team 1/part 2",
            subject="Checklist nghiệm thu Part 2 đợt 1",
            sender_name="Lê Văn Ba (nguoi_3)",
            sender_email="nguoi_3@company.com",
            to=["nguyenvana@company.com"],
            received_at=ts(120),
            body_preview="Mail cũ của nguoi_3 trong team 1/part 2.",
            is_read=True,
        ),
        # Mail from several years in one folder, to try "split by sent year"
        *(
            MailMessage(
                entry_id=f"pst_year_{i:03d}",
                store_id="store_pst_2027_01",
                store_name="Mail_2027_01",
                folder_path="02_Vendors/Automation",
                subject=subject,
                sender_name="Siemens Sales VN",
                sender_email="sales.vn@siemens.com",
                to=["nguyenvana@company.com"],
                sent_at=sent,
                received_at=received,
                body_preview="Older vendor mail.",
                is_read=True,
            )
            for i, (subject, sent, received) in enumerate(
                [
                    ("PLC quotation 2025", "2025-03-10 09:00", "2025-03-10 09:01"),
                    ("HMI delivery plan 2025", "2025-11-02 14:20", "2025-11-02 14:21"),
                    ("Happy New Year (sent 31 Dec 2025)", "2025-12-31 23:58", "2026-01-01 00:03"),
                    ("Service contract 2026", "2026-05-18 08:30", "2026-05-18 08:31"),
                    ("Mail without any date", "", ""),
                ],
                start=1,
            )
        ),
    ]


class SandboxConnector(SandboxRulesMixin, MailConnector):
    """In-memory Outlook Classic simulator with virtual IMAP inbox & multiple PST stores."""

    name = "sandbox"

    def __init__(self) -> None:
        self._mails: dict[str, MailMessage] = {m.entry_id: m for m in _default_demo_mails()}
        self._stores: dict[str, StoreHealthInfo] = {
            "nguyenvana@company.com (IMAP)": StoreHealthInfo(
                name="nguyenvana@company.com (IMAP)",
                store_id="store_imap_main",
                file_path=r"C:\Users\nguyenvana\AppData\Local\Microsoft\Outlook\nguyenvana@company.com.ost",
                store_type="imap",
                size_bytes=int(3.2 * (1024**3)),
                size_gb=3.2,
                status="ok",
                is_default=True,
            ),
            "Mail_2025_01": StoreHealthInfo(
                name="Mail_2025_01",
                store_id="store_pst_2025_01",
                file_path=r"D:\MailArchive\Mail_2025_01.pst",
                store_type="pst",
                size_bytes=int(11.4 * (1024**3)),
                size_gb=11.4,
                status="ok",
            ),
            "Mail_2026_01": StoreHealthInfo(
                name="Mail_2026_01",
                store_id="store_pst_2026_01",
                file_path=r"D:\MailArchive\Mail_2026_01.pst",
                store_type="pst",
                size_bytes=int(14.8 * (1024**3)),
                size_gb=14.8,
                status="ok",
            ),
            "Mail_2027_01": StoreHealthInfo(
                name="Mail_2027_01",
                store_id="store_pst_2027_01",
                file_path=r"D:\MailArchive\Mail_2027_01.pst",
                store_type="pst",
                size_bytes=int(13.2 * (1024**3)),
                size_gb=13.2,
                status="warning_size",
                is_active=True,
            ),
        }
        self._store_folders: dict[str, set[str]] = {
            "nguyenvana@company.com (IMAP)": {"Inbox", "Sent Items", "Drafts"},
            "Mail_2025_01": {
                "team 1",
                "team 1/part 1",
                "team 1/part 2",
                "02_Vendors",
                "02_Vendors/Automation",
                "03_HR_Admin",
            },
            "Mail_2026_01": {
                "team 1",
                "team 1/part 1",
                "team 1/part 2",
                "team 1/part 2/nguoi_4",
                "99_Alerts",
                "99_Alerts/SCADA",
                "00_VIP",
            },
            "Mail_2027_01": {
                "02_Vendors",
                "02_Vendors/Automation",
                "team 1",
                "team 1/part 1",
                "team 1/part 2",
                "team 1/part 2/nguoi_4",
                "99_Alerts",
                "99_Alerts/SCADA",
                "00_VIP",
            },
        }

    def get_status(self) -> dict[str, Any]:
        return {
            "connector": "sandbox",
            "connected": True,
            "mode_label": "Sandbox Offline (Simulated Outlook IMAP + Multiple PST Stores)",
            "outlook_installed": False,
            "stores_count": len(self._stores),
            "inbox_count": len(self.fetch_mails()),
        }

    def list_stores(self) -> list[StoreHealthInfo]:
        return [s.model_copy(deep=True) for s in self._stores.values()]

    def list_source_folders(self) -> list[dict[str, str]]:
        imap = self._stores.get("nguyenvana@company.com (IMAP)")
        return [
            {
                "store": "nguyenvana@company.com (IMAP)",
                "path": "Inbox",
                "file_path": imap.file_path if imap else "",
                "label": "nguyenvana@company.com (IMAP) / Inbox (Default)",
            },
        ]

    def fetch_mails(
        self,
        source_store: str = "",
        source_path: str = "Inbox",
        limit: int = 150,
        fallback_to_default_inbox: bool = True,
    ) -> list[MailMessage]:
        norm_path = normalize_folder_path(source_path or "Inbox").lower()
        store_exists = (not source_store) or any(
            k.lower() == source_store.lower() for k in self._stores
        )
        effective_store = source_store if store_exists else ""
        if not store_exists and not fallback_to_default_inbox:
            return []
        if not store_exists and fallback_to_default_inbox:
            default_store = next((s.name for s in self._stores.values() if s.is_default), "")
            effective_store = default_store
            norm_path = "inbox"

        results = [
            m.model_copy(deep=True)
            for m in self._mails.values()
            if normalize_folder_path(m.folder_path).lower() == norm_path
            and (
                not effective_store
                or m.store_name.lower() == effective_store.lower()
                or (norm_path == "inbox" and m.store_id == "dropped_file")
            )
        ]
        results.sort(key=lambda x: x.received_at, reverse=True)
        return results[:limit]

    def get_mail_detail(self, entry_id: str, store_id: str = "") -> MailDetail:
        m = self._mails.get(entry_id)
        if m is None:
            raise ValueError(f"Email '{entry_id}' not found.")
        atts = [MailAttachmentInfo(name=a, size_bytes=24_576) for a in m.attachments]
        body_text = m.body_preview or "(No body content)"
        body_html = f"<div style='font-family:Segoe UI,sans-serif;font-size:14px;line-height:1.5;'><p>{body_text}</p></div>"
        return MailDetail(
            entry_id=m.entry_id,
            store_id=m.store_id,
            store_name=m.store_name,
            folder_path=m.folder_path,
            subject=m.subject,
            sender_name=m.sender_name,
            sender_email=m.sender_email,
            to=list(m.to),
            cc=list(m.cc),
            received_at=m.received_at,
            body_text=body_text,
            body_html=body_html,
            has_attachment=m.has_attachment or bool(atts),
            attachments=atts,
            is_read=m.is_read,
            categories=list(m.categories),
        )

    def open_mail_in_client(self, entry_id: str, store_id: str = "") -> bool:
        return entry_id in self._mails

    def grab_selected_mails(self) -> list[MailMessage]:
        inbox = self.fetch_mails(limit=20)
        # In sandbox mode, return first 2 unmatched-style demo mails to demonstrate Grab Selected
        picks = [m for m in inbox if m.entry_id in ("sb_010", "sb_011")]
        return picks or inbox[:1]

    def list_store_folder_tree(self, store_name: str, max_depth: int = 6) -> list[str]:
        key = next((k for k in self._store_folders if k.lower() == store_name.lower()), None)
        if key is None:
            raise ValueError(f"Không tìm thấy Store '{store_name}'.")
        return sorted(p for p in self._store_folders[key] if len(p.split("/")) <= max_depth)

    def list_mail_folders(self, store_name: str) -> list[str]:
        return [p for p in self.list_store_folder_tree(store_name, max_depth=99) if p != "Drafts"]

    def list_all_folders(self, store_name: str) -> list[FolderStat]:
        return [
            FolderStat(path=p, protected="Outlook needs this folder." if p.casefold() in ("inbox", "drafts") else "")
            for p in self.list_store_folder_tree(store_name, max_depth=99)
        ]

    def measure_folder(self, store_name: str, folder: FolderStat, should_stop: Callable[[], bool]) -> None:
        headers, _ = self.iter_folder_headers(store_name, folder.path, 0, 1_000_000)
        dates = sorted(h.received_at for h in headers if h.received_at)
        folder.items, folder.size_bytes = len(headers), sum(h.size_bytes for h in headers)
        folder.oldest, folder.newest = (dates[0], dates[-1]) if dates else ("", "")

    def remove_empty_folder(self, store_name: str, folder: FolderStat) -> None:
        name = next(n for n in self._store_folders if n.lower() == store_name.strip().lower())
        inside = f"{folder.path}/".casefold()
        if any(p.casefold().startswith(inside) for p in self._store_folders[name]):
            raise ValueError("The folder has subfolders.")
        if self.iter_folder_headers(store_name, folder.path, 0, 1)[0]:
            raise ValueError("The folder is no longer empty.")
        self._store_folders[name].discard(folder.path)

    def find_store_use(self, store_name: str, should_stop: Callable[[], bool]) -> str:
        used = next((m for m in self._mails.values() if m.store_name.lower() == store_name.lower()), None)
        return f"It holds items in '{used.folder_path}'." if used else ""

    def detach_empty_store(self, store_name: str) -> None:
        name = next(n for n in self._stores if n.lower() == store_name.lower())
        if use := self.find_store_use(name, lambda: False):
            raise ValueError(use)
        del self._stores[name]
        self._store_folders.pop(name, None)

    def recycle_store_file(self, file_path: str) -> None:
        pass  # the sample paths may exist for real on this computer, so the disk is never touched here

    def mail_is_in_folder(self, entry_id: str, store_id: str, folder: FolderStat) -> bool:
        mail = self._mails.get(entry_id)
        return mail is not None and mail.store_id == store_id and mail.folder_path.casefold() == folder.path.casefold()

    def iter_folder_headers(
        self, store_name: str, folder_path: str, start: int, count: int
    ) -> tuple[list[MailHeader], bool]:
        wanted = (store_name.strip().lower(), normalize_folder_path(folder_path).lower())
        rows = [
            m
            for m in list(self._mails.values())
            if (m.store_name.strip().lower(), normalize_folder_path(m.folder_path).lower()) == wanted
        ]
        headers = [
            MailHeader(
                entry_id=m.entry_id,
                store_id=m.store_id,
                store_name=m.store_name,
                folder_path=m.folder_path,
                subject=m.subject,
                sender_email=m.sender_email,
                sent_at=m.sent_at,
                received_at=m.received_at,
                size_bytes=24_576,
                message_id=m.headers.get("Message-ID", ""),
                sender_name=m.sender_name,
                has_attachment=m.has_attachment,
            )
            for m in rows[start : start + count]
        ]
        return headers, start + count < len(rows)

    def simulate_store_error(self, store_name: str, corrupted: bool = True) -> StoreHealthInfo:
        key = next((k for k in self._stores if k.lower() == store_name.lower()), None)
        if key is None:
            raise ValueError(f"Store '{store_name}' not found.")
        store = self._stores[key]
        if corrupted:
            store.status = "error"
            store.error_message = f"Simulated read/write failure on '{store.file_path}' (PST may be corrupted)."
        else:
            store.status = "ok"
            store.error_message = None
        return store.model_copy(deep=True)

    def create_and_mount_store(self, display_name: str, file_path: str) -> StoreHealthInfo:
        if display_name in self._stores:
            return self._stores[display_name].model_copy(deep=True)
        new_store = StoreHealthInfo(
            name=display_name,
            store_id=f"store_pst_{uuid.uuid4().hex[:8]}",
            file_path=file_path,
            store_type="pst",
            size_bytes=262_144,  # 256 KB empty Unicode PST
            size_gb=0.0,
            status="ok",
        )
        self._stores[display_name] = new_store
        self._store_folders[display_name] = set()
        return new_store.model_copy(deep=True)

    def ensure_folder_path(self, store_name: str, folder_path: str, root_subfolder: str = "") -> str:
        key = next((k for k in self._stores if k.lower() == store_name.lower()), None)
        if key is None:
            raise ValueError(f"Store '{store_name}' chưa được mount.")
        if self._stores[key].status == "error":
            raise RuntimeError(
                f"Không thể ghi vào Store '{key}' vì đang báo lỗi: {self._stores[key].error_message}"
            )
        full = normalize_folder_path(f"{root_subfolder}/{folder_path}" if root_subfolder else folder_path)
        parts = full.split("/")
        folders = self._store_folders.setdefault(key, set())
        acc = []
        for part in parts:
            acc.append(part)
            folders.add("/".join(acc))
        return full

    def move_mail(
        self,
        mail: MailMessage,
        target_store_name: str,
        target_folder_path: str,
        actions: ActionConfig,
        root_subfolder: str = "",
    ) -> tuple[str, str, str]:
        resolved = self.ensure_folder_path(target_store_name, target_folder_path, root_subfolder=root_subfolder)
        target_store = next(s for k, s in self._stores.items() if k.lower() == target_store_name.lower())

        stored = self._mails.get(mail.entry_id)
        if stored is None:
            raise ValueError(f"Không tìm thấy email '{mail.entry_id}'.")

        working = copy.deepcopy(stored) if actions.copy_instead else stored
        if actions.mark_read:
            working.is_read = True
        if actions.category and actions.category not in working.categories:
            working.categories.append(actions.category)

        # Simulate Outlook generating a new EntryID when moving across stores (OST -> PST)
        new_eid = f"pst_{uuid.uuid4().hex[:10]}"
        if not actions.copy_instead:
            del self._mails[mail.entry_id]
        working.entry_id = new_eid
        working.store_id = target_store.store_id
        working.store_name = target_store.name
        working.folder_path = resolved
        self._mails[new_eid] = working
        return new_eid, target_store.store_id, resolved

    def undo_move(
        self,
        new_entry_id: str,
        new_store_id: str,
        old_store_id: str,
        old_folder_path: str,
    ) -> bool:
        mail = self._mails.get(new_entry_id)
        if mail is None:
            return False
        orig_store = next((s for s in self._stores.values() if s.store_id == old_store_id), None)
        if orig_store is None and old_store_id != "dropped_file":
            return False
        mail.store_id = old_store_id
        mail.store_name = orig_store.name if orig_store else "nguyenvana@company.com (IMAP)"
        mail.folder_path = normalize_folder_path(old_folder_path) or "Inbox"
        return True

    def delete_copied_mail(self, entry_id: str, store_id: str) -> bool:
        return self._mails.pop(entry_id, None) is not None

    def add_dropped_mail(self, mail: MailMessage) -> MailMessage:
        mail.folder_path = "Inbox"
        self._mails[mail.entry_id] = mail
        return mail

    def reset_demo_inbox(self) -> None:
        self._mails = {m.entry_id: m for m in _default_demo_mails()}
