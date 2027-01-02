"""PST Store lifecycle management: yearly naming, size monitoring, rotation, and emergency failover."""

from __future__ import annotations

import ntpath
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from .models import StorageLocalConfig, StoreHealthInfo, StorePolicy, StoreRef

SCANPST_COMMON_PATHS = [
    r"C:\Program Files\Microsoft Office\root\Office16\SCANPST.EXE",
    r"C:\Program Files (x86)\Microsoft Office\root\Office16\SCANPST.EXE",
    r"C:\Program Files\Microsoft Office\Office16\SCANPST.EXE",
]


def default_pst_base_dir() -> str:
    """D:\\MailArchive, so large PST files never fill up drive C:; the user's Documents when there is no drive D:."""
    if os.name == "nt" and os.path.exists("D:\\"):
        return r"D:\MailArchive"
    return str(Path.home() / "Documents" / "MailRuleStudio" / "Stores")


def find_scanpst_hint() -> str:
    for p in SCANPST_COMMON_PATHS:
        if os.path.exists(p):
            return p
    return SCANPST_COMMON_PATHS[0]


# Outlook gives every new PST the same name, in the language of Outlook
DEFAULT_PST_NAMES = {"outlook data file", "personal folders", "outlook 데이터 파일", "tệp dữ liệu outlook"}


def suggest_next_store(
    policy: StorePolicy,
    existing_names: list[str],
    existing_paths: list[str],
    year: Optional[int] = None,
) -> tuple[str, str]:
    """Compute the next sequential PST display name & file path for the given year.

    Example: if Mail_2027_01.pst exists, returns ('Mail_2027_02', '<base_dir>\\Mail_2027_02.pst').
    """
    target_year = year or datetime.now().year
    base_dir = Path(policy.base_dir) if policy.base_dir else Path(default_pst_base_dir())

    used_names = {n.strip().lower() for n in existing_names if n}
    used_files = {Path(p).name.lower() for p in existing_paths if p}
    if base_dir.exists():
        for f in base_dir.glob("*.pst"):
            used_files.add(f.name.lower())

    # Scan existing sequence numbers for target_year
    seq = 1
    while seq <= 99:
        try:
            file_name = policy.naming_pattern.format(year=target_year, seq=seq)
            display_name = policy.display_pattern.format(year=target_year, seq=seq)
        except Exception:
            file_name = f"Mail_{target_year}_{seq:02d}.pst"
            display_name = f"Mail_{target_year}_{seq:02d}"

        if display_name.lower() not in used_names and file_name.lower() not in used_files:
            return display_name, str(base_dir / file_name)
        seq += 1

    # Fallback timestamp suffix
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"Mail_{target_year}_{stamp}", str(base_dir / f"Mail_{target_year}_{stamp}.pst")


def find_year_store_file(policy: StorePolicy, year: Optional[int] = None) -> str:
    """Newest existing PST of the year that follows the naming pattern, or "" when there is none."""
    base_dir = Path(policy.base_dir) if policy.base_dir else Path(default_pst_base_dir())
    for seq in range(99, 0, -1):
        try:
            candidate = base_dir / policy.naming_pattern.format(year=year or datetime.now().year, seq=seq)
        except Exception:
            return ""
        if candidate.suffix.lower() == ".pst" and candidate.is_file():
            return str(candidate)
    return ""


def same_file(a: str, b: str) -> bool:
    return bool(a.strip() and b.strip()) and (
        ntpath.normcase(ntpath.normpath(a.strip())) == ntpath.normcase(ntpath.normpath(b.strip()))
    )


def find_configured_store(ref: Optional[StoreRef], stores: list[StoreHealthInfo]) -> Optional[StoreHealthInfo]:
    """The open store that `ref` means. A PST is known by its file, because Outlook names many of them alike."""
    if ref is None:
        return None
    for store in stores:
        if same_file(store.file_path, ref.path):
            return store
    name = ref.name.strip().casefold()
    is_pst = ref.path.strip().lower().endswith(".pst")
    named = [
        s for s in stores if name and s.name.strip().casefold() == name and not (is_pst and s.file_path.strip())
    ]
    return named[0] if len(named) == 1 else None


