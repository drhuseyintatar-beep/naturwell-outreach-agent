"""Idempotency, integrity, backups, metrics, provider events, pilots and orchestration runs.

Mixin of naturwell.repository.Repository; relies on its connection helpers
(_write, _fetchone, _fetchall, _connection, audit).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any
from pathlib import Path
from datetime import datetime, timezone
from uuid import uuid4

from ..models import OutreachOrchestrationRun, ProviderPilotRun
from .common import now


class OperationsMixin:

    # =========================================================================
    # Phase 5.0: Production Hardening, Observability & Operational Safety
    # =========================================================================

    def get_idempotency_record(self, key: str) -> sqlite3.Row | None:
        """Retrieve stored idempotency record by key."""
        return self._fetchone("SELECT * FROM idempotency_keys WHERE key = ?", (key,))

    def save_idempotency_record(
        self, key: str, endpoint: str, request_hash: str, status_code: int, response_body: str
    ) -> None:
        """Atomically persist or replace an idempotency record."""
        self._write(
            """
            INSERT OR REPLACE INTO idempotency_keys (
                key, endpoint, request_hash, status_code, response_body, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (key, endpoint, request_hash, status_code, response_body, now()),
        )

    def check_integrity(self) -> dict[str, Any]:
        """
        Execute SQLite PRAGMA integrity_check and PRAGMA foreign_key_check.
        Validates schema tables and relationship integrity.
        """
        cursor = self._connection.cursor()
        try:
            cursor.execute("PRAGMA integrity_check;")
            integrity_rows = [row[0] for row in cursor.fetchall()]

            cursor.execute("PRAGMA foreign_key_check;")
            fk_violations = [dict(row) if hasattr(row, "keys") else tuple(row) for row in cursor.fetchall()]

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;")
            tables = [row["name"] for row in cursor.fetchall()]

            is_ok = (
                (integrity_rows == ["ok"] or integrity_rows == ["OK"])
                and len(fk_violations) == 0
            )

            return {
                "status": "ok" if is_ok else "failed",
                "integrity_check": integrity_rows,
                "foreign_key_violations": fk_violations,
                "table_count": len(tables),
                "tables": tables,
            }
        finally:
            cursor.close()

    def is_ready(self) -> tuple[bool, str]:
        """
        Operational readiness probe verifying database connectivity, schema tables, and integrity.
        Zero external SMTP or AI calls.
        """
        if self.db is None:
            return False, "DATABASE_CONNECTION_CLOSED"
        try:
            integrity = self.check_integrity()
            if integrity["status"] != "ok":
                return False, f"INTEGRITY_CHECK_FAILED: {integrity['integrity_check']}"

            required_tables = {
                "leads",
                "campaigns",
                "drafts",
                "suppressions",
                "send_log",
                "audit_log",
                "discovery_candidates",
                "discovery_runs",
                "discovery_jobs",
                "outreach_campaigns",
                "campaign_recipients",
                "email_drafts",
                "email_draft_versions",
                "ai_generation_records",
                "idempotency_keys",
            }
            existing = set(integrity["tables"])
            missing = required_tables - existing
            if missing:
                return False, f"MISSING_SCHEMA_TABLES: {sorted(missing)}"

            return True, "READY"
        except Exception as e:
            return False, f"DATABASE_ERROR: {str(e)}"

    def create_backup(self, backup_path: str | None = None) -> str:
        """
        Create an atomic, non-destructive SQLite backup.
        Guarantees the source database is never overwritten or mutated.
        """
        if not backup_path:
            timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            backup_dir = Path(self.database_path).parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = str(backup_dir / f"naturwell_backup_{timestamp_str}.db")
        else:
            Path(backup_path).parent.mkdir(parents=True, exist_ok=True)

        src_abs = Path(self.database_path).resolve()
        dst_abs = Path(backup_path).resolve()
        if src_abs == dst_abs:
            raise ValueError("CANNOT_BACKUP_TO_SOURCE_DATABASE")

        target_conn = sqlite3.connect(str(dst_abs))
        try:
            with target_conn:
                self._connection.backup(target_conn)
        finally:
            target_conn.close()

        self.audit(
            action="database_backup_created",
            entity_type="system",
            entity_id=str(dst_abs.name),
            actor="ops",
            backup_path=str(dst_abs),
        )

        return str(dst_abs)

    def get_metrics_summary(self) -> dict[str, Any]:
        """
        Aggregate safe operational metrics across all subsystem lifecycles.
        Excludes all secrets, passwords, tokens, and tracebacks.
        """
        cursor = self._connection.cursor()
        try:
            # Discovery runs
            cursor.execute("SELECT status, count(*) as count FROM discovery_runs GROUP BY status")
            discovery_run_counts = {row["status"]: row["count"] for row in cursor.fetchall()}
            total_discovery_runs = sum(discovery_run_counts.values())

            # Discovery candidates
            cursor.execute("SELECT status, count(*) as count FROM discovery_candidates GROUP BY status")
            candidate_counts = {row["status"]: row["count"] for row in cursor.fetchall()}
            total_candidates = sum(candidate_counts.values())

            # Discovery jobs
            cursor.execute("SELECT state, count(*) as count FROM discovery_jobs GROUP BY state")
            job_counts = {row["state"]: row["count"] for row in cursor.fetchall()}

            # Leads
            cursor.execute("SELECT count(*) as count FROM leads")
            total_leads = cursor.fetchone()["count"]

            # Outreach campaigns
            cursor.execute("SELECT status, count(*) as count FROM outreach_campaigns GROUP BY status")
            campaign_counts = {row["status"]: row["count"] for row in cursor.fetchall()}
            total_campaigns = sum(campaign_counts.values())

            # Email drafts
            cursor.execute("SELECT status, count(*) as count FROM email_drafts GROUP BY status")
            draft_counts = {row["status"]: row["count"] for row in cursor.fetchall()}
            total_drafts = sum(draft_counts.values())

            # AI Generations
            cursor.execute("SELECT status, count(*) as count FROM ai_generation_records GROUP BY status")
            ai_gen_counts = {row["status"]: row["count"] for row in cursor.fetchall()}
            total_ai_generations = sum(ai_gen_counts.values())

            cursor.execute("SELECT validation_status, count(*) as count FROM ai_generation_records GROUP BY validation_status")
            ai_val_counts = {row["validation_status"]: row["count"] for row in cursor.fetchall()}

            # Send logs
            cursor.execute("SELECT status, count(*) as count FROM send_log GROUP BY status")
            send_counts = {row["status"]: row["count"] for row in cursor.fetchall()}

            # Audit events
            cursor.execute("SELECT count(*) as count FROM audit_log")
            total_audit_events = cursor.fetchone()["count"]

            # Suppressions
            cursor.execute("SELECT count(*) as count FROM suppressions")
            total_suppressions = cursor.fetchone()["count"]

            return {
                "discovery": {
                    "total_runs": total_discovery_runs,
                    "runs_by_status": discovery_run_counts,
                    "total_candidates": total_candidates,
                    "candidates_by_status": candidate_counts,
                    "jobs_by_state": job_counts,
                },
                "outreach": {
                    "total_leads": total_leads,
                    "total_campaigns": total_campaigns,
                    "campaigns_by_status": campaign_counts,
                    "total_drafts": total_drafts,
                    "drafts_by_status": draft_counts,
                    "simulations_sent": send_counts.get("sent_simulated", 0),
                    "blocked_sends": send_counts.get("blocked", 0),
                    "total_suppressions": total_suppressions,
                },
                "ai_intelligence": {
                    "total_generations": total_ai_generations,
                    "generations_by_status": ai_gen_counts,
                    "validation_passed": ai_val_counts.get("passed", 0),
                    "validation_failed": ai_val_counts.get("failed", 0),
                },
                "observability": {
                    "total_audit_events": total_audit_events,
                },
            }
        finally:
            cursor.close()

    # --- Phase 5.1 Provider Gateway & Circuit Persistence ---

    def save_provider_event(
        self,
        provider: str,
        category: str,
        operation: str,
        request_id: str | None = None,
        duration_ms: int = 0,
        success: bool = True,
        error_code: str | None = None,
        retry_count: int = 0,
        fallback_used: bool = False,
    ) -> str:
        from uuid import uuid4
        event_id = str(uuid4())
        created_at = now()
        self._write(
            """
            INSERT INTO provider_events (
                id, provider, category, operation, request_id,
                duration_ms, success, error_code, retry_count, fallback_used, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                provider,
                category,
                operation,
                request_id,
                duration_ms,
                1 if success else 0,
                error_code,
                retry_count,
                1 if fallback_used else 0,
                created_at,
            ),
        )
        return event_id

    def list_provider_events(
        self,
        provider: str | None = None,
        category: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM provider_events WHERE 1=1"
        params: list[Any] = []
        if provider:
            query += " AND provider = ?"
            params.append(provider)
        if category:
            query += " AND category = ?"
            params.append(category)
        query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        rows = self._fetchall(query, tuple(params))
        return [
            {
                "id": r["id"],
                "provider": r["provider"],
                "category": r["category"],
                "operation": r["operation"],
                "request_id": r["request_id"],
                "duration_ms": r["duration_ms"],
                "success": bool(r["success"]),
                "error_code": r["error_code"],
                "retry_count": r["retry_count"],
                "fallback_used": bool(r["fallback_used"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def save_circuit_state(
        self,
        provider: str,
        category: str,
        state: str,
        failure_count: int = 0,
        last_failure_at: str | None = None,
        opened_at: str | None = None,
    ) -> None:
        updated_at = now()
        self._write(
            """
            INSERT INTO provider_circuit_state (
                provider, category, state, failure_count, last_failure_at, opened_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, category) DO UPDATE SET
                state = excluded.state,
                failure_count = excluded.failure_count,
                last_failure_at = excluded.last_failure_at,
                opened_at = excluded.opened_at,
                updated_at = excluded.updated_at
            """,
            (provider, category, state, failure_count, last_failure_at, opened_at, updated_at),
        )

    def get_circuit_state(self, provider: str, category: str) -> dict[str, Any] | None:
        row = self._fetchone(
            "SELECT * FROM provider_circuit_state WHERE provider = ? AND category = ?",
            (provider, category),
        )
        if not row:
            return None
        return {
            "provider": row["provider"],
            "category": row["category"],
            "state": row["state"],
            "failure_count": row["failure_count"],
            "last_failure_at": row["last_failure_at"],
            "opened_at": row["opened_at"],
            "updated_at": row["updated_at"],
        }

    def create_provider_pilot_run(self, run: ProviderPilotRun | dict[str, Any]) -> str:
        if isinstance(run, ProviderPilotRun):
            run_id = run.id or str(uuid4())
            p_type = run.provider_type
            p_name = run.provider_name
            op = run.operation
            st = run.status
            s_at = run.started_at
            f_at = run.finished_at
            lat = run.latency_ms
            req_c = run.request_count
            res_c = run.result_count
            tok = json.dumps(run.token_usage)
            cost = run.estimated_cost
            val_st = run.validation_status
            err_c = run.error_code
            det = json.dumps(run.details)
            c_at = run.created_at or now()
        else:
            run_id = run.get("id") or str(uuid4())
            p_type = run.get("provider_type", "ai")
            p_name = run.get("provider_name", "mock")
            op = run.get("operation", "generation")
            st = run.get("status", "success")
            s_at = run.get("started_at", now())
            f_at = run.get("finished_at")
            lat = run.get("latency_ms", 0)
            req_c = run.get("request_count", 1)
            res_c = run.get("result_count", 0)
            tok = json.dumps(run.get("token_usage", {}))
            cost = float(run.get("estimated_cost", 0.0))
            val_st = run.get("validation_status")
            err_c = run.get("error_code")
            det = json.dumps(run.get("details", {}))
            c_at = run.get("created_at") or now()

        self._write(
            """
            INSERT INTO provider_pilot_runs (
                id, provider_type, provider_name, operation, status, started_at, finished_at,
                latency_ms, request_count, result_count, token_usage, estimated_cost,
                validation_status, error_code, details, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, p_type, p_name, op, st, s_at, f_at, lat, req_c, res_c, tok, cost, val_st, err_c, det, c_at),
        )
        return run_id

    def get_provider_pilot_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM provider_pilot_runs WHERE id = ?", (run_id,))
        if not row:
            return None
        d = dict(row)
        if isinstance(d.get("token_usage"), str):
            try:
                d["token_usage"] = json.loads(d["token_usage"])
            except Exception:
                d["token_usage"] = {}
        if isinstance(d.get("details"), str):
            try:
                d["details"] = json.loads(d["details"])
            except Exception:
                d["details"] = {}
        return d

    def list_provider_pilot_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._fetchall(
            "SELECT * FROM provider_pilot_runs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        results = []
        for row in rows:
            d = dict(row)
            if isinstance(d.get("token_usage"), str):
                try:
                    d["token_usage"] = json.loads(d["token_usage"])
                except Exception:
                    d["token_usage"] = {}
            if isinstance(d.get("details"), str):
                try:
                    d["details"] = json.loads(d["details"])
                except Exception:
                    d["details"] = {}
            results.append(d)
        return results

    # =========================================================================
    # Phase 6.1: Production Outreach Orchestration & Review Queue
    # =========================================================================

    def create_orchestration_run(self, run: OutreachOrchestrationRun) -> str:
        run_id = run.id or str(uuid4())
        c_at = run.created_at or now()
        met = json.dumps(run.metrics or {})
        self._write(
            """
            INSERT INTO outreach_orchestration_runs (
                id, status, campaign_id, is_dry_run, started_at, finished_at,
                duration_ms, metrics, error_summary, actor, request_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                run.status,
                run.campaign_id,
                1 if run.is_dry_run else 0,
                run.started_at,
                run.finished_at,
                run.duration_ms,
                met,
                run.error_summary,
                run.actor,
                run.request_id,
                c_at,
            ),
        )
        return run_id

    def update_orchestration_run(self, run: OutreachOrchestrationRun) -> None:
        met = json.dumps(run.metrics or {})
        self._write(
            """
            UPDATE outreach_orchestration_runs
            SET status = ?, campaign_id = ?, is_dry_run = ?, started_at = ?, finished_at = ?,
                duration_ms = ?, metrics = ?, error_summary = ?, actor = ?, request_id = ?
            WHERE id = ?
            """,
            (
                run.status,
                run.campaign_id,
                1 if run.is_dry_run else 0,
                run.started_at,
                run.finished_at,
                run.duration_ms,
                met,
                run.error_summary,
                run.actor,
                run.request_id,
                run.id,
            ),
        )

    def get_orchestration_run(self, run_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM outreach_orchestration_runs WHERE id = ?", (run_id,))
        if not row:
            raise KeyError("ORCHESTRATION_RUN_NOT_FOUND")
        return row

    def list_orchestration_runs(self, limit: int = 50, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall(
            "SELECT * FROM outreach_orchestration_runs ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
