"""SQLite state store for sync runs, proposals, idempotent decision memory, and audit logs."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import DATABASE_PATH


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


class ReviewStore:
    def __init__(self, db_path: Path = DATABASE_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    status TEXT NOT NULL,
                    locations_scraped INTEGER DEFAULT 0,
                    accounts_fetched INTEGER DEFAULT 0,
                    contacts_fetched INTEGER DEFAULT 0,
                    new_proposals INTEGER DEFAULT 0,
                    refreshed_pending INTEGER DEFAULT 0,
                    skipped_decided INTEGER DEFAULT 0,
                    verified_clean_count INTEGER DEFAULT 0,
                    meta_json TEXT DEFAULT '{}',
                    error_message TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL UNIQUE,
                    proposal_type TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    target_account_id TEXT,
                    site_slug TEXT,
                    site_name TEXT,
                    evidence_json TEXT NOT NULL,
                    proposed_actions_json TEXT NOT NULL,
                    decision TEXT NOT NULL DEFAULT 'pending',
                    decision_note TEXT DEFAULT '',
                    decided_at TEXT,
                    execution_result_json TEXT,
                    first_seen_run_id INTEGER,
                    last_seen_run_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS verified_clean_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    proposal_id INTEGER,
                    action TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );
                """
            )

    def start_run(self) -> int:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO sync_runs (started_at, status) VALUES (?, 'running')",
                (now,),
            )
            return int(cur.lastrowid)

    def fail_run(self, run_id: int, error_message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE sync_runs SET completed_at = ?, status = 'failed', error_message = ? WHERE id = ?",
                (_utc_now(), error_message, run_id),
            )

    def record_sync_results(
        self,
        run_id: int,
        scrape_meta: dict[str, Any],
        accounts_count: int,
        contacts_count: int,
        reconcile_result: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Persist proposals with strict fingerprint-based idempotency:
          - Previously 'approved' or 'rejected' fingerprints are NEVER re-proposed.
          - Still-'pending' fingerprints are refreshed with latest evidence/payloads.
          - Old 'pending' proposals absent from the latest run are marked 'superseded'.
        """
        now = _utc_now()
        proposals = reconcile_result["proposals"]
        verified_clean = reconcile_result["verified_clean"]

        new_count = 0
        refreshed_count = 0
        skipped_decided = 0
        seen_fingerprints: set[str] = set()

        with self._connect() as conn:
            for p in proposals:
                fp = p["fingerprint"]
                seen_fingerprints.add(fp)
                existing = conn.execute(
                    "SELECT id, decision FROM proposals WHERE fingerprint = ?", (fp,)
                ).fetchone()

                if existing:
                    if existing["decision"] in ("approved", "rejected"):
                        skipped_decided += 1
                        continue
                    # Refresh pending (or re-activate previously superseded if issue returned)
                    conn.execute(
                        """
                        UPDATE proposals
                        SET title = ?, summary = ?, priority = ?, target_account_id = ?,
                            site_slug = ?, site_name = ?, evidence_json = ?,
                            proposed_actions_json = ?, decision = 'pending',
                            last_seen_run_id = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            p["title"],
                            p["summary"],
                            p["priority"],
                            p.get("target_account_id"),
                            p.get("site_slug"),
                            p.get("site_name"),
                            json.dumps(p["evidence"]),
                            json.dumps(p["proposed_actions"]),
                            run_id,
                            now,
                            existing["id"],
                        ),
                    )
                    refreshed_count += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO proposals (
                            fingerprint, proposal_type, priority, title, summary,
                            target_account_id, site_slug, site_name,
                            evidence_json, proposed_actions_json,
                            decision, first_seen_run_id, last_seen_run_id,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                        """,
                        (
                            fp,
                            p["proposal_type"],
                            p["priority"],
                            p["title"],
                            p["summary"],
                            p.get("target_account_id"),
                            p.get("site_slug"),
                            p.get("site_name"),
                            json.dumps(p["evidence"]),
                            json.dumps(p["proposed_actions"]),
                            run_id,
                            run_id,
                            now,
                            now,
                        ),
                    )
                    new_count += 1

            # Mark stale pending proposals that no longer apply as superseded
            pending_rows = conn.execute(
                "SELECT id, fingerprint FROM proposals WHERE decision = 'pending'"
            ).fetchall()
            for row in pending_rows:
                if row["fingerprint"] not in seen_fingerprints:
                    conn.execute(
                        "UPDATE proposals SET decision = 'superseded', updated_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )

            conn.execute("DELETE FROM verified_clean_snapshots")
            conn.execute(
                "INSERT INTO verified_clean_snapshots (run_id, payload_json) VALUES (?, ?)",
                (run_id, json.dumps(verified_clean)),
            )

            conn.execute(
                """
                UPDATE sync_runs
                SET completed_at = ?, status = 'completed',
                    locations_scraped = ?, accounts_fetched = ?, contacts_fetched = ?,
                    new_proposals = ?, refreshed_pending = ?, skipped_decided = ?,
                    verified_clean_count = ?, meta_json = ?
                WHERE id = ?
                """,
                (
                    now,
                    scrape_meta.get("total_scraped", 0),
                    accounts_count,
                    contacts_count,
                    new_count,
                    refreshed_count,
                    skipped_decided,
                    len(verified_clean),
                    json.dumps(scrape_meta),
                    run_id,
                ),
            )

            conn.execute(
                "INSERT INTO audit_log (timestamp, proposal_id, action, details_json) VALUES (?, NULL, 'sync_run', ?)",
                (
                    now,
                    json.dumps(
                        {
                            "run_id": run_id,
                            "locations_scraped": scrape_meta.get("total_scraped", 0),
                            "accounts_fetched": accounts_count,
                            "new_proposals": new_count,
                            "refreshed_pending": refreshed_count,
                            "skipped_decided": skipped_decided,
                            "verified_clean": len(verified_clean),
                        }
                    ),
                ),
            )

        return {
            "run_id": run_id,
            "locations_scraped": scrape_meta.get("total_scraped", 0),
            "accounts_fetched": accounts_count,
            "contacts_fetched": contacts_count,
            "new_proposals": new_count,
            "refreshed_pending": refreshed_count,
            "skipped_decided": skipped_decided,
            "verified_clean_count": len(verified_clean),
            "meta": scrape_meta,
        }

    def _deserialize_proposal(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "fingerprint": row["fingerprint"],
            "proposal_type": row["proposal_type"],
            "priority": row["priority"],
            "title": row["title"],
            "summary": row["summary"],
            "target_account_id": row["target_account_id"],
            "site_slug": row["site_slug"],
            "site_name": row["site_name"],
            "evidence": json.loads(row["evidence_json"]),
            "proposed_actions": json.loads(row["proposed_actions_json"]),
            "decision": row["decision"],
            "decision_note": row["decision_note"] or "",
            "decided_at": row["decided_at"],
            "execution_result": json.loads(row["execution_result_json"])
            if row["execution_result_json"]
            else None,
            "first_seen_run_id": row["first_seen_run_id"],
            "last_seen_run_id": row["last_seen_run_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
            return self._deserialize_proposal(row) if row else None

    def list_proposals(
        self, decision: str | None = None, proposal_type: str | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if decision and decision != "all":
            clauses.append("decision = ?")
            params.append(decision)
        if proposal_type and proposal_type != "all":
            clauses.append("proposal_type = ?")
            params.append(proposal_type)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM proposals {where}
            ORDER BY
                CASE priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
                id ASC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._deserialize_proposal(r) for r in rows]

    def mark_approved(
        self, proposal_id: int, execution_result: dict[str, Any], decision_note: str = ""
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE proposals
                SET decision = 'approved', decision_note = ?, decided_at = ?,
                    execution_result_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (decision_note, now, json.dumps(execution_result), now, proposal_id),
            )
            conn.execute(
                "INSERT INTO audit_log (timestamp, proposal_id, action, details_json) VALUES (?, ?, 'approved_and_executed', ?)",
                (now, proposal_id, json.dumps({"note": decision_note, "result": execution_result})),
            )
        updated = self.get_proposal(proposal_id)
        assert updated is not None
        return updated

    def mark_rejected(self, proposal_id: int, decision_note: str = "") -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE proposals
                SET decision = 'rejected', decision_note = ?, decided_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (decision_note, now, now, proposal_id),
            )
            conn.execute(
                "INSERT INTO audit_log (timestamp, proposal_id, action, details_json) VALUES (?, ?, 'rejected', ?)",
                (now, proposal_id, json.dumps({"note": decision_note})),
            )
        updated = self.get_proposal(proposal_id)
        assert updated is not None
        return updated

    def mark_reopened(self, proposal_id: int) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE proposals
                SET decision = 'pending', decision_note = '', decided_at = NULL, updated_at = ?
                WHERE id = ? AND decision = 'rejected'
                """,
                (now, proposal_id),
            )
            conn.execute(
                "INSERT INTO audit_log (timestamp, proposal_id, action, details_json) VALUES (?, ?, 'reopened', ?)",
                (now, proposal_id, json.dumps({"reason": "Moved back to Needs Review by reviewer"})),
            )
        updated = self.get_proposal(proposal_id)
        assert updated is not None
        return updated

    def get_verified_clean(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM verified_clean_snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return json.loads(row["payload_json"]) if row else []

    def get_latest_run(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["meta"] = json.loads(d.pop("meta_json") or "{}")
            return d

    def get_audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["details"] = json.loads(d.pop("details_json") or "{}")
                out.append(d)
            return out

    def get_counts(self) -> dict[str, Any]:
        with self._connect() as conn:
            by_decision = {
                r["decision"]: r["c"]
                for r in conn.execute(
                    "SELECT decision, COUNT(*) AS c FROM proposals GROUP BY decision"
                ).fetchall()
            }
            pending_by_type = {
                r["proposal_type"]: r["c"]
                for r in conn.execute(
                    "SELECT proposal_type, COUNT(*) AS c FROM proposals WHERE decision = 'pending' GROUP BY proposal_type"
                ).fetchall()
            }
            return {
                "by_decision": by_decision,
                "pending_by_type": pending_by_type,
                "verified_clean": len(self.get_verified_clean()),
            }
