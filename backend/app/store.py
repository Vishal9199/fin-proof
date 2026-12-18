"""Zero-dependency SQLite persistence layer for FinProof (SOX-ready durability).

Stores:
  - Reconciled run summaries & full RunResult payloads (`runs`)
  - Raw uploaded document previews for side-by-side Evidence Diff (`run_docs`)
  - Immutable audit events for HITL overrides, agent resolutions, & security blocks (`audit_events`)
  - Active-learning vendor rules (`vendor_rules`)

Database path defaults to `backend/data/finproof.db` (already gitignored) and
can be overridden via `FIN_PROOF_DB_PATH` for isolated tests or container mounts.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("ledger.store")

_DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "finproof.db"
_LOCK = threading.RLock()


def _db_path() -> Path:
    raw = os.getenv("FIN_PROOF_DB_PATH", "").strip()
    p = Path(raw) if raw else _DEFAULT_DB
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db() -> None:
    with _LOCK, _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                workspace_mode TEXT NOT NULL DEFAULT 'enterprise_ap',
                documents INTEGER NOT NULL DEFAULT 0,
                posted_count INTEGER NOT NULL DEFAULT 0,
                quarantined_count INTEGER NOT NULL DEFAULT 0,
                total_posted_amount TEXT NOT NULL DEFAULT '0.00',
                audit_seal TEXT,
                status TEXT NOT NULL DEFAULT 'completed',
                created_at TEXT NOT NULL,
                result_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS run_docs (
                run_id TEXT NOT NULL,
                doc_name TEXT NOT NULL,
                content_preview TEXT NOT NULL,
                PRIMARY KEY (run_id, doc_name)
            );

            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target_id TEXT,
                detail_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS vendor_rules (
                rule_id TEXT PRIMARY KEY,
                vendor_pattern TEXT NOT NULL,
                vendor_name TEXT NOT NULL,
                rule_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def save_run(result: Any) -> None:
    init_db()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO runs (
                run_id, workspace_mode, documents, posted_count, quarantined_count,
                total_posted_amount, audit_seal, status, created_at, result_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'completed', ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                workspace_mode=excluded.workspace_mode,
                documents=excluded.documents,
                posted_count=excluded.posted_count,
                quarantined_count=excluded.quarantined_count,
                total_posted_amount=excluded.total_posted_amount,
                audit_seal=excluded.audit_seal,
                result_json=excluded.result_json
            """,
            (
                result.run_id,
                getattr(result, "workspace_mode", "enterprise_ap"),
                result.documents,
                len(result.posted),
                len(result.quarantined),
                str(result.total_posted_amount),
                result.audit_seal,
                _now_iso(),
                result.model_dump_json(),
            ),
        )


def load_run_json(run_id: str) -> Optional[str]:
    init_db()
    with _LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT result_json FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return str(row["result_json"]) if row else None


def list_runs(limit: int = 25) -> list[dict[str, Any]]:
    init_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            """
            SELECT run_id, workspace_mode, documents, posted_count, quarantined_count,
                   total_posted_amount, audit_seal, status, created_at
            FROM runs
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def list_all_run_ids(limit: int = 100) -> list[str]:
    init_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT run_id FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [str(r["run_id"]) for r in rows]


def save_run_docs(run_id: str, doc_map: dict[str, str]) -> None:
    init_db()
    with _LOCK, _connect() as conn:
        conn.executemany(
            """
            INSERT INTO run_docs (run_id, doc_name, content_preview)
            VALUES (?, ?, ?)
            ON CONFLICT(run_id, doc_name) DO UPDATE SET content_preview=excluded.content_preview
            """,
            [(run_id, k, v) for k, v in doc_map.items()],
        )


def load_run_doc(run_id: str, doc_name: str) -> Optional[str]:
    init_db()
    with _LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT content_preview FROM run_docs WHERE run_id = ? AND doc_name = ?",
            (run_id, doc_name),
        ).fetchone()
        return str(row["content_preview"]) if row else None


def append_audit_event(
    run_id: str,
    *,
    actor: str,
    action: str,
    target_id: Optional[str] = None,
    detail: Optional[dict[str, Any]] = None,
) -> None:
    init_db()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO audit_events (run_id, actor, action, target_id, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, actor, action, target_id, json.dumps(detail or {}), _now_iso()),
        )


def get_audit_events(run_id: str) -> list[dict[str, Any]]:
    init_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            """
            SELECT id, run_id, actor, action, target_id, detail_json, created_at
            FROM audit_events
            WHERE run_id = ?
            ORDER BY id ASC
            """,
            (run_id,),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["detail"] = json.loads(item.pop("detail_json", "{}"))
            except Exception:
                item["detail"] = {}
            out.append(item)
        return out


def load_vendor_rule_rows() -> list[str]:
    init_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute("SELECT rule_json FROM vendor_rules ORDER BY rule_id ASC").fetchall()
        return [str(r["rule_json"]) for r in rows]


def save_vendor_rule_rows(rules: list[Any]) -> None:
    init_db()
    now = _now_iso()
    with _LOCK, _connect() as conn:
        for r in rules:
            conn.execute(
                """
                INSERT INTO vendor_rules (rule_id, vendor_pattern, vendor_name, rule_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(rule_id) DO UPDATE SET
                    vendor_pattern=excluded.vendor_pattern,
                    vendor_name=excluded.vendor_name,
                    rule_json=excluded.rule_json,
                    updated_at=excluded.updated_at
                """,
                (r.rule_id, r.vendor_pattern, r.vendor_name, r.model_dump_json(), now),
            )
