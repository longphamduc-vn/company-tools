"""'Trust access to the VBA project object model' (AccessVBOM) for Excel.

Excel KING Cleaner turns it on while it runs and puts the original value back when it
exits. Originals are written to a state file first, so a crash is undone at
the next start (or with ``KingCleaner.exe --restore-vbom``).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Dict, List, Optional

log = logging.getLogger(__name__)

OFFICE_ROOT = r"Software\Microsoft\Office"
POLICY_ROOT = r"Software\Policies\Microsoft\Office"
_MISSING = "missing"


def _winreg():
    import winreg
    return winreg


def state_file() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "KingCleaner", "vbom_state.json")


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


def _read(path: str):
    wr = _winreg()
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, path) as k:
            return wr.QueryValueEx(k, "AccessVBOM")[0]
    except OSError:
        return None


def policy_blocks(ver: str, policy_root: str = POLICY_ROOT) -> bool:
    """True when a group policy forces AccessVBOM off (we cannot override it)."""
    wr = _winreg()
    for hive in (wr.HKEY_CURRENT_USER, wr.HKEY_LOCAL_MACHINE):
        try:
            with wr.OpenKey(hive, rf"{policy_root}\{ver}\Excel\Security") as k:
                if wr.QueryValueEx(k, "AccessVBOM")[0] == 0:
                    return True
        except OSError:
            continue
    return False


def _write(path: str, value) -> None:
    wr = _winreg()
    if value == _MISSING or value is None:
        try:
            with wr.OpenKey(wr.HKEY_CURRENT_USER, path, 0, wr.KEY_SET_VALUE) as k:
                wr.DeleteValue(k, "AccessVBOM")
        except OSError:
            pass
        return
    with wr.CreateKeyEx(wr.HKEY_CURRENT_USER, path, 0, wr.KEY_SET_VALUE) as k:
        wr.SetValueEx(k, "AccessVBOM", 0, wr.REG_DWORD, int(value))


def enable(root: str = OFFICE_ROOT, state_path: Optional[str] = None) -> Dict[str, object]:
    """Set AccessVBOM=1 for every Excel version; return {version: original}."""
    if state_path is None:
        state_path = state_file()
        _adopt_legacy_state(state_path)
    originals = load_state(state_path)       # left over from a crash: keep the true originals
    for ver in excel_versions(root):
        key = rf"{root}\{ver}\Excel\Security"
        if ver not in originals:
            cur = _read(key)
            originals[ver] = _MISSING if cur is None else cur
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(originals, fh)
    for ver in originals:
        _write(rf"{root}\{ver}\Excel\Security", 1)
    log.info("AccessVBOM enabled for %s (originals %s)", list(originals), originals)
    return originals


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
    originals = load_state(state_path)
    for ver, value in originals.items():
        _write(rf"{root}\{ver}\Excel\Security", value)
    try:
        os.remove(state_path)
    except OSError:
        pass
    if originals:
        log.info("AccessVBOM restored: %s", originals)
