"""Read and write BIFF12 records (the binary parts inside .xlsb files).

Only what Excel KING Cleaner needs: the sheet list (BrtBundleSh), defined names (BrtName)
and the workbook code name (BrtWbProp) from ``xl/workbook.bin``.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Iterator, List, Optional, Tuple

BRT_NAME = 39
BRT_BEGIN_BOOK = 131
BRT_END_BOOK = 132
BRT_BEGIN_BUNDLE_SHS = 143
BRT_END_BUNDLE_SHS = 144
BRT_WB_PROP = 153
BRT_BUNDLE_SH = 156

STATE_VISIBLE = "visible"
STATE_HIDDEN = "hidden"
STATE_VERY_HIDDEN = "veryHidden"
_STATES = (STATE_VISIBLE, STATE_HIDDEN, STATE_VERY_HIDDEN)

_NULL_STRING = 0xFFFFFFFF


class XlsbFormatError(ValueError):
    """A BIFF12 stream is malformed."""


def iter_records(data: bytes) -> Iterator[Tuple[int, bytes, int]]:
    """Yield ``(record_type, payload, offset_of_record)``."""
    pos, end = 0, len(data)
    while pos < end:
        start = pos
        b = data[pos]
        pos += 1
        rtype = b & 0x7F
        if b & 0x80:
            if pos >= end:
                raise XlsbFormatError("truncated record type")
            rtype |= (data[pos] & 0x7F) << 7
            pos += 1
        size, shift = 0, 0
        for _ in range(4):
            if pos >= end:
                raise XlsbFormatError("truncated record size")
            b = data[pos]
            pos += 1
            size |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                break
        if pos + size > end:
            raise XlsbFormatError(f"record {rtype} at {start} overruns stream")
        yield rtype, data[pos:pos + size], start
        pos += size


def encode_record(rtype: int, payload: bytes = b"") -> bytes:
    if not 0 <= rtype < 1 << 14:
        raise ValueError("record type out of range")
    head = bytes([rtype]) if rtype < 0x80 else bytes([(rtype & 0x7F) | 0x80, rtype >> 7])
    size, size_bytes = len(payload), bytearray()
    if size >= 1 << 28:
        raise ValueError("record too large")
    while True:
        b = size & 0x7F
        size >>= 7
        size_bytes.append(b | (0x80 if size else 0))
        if not size:
            break
    return head + bytes(size_bytes) + payload


def read_wide_string(buf: bytes, offset: int, nullable: bool = False) -> Tuple[Optional[str], int]:
    if offset + 4 > len(buf):
        raise XlsbFormatError("truncated string length")
    n = struct.unpack_from("<I", buf, offset)[0]
    offset += 4
    if n == _NULL_STRING and nullable:
        return None, offset
    if offset + 2 * n > len(buf):
        raise XlsbFormatError("string overruns record")
    return buf[offset:offset + 2 * n].decode("utf-16le", "replace"), offset + 2 * n


def encode_wide_string(value: Optional[str]) -> bytes:
    if value is None:
        return struct.pack("<I", _NULL_STRING)
    raw = value.encode("utf-16le")
    return struct.pack("<I", len(raw) // 2) + raw


@dataclass
class SheetEntry:
    name: str
    state: str
    tab_id: int
    rel_id: Optional[str]       # None = the record points at no part
    record_offset: int = 0


@dataclass
class DefinedName:
    name: str
    flags: int
    sheet_index: int            # -1 = workbook scope; else index into the sheet list
    record_offset: int = 0

    @property
    def hidden(self) -> bool:
        return bool(self.flags & 0x1)


@dataclass
class WorkbookBin:
    sheets: List[SheetEntry] = field(default_factory=list)
    names: List[DefinedName] = field(default_factory=list)
    code_name: Optional[str] = None


def encode_bundle_sh(name: str, state: str, tab_id: int, rel_id: Optional[str]) -> bytes:
    payload = struct.pack("<II", _STATES.index(state), tab_id)
    return encode_record(BRT_BUNDLE_SH, payload + encode_wide_string(rel_id) + encode_wide_string(name))


def parse_workbook_bin(data: bytes) -> WorkbookBin:
    wb = WorkbookBin()
    for rtype, p, off in iter_records(data):
        if rtype == BRT_BUNDLE_SH:
            if len(p) < 8:
                raise XlsbFormatError("short BrtBundleSh")
            hs, tab_id = struct.unpack_from("<II", p, 0)
            rel_id, o = read_wide_string(p, 8, nullable=True)
            name, _ = read_wide_string(p, o)
            state = _STATES[hs] if hs < len(_STATES) else STATE_VISIBLE
            wb.sheets.append(SheetEntry(name or "", state, tab_id, rel_id or None, off))
        elif rtype == BRT_NAME:
            if len(p) < 9:
                raise XlsbFormatError("short BrtName")
            flags = struct.unpack_from("<I", p, 0)[0]
            itab = struct.unpack_from("<i", p, 5)[0]
            name, _ = read_wide_string(p, 9)
            wb.names.append(DefinedName(name or "", flags, itab, off))
        elif rtype == BRT_WB_PROP and len(p) >= 12:
            try:
                wb.code_name, _ = read_wide_string(p, 8)
            except XlsbFormatError:
                pass
    return wb