def evaluate_store_health(
    raw_stores: list[StoreHealthInfo],
    config: StorageLocalConfig,
) -> list[StoreHealthInfo]:
    """Enrich connector-reported stores with active flag, usage %, thresholds, and scanpst hints."""
    policy = config.store_policy
    active = find_configured_store(policy.active_store, raw_stores)
    max_gb = max(policy.max_size_gb, 0.5)
    warn_pct = policy.warn_ratio * 100.0

    enriched: list[StoreHealthInfo] = []
    for s in raw_stores:
        item = s.model_copy(deep=True)
        item.max_size_gb = max_gb
        item.size_gb = round(item.size_bytes / (1024**3), 2) if item.size_bytes > 0 else round(item.size_gb, 2)
        item.usage_pct = round((item.size_gb / max_gb) * 100.0, 1) if max_gb > 0 else 0.0
        item.is_active = s is active
        if item.status == "error":
            item.scanpst_hint = item.scanpst_hint or find_scanpst_hint()
        elif item.store_type in ("pst", "sandbox"):
            if item.usage_pct >= 100.0:
                item.status = "over_limit"
            elif item.usage_pct >= warn_pct:
                item.status = "warning_size"
            else:
                item.status = "ok"
        enriched.append(item)
    return enriched


def scan_disk_pst_files(base_dir: str, mounted_stores: list[StoreHealthInfo]) -> list[dict[str, object]]:
    """Scan local PST directory (e.g. D:\\outlook) and flag which .pst files are not yet attached in Outlook."""
    target_dir = Path(base_dir) if base_dir else Path(default_pst_base_dir())
    if not target_dir.exists() or not target_dir.is_dir():
        return []

    mounted_paths = {
        os.path.normcase(os.path.abspath(s.file_path))
        for s in mounted_stores
        if s.file_path
    }
    mounted_names = {s.name.strip().lower() for s in mounted_stores if s.name and not s.file_path}

    found: list[dict[str, object]] = []
    try:
        pst_files = sorted(target_dir.glob("*.pst"), key=lambda p: p.name.lower())
    except OSError:
        return []

    for p in pst_files:
        abs_p = os.path.abspath(str(p))
        try:
            size_bytes = p.stat().st_size
        except OSError:
            size_bytes = 0
        is_mounted = (os.path.normcase(abs_p) in mounted_paths) or (p.stem.lower() in mounted_names)
        found.append(
            {
                "name": p.stem,
                "filename": p.name,
                "file_path": abs_p,
                "size_bytes": size_bytes,
                "size_gb": round(size_bytes / (1024**3), 2) if size_bytes else 0.0,
                "mounted": is_mounted,
            }
        )
    return found


def detect_year_rollover_needed(config: StorageLocalConfig, current_year: Optional[int] = None) -> bool:
    """Return True if rotate_yearly is enabled and active_store belongs to a previous year."""
    if not config.store_policy.rotate_yearly or not config.store_policy.active_store:
        return False
    yr = current_year or datetime.now().year
    m = re.search(r"(20\d{2})", config.store_policy.active_store.name)
    if not m:
        return False
    return int(m.group(1)) < yr


def record_rotation_in_config(
    config: StorageLocalConfig,
    new_store_name: str,
    new_store_path: str,
    reason: str = "yearly_or_size_rotation",
    mark_old_corrupted: bool = False,
) -> StorageLocalConfig:
    """Update StorageLocalConfig after rotating to a brand-new PST store."""
    updated = config.model_copy(deep=True)
    old = updated.store_policy.active_store
    if old is not None and not (
        same_file(old.path, new_store_path) if old.path and new_store_path else old.name.lower() == new_store_name.lower()
    ):
        archived = old.model_copy(deep=True)
        archived.status = "corrupted_replaced" if mark_old_corrupted else "archived"
        archived.notes = reason
        # Avoid duplicates in archive_stores
        if not any(
            same_file(a.path, archived.path) if a.path and archived.path else a.name.lower() == archived.name.lower()
            for a in updated.archive_stores
        ):
            updated.archive_stores.insert(0, archived)

    updated.store_policy.active_store = StoreRef(
        name=new_store_name,
        path=new_store_path,
        root_subfolder=old.root_subfolder if old else "",
        status="active",
        notes=reason,
    )
    return updated
