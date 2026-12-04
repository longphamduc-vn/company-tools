import os
import random
import struct

import pytest

from kingcleaner import vba_ole
from tests.builders import DOC_HEADER, build_cfb, build_vba_bin


@pytest.mark.parametrize("data", [
    b"",
    b"a",
    b"abcabcabcabcabcabc",
    b"#aaabcdefaaaaghijaaaaaklaaamnopqaaaaaaaaaaaarstuvwxyzaaa",
    b"Attribute VB_Name = \"Module1\"\r\n" * 300,      # > 1 chunk, highly repetitive
    bytes(random.Random(7).getrandbits(8) for _ in range(9000)),  # incompressible
])
def test_compress_roundtrip(data):
    out = vba_ole.decompress(vba_ole.compress(data))
    # raw (incompressible) chunks are zero-padded to 4096 bytes by the spec
    assert out[:len(data)] == data
    assert not out[len(data):].strip(b"\0")


def test_decompress_spec_vector():
    # MS-OVBA 3.2.3 example
    container = bytes.fromhex(
        "012FB000236161616263646582660070616768696A013808616B6C00306D6E6F70"
        "06710270041072737475761077787 97A003C".replace(" ", ""))
    assert vba_ole.decompress(container) == b"#aaabcdefaaaaghijaaaaaklaaamnopqaaaaaaaaaaaarstuvwxyzaaa"


def test_decompress_rejects_garbage():
    with pytest.raises(vba_ole.VbaFormatError):
        vba_ole.decompress(b"\x02abc")
    with pytest.raises(vba_ole.VbaFormatError):
        # copy token as the very first token of a chunk points before the chunk
        vba_ole.decompress(b"\x01" + struct.pack("<H", 0xB000 | 1) + b"\x01\x00\x00")


def test_cfb_reads_mini_and_regular_streams():
    big = os.urandom(10000)
    cf = vba_ole.CompoundFile(build_cfb({"A/small": b"hello", "A/big": big, "top": b""}))
    assert cf.read("A/small") == b"hello"
    assert cf.read("a/BIG") == big
    assert cf.read("top") == b""
    assert cf.is_stream("A/small") and not cf.is_stream("A")
    with pytest.raises(KeyError):
        cf.read("missing")


def test_cfb_rejects_non_ole_and_loops():
    with pytest.raises(vba_ole.VbaFormatError):
        vba_ole.CompoundFile(b"PK\x03\x04" + b"\0" * 600)
    data = bytearray(build_cfb({"s": b"x" * 5000}))
    fat_sector = struct.unpack_from("<I", data, 76)[0]
    fat_off = (fat_sector + 1) * 512
    # make sector 0 point to itself -> loop
    struct.pack_into("<I", data, fat_off, 0)
    with pytest.raises(vba_ole.VbaFormatError):
        vba_ole.CompoundFile(bytes(data)).read("s")


def test_read_vba_project_modules_and_status():
    src = DOC_HEADER.format("Module1") + "Sub Hello()\r\nEnd Sub\r\n"
    vba_bin = build_vba_bin([
        ("ThisWorkbook", "document", DOC_HEADER.format("ThisWorkbook")),
        ("Module1", "standard", src),
        ("KING", "standard", None),         # declared, stream empty
        ("Class1", "class", DOC_HEADER.format("Class1")),
    ])
    proj = vba_ole.read_vba_bin(vba_bin)
    assert [m.name for m in proj.modules] == ["ThisWorkbook", "Module1", "KING", "Class1"]
    assert proj.module("module1").source == src
    assert proj.module("Module1").status == vba_ole.MODULE_OK
    assert proj.module("KING").status == vba_ole.MODULE_EMPTY
    assert proj.module("ThisWorkbook").kind == vba_ole.KIND_DOCUMENT
    assert proj.module("Class1").kind == vba_ole.KIND_CLASS
    assert proj.pcode_markers == []


def test_pcode_markers_found_in_srp_cache():
    vba_bin = build_vba_bin(
        [("KING", "standard", None)],
        extra_streams={"VBA/__SRP_0": b"..KING.XLS!ck_files..", "VBA/__SRP_1": "auto_open".encode("utf-16le")})
    markers = vba_ole.read_vba_bin(vba_bin).pcode_markers
    assert {"ck_files", "KING.XLS", "auto_open"} <= set(markers)


def test_vba_codepage_1258_names():
    name = "Tính"   # Vietnamese module name in cp1258
    proj = vba_ole.read_vba_bin(build_vba_bin([(name, "standard", "x")], codepage=1258))
    assert proj.codepage == 1258
    assert proj.modules[0].name == name


def test_missing_module_stream():
    vba_bin = build_vba_bin([("Module1", "standard", "x")])
    cf = vba_ole.CompoundFile(vba_bin)
    # rebuild without the module stream
    streams = {p: cf.read(p) for p in cf.streams() if p != "vba/module1"}
    proj = vba_ole.read_vba_bin(build_cfb(streams))
    assert proj.modules[0].status == vba_ole.MODULE_MISSING
