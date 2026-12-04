"""Detection rules for the KING macro virus — pure logic, no Excel needed.

Rules use exact names only. Anything that is not a KING artefact is never
reported, so callers can act on every finding without touching other sheets,
modules or code lines.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Iterable, List, Optional

TARGET = "KING"
DROPPER_FILENAMES = frozenset({"KING.XLS", "KING.XLSM", "KING.XLSB", "KING.XLA"})

# Excel 4 era Application properties the dropper hooks (e.g. "KING.XLS!ck_files").
APP_HOOK_PROPERTIES = (
    "OnSheetActivate", "OnSheetDeactivate", "OnWindow",
    "OnDoubleClick", "OnEntry", "OnCalculate", "OnData",
)

VISIBLE = "visible"
HIDDEN = "hidden"
VERY_HIDDEN = "veryHidden"

# Excel COM XlSheetVisibility values.
_COM_VISIBILITY = {-1: VISIBLE, 0: HIDDEN, 2: VERY_HIDDEN}

# "KING.XLS!", "'KING.XLS'!", "C:\...\XLSTART\KING.XLS!" — but not "MARKING.XLS".
_DROPPER_REF = re.compile(r"(?i)(?:^|[\s'\[\\/=:])KING\.XL(?:SM|SB|S|A)\b")
_CK_FILES = re.compile(r"(?i)(?:^|[!\s'])ck_files\b")
# A formula reference to the sheet KING: "=KING!$A$1", "='KING'!A1", "=Book.xlsb!KING" not matched.
_KING_SHEET_REF = re.compile(r"(?i)(?:^|[=\s,(+\-*/&:;])'?KING'?!")


class FindingKind(str, Enum):
    KING_MODULE = "king_module"            # standard VBA module named KING
    KING_SHEET = "king_sheet"              # very hidden sheet named KING
    KING_NAME = "king_name"                # defined name pointing at the KING sheet
    DROPPER_WORKBOOK = "dropper_workbook"  # the workbook *is* KING.XLS(M/B)/KING.XLA
    APP_HOOK = "app_hook"                  # Application.OnXxx = "KING.XLS!..."


@dataclass(frozen=True)
class Finding:
    kind: FindingKind
    target: str
    detail: str = ""


@dataclass
class SheetInfo:
    name: str
    visibility: str = VISIBLE
    has_part: bool = True          # False: workbook record with no sheet part (orphan)


@dataclass
class NameInfo:
    name: str
    refers_to: Optional[str] = None


@dataclass
class ModuleInfo:
    name: str
    kind: str = "standard"         # standard | class | document | form
    status: str = "ok"             # ok | empty | missing | corrupt


@dataclass
class WorkbookSnapshot:
    name: str
    sheets: List[SheetInfo] = field(default_factory=list)
    names: List[NameInfo] = field(default_factory=list)
    modules: List[ModuleInfo] = field(default_factory=list)


def visibility_from_com(value: int) -> str:
    return _COM_VISIBILITY.get(int(value), VISIBLE)


def is_target(name: Optional[str]) -> bool:
    return (name or "").strip().casefold() == TARGET.casefold()


def is_dropper_filename(path_or_name: str) -> bool:
    return os.path.basename(path_or_name or "").upper() in DROPPER_FILENAMES


def refers_to_dropper(value: Optional[str]) -> bool:
    text = value or ""
    return bool(_DROPPER_REF.search(text) or _CK_FILES.search(text))


def refers_to_king_sheet(formula: Optional[str]) -> bool:
    return bool(_KING_SHEET_REF.search(formula or ""))


def evaluate_workbook(snap: WorkbookSnapshot) -> List[Finding]:
    """Return the KING artefacts in one workbook (empty list = clean)."""
    if is_dropper_filename(snap.name):
        return [Finding(FindingKind.DROPPER_WORKBOOK, snap.name, "workbook is the virus dropper")]

    findings: List[Finding] = []
    for m in snap.modules:
        if is_target(m.name) and m.kind == "standard":
            findings.append(Finding(FindingKind.KING_MODULE, m.name, m.status))

    king_sheets = [s for s in snap.sheets if is_target(s.name)]
    flagged_sheet = False
    for s in king_sheets:
        if s.visibility == VERY_HIDDEN:
            flagged_sheet = True
            findings.append(Finding(FindingKind.KING_SHEET, s.name,
                                    "orphan record" if not s.has_part else "very hidden"))

    # A name that points at KING is only virus-related when the KING sheet is the
    # virus' (very hidden) one, or when no KING sheet exists any more (dangling).
    if flagged_sheet or not king_sheets:
        for n in snap.names:
            if refers_to_king_sheet(n.refers_to):
                findings.append(Finding(FindingKind.KING_NAME, n.name, n.refers_to or ""))
    return findings


def evaluate_app_hooks(hooks: Dict[str, Optional[str]]) -> List[Finding]:
    return [Finding(FindingKind.APP_HOOK, prop, value or "")
            for prop, value in hooks.items() if refers_to_dropper(value)]


class XlstartAction(str, Enum):
    IGNORE = "ignore"
    REPORT = "report"          # dropper name, but content does not match: leave it, tell user
    QUARANTINE = "quarantine"  # dropper name and virus content


def xlstart_decision(filename: str, content_is_virus: bool) -> XlstartAction:
    if not is_dropper_filename(filename):
        return XlstartAction.IGNORE
    return XlstartAction.QUARANTINE if content_is_virus else XlstartAction.REPORT


def summarize(findings: Iterable[Finding]) -> str:
    labels = {
        FindingKind.KING_MODULE: "module VBA KING",
        FindingKind.KING_SHEET: "sheet ẩn KING",
        FindingKind.KING_NAME: "tên định nghĩa trỏ tới KING",
        FindingKind.DROPPER_WORKBOOK: "file phát tán KING",
        FindingKind.APP_HOOK: "hook sự kiện của virus",
    }
    seen: List[str] = []
    for f in findings:
        label = labels[f.kind]
        if label not in seen:
            seen.append(label)
    return ", ".join(seen)
