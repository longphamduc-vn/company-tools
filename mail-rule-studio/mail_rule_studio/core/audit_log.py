"""SQLite execution audit log and 1-Click Undo store (supports cross-store OST->PST moves)."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from .models import ExecutionMoveRecord, ExecutionRunSummary


class AuditLogStore:
    """Persists rule execution runs and per-email move records for reliable 1-Click Undo."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        # Keeping one connection open stops SQLite from checkpointing (and flushing) after every record
        self._keepalive = sqlite3.connect(str(db_path), check_same_thread=False)
        self._keepalive.execute("SELECT COUNT(*) FROM runs").fetchone()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        # With WAL this survives an app crash without paying a disk flush for every moved mail
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    connector TEXT NOT NULL,
                    source_folder TEXT NOT NULL,
                    active_store TEXT NOT NULL,
                    total_scanned INTEGER NOT NULL,
                    total_moved INTEGER NOT NULL,
                    total_errors INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'completed',
                    undone_at TEXT
                );

                CREATE TABLE IF NOT EXISTS move_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    old_entry_id TEXT NOT NULL,
                    old_store_id TEXT NOT NULL DEFAULT '',
                    old_folder_path TEXT NOT NULL,
                    new_entry_id TEXT NOT NULL,
                    new_store_id TEXT NOT NULL DEFAULT '',
                    new_folder_path TEXT NOT NULL,
                    subject TEXT NOT NULL DEFAULT '',
                    sender_email TEXT NOT NULL DEFAULT '',
                    matched_folder TEXT NOT NULL DEFAULT '',
                    matched_rule_label TEXT NOT NULL DEFAULT '',
                    action_summary TEXT NOT NULL DEFAULT '',
                    undone INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (run_id) REFERENCES runs(run_id)
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(move_records)")}
            if "operation" not in cols:
                conn.execute("ALTER TABLE move_records ADD COLUMN operation TEXT NOT NULL DEFAULT 'move'")
                conn.execute("UPDATE move_records SET operation = 'copy' WHERE action_summary LIKE 'Copy%'")

    def save_run(self, summary: ExecutionRunSummary) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs
                (run_id, timestamp, connector, source_folder, active_store,
                 total_scanned, total_moved, total_errors, status, undone_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    summary.run_id,
                    summary.timestamp,
                    summary.connector,
                    summary.source_folder,
                    summary.active_store,
                    summary.total_scanned,
                    summary.total_moved,
                    summary.total_errors,
                    summary.status,
                    summary.undone_at,
                ),
            )
            for rec in summary.records:
                self._insert_record(conn, rec)

    @staticmethod
    def _insert_record(conn: sqlite3.Connection, rec: ExecutionMoveRecord) -> None:
        conn.execute(
            """
            INSERT INTO move_records
            (run_id, old_entry_id, old_store_id, old_folder_path,
             new_entry_id, new_store_id, new_folder_path,
             subject, sender_email, matched_folder, matched_rule_label,
             action_summary, operation, undone)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.run_id,
                rec.old_entry_id,
                rec.old_store_id,
                rec.old_folder_path,
                rec.new_entry_id,
                rec.new_store_id,
                rec.new_folder_path,
                rec.subject,
                rec.sender_email,
                rec.matched_folder,
                rec.matched_rule_label,
                rec.action_summary,
                rec.operation,
                1 if rec.undone else 0,
            ),
        )

    def add_record(self, rec: ExecutionMoveRecord) -> None:
        """Persist one move immediately so it stays undoable even if the run never finishes."""
        with self._connect() as conn:
            self._insert_record(conn, rec)
            conn.execute("UPDATE runs SET total_moved = total_moved + 1 WHERE run_id = ?", (rec.run_id,))

    def finish_run(self, run_id: str, status: str, total_errors: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET status = ?, total_errors = ? WHERE run_id = ?", (status, total_errors, run_id)
            )

    def copied_keys(self) -> set[tuple[str, str]]:
        """(source entry id, rule folder) pairs already copied and not undone."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT old_entry_id, matched_folder FROM move_records WHERE operation = 'copy' AND undone = 0"
            ).fetchall()
            return {(r["old_entry_id"], r["matched_folder"].lower()) for r in rows}

    def list_runs(self, limit: int = 20) -> list[ExecutionRunSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY timestamp DESC LIMIT ?", (limit,)
            ).fetchall()
            return [
                ExecutionRunSummary(
                    run_id=r["run_id"],
                    timestamp=r["timestamp"],
                    connector=r["connector"],
                    source_folder=r["source_folder"],
                    active_store=r["active_store"],
                    total_scanned=r["total_scanned"],
                    total_moved=r["total_moved"],
                    total_errors=r["total_errors"],
                    status=r["status"],
                    undone_at=r["undone_at"],
                )
                for r in rows
            ]

    def get_run(self, run_id: str) -> Optional[ExecutionRunSummary]:
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if r is None:
                return None
            rec_rows = conn.execute(
                "SELECT * FROM move_records WHERE run_id = ? ORDER BY id DESC", (run_id,)
            ).fetchall()
            records = [
                ExecutionMoveRecord(
                    id=rr["id"],
                    run_id=rr["run_id"],
                    old_entry_id=rr["old_entry_id"],
                    old_store_id=rr["old_store_id"],
                    old_folder_path=rr["old_folder_path"],
                    new_entry_id=rr["new_entry_id"],
                    new_store_id=rr["new_store_id"],
                    new_folder_path=rr["new_folder_path"],
                    subject=rr["subject"],
                    sender_email=rr["sender_email"],
                    matched_folder=rr["matched_folder"],
                    matched_rule_label=rr["matched_rule_label"],
                    action_summary=rr["action_summary"],
                    operation=rr["operation"],
                    undone=bool(rr["undone"]),
                )
                for rr in rec_rows
            ]
            return ExecutionRunSummary(
                run_id=r["run_id"],
                timestamp=r["timestamp"],
                connector=r["connector"],
                source_folder=r["source_folder"],
                active_store=r["active_store"],
                total_scanned=r["total_scanned"],
                total_moved=r["total_moved"],
                total_errors=r["total_errors"],
                status=r["status"],
                undone_at=r["undone_at"],
                records=records,
            )

    def mark_record_undone(self, record_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE move_records SET undone = 1 WHERE id = ?", (record_id,))

    def mark_run_undone(self, run_id: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET status = 'undone', undone_at = ? WHERE run_id = ?",
                (now, run_id),
            )
