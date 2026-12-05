"""Excel Trust Center values Excel KING Cleaner changes while it runs.

* AccessVBOM ("Trust access to the VBA project object model") is turned on,
  so the KING module can be removed through COM.
* VBAWarnings is moved from 1 ("Enable all macros") to 2 ("Disable with
  notification"), so the virus cannot run when an infected file is opened
  (once it has run, VBA can no longer remove it: real Excel, 2026-12-05).
  Stricter settings (2, 3, 4) are left alone.

Originals are written to a state file first and put back when the tool exits;
a crash is undone at the next start (or with ``KingCleaner.exe restore-vbom``).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Callable, Dict, List, Optional

log = logging.getLogger(__name__)

OFFICE_ROOT = r"Software\Microsoft\Office"
POLICY_ROOT = r"Software\Policies\Microsoft\Office"
_MISSING = "missing"
ACCESS_VBOM = "AccessVBOM"
VBA_WARNINGS = "VBAWarnings"
ENABLE_ALL_MACROS = 1
DISABLE_WITH_NOTIFICATION = 2


def _winreg():
    import winreg
    return winreg


def state_file() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "KingCleaner", "vbom_state.json")


def macro_state_file() -> str:
    return os.path.join(os.path.dirname(state_file()), "macro_state.json")


def _legacy_state_file() -> str:
    """Where the tool kept its state before it was renamed from RE-KING."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "ReKing", "vbom_state.json")


def _adopt_legacy_state(state_path: str) -> None:
    legacy = _legacy_state_file()
    if os.path.exists(state_path) or not os.path.exists(legacy):
        return
    try:
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        os.replace(legacy, state_path)
        log.info("adopted AccessVBOM state left by RE-KING: %s", legacy)
    except OSError:
        pass


def excel_versions(root: str = OFFICE_ROOT) -> List[str]:
    """Office versions under HKCU that have an Excel key (e.g. ['16.0'])."""
    wr = _winreg()
    out = []
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, root) as k:
            i = 0
            while True:
                try:
                    ver = wr.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                try:
                    with wr.OpenKey(k, ver + r"\Excel"):
                        out.append(ver)
                except OSError:
                    pass
    except OSError:
        pass
    return [v for v in out if v.replace(".", "").isdigit()]


def _read(path: str, name: str = ACCESS_VBOM):
    wr = _winreg()
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, path) as k:
            return wr.QueryValueEx(k, name)[0]
    except OSError:
        return None


def policy_value(ver: str, name: str, policy_root: str = POLICY_ROOT) -> Optional[int]:
    """Value forced by group policy (HKCU first, then HKLM), or None."""
    wr = _winreg()
    for hive in (wr.HKEY_CURRENT_USER, wr.HKEY_LOCAL_MACHINE):
        try:
            with wr.OpenKey(hive, rf"{policy_root}\{ver}\Excel\Security") as k:
                return int(wr.QueryValueEx(k, name)[0])
        except (OSError, ValueError, TypeError):
            continue
    return None


def policy_blocks(ver: str, policy_root: str = POLICY_ROOT) -> bool:
    """True when a group policy forces AccessVBOM off (we cannot override it)."""
    return policy_value(ver, ACCESS_VBOM, policy_root) == 0


def _write(path: str, value, name: str = ACCESS_VBOM) -> None:
    wr = _winreg()
    if value == _MISSING or value is None:
        try:
            with wr.OpenKey(wr.HKEY_CURRENT_USER, path, 0, wr.KEY_SET_VALUE) as k:
                wr.DeleteValue(k, name)
        except OSError:
            pass
        return
    with wr.CreateKeyEx(wr.HKEY_CURRENT_USER, path, 0, wr.KEY_SET_VALUE) as k:
        wr.SetValueEx(k, name, 0, wr.REG_DWORD, int(value))


def _apply(name: str, new_value: int, root: str, state_path: str,
           should_change: Callable[[object], bool]) -> Dict[str, object]:
    """Set ``name`` to ``new_value`` where ``should_change(current)``; return {version: original}."""
    originals = load_state(state_path)       # left over from a crash: keep the true originals
    for ver in excel_versions(root):
        if ver not in originals:
            cur = _read(rf"{root}\{ver}\Excel\Security", name)
            if should_change(cur):
                originals[ver] = _MISSING if cur is None else cur
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(originals, fh)
    for ver in originals:
        _write(rf"{root}\{ver}\Excel\Security", new_value, name)
    return originals


def _undo(name: str, root: str, state_path: str) -> Dict[str, object]:
    originals = load_state(state_path)
    for ver, value in originals.items():
        _write(rf"{root}\{ver}\Excel\Security", value, name)
    try:
        os.remove(state_path)
    except OSError:
        pass
    return originals


def enable(root: str = OFFICE_ROOT, state_path: Optional[str] = None) -> Dict[str, object]:
    """Set AccessVBOM=1 for every Excel version; return {version: original}."""
    if state_path is None:
        state_path = state_file()
        _adopt_legacy_state(state_path)
    originals = _apply(ACCESS_VBOM, 1, root, state_path, lambda cur: True)
    log.info("AccessVBOM enabled for %s (originals %s)", list(originals), originals)
    return originals


def block_auto_macros(root: str = OFFICE_ROOT, state_path: Optional[str] = None,
                      policy_root: str = POLICY_ROOT) -> Dict[str, object]:
    """Move "Enable all macros" to "Disable with notification"; return {version: original}.

    Only versions set to Enable all (1) are changed. A group policy value wins
    over ours, so it is only logged.
    """
    state_path = state_path or macro_state_file()
    originals = _apply(VBA_WARNINGS, DISABLE_WITH_NOTIFICATION, root, state_path,
                       lambda cur: cur == ENABLE_ALL_MACROS)
    if originals:
        log.info("VBAWarnings set to %d for %s (originals %s)", DISABLE_WITH_NOTIFICATION, list(originals), originals)
    for ver in excel_versions(root):
        forced = policy_value(ver, VBA_WARNINGS, policy_root)
        if forced is not None:
            log.info("VBAWarnings for Excel %s is forced to %s by group policy", ver, forced)
    return originals


def restore_macros(root: str = OFFICE_ROOT, state_path: Optional[str] = None) -> None:
    originals = _undo(VBA_WARNINGS, root, state_path or macro_state_file())
    if originals:
        log.info("VBAWarnings restored: %s", originals)


def load_state(state_path: Optional[str] = None) -> Dict[str, object]:
    state_path = state_path or state_file()
    try:
        with open(state_path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def restore(root: str = OFFICE_ROOT, state_path: Optional[str] = None) -> None:
    if state_path is None:
        state_path = state_file()
        _adopt_legacy_state(state_path)
    originals = _undo(ACCESS_VBOM, root, state_path)
    if originals:
        log.info("AccessVBOM restored: %s", originals)
