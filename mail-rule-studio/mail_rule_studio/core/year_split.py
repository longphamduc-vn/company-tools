"""Split existing mail into PST stores by the year it was SENT (Outlook rules cannot do this).

Runs only on explicit request: scan (read-only), then move. Jobs live in memory and run one at a time.
"""

from __future__ import annotations

import ntpath
import re
import threading
import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from ..connectors.base import MailConnector
from .models import ActionConfig, MailHeader, MailMessage, StoreHealthInfo, StorePolicy
from .store_manager import (
    DEFAULT_PST_NAMES,
    default_pst_base_dir,
    evaluate_store_health,
    find_year_store_file,
    suggest_next_store,
)
from .yaml_store import normalize_folder_path

if TYPE_CHECKING:
    from .workspace import MoveJob, WorkspaceManager

SCAN_BATCH_SIZE = 500
KEPT_JOBS = 10
# Headers of older scans are dropped: a large mailbox takes tens of MB per scan
KEPT_SCANS = 2
MAX_REPORTED_ERRORS = 100
# A full disk or a detached PST fails on every mail; do not grind through the whole list
MAX_CONSECUTIVE_FAILURES = 20
CLOSE_TIMEOUT_S = 10.0
MIN_YEAR, MAX_YEAR = 1980, 2200

_INVALID_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10))}


class JobNotFoundError(ValueError):
    pass


@dataclass
class YearSplitJob:
    job_id: str
    kind: str
    connector: MailConnector
    status: str = "running"
    processed: int = 0
    total: int = 0
    error: str = ""
    result: Optional[dict[str, Any]] = None
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None
    # Scan jobs only
    store: str = ""
    headers: list[MailHeader] = field(default_factory=list)
    moved_ids: set[str] = field(default_factory=set)

    def public(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "processed": self.processed,
            "total": self.total,
            "error": self.error,
            "result": self.result,
        }


def mail_year(header: MailHeader) -> Optional[int]:
    """Local year the mail was sent, else received, else None (such mail is never moved)."""
    text = header.sent_at or header.received_at
    return int(text[:4]) if text[:4].isdigit() else None


def name_has_year(name: str, year: int) -> bool:
    return bool(re.search(rf"(?<!\d){year}(?!\d)", name))


def _file_stem(store: StoreHealthInfo) -> str:
    return ntpath.splitext(ntpath.basename(store.file_path))[0]


def store_has_year(store: StoreHealthInfo, year: int) -> bool:
    """By its name, or by its file when Outlook still shows the default name of a new PST."""
    name = store.name.strip()
    return name_has_year(_file_stem(store) if name.casefold() in DEFAULT_PST_NAMES else name, year)


def store_address(store: StoreHealthInfo, stores: list[StoreHealthInfo]) -> str:
    """What to call a store in Outlook calls: the file path when the name is unclear or about to change."""
    name = store.name.strip().casefold()
    unclear = name in DEFAULT_PST_NAMES or sum(s.name.strip().casefold() == name for s in stores) > 1
    return store.file_path if unclear and store.file_path else store.name


def pick_store_for_year(
    stores: list[StoreHealthInfo], year: int, policy: StorePolicy
) -> Optional[StoreHealthInfo]:
    """Latest mounted PST that belongs to `year` and is below the size limit."""
    pattern_names = set()
    for seq in range(1, 100):
        try:
            pattern_names.add(policy.display_pattern.format(year=year, seq=seq).casefold())
        except Exception:
            break

    def rank(store: StoreHealthInfo) -> tuple[Any, ...]:
        label = store.name.strip().casefold()
        if label in DEFAULT_PST_NAMES:
            label = _file_stem(store).casefold()
        parts = [p for p in re.split(r"(\d+)", label) if p]
        natural = tuple((0, int(p), "") if p.isdecimal() else (1, 0, p) for p in parts)
        return label in pattern_names, natural

    fits = [
        s
        for s in stores
        if s.store_type == "pst"
        and s.status in ("ok", "warning_size")
        and store_has_year(s, year)
    ]
    return max(fits, key=rank) if fits else None


def _same_store(header: MailHeader, store: StoreHealthInfo) -> bool:
    if header.store_id and store.store_id:
        return header.store_id == store.store_id
    return header.store_name.strip().casefold() == store.name.strip().casefold()


