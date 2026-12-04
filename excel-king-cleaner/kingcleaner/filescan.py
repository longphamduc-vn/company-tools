"""Offline (file on disk) scan: build a snapshot and evaluate KING signatures.

Reads .xlsb / .xlsm / .xlsx (ZIP) and .xls / .xla (OLE) without Excel and
without executing anything.
"""

from __future__ import annotations

import os
import re
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import List, Optional

from . import signatures as sig
from . import vba_ole, xlsb

_MAX_PART = 256 * 1024 * 1024  # refuse to inflate a single part beyond this
_NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_NS_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_REL_ID = re.compile(rb'Id="([^"]+)"')


@dataclass
class FileReport:
    path: str
    fmt: str                                   # xlsb | xlsm | xlsx | xls | unknown
    snapshot: sig.WorkbookSnapshot
    vba: Optional[vba_ole.VbaProject] = None
    vba_error: Optional[str] = None
    findings: List[sig.Finding] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    raw_markers: List[str] = field(default_factory=list)

    @property
    def content_is_virus(self) -> bool:
        """Strong evidence of the KING family, judged on content only (the file
        name is checked separately). Used to decide on XLSTART files."""
        if any(sig.is_target(m.name) and m.kind == "standard" for m in self.snapshot.modules):
            return True
        if any(sig.is_target(s.name) and s.visibility == sig.VERY_HIDDEN for s in self.snapshot.sheets):
            return True
        return bool("ck_files" in self.raw_markers or (self.vba and "ck_files" in self.vba.pcode_markers))

    @property
    def orphan_sheets(self) -> List[str]:
        return [s.name for s in self.snapshot.sheets if not s.has_part]


def _read_part(zf: zipfile.ZipFile, name: str) -> Optional[bytes]:
    for info in zf.infolist():
        if info.filename.lower() == name.lower():
            if info.file_size > _MAX_PART:
                raise ValueError(f"{name} is too large ({info.file_size} bytes)")
            return zf.read(info)
    return None


def _apply_vba(report: FileReport, data: Optional[bytes]) -> None:
    if not data:
        return
    try:
        report.vba = vba_ole.read_vba_bin(data)
    except (vba_ole.VbaFormatError, KeyError, ValueError) as exc:
        report.vba_error = str(exc) or exc.__class__.__name__
        return
    report.snapshot.modules = [
        sig.ModuleInfo(m.name, m.kind, m.status) for m in report.vba.modules]


def _scan_xlsb(zf: zipfile.ZipFile, report: FileReport) -> None:
    wb_bin = _read_part(zf, "xl/workbook.bin")
    rels = _read_part(zf, "xl/_rels/workbook.bin.rels") or b""
    rel_ids = {m.decode() for m in _REL_ID.findall(rels)}
    try:
        wb = xlsb.parse_workbook_bin(wb_bin or b"")
    except xlsb.XlsbFormatError as exc:
        report.errors.append(f"workbook.bin: {exc}")
        return
    report.snapshot.sheets = [
        sig.SheetInfo(s.name, s.state, has_part=bool(s.rel_id) and s.rel_id in rel_ids)
        for s in wb.sheets]
    # BIFF12 name formulas are binary; only names are recorded offline.
    report.snapshot.names = [sig.NameInfo(n.name) for n in wb.names]


def _scan_xml_workbook(zf: zipfile.ZipFile, report: FileReport) -> None:
    data = _read_part(zf, "xl/workbook.xml")
    rels = _read_part(zf, "xl/_rels/workbook.xml.rels") or b""
    rel_ids = {m.decode() for m in _REL_ID.findall(rels)}
    try:
        root = ET.fromstring(data or b"")
    except ET.ParseError as exc:
        report.errors.append(f"workbook.xml: {exc}")
        return
    for sh in root.iter(f"{_NS_MAIN}sheet"):
        rid = sh.get(f"{_NS_REL}id")
        report.snapshot.sheets.append(sig.SheetInfo(
            sh.get("name", ""), sh.get("state", sig.VISIBLE), has_part=bool(rid) and rid in rel_ids))
    for dn in root.iter(f"{_NS_MAIN}definedName"):
        report.snapshot.names.append(sig.NameInfo(dn.get("name", ""), "=" + (dn.text or "")))


def scan_file(path: str) -> FileReport:
    abs_path = os.path.abspath(path)
    report = FileReport(abs_path, "unknown", sig.WorkbookSnapshot(os.path.basename(abs_path)))
    with open(abs_path, "rb") as fh:
        head = fh.read(8)

    if head == vba_ole.OLE_SIGNATURE:
        report.fmt = "xls"
        with open(abs_path, "rb") as fh:
            raw = fh.read(_MAX_PART)
        # Excel 4 macro droppers keep "ck_files" in the BIFF8 Workbook stream
        if re.search(rb"(?i)ck_files", raw) or re.search(re.escape("ck_files".encode("utf-16le")), raw):
            report.raw_markers.append("ck_files")
        _apply_vba(report, raw)
    elif zipfile.is_zipfile(abs_path):
        with zipfile.ZipFile(abs_path) as zf:
            names = {n.lower() for n in zf.namelist()}
            if "xl/workbook.bin" in names:
                report.fmt = "xlsb"
                _scan_xlsb(zf, report)
            elif "xl/workbook.xml" in names:
                report.fmt = "xlsm" if "xl/vbaproject.bin" in names else "xlsx"
                _scan_xml_workbook(zf, report)
            _apply_vba(report, _read_part(zf, "xl/vbaProject.bin"))
    else:
        report.errors.append("not an Excel workbook")

    report.findings = sig.evaluate_workbook(report.snapshot)
    return report
