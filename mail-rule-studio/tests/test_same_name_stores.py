"""Outlook calls every new PST "Outlook Data File": the active PST must be known by its file."""

from __future__ import annotations

from pathlib import Path

from mail_rule_studio.core.models import StorageLocalConfig, StoreHealthInfo, StoreRef
from mail_rule_studio.core.store_manager import (
    evaluate_store_health,
    find_configured_store,
    record_rotation_in_config,
    scan_disk_pst_files,
)

NAME = "Outlook Data File"


def _store(path: str, name: str = NAME) -> StoreHealthInfo:
    return StoreHealthInfo(name=name, file_path=path, store_type="pst")


def _config(path: str, name: str = NAME) -> StorageLocalConfig:
    cfg = StorageLocalConfig()
    cfg.store_policy.active_store = StoreRef(name=name, path=path)
    return cfg


def test_only_the_chosen_file_is_active() -> None:
    stores = [_store("C:\\x\\a.pst"), _store("D:\\m\\B.pst"), _store("D:\\m\\c.pst")]
    assert [s.is_active for s in evaluate_store_health(stores, _config("d:/m/b.pst"))] == [False, True, False]


def test_same_name_is_not_the_closed_active_file() -> None:
    ref = StoreRef(name="Store_2026", path="D:\\old\\Store_2026.pst")
    assert find_configured_store(ref, [_store("C:\\docs\\Store_2026.pst", "Store_2026")]) is None
    # Without a file path only a name that is not shared can be trusted
    by_name = StoreRef(name=NAME, path="")
    assert find_configured_store(by_name, [_store("C:\\a.pst")]) is not None
    assert find_configured_store(by_name, [_store("C:\\a.pst"), _store("C:\\b.pst")]) is None


def test_rotation_keeps_the_old_file_of_the_same_name() -> None:
    cfg = record_rotation_in_config(_config("D:\\1.pst"), NAME, "D:\\2.pst")
    cfg = record_rotation_in_config(cfg, NAME, "D:\\3.pst")
    assert [a.path for a in cfg.archive_stores] == ["D:\\2.pst", "D:\\1.pst"]


def test_closed_file_is_not_shown_as_open(tmp_path: Path) -> None:
    (tmp_path / "Store_2026.pst").write_bytes(b"x")
    found = scan_disk_pst_files(str(tmp_path), [_store("C:\\docs\\Store_2026.pst", "Store_2026")])
    assert [f["mounted"] for f in found] == [False]
