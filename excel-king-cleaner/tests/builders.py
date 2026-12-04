"""Build synthetic OLE / VBA / xlsb fixtures, so tests never need real files."""

from __future__ import annotations

import io
import struct
import zipfile
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from kingcleaner import vba_ole, xlsb

_FREE, _END, _FATSECT, _NOSTREAM = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFF
SECTOR, MINI, CUTOFF = 512, 64, 4096


def build_cfb(streams: Dict[str, bytes]) -> bytes:
    """Build an OLE v3 file. Keys are paths like 'VBA/dir'; storages are implied."""
    # ---- directory tree --------------------------------------------------
    entries: List[dict] = [dict(name="Root Entry", type=5, children=[], data=b"")]
    index: Dict[str, int] = {"": 0}
    for path in sorted(streams):
        parts = path.split("/")
        parent = 0
        for depth, part in enumerate(parts):
            key = "/".join(parts[:depth + 1])
            if key not in index:
                is_stream = depth == len(parts) - 1
                entries.append(dict(name=part, type=2 if is_stream else 1, children=[],
                                    data=streams[path] if is_stream else b""))
                index[key] = len(entries) - 1
                entries[parent]["children"].append(index[key])
            parent = index[key]

    # ---- allocate data: big streams in sectors, small ones in the ministream
    sectors: List[bytes] = []
    fat: List[int] = []

    def alloc(data: bytes, unit: int, store: List[bytes], table: List[int]) -> int:
        if not data:
            return _END
        start = len(store)
        chunks = [data[i:i + unit].ljust(unit, b"\0") for i in range(0, len(data), unit)]
        for i, chunk in enumerate(chunks):
            store.append(chunk)
            table.append(start + i + 1 if i < len(chunks) - 1 else _END)
        return start

    mini_store: List[bytes] = []
    minifat: List[int] = []
    for e in entries[1:]:
        if e["type"] == 2:
            unit_store = (mini_store, minifat, MINI) if len(e["data"]) < CUTOFF else (sectors, fat, SECTOR)
            e["start"] = alloc(e["data"], unit_store[2], unit_store[0], unit_store[1])
    ministream = b"".join(mini_store)
    entries[0]["start"] = alloc(ministream, SECTOR, sectors, fat)
    entries[0]["size"] = len(ministream)
    minifat_bytes = b"".join(struct.pack("<I", x) for x in minifat)
    minifat_bytes = minifat_bytes.ljust(-(-len(minifat_bytes) // SECTOR) * SECTOR, b"\xff")
    first_minifat = alloc(minifat_bytes, SECTOR, sectors, fat) if minifat else _END

    # ---- directory entries (siblings chained through 'right') ------------
    for e in entries:
        kids = e["children"]
        e["child"] = kids[0] if kids else _NOSTREAM
        for a, b in zip(kids, kids[1:]):
            entries[a]["right"] = b
    raw_dir = bytearray()
    for e in entries:
        name = e["name"].encode("utf-16le") + b"\0\0"
        rec = bytearray(128)
        rec[:len(name)] = name
        struct.pack_into("<HBB", rec, 64, len(name), e["type"], 1)
        struct.pack_into("<III", rec, 68, e.get("left", _NOSTREAM), e.get("right", _NOSTREAM), e["child"])
        size = e.get("size", len(e["data"]))
        struct.pack_into("<IQ", rec, 116, e.get("start", _END) if size or e["type"] == 5 else _END, size)
        raw_dir += rec
    while len(raw_dir) % SECTOR:
        rec = bytearray(128)
        struct.pack_into("<III", rec, 68, _NOSTREAM, _NOSTREAM, _NOSTREAM)
        raw_dir += rec
    first_dir = alloc(bytes(raw_dir), SECTOR, sectors, fat)

    # ---- FAT sectors -----------------------------------------------------
    n_fat = 1
    while (len(fat) + n_fat) > n_fat * (SECTOR // 4):
        n_fat += 1
    fat_start = len(fat)
    fat.extend([_FATSECT] * n_fat)
    fat.extend([_FREE] * (n_fat * (SECTOR // 4) - len(fat)))
    fat_bytes = b"".join(struct.pack("<I", x) for x in fat)
    for i in range(n_fat):
        sectors.append(fat_bytes[i * SECTOR:(i + 1) * SECTOR])

    header = bytearray(512)
    header[:8] = vba_ole.OLE_SIGNATURE
    struct.pack_into("<HHHHH", header, 24, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIIIII", header, 40, 0, n_fat, first_dir, 0, CUTOFF,
                     first_minifat, len(minifat_bytes) // SECTOR if minifat else 0, _END, 0)
    difat = [fat_start + i for i in range(n_fat)] + [_FREE] * (109 - n_fat)
    struct.pack_into("<109I", header, 76, *difat)
    return bytes(header) + b"".join(sectors)


# --------------------------------------------------------------------------
# VBA project
# --------------------------------------------------------------------------

def _rec(rid: int, data: bytes = b"", size: Optional[int] = None) -> bytes:
    return struct.pack("<HI", rid, len(data) if size is None else size) + data


def build_vba_bin(modules: Sequence[Tuple[str, str, Optional[str]]],
                  codepage: int = 1252,
                  extra_streams: Optional[Dict[str, bytes]] = None,
                  pcode_size: int = 32) -> bytes:
    """modules: (name, kind, source). kind = standard | document | class.
    source=None makes the module stream empty while dir still declares an
    offset (the half-removed KING case)."""
    enc = f"cp{codepage}"
    d = bytearray()
    d += _rec(0x01, struct.pack("<I", 1)) + _rec(0x02, struct.pack("<I", 0x409))
    d += _rec(0x14, struct.pack("<I", 0x409)) + _rec(0x03, struct.pack("<H", codepage))
    d += _rec(0x04, b"VBAProject") + _rec(0x05) + _rec(0x40) + _rec(0x06) + _rec(0x3D)
    d += _rec(0x07, struct.pack("<I", 0)) + _rec(0x08, struct.pack("<I", 0))
    d += _rec(0x09, struct.pack("<IH", 1, 2), size=4)          # the 6-byte quirk
    d += _rec(0x0C) + _rec(0x3C)
    d += _rec(0x0F, struct.pack("<H", len(modules))) + _rec(0x13, struct.pack("<H", 0xFFFF))

    streams: Dict[str, bytes] = {}
    project_lines = ['ID="{00000000-0000-0000-0000-000000000000}"']
    for name, kind, source in modules:
        n = name.encode(enc)
        d += _rec(0x19, n) + _rec(0x47, name.encode("utf-16le"))
        d += _rec(0x1A, n) + _rec(0x32, name.encode("utf-16le"))
        d += _rec(0x1C) + _rec(0x48)
        d += _rec(0x31, struct.pack("<I", pcode_size))
        d += _rec(0x1E, struct.pack("<I", 0)) + _rec(0x2C, struct.pack("<H", 0xFFFF))
        d += _rec(0x22 if kind == "document" else 0x21) + _rec(0x2B)
        if source is None:
            streams[f"VBA/{name}"] = b""
        else:
            streams[f"VBA/{name}"] = b"\xcc" * pcode_size + vba_ole.compress(source.encode(enc))
        project_lines.append({"standard": f"Module={name}", "class": f"Class={name}",
                              "document": f"Document={name}/&H00000000"}[kind])
    d += _rec(0x10)
    project_lines.append('Name="VBAProject"')

    streams["VBA/dir"] = vba_ole.compress(bytes(d))
    streams["VBA/_VBA_PROJECT"] = b"\xcc\x61\xff\xff\x00\x00\x00"
    streams["PROJECT"] = ("\r\n".join(project_lines) + "\r\n").encode(enc)
    streams.update(extra_streams or {})
    return build_cfb(streams)


DOC_HEADER = 'Attribute VB_Name = "{0}"\r\nAttribute VB_Base = "0{{00020819-0000-0000-C000-000000000046}}"\r\n'


# --------------------------------------------------------------------------
# xlsb / xlsm packages
# --------------------------------------------------------------------------

def build_workbook_bin(sheets: Iterable[Tuple[str, str, Optional[str]]],
                       names: Iterable[Tuple[str, int]] = (),
                       code_name: str = "ThisWorkbook") -> bytes:
    """sheets: (name, state, rel_id or None). names: (name, sheet_index)."""
    out = bytearray(xlsb.encode_record(xlsb.BRT_BEGIN_BOOK))
    out += xlsb.encode_record(xlsb.BRT_WB_PROP, struct.pack("<II", 0x10020, 0x1E542)
                              + xlsb.encode_wide_string(code_name))
    out += xlsb.encode_record(xlsb.BRT_BEGIN_BUNDLE_SHS)
    for tab, (name, state, rel) in enumerate(sheets, start=1):
        out += xlsb.encode_bundle_sh(name, state, tab, rel)
    out += xlsb.encode_record(xlsb.BRT_END_BUNDLE_SHS)
    for name, itab in names:
        payload = struct.pack("<IBi", 0x21, 0, itab) + xlsb.encode_wide_string(name) + b"\0" * 12
        out += xlsb.encode_record(xlsb.BRT_NAME, payload)
    out += xlsb.encode_record(xlsb.BRT_END_BOOK)
    return bytes(out)


def build_xlsb(sheets: Sequence[Tuple[str, str, Optional[str]]],
               vba_bin: Optional[bytes] = None) -> bytes:
    rels = ['<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, _state, rel in sheets:
            if rel:
                target = f"worksheets/{rel}.bin"
                rels.append(f'<Relationship Id="{rel}" Type="http://schemas.openxmlformats.org/'
                            f'officeDocument/2006/relationships/worksheet" Target="{target}"/>')
                zf.writestr(f"xl/{target}", b"")
        if vba_bin is not None:
            rels.append('<Relationship Id="rIdVba" Type="http://schemas.microsoft.com/office/2006/'
                        'relationships/vbaProject" Target="vbaProject.bin"/>')
            zf.writestr("xl/vbaProject.bin", vba_bin)
        rels.append("</Relationships>")
        zf.writestr("xl/workbook.bin", build_workbook_bin(sheets))
        zf.writestr("xl/_rels/workbook.bin.rels", "".join(rels))
    return buf.getvalue()


def build_xlsm(sheets: Sequence[Tuple[str, str]], defined_names: Dict[str, str],
               vba_bin: Optional[bytes] = None) -> bytes:
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    sheet_xml = "".join(
        f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"' + (f' state="{s}"' if s != "visible" else "") + "/>"
        for i, (n, s) in enumerate(sheets, start=1))
    names_xml = "".join(f'<definedName name="{k}">{v}</definedName>' for k, v in defined_names.items())
    wb = (f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{main}" xmlns:r="{r_ns}">'
          f"<sheets>{sheet_xml}</sheets><definedNames>{names_xml}</definedNames></workbook>")
    rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="rId{i}" Type="{r_ns}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                      for i in range(1, len(sheets) + 1)) + "</Relationships>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", wb)
        zf.writestr("xl/_rels/workbook.xml.rels", rels)
        if vba_bin is not None:
            zf.writestr("xl/vbaProject.bin", vba_bin)
    return buf.getvalue()
