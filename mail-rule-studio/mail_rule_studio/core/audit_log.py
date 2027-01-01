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

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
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
                conn.execute(
                    """
                    INSERT INTO move_records
                    (run_id, old_entry_id, old_store_id, old_folder_path,
                     new_entry_id, new_store_id, new_folder_path,
                     subject, sender_email, matched_folder, matched_rule_label,
                     action_summary, undone)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        summary.run_id,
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
                        1 if rec.undone else 0,
                    ),
                )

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
