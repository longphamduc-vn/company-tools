"""Parse dropped .eml and .msg email files into MailMessage models."""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import tempfile
from datetime import datetime
from pathlib import Path

from ..core.models import MailMessage


def parse_eml_bytes(raw_bytes: bytes, filename: str = "dropped.eml") -> MailMessage:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    sender_name, sender_email = email.utils.parseaddr(str(msg.get("From", "")))
    to_addrs = [addr for _, addr in email.utils.getaddresses(msg.get_all("To", [])) if addr]
    cc_addrs = [addr for _, addr in email.utils.getaddresses(msg.get_all("Cc", [])) if addr]
    subject = str(msg.get("Subject", "(Không tiêu đề)"))
    date_str = str(msg.get("Date", "")) or datetime.now().isoformat(timespec="seconds")

    attachments: list[str] = []
    body_text = ""
    if msg.is_multipart():
        for part in msg.walk():
            disp = part.get_content_disposition()
            fname = part.get_filename()
            if fname:
                attachments.append(fname)
            elif disp != "attachment" and part.get_content_type() == "text/plain" and not body_text:
                try:
                    body_text = str(part.get_content() or "")
                except Exception:
                    pass
    else:
        try:
            body_text = str(msg.get_content() or "")
        except Exception:
            body_text = ""

    headers = {k: str(v) for k, v in list(msg.items())[:25]}
    eid = "eml_" + hashlib.sha1(raw_bytes[:2048] + filename.encode("utf-8")).hexdigest()[:12]
    return MailMessage(
        entry_id=eid,
        store_id="dropped_file",
        store_name="Dropped Files",
        folder_path="Inbox",
        subject=subject,
        sender_name=sender_name or sender_email,
        sender_email=sender_email.lower(),
        to=[a.lower() for a in to_addrs],
        cc=[a.lower() for a in cc_addrs],
        received_at=date_str,
        body_preview=body_text[:400].strip(),
        body_text=body_text,
        has_attachment=bool(attachments),
        attachments=attachments,
        headers=headers,
    )


def parse_msg_bytes(raw_bytes: bytes, filename: str = "dropped.msg") -> MailMessage:
    try:
        import extract_msg  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Để đọc file .msg của Outlook, hãy cài thêm thư viện 'extract-msg' (pip install extract-msg)."
        ) from exc

    with tempfile.NamedTemporaryFile(suffix=".msg", delete=False) as tmp:
        tmp.write(raw_bytes)
        tmp_path = Path(tmp.name)

    try:
        m = extract_msg.Message(str(tmp_path))
        try:
            sender_name, sender_email = email.utils.parseaddr(str(m.sender or ""))
            if not sender_email and getattr(m, "senderEmail", None):
                sender_email = str(m.senderEmail)
            to_list = [a for _, a in email.utils.getaddresses([str(m.to or "")]) if a]
            cc_list = [a for _, a in email.utils.getaddresses([str(m.cc or "")]) if a]
            attachments = [
                str(getattr(att, "longFilename", None) or getattr(att, "shortFilename", None) or "attachment")
                for att in (m.attachments or [])
            ]
            eid = "msg_" + hashlib.sha1(raw_bytes[:2048] + filename.encode("utf-8")).hexdigest()[:12]
            return MailMessage(
                entry_id=eid,
                store_id="dropped_file",
                store_name="Dropped Files",
                folder_path="Inbox",
                subject=str(m.subject or "(Không tiêu đề)"),
                sender_name=sender_name or sender_email,
                sender_email=sender_email.lower(),
                to=[a.lower() for a in to_list],
                cc=[a.lower() for a in cc_list],
                received_at=str(m.date or datetime.now().isoformat(timespec="seconds")),
                body_preview=str(m.body or "")[:400].strip(),
                body_text=str(m.body or ""),
                has_attachment=bool(attachments),
                attachments=attachments,
            )
        finally:
            m.close()
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def parse_mail_file(filename: str, raw_bytes: bytes) -> MailMessage:
    low = filename.lower()
    if low.endswith(".msg"):
        return parse_msg_bytes(raw_bytes, filename)
    return parse_eml_bytes(raw_bytes, filename)