class YearSplitManager:
    def __init__(self, ws: "WorkspaceManager") -> None:
        self._ws = ws
        self._jobs: dict[str, YearSplitJob] = {}
        self._jobs_lock = threading.Lock()

    # --- Jobs --------------------------------------------------------------

    def get_job(self, job_id: str) -> YearSplitJob:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError("This job no longer exists. Scan again.")
        return job

    def cancel_job(self, job_id: str) -> None:
        self.get_job(job_id).cancel.set()

    def close(self) -> None:
        """Stop after the current mail, so that its undo record is written before the app exits."""
        running = [j for j in list(self._jobs.values()) if j.thread is not None and j.thread.is_alive()]
        for job in running:
            job.cancel.set()
        for job in running:
            if job.thread is not None:
                job.thread.join(CLOSE_TIMEOUT_S)

    def _start(self, job: YearSplitJob, work: Callable[[YearSplitJob], None]) -> str:
        # A scan holds the run lock too: its paging is only correct while nothing is being moved
        run_lock: AbstractContextManager[None] = self._ws._exclusive_run()
        run_lock.__enter__()

        def _main() -> None:
            status = "error"
            try:
                work(job)
                status = "cancelled" if job.cancel.is_set() else "done"
            except Exception as exc:
                job.error = str(exc) or type(exc).__name__
            finally:
                # Released first: a client that sees the job finished may start the next one at once
                run_lock.__exit__(None, None, None)
                job.status = status

        job.thread = threading.Thread(target=_main, name=f"year-split-{job.kind}", daemon=True)
        with self._jobs_lock:
            self._jobs[job.job_id] = job
            finished = [j for j in self._jobs.values() if j.status != "running"]
            for old in finished[: max(0, len(finished) - KEPT_JOBS)]:
                del self._jobs[old.job_id]
            scans = [j for j in self._jobs.values() if j.kind == "scan"]
            for old in scans[: max(0, len(scans) - KEPT_SCANS)]:
                del self._jobs[old.job_id]
        try:
            job.thread.start()
        except BaseException:
            self._jobs.pop(job.job_id, None)
            run_lock.__exit__(None, None, None)
            raise
        return job.job_id

    # --- Stores ------------------------------------------------------------

    def _stores(self, conn: MailConnector) -> list[StoreHealthInfo]:
        return evaluate_store_health(conn.list_stores(), self._ws.storage_config)

    @staticmethod
    def _require_store(stores: list[StoreHealthInfo], name: str) -> StoreHealthInfo:
        """`name` is a store name, or the file path, which stays clear when several stores share a name."""
        wanted = name.strip().casefold()
        found = [s for s in stores if s.file_path and s.file_path.strip().casefold() == wanted]
        found = found or [s for s in stores if s.name.strip().casefold() == wanted]
        if not found:
            raise ValueError(f"Store '{name}' is not open in Outlook.")
        if len(found) > 1:
            # Stores are addressed by name, so the mail could end up in the wrong one
            raise ValueError(f"Outlook has {len(found)} open stores named '{name}'. Rename one of them first.")
        if found[0].status == "error":
            raise ValueError(f"Store '{name}' cannot be used: {found[0].error_message or 'it reports an error'}")
        return found[0]

    def list_folders(self, store_name: str) -> list[str]:
        return self._ws.get_connector().list_mail_folders(store_name)

    def open_store(self, path: str) -> dict[str, Any]:
        """Open an existing PST in Outlook without touching the active store."""
        with self._ws.lock:
            self._ws._auto_discover_real_outlook_defaults()
            opened = self._ws.get_connector().attach_existing_store(path.strip().strip('"'))
            opened.is_active = False
            return opened.model_dump()

    def create_store(self, year: int, name: str = "", path: str = "") -> dict[str, Any]:
        """Create and open a new PST for `year` without touching the active store."""
        ws = self._ws
        if not MIN_YEAR <= year <= MAX_YEAR:
            raise ValueError(f"Invalid year: {year}.")
        with ws.lock:
            conn = ws.get_connector()
            # If no active store is chosen yet, choose it now: otherwise the new PST would be picked up as active
            ws._auto_discover_real_outlook_defaults()
            policy = ws.storage_config.store_policy
            stores = conn.list_stores()
            suggested_name, suggested_path = self._suggest_new(stores, year)
            name, path = name.strip(), path.strip().strip('"')
            if path:
                target = Path(path)
                if not target.name.lower().endswith(".pst"):
                    target = target.with_name(f"{target.name}.pst")
                name = name or target.name[:-4]
            elif name:
                target = Path(f"{name}.pst")
            else:
                name, target = suggested_name, Path(suggested_path)
            for label, value in (("store name", name), ("file name", target.name[:-4])):
                if (
                    not value.strip(" .")
                    or len(value) > 120
                    or value != value.strip()
                    or _INVALID_NAME_CHARS.search(value)
                    or value.split(".")[0].strip().casefold() in _RESERVED_NAMES
                ):
                    raise ValueError(f"Invalid {label}: '{value}'.")
            if ".." in target.parts:
                raise ValueError("The PST path must not contain '..'.")
            if not target.is_absolute():
                if target.drive or target.root:
                    raise ValueError(f"The PST path must be complete, for example D:\\MailArchive\\{target.name}.")
                target = Path(policy.base_dir or default_pst_base_dir()) / target
            if target.exists():
                raise ValueError(f"'{target}' already exists. Attach it instead, or choose another name.")
            wanted_path = str(target).casefold()
            if any(s.file_path and s.file_path.strip().casefold() == wanted_path for s in stores):
                raise ValueError(f"'{target}' is already open in Outlook.")
            if any(s.name.strip().casefold() == name.casefold() for s in stores):
                raise ValueError(f"A store named '{name}' is already open in Outlook. Choose another name.")
            created = conn.create_and_mount_store(name, str(target))
            created.is_active = False
            return created.model_dump()

    def _suggest_new(self, stores: list[StoreHealthInfo], year: int) -> tuple[str, str]:
        cfg = self._ws.storage_config
        return suggest_next_store(
            cfg.store_policy,
            existing_names=[s.name for s in stores] + [a.name for a in cfg.archive_stores],
            existing_paths=[s.file_path for s in stores] + [a.path for a in cfg.archive_stores],
            year=year,
        )

    # --- Scan --------------------------------------------------------------

    def start_scan(self, store: str, folder_path: str = "", include_subfolders: bool = True) -> str:
        conn = self._ws.get_connector()
        source = self._require_store(self._stores(conn), store)
        folder = normalize_folder_path(folder_path)
        job = YearSplitJob(job_id=uuid.uuid4().hex, kind="scan", connector=conn, store=source.name)
        return self._start(job, lambda j: self._scan(j, folder, include_subfolders))

    def _scan(self, job: YearSplitJob, folder: str, include_subfolders: bool) -> None:
        conn = job.connector
        warnings: list[str] = []
        folders = [folder]
        if not folder or include_subfolders:
            prefix = f"{folder.casefold()}/" if folder else ""
            folders += [
                p for p in conn.list_mail_folders(job.store) if p and p.casefold().startswith(prefix)
            ]
        seen: set[str] = set()
        for path in folders:
            start, more = 0, True
            while more and not job.cancel.is_set():
                try:
                    batch, more = conn.iter_folder_headers(job.store, path, start, SCAN_BATCH_SIZE)
                except TimeoutError:
                    # Outlook is stuck: every other folder would time out as well
                    raise
                except Exception as exc:
                    if path == folder and folder:
                        raise
                    # One unreadable folder must not hide the rest, but the user has to know about it
                    warnings.append(f"Folder '{path or '(top level)'}' was not fully read: {exc}")
                    break
                start += SCAN_BATCH_SIZE
                for header in batch:
                    if header.entry_id not in seen:
                        seen.add(header.entry_id)
                        job.headers.append(header)
                job.processed = len(job.headers)
        if job.cancel.is_set():
            job.headers = []
            return
        job.total = job.processed
        job.result = self._scan_result(job, folder, warnings)

    def _scan_result(self, job: YearSplitJob, folder: str, warnings: list[str]) -> dict[str, Any]:
        stores = self._stores(job.connector)
        source = next((s for s in stores if s.name.strip().casefold() == job.store.strip().casefold()), None)
        others = [s for s in stores if s is not source]
        policy = self._ws.storage_config.store_policy
        current_year = datetime.now().year
        counts: dict[int, list[int]] = {}
        undated = 0
        for header in job.headers:
            year = mail_year(header)
            if year is None:
                undated += 1
                continue
            entry = counts.setdefault(year, [0, 0])
            entry[0] += 1
            entry[1] += header.size_bytes
        years = []
        for year, (count, size_bytes) in sorted(counts.items()):
            fit = pick_store_for_year(others, year, policy)
            closed = "" if fit else self._closed_store_file(stores, year, policy)
            new_name, new_path = (Path(closed).stem, closed) if closed else self._suggest_new(stores, year)
            years.append(
                {
                    "year": year,
                    "count": count,
                    "size_bytes": size_bytes,
                    "is_current_year": year == current_year,
                    # Mail of 2026 in a PST called "store-2026" is already where it belongs
                    "already_in_place": bool(
                        source and source.store_type == "pst" and store_has_year(source, year)
                    ),
                    "suggested_store": fit.name if fit else None,
                    "suggested_path": fit.file_path if fit else "",
                    "suggested_new": {"name": new_name, "path": new_path, "exists": bool(closed)},
                }
            )
        return {
            "store": job.store,
            "folder_path": folder,
            "total": len(job.headers),
            "undated": undated,
            "current_year": current_year,
            "years": years,
            "warnings": warnings,
        }

    @staticmethod
    def _closed_store_file(stores: list[StoreHealthInfo], year: int, policy: StorePolicy) -> str:
        """This year's PST in the archive folder when it exists but is not open in Outlook."""
        path = find_year_store_file(policy, year)
        if not path or any(s.file_path.strip().casefold() == path.casefold() for s in stores):
            return ""
        return path if Path(path).stat().st_size < max(policy.max_size_gb, 0.5) * 1024**3 else ""

    # --- Move --------------------------------------------------------------

    def start_move(self, scan_job_id: str, targets: dict[str, str]) -> str:
        scan = self.get_job(scan_job_id)
        if scan.kind != "scan" or scan.status != "done" or scan.result is None:
            raise ValueError("The scan has not finished. Wait for it, or scan again.")
        conn = self._ws.get_connector()
        if conn is not scan.connector:
            raise ValueError("The app switched to another mailbox after this scan. Scan again.")
        known_years = {str(y["year"]) for y in scan.result["years"]}
        unknown = sorted(set(targets) - known_years)
        if unknown:
            raise ValueError(f"The scan found no mail for: {', '.join(unknown)}.")
        stores = self._stores(conn)
        self._require_store(stores, scan.store)
        by_year = {int(y): self._require_store(stores, name) for y, name in targets.items() if name.strip()}
        if not by_year:
            raise ValueError("Choose a target store for at least one year.")
        planned = [h for h in scan.headers if mail_year(h) in by_year and h.entry_id not in scan.moved_ids]
        if not planned:
            raise ValueError("Nothing is left to move for these years. Scan again to refresh the list.")
        job = YearSplitJob(job_id=uuid.uuid4().hex, kind="move", connector=conn, total=len(planned))
        return self._start(job, lambda j: self._move(j, scan, planned, by_year))

    def _move(
        self,
        job: YearSplitJob,
        scan: YearSplitJob,
        planned: list[MailHeader],
        by_year: dict[int, StoreHealthInfo],
    ) -> None:
        ws = self._ws
        if ws.get_connector() is not job.connector:
            raise ValueError("The app switched to another mailbox. Scan again.")
        stores = self._stores(job.connector)
        addresses = {year: store_address(store, stores) for year, store in by_year.items()}
        moves: list["MoveJob"] = []
        for header in planned:
            year = mail_year(header)
            target = by_year[year]  # type: ignore[index]
            if not _same_store(header, target):
                moves.append(self._move_job(header, year, addresses[year]))  # type: ignore[arg-type]
        skipped = len(planned) - len(moves)
        job.processed = skipped
        failures_in_a_row = 0

        def _progress(move: "MoveJob", moved: bool) -> None:
            nonlocal failures_in_a_row
            job.processed += 1
            failures_in_a_row = 0 if moved else failures_in_a_row + 1
            if moved:
                scan.moved_ids.add(move.mail.entry_id)

        def _should_stop() -> bool:
            return job.cancel.is_set() or failures_in_a_row >= MAX_CONSECUTIVE_FAILURES

        run_id, moved, errors = "", 0, []
        if moves:
            summary = ws._run_moves(
                moves,
                run_prefix="year",
                source_folder=f"Split by year: {scan.store}/{(scan.result or {}).get('folder_path', '')}".rstrip("/"),
                total_scanned=len(planned),
                root_subfolder="",
                store_label=", ".join(sorted({m.target_store for m in moves})),
                on_progress=_progress,
                should_stop=_should_stop,
            )
            run_id, moved, errors = summary.run_id, summary.total_moved, list(summary.errors)
        if failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
            errors.insert(0, f"Stopped after {failures_in_a_row} failures in a row.")
        if len(errors) > MAX_REPORTED_ERRORS:
            hidden = len(errors) - MAX_REPORTED_ERRORS
            errors = [*errors[:MAX_REPORTED_ERRORS], f"... and {hidden} more error(s)."]
        job.result = {
            "run_id": run_id,
            "moved": moved,
            "skipped": skipped,
            "errors": errors,
            "remaining": len(moves) - moved,
        }

    @staticmethod
    def _move_job(header: MailHeader, year: int, target_store: str) -> "MoveJob":
        from .workspace import MoveJob

        path = header.archive_path or header.folder_path
        return MoveJob(
            mail=MailMessage(
                entry_id=header.entry_id,
                store_id=header.store_id,
                store_name=header.store_name,
                folder_path=header.folder_path,
                subject=header.subject,
                sender_email=header.sender_email,
                sent_at=header.sent_at,
                received_at=header.received_at,
            ),
            target_folder_path=path,
            actions=ActionConfig(),
            matched_folder=path,
            rule_label=f"Sent in {year}",
            summary=f"Move to {target_store}",
            target_store=target_store,
        )
