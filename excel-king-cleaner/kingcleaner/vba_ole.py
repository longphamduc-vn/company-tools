"""Read VBA projects statically: OLE compound files + MS-OVBA compression.

Everything here parses untrusted bytes, so every offset, length and sector
chain is bounds-checked; malformed input raises :class:`VbaFormatError`.
Nothing is ever executed.
"""

from __future__ import annotations

import codecs
import re
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


class VbaFormatError(ValueError):
    """The OLE container or the VBA project inside it is malformed."""


# --------------------------------------------------------------------------
# OLE / Compound File Binary
# --------------------------------------------------------------------------

OLE_SIGNATURE = bytes.fromhex("D0CF11E0A1B11AE1")
_MAXREGSECT = 0xFFFFFFFA
_NOSTREAM = 0xFFFFFFFF
_TYPE_STORAGE, _TYPE_STREAM, _TYPE_ROOT = 1, 2, 5


@dataclass
class _DirEntry:
    name: str
    type: int
    left: int
    right: int
    child: int
    start: int
    size: int


class CompoundFile:
    """Minimal read-only reader for OLE compound files (v3 and v4)."""

    def __init__(self, data: bytes):
        if len(data) < 512 or data[:8] != OLE_SIGNATURE:
            raise VbaFormatError("not an OLE compound file")
        self._data = data
        major = struct.unpack_from("<H", data, 26)[0]
        self._sector_size = 1 << struct.unpack_from("<H", data, 30)[0]
        self._mini_size = 1 << struct.unpack_from("<H", data, 32)[0]
        if self._sector_size not in (512, 4096) or self._mini_size != 64:
            raise VbaFormatError("unsupported sector size")
        num_fat = struct.unpack_from("<I", data, 44)[0]
        first_dir = struct.unpack_from("<I", data, 48)[0]
        self._cutoff = struct.unpack_from("<I", data, 56)[0]
        first_minifat = struct.unpack_from("<I", data, 60)[0]
        first_difat = struct.unpack_from("<I", data, 68)[0]
        num_difat = struct.unpack_from("<I", data, 72)[0]

        fat_sectors = [s for s in struct.unpack_from("<109I", data, 76) if s < _MAXREGSECT]
        per_sector = self._sector_size // 4
        sect, seen = first_difat, set()
        for _ in range(num_difat):
            if sect >= _MAXREGSECT or sect in seen:
                break
            seen.add(sect)
            entries = struct.unpack("<%dI" % per_sector, self._sector(sect))
            fat_sectors.extend(s for s in entries[:-1] if s < _MAXREGSECT)
            sect = entries[-1]
        fat_sectors = fat_sectors[:num_fat] if num_fat else fat_sectors

        self._fat: List[int] = []
        for s in fat_sectors:
            self._fat.extend(struct.unpack("<%dI" % per_sector, self._sector(s)))

        dir_bytes = self._read_chain(first_dir, self._fat, self._sector, self._sector_size)
        self._entries: List[_DirEntry] = []
        for off in range(0, len(dir_bytes) - 127, 128):
            e = dir_bytes[off:off + 128]
            name_len = struct.unpack_from("<H", e, 64)[0]
            name = e[:max(0, min(name_len, 64) - 2)].decode("utf-16le", "replace")
            left, right, child = struct.unpack_from("<III", e, 68)
            start = struct.unpack_from("<I", e, 116)[0]
            size = struct.unpack_from("<Q", e, 120)[0]
            if major == 3:
                size &= 0xFFFFFFFF
            self._entries.append(_DirEntry(name, e[66], left, right, child, start, size))
        if not self._entries or self._entries[0].type != _TYPE_ROOT:
            raise VbaFormatError("missing root directory entry")

        root = self._entries[0]
        self._ministream = b""
        self._minifat: List[int] = []
        if first_minifat < _MAXREGSECT:
            raw = self._read_chain(first_minifat, self._fat, self._sector, self._sector_size)
            self._minifat = list(struct.unpack("<%dI" % (len(raw) // 4), raw))
            if root.start < _MAXREGSECT:
                self._ministream = self._read_chain(
                    root.start, self._fat, self._sector, self._sector_size)[:root.size]

        self._paths: Dict[str, _DirEntry] = {}
        self._walk(root.child, "")

    # -- internals ---------------------------------------------------------
    def _sector(self, n: int) -> bytes:
        off = (n + 1) * self._sector_size
        if n >= _MAXREGSECT or off >= len(self._data):
            raise VbaFormatError(f"sector {n} out of range")
        return self._data[off:off + self._sector_size].ljust(self._sector_size, b"\0")

    def _mini_sector(self, n: int) -> bytes:
        off = n * self._mini_size
        if off >= len(self._ministream):
            raise VbaFormatError(f"mini sector {n} out of range")
        return self._ministream[off:off + self._mini_size]

    @staticmethod
    def _read_chain(start, table, reader, unit) -> bytes:
        out, seen, n = [], set(), start
        while n < _MAXREGSECT:
            if n in seen or n >= len(table):
                raise VbaFormatError("broken sector chain")
            seen.add(n)
            out.append(reader(n))
            n = table[n]
        return b"".join(out)

    def _walk(self, idx: int, prefix: str) -> None:
        stack, seen = [(idx, prefix)], set()
        while stack:
            i, pre = stack.pop()
            if i == _NOSTREAM or i >= len(self._entries) or i in seen:
                continue
            seen.add(i)
            e = self._entries[i]
            path = f"{pre}/{e.name}" if pre else e.name
            if e.type in (_TYPE_STORAGE, _TYPE_STREAM):
                self._paths[path.lower()] = e
            stack.append((e.left, pre))
            stack.append((e.right, pre))
            if e.type == _TYPE_STORAGE:
                stack.append((e.child, path))

    # -- public API --------------------------------------------------------
    def exists(self, path: str) -> bool:
        return path.lower() in self._paths

    def is_stream(self, path: str) -> bool:
        e = self._paths.get(path.lower())
        return e is not None and e.type == _TYPE_STREAM

    def streams(self) -> List[str]:
        return sorted(p for p, e in self._paths.items() if e.type == _TYPE_STREAM)

    def read(self, path: str) -> bytes:
        e = self._paths.get(path.lower())
        if e is None or e.type != _TYPE_STREAM:
            raise KeyError(path)
        if e.size == 0:
            return b""
        if e.size < self._cutoff:
            data = self._read_chain(e.start, self._minifat, self._mini_sector, self._mini_size)
        else:
            data = self._read_chain(e.start, self._fat, self._sector, self._sector_size)
        return data[:e.size]


# --------------------------------------------------------------------------
# MS-OVBA compression (section 2.4.1)
# --------------------------------------------------------------------------

_CHUNK = 4096


def _copy_token_masks(difference: int) -> Tuple[int, int, int]:
    bit_count = max((difference - 1).bit_length(), 4)
    length_mask = 0xFFFF >> bit_count
    return bit_count, length_mask, (~length_mask) & 0xFFFF


def decompress(container: bytes) -> bytes:
    """Decompress an MS-OVBA CompressedContainer."""
    if not container or container[0] != 0x01:
        raise VbaFormatError("bad compressed container signature")
    out = bytearray()
    pos, end = 1, len(container)
    while pos < end:
        if pos + 2 > end:
            raise VbaFormatError("truncated chunk header")
        header = struct.unpack_from("<H", container, pos)[0]
        chunk_end = min(pos + (header & 0x0FFF) + 3, end)
        compressed = header & 0x8000
        pos += 2
        chunk_start = len(out)
        if not compressed:
            out += container[pos:pos + _CHUNK]
            pos += _CHUNK
            continue
        while pos < chunk_end:
            flags = container[pos]
            pos += 1
            for bit in range(8):
                if pos >= chunk_end:
                    break
                if not flags & (1 << bit):
                    out.append(container[pos])
                    pos += 1
                    continue
                if pos + 2 > chunk_end:
                    raise VbaFormatError("truncated copy token")
                token = struct.unpack_from("<H", container, pos)[0]
                pos += 2
                difference = len(out) - chunk_start
                if difference <= 0:
                    raise VbaFormatError("copy token at chunk start")
                bit_count, length_mask, offset_mask = _copy_token_masks(difference)
                length = (token & length_mask) + 3
                offset = ((token & offset_mask) >> (16 - bit_count)) + 1
                if offset > difference:
                    raise VbaFormatError("copy token points before chunk")
                for _ in range(length):
                    out.append(out[-offset])
    return bytes(out)


def compress(data: bytes) -> bytes:
    """Compress bytes into an MS-OVBA CompressedContainer (greedy matching)."""
    out = bytearray(b"\x01")
    for cstart in range(0, len(data), _CHUNK):
        chunk = data[cstart:cstart + _CHUNK]
        body = bytearray()
        i = 0
        while i < len(chunk):
            flag_pos = len(body)
            body.append(0)
            flags = 0
            for bit in range(8):
                if i >= len(chunk):
                    break
                best_len, best_off = 0, 0
                if i > 0:
                    _, length_mask, _ = _copy_token_masks(i)
                    max_len = min(length_mask + 3, len(chunk) - i)
                    for cand in range(i - 1, -1, -1):
                        n = 0
                        while n < max_len and chunk[cand + n] == chunk[i + n]:
                            n += 1
                        if n > best_len:
                            best_len, best_off = n, i - cand
                            if n == max_len:
                                break
                if best_len >= 3:
                    bit_count, _, _ = _copy_token_masks(i)
                    token = ((best_off - 1) << (16 - bit_count)) | (best_len - 3)
                    body += struct.pack("<H", token)
                    flags |= 1 << bit
                    i += best_len
                else:
                    body.append(chunk[i])
                    i += 1
            body[flag_pos] = flags
        if len(body) + 2 <= _CHUNK + 2:
            out += struct.pack("<H", 0xB000 | (len(body) + 2 - 3))
            out += body
        else:  # incompressible: raw chunk, padded per spec
            out += struct.pack("<H", 0x3FFF)
            out += chunk.ljust(_CHUNK, b"\0")
    return bytes(out)


# --------------------------------------------------------------------------
# VBA project model
# --------------------------------------------------------------------------

MODULE_OK = "ok"
MODULE_EMPTY = "empty"        # declared in dir, but its stream holds no source
MODULE_MISSING = "missing"    # declared in dir, but the stream does not exist
MODULE_CORRUPT = "corrupt"    # source present but cannot be decompressed

KIND_STANDARD = "standard"
KIND_CLASS = "class"
KIND_DOCUMENT = "document"
KIND_FORM = "form"

# Strings that the KING.XLS family leaves in compiled p-code / SRP caches.
PCODE_MARKERS = ("ck_files", "auto_open", "KING.XLS", "OnSheetActivate")


@dataclass
class VbaModule:
    name: str
    stream_name: str
    kind: str
    status: str
    source_offset: int = 0
    stream_size: int = 0
    source: Optional[str] = None


@dataclass
class VbaProject:
    storage: str                      # "" for vbaProject.bin, "_VBA_PROJECT_CUR" for .xls
    codepage: int
    modules: List[VbaModule] = field(default_factory=list)
    project_text: str = ""
    pcode_markers: List[str] = field(default_factory=list)

    def module(self, name: str) -> Optional[VbaModule]:
        for m in self.modules:
            if m.name.lower() == name.lower():
                return m
        return None


def _codec(codepage: int) -> str:
    try:
        return codecs.lookup(f"cp{codepage}").name
    except LookupError:
        return "latin-1"


def _parse_dir(dir_bytes: bytes) -> Tuple[int, List[dict]]:
    codepage, modules, cur = 1252, [], None
    pos, end = 0, len(dir_bytes)
    while pos + 6 <= end:
        rid, size = struct.unpack_from("<HI", dir_bytes, pos)
        pos += 6
        if rid == 0x0009:        # PROJECTVERSION: Size says 4, record is 6 bytes
            size = 6
        if pos + size > end:
            raise VbaFormatError("dir record overruns stream")
        val = dir_bytes[pos:pos + size]
        pos += size
        if rid == 0x0003 and size == 2:
            codepage = struct.unpack("<H", val)[0]
        elif rid == 0x0019:
            cur = {"name_raw": val, "stream_raw": val, "offset": 0, "type": None}
            modules.append(cur)
        elif cur is not None:
            if rid == 0x0047:
                cur["name_u"] = val.decode("utf-16le", "replace")
            elif rid == 0x001A:
                cur["stream_raw"] = val
            elif rid == 0x0032:
                cur["stream_u"] = val.decode("utf-16le", "replace")
            elif rid == 0x0031 and size == 4:
                cur["offset"] = struct.unpack("<I", val)[0]
            elif rid == 0x0021:
                cur["type"] = "procedural"
            elif rid == 0x0022:
                cur["type"] = "document"
            elif rid == 0x002B:
                cur = None
        if rid == 0x0010:
            break
    return codepage, modules


def _kinds_from_project(text: str) -> Dict[str, str]:
    kinds = {}
    for line in text.splitlines():
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"')
        if key == "Module":
            kinds[val.lower()] = KIND_STANDARD
        elif key == "Class":
            kinds[val.lower()] = KIND_CLASS
        elif key == "BaseClass":
            kinds[val.lower()] = KIND_FORM
        elif key == "Document":
            kinds[val.split("/")[0].lower()] = KIND_DOCUMENT
    return kinds


def find_vba_storage(cf: CompoundFile) -> Optional[str]:
    """Return the storage prefix holding ``VBA/dir`` ("" or "_VBA_PROJECT_CUR")."""
    for prefix in ("", "_VBA_PROJECT_CUR", "Macros"):
        path = f"{prefix}/VBA/dir" if prefix else "VBA/dir"
        if cf.is_stream(path):
            return prefix
    return None


def read_vba_project(cf: CompoundFile, storage: Optional[str] = None) -> VbaProject:
    if storage is None:
        storage = find_vba_storage(cf)
        if storage is None:
            raise VbaFormatError("no VBA/dir stream")
    base = f"{storage}/" if storage else ""
    codepage, raw_modules = _parse_dir(decompress(cf.read(f"{base}VBA/dir")))
    enc = _codec(codepage)
    project_text = cf.read(f"{base}PROJECT").decode(enc, "replace") if cf.is_stream(f"{base}PROJECT") else ""
    kinds = _kinds_from_project(project_text)

    project = VbaProject(storage=storage, codepage=codepage, project_text=project_text)
    for rm in raw_modules:
        name = rm.get("name_u") or rm["name_raw"].decode(enc, "replace")
        stream_name = rm.get("stream_u") or rm["stream_raw"].decode(enc, "replace")
        kind = kinds.get(name.lower()) or (KIND_DOCUMENT if rm["type"] == "document" else KIND_STANDARD)
        mod = VbaModule(name=name, stream_name=stream_name, kind=kind, status=MODULE_MISSING,
                        source_offset=rm["offset"])
        spath = f"{base}VBA/{stream_name}"
        if cf.is_stream(spath):
            data = cf.read(spath)
            mod.stream_size = len(data)
            if mod.source_offset >= len(data):
                mod.status = MODULE_EMPTY
            else:
                try:
                    mod.source = decompress(data[mod.source_offset:]).decode(enc, "replace")
                    mod.status = MODULE_OK
                except VbaFormatError:
                    mod.status = MODULE_CORRUPT
        project.modules.append(mod)

    project.pcode_markers = scan_pcode_markers(cf, base)
    return project


def scan_pcode_markers(cf: CompoundFile, base: str = "") -> List[str]:
    """Find KING markers in compiled caches (_VBA_PROJECT, __SRP_*, module p-code)."""
    blob = b"".join(cf.read(p) for p in cf.streams() if p.startswith(f"{base}vba/".lower()))
    found = []
    for marker in PCODE_MARKERS:
        pat = re.escape(marker.encode("ascii"))
        if re.search(pat, blob, re.IGNORECASE) or re.search(
                re.escape(marker.encode("utf-16le")), blob, re.IGNORECASE):
            found.append(marker)
    return found


def read_vba_bin(data: bytes) -> VbaProject:
    """Parse a ``vbaProject.bin`` (or a whole .xls / .xla OLE file)."""
    return read_vba_project(CompoundFile(data))
