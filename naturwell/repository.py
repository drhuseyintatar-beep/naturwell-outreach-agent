from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

from .logging import get_request_id

from .persistence.common import FAILED_VALIDATION_STATUSES, compute_next_run, now  # noqa: F401 (re-exported)
from .persistence.leads import LeadsMixin
from .persistence.discovery import DiscoveryMixin
from .persistence.send_log import SendLogMixin
from .persistence.discovery_runs import DiscoveryRunsMixin
from .persistence.outreach import OutreachMixin
from .persistence.operations import OperationsMixin
from .persistence.execution import ExecutionMixin


class Repository(
    LeadsMixin,
    DiscoveryMixin,
    SendLogMixin,
    DiscoveryRunsMixin,
    OutreachMixin,
    OperationsMixin,
    ExecutionMixin,
):
    """Thread-safe SQLite repository for leads, campaigns, drafts, suppressions, discovery candidates, and audit trails."""

    def __init__(self, database_path: str):
        self.database_path = database_path
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        self.db: sqlite3.Connection | None = sqlite3.connect(
            database_path,
            check_same_thread=False,
            timeout=30.0,
            isolation_level=None,
        )
        self.db.row_factory = sqlite3.Row
        self._configure_connection()
        self._migrate()

    def _configure_connection(self) -> None:
        if self.db is None:
            return
        cursor = self.db.cursor()
        try:
            cursor.execute("PRAGMA journal_mode = WAL;")
            cursor.execute("PRAGMA busy_timeout = 5000;")
            cursor.execute("PRAGMA synchronous = NORMAL;")
            cursor.execute("PRAGMA foreign_keys = ON;")
        finally:
            cursor.close()

    def close(self) -> None:
        """Deterministically close the database connection and truncate WAL files on Windows."""
        connection, self.db = self.db, None
        if connection is not None:
            try:
                cursor = connection.cursor()
                cursor.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                cursor.close()
            except Exception:
                pass
            try:
                connection.close()
            except Exception:
                pass

    def __enter__(self) -> "Repository":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    @property
    def _connection(self) -> sqlite3.Connection:
        if self.db is None:
            raise RuntimeError("REPOSITORY_CLOSED")
        return self.db

    def _write(self, statement: str, parameters: tuple | dict = ()) -> None:
        cursor = self._connection.cursor()
        try:
            cursor.execute(statement, parameters)
            self._connection.commit()
        finally:
            cursor.close()

    def _fetchone(self, statement: str, parameters: tuple = ()) -> sqlite3.Row | None:
        cursor = self._connection.cursor()
        try:
            cursor.execute(statement, parameters)
            return cursor.fetchone()
        finally:
            cursor.close()

    def _fetchall(self, statement: str, parameters: tuple = ()) -> list[sqlite3.Row]:
        cursor = self._connection.cursor()
        try:
            cursor.execute(statement, parameters)
            return cursor.fetchall()
        finally:
            cursor.close()

    def _migrate(self) -> None:
        cursor = self._connection.cursor()
        try:
            cursor.executescript("""
            CREATE TABLE IF NOT EXISTS leads (
                id TEXT PRIMARY KEY,
                company_name TEXT NOT NULL,
                website_url TEXT NOT NULL,
                website_key TEXT NOT NULL UNIQUE,
                market TEXT NOT NULL,
                sector TEXT NOT NULL,
                contact_email TEXT,
                contact_name TEXT,
                website_languages TEXT NOT NULL,
                audience_language TEXT,
                evidence TEXT NOT NULL,
                score INTEGER,
                score_rationale TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_lead_email ON leads(contact_email) WHERE contact_email IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_lead_website_key ON leads(website_key);

            CREATE TABLE IF NOT EXISTS campaigns (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                market TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY,
                lead_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                language TEXT NOT NULL,
                subjects TEXT NOT NULL,
                selected_subject TEXT,
                body TEXT NOT NULL,
                evidence TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft',
                approved_by TEXT,
                approved_at TEXT,
                rejection_reason TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE CASCADE,
                FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_draft_lead ON drafts(lead_id);
            CREATE INDEX IF NOT EXISTS idx_draft_status ON drafts(status);

            CREATE TABLE IF NOT EXISTS suppressions (
                email TEXT PRIMARY KEY,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS send_log (
                id TEXT PRIMARY KEY,
                draft_id TEXT,
                lead_id TEXT,
                recipient TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                error_code TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_send_recipient ON send_log(recipient);

            CREATE TABLE IF NOT EXISTS audit_log (
                id TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                actor TEXT,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL,
                request_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action);
            CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
            CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_log(actor);
            CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity_type, entity_id);

            CREATE TABLE IF NOT EXISTS discovery_candidates (
                id TEXT PRIMARY KEY,
                company_name TEXT NOT NULL,
                website_url TEXT NOT NULL,
                website_key TEXT NOT NULL UNIQUE,
                market TEXT NOT NULL,
                sector TEXT NOT NULL,
                contact_email TEXT,
                contact_name TEXT,
                website_languages TEXT NOT NULL,
                audience_language TEXT,
                evidence TEXT NOT NULL,
                discovery_source TEXT NOT NULL,
                discovery_run_id TEXT,
                score INTEGER,
                score_rationale TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                qualification_reason TEXT,
                promoted_lead_id TEXT,
                discovered_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT,
                FOREIGN KEY (promoted_lead_id) REFERENCES leads(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_candidate_status ON discovery_candidates(status);
            CREATE TABLE IF NOT EXISTS discovery_runs (
                id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                adapter_type TEXT NOT NULL,
                query TEXT NOT NULL,
                market TEXT NOT NULL,
                requested_limit INTEGER NOT NULL,
                search_depth INTEGER NOT NULL,
                fetch_impressum INTEGER NOT NULL,
                auto_qualify INTEGER NOT NULL,
                discovered_count INTEGER NOT NULL DEFAULT 0,
                fetched_count INTEGER NOT NULL DEFAULT 0,
                candidate_count INTEGER NOT NULL DEFAULT 0,
                qualified_count INTEGER NOT NULL DEFAULT 0,
                rejected_count INTEGER NOT NULL DEFAULT 0,
                promoted_count INTEGER NOT NULL DEFAULT 0,
                robots_blocked_count INTEGER NOT NULL DEFAULT 0,
                ssrf_blocked_count INTEGER NOT NULL DEFAULT 0,
                fetch_error_count INTEGER NOT NULL DEFAULT 0,
                timeout_count INTEGER NOT NULL DEFAULT 0,
                duplicate_count INTEGER NOT NULL DEFAULT 0,
                rejection_summary TEXT NOT NULL DEFAULT '{}',
                error_summary TEXT NOT NULL DEFAULT '{}',
                duration_ms INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_discovery_run_status ON discovery_runs(status);
            CREATE INDEX IF NOT EXISTS idx_discovery_run_created ON discovery_runs(created_at);

            CREATE TABLE IF NOT EXISTS discovery_jobs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                query TEXT NOT NULL DEFAULT '',
                market TEXT NOT NULL DEFAULT 'DE',
                adapter_type TEXT NOT NULL DEFAULT 'mock',
                requested_limit INTEGER NOT NULL DEFAULT 10,
                search_depth INTEGER NOT NULL DEFAULT 1,
                fetch_impressum INTEGER NOT NULL DEFAULT 1,
                auto_qualify INTEGER NOT NULL DEFAULT 1,
                state TEXT NOT NULL DEFAULT 'active',
                schedule TEXT NOT NULL DEFAULT 'daily',
                max_runs INTEGER,
                run_count INTEGER NOT NULL DEFAULT 0,
                last_run_id TEXT,
                last_run_at TEXT,
                next_run_at TEXT,
                locked_by TEXT,
                lease_until TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 3,
                created_at TEXT NOT NULL,
                updated_at TEXT,
                FOREIGN KEY (last_run_id) REFERENCES discovery_runs(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_discovery_job_state ON discovery_jobs(state);
            CREATE INDEX IF NOT EXISTS idx_discovery_job_next_run ON discovery_jobs(next_run_at);
            CREATE INDEX IF NOT EXISTS idx_discovery_job_created ON discovery_jobs(created_at);

            CREATE TABLE IF NOT EXISTS outreach_campaigns (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                market TEXT NOT NULL DEFAULT 'DE',
                language TEXT NOT NULL DEFAULT 'de',
                status TEXT NOT NULL DEFAULT 'draft',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'operator',
                approved_at TEXT,
                approved_by TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_outreach_campaign_status ON outreach_campaigns(status);
            CREATE INDEX IF NOT EXISTS idx_outreach_campaign_created ON outreach_campaigns(created_at);

            CREATE TABLE IF NOT EXISTS campaign_recipients (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                lead_id TEXT NOT NULL,
                email TEXT NOT NULL,
                company_name TEXT NOT NULL,
                contact_name TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_error TEXT,
                FOREIGN KEY (campaign_id) REFERENCES outreach_campaigns(id) ON DELETE CASCADE,
                FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE CASCADE,
                UNIQUE(campaign_id, lead_id),
                UNIQUE(campaign_id, email)
            );
            CREATE INDEX IF NOT EXISTS idx_campaign_recipients_campaign ON campaign_recipients(campaign_id);
            CREATE INDEX IF NOT EXISTS idx_campaign_recipients_lead ON campaign_recipients(lead_id);
            CREATE INDEX IF NOT EXISTS idx_campaign_recipients_status ON campaign_recipients(status);

            CREATE TABLE IF NOT EXISTS email_drafts (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL UNIQUE,
                lead_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                subject_variants TEXT NOT NULL DEFAULT '[]',
                selected_subject TEXT,
                body_text TEXT NOT NULL,
                language TEXT NOT NULL DEFAULT 'de',
                personalization_context TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'generated',
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                approved_at TEXT,
                approved_by TEXT,
                rejected_at TEXT,
                rejected_by TEXT,
                rejection_reason TEXT,
                FOREIGN KEY (campaign_id) REFERENCES outreach_campaigns(id) ON DELETE CASCADE,
                FOREIGN KEY (recipient_id) REFERENCES campaign_recipients(id) ON DELETE CASCADE,
                FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_email_drafts_campaign ON email_drafts(campaign_id);
            CREATE INDEX IF NOT EXISTS idx_email_drafts_recipient ON email_drafts(recipient_id);
            CREATE INDEX IF NOT EXISTS idx_email_drafts_status ON email_drafts(status);

            CREATE TABLE IF NOT EXISTS email_draft_versions (
                id TEXT PRIMARY KEY,
                draft_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                subject TEXT NOT NULL,
                body_text TEXT NOT NULL,
                change_summary TEXT,
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'operator',
                FOREIGN KEY (draft_id) REFERENCES email_drafts(id) ON DELETE CASCADE,
                UNIQUE(draft_id, version)
            );
            CREATE INDEX IF NOT EXISTS idx_email_draft_versions_draft ON email_draft_versions(draft_id);

            CREATE TABLE IF NOT EXISTS ai_generation_records (
                id TEXT PRIMARY KEY,
                draft_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL,
                lead_id TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'mock',
                model TEXT NOT NULL DEFAULT 'naturwell-outreach-v1',
                prompt_version TEXT NOT NULL DEFAULT 'v1',
                subject_variants TEXT NOT NULL DEFAULT '[]',
                body_text TEXT NOT NULL,
                personalization_context TEXT NOT NULL DEFAULT '{}',
                evidence_references TEXT NOT NULL DEFAULT '[]',
                confidence_score REAL NOT NULL DEFAULT 1.0,
                validation_status TEXT NOT NULL DEFAULT 'passed',
                validation_issues TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'success',
                error_message TEXT,
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'ai_engine',
                FOREIGN KEY (draft_id) REFERENCES email_drafts(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_ai_generation_draft ON ai_generation_records(draft_id);
            CREATE INDEX IF NOT EXISTS idx_ai_generation_campaign ON ai_generation_records(campaign_id);
            CREATE INDEX IF NOT EXISTS idx_ai_generation_created ON ai_generation_records(created_at);

            CREATE TABLE IF NOT EXISTS idempotency_keys (
                key TEXT PRIMARY KEY,
                endpoint TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                response_body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_idempotency_created ON idempotency_keys(created_at);

            CREATE TABLE IF NOT EXISTS provider_health (
                provider TEXT NOT NULL,
                category TEXT NOT NULL,
                status TEXT NOT NULL,
                last_error_code TEXT,
                last_success_at TEXT,
                failure_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (provider, category)
            );

            CREATE TABLE IF NOT EXISTS provider_events (
                id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                category TEXT NOT NULL,
                operation TEXT NOT NULL,
                request_id TEXT,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                success INTEGER NOT NULL DEFAULT 1,
                error_code TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                fallback_used INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_provider_events_provider ON provider_events(provider);
            CREATE INDEX IF NOT EXISTS idx_provider_events_created ON provider_events(created_at);

            CREATE TABLE IF NOT EXISTS provider_circuit_state (
                provider TEXT NOT NULL,
                category TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'CLOSED',
                failure_count INTEGER NOT NULL DEFAULT 0,
                last_failure_at TEXT,
                opened_at TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (provider, category)
            );

            CREATE TABLE IF NOT EXISTS provider_pilot_runs (
                id TEXT PRIMARY KEY,
                provider_type TEXT NOT NULL,
                provider_name TEXT NOT NULL,
                operation TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                request_count INTEGER NOT NULL DEFAULT 1,
                result_count INTEGER NOT NULL DEFAULT 0,
                token_usage TEXT NOT NULL DEFAULT '{}',
                estimated_cost REAL NOT NULL DEFAULT 0.0,
                validation_status TEXT,
                error_code TEXT,
                details TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_pilot_runs_provider ON provider_pilot_runs(provider_name);
            CREATE INDEX IF NOT EXISTS idx_pilot_runs_created ON provider_pilot_runs(created_at);

            CREATE TABLE IF NOT EXISTS outreach_orchestration_runs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                campaign_id TEXT,
                is_dry_run INTEGER NOT NULL DEFAULT 0,
                started_at TEXT,
                finished_at TEXT,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                metrics TEXT NOT NULL DEFAULT '{}',
                error_summary TEXT,
                actor TEXT NOT NULL DEFAULT 'orchestrator',
                request_id TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_orchestration_runs_status ON outreach_orchestration_runs(status);
            CREATE INDEX IF NOT EXISTS idx_orchestration_runs_created ON outreach_orchestration_runs(created_at);

            CREATE TABLE IF NOT EXISTS outreach_review_queue (
                id TEXT PRIMARY KEY,
                draft_id TEXT NOT NULL UNIQUE,
                campaign_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL,
                lead_id TEXT NOT NULL,
                priority_score INTEGER NOT NULL DEFAULT 0,
                priority_band TEXT NOT NULL DEFAULT 'C',
                status TEXT NOT NULL DEFAULT 'pending_review',
                validation_status TEXT NOT NULL DEFAULT 'passed',
                validation_issues TEXT NOT NULL DEFAULT '[]',
                assigned_to TEXT,
                decision_by TEXT,
                decision_at TEXT,
                decision_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_review_queue_status ON outreach_review_queue(status);
            CREATE INDEX IF NOT EXISTS idx_review_queue_campaign ON outreach_review_queue(campaign_id);
            CREATE INDEX IF NOT EXISTS idx_review_queue_priority ON outreach_review_queue(priority_score DESC);

            CREATE TABLE IF NOT EXISTS execution_intents (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL,
                draft_id TEXT NOT NULL,
                approval_id TEXT,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                eligibility_snapshot TEXT NOT NULL,
                simulation_only INTEGER NOT NULL DEFAULT 1,
                provider TEXT NOT NULL DEFAULT 'mock',
                idempotency_key TEXT UNIQUE,
                executed_at TEXT,
                error_code TEXT,
                requested_by TEXT DEFAULT 'system',
                FOREIGN KEY (campaign_id) REFERENCES outreach_campaigns(id) ON DELETE CASCADE,
                FOREIGN KEY (recipient_id) REFERENCES campaign_recipients(id) ON DELETE CASCADE,
                FOREIGN KEY (draft_id) REFERENCES email_drafts(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_exec_intents_campaign ON execution_intents(campaign_id);
            CREATE INDEX IF NOT EXISTS idx_exec_intents_recipient ON execution_intents(recipient_id);
            CREATE INDEX IF NOT EXISTS idx_exec_intents_draft ON execution_intents(draft_id);
            CREATE INDEX IF NOT EXISTS idx_exec_intents_status ON execution_intents(status);
            CREATE INDEX IF NOT EXISTS idx_exec_intents_created ON execution_intents(created_at);
            CREATE INDEX IF NOT EXISTS idx_exec_intents_idempotency ON execution_intents(idempotency_key);

            CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
            BEFORE UPDATE ON audit_log
            BEGIN
                SELECT RAISE(FAIL, 'AUDIT_LOG_IMMUTABLE: Updates to audit_log are prohibited.');
            END;

            CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
            BEFORE DELETE ON audit_log
            BEGIN
                SELECT RAISE(FAIL, 'AUDIT_LOG_IMMUTABLE: Deletions from audit_log are prohibited.');
            END;
            """)
            self._connection.commit()

            # Ensure backward-compatible migrations for optional columns
            self._ensure_column("leads", "score_rationale", "TEXT")
            self._ensure_column("drafts", "selected_subject", "TEXT")
            self._ensure_column("drafts", "rejection_reason", "TEXT")
            self._ensure_column("discovery_candidates", "discovery_run_id", "TEXT")
            self._ensure_column("discovery_candidates", "updated_at", "TEXT")
            self._ensure_column("discovery_runs", "job_id", "TEXT")
            self._ensure_column("discovery_jobs", "locked_by", "TEXT")
            self._ensure_column("discovery_jobs", "lease_until", "TEXT")
            self._ensure_column("discovery_jobs", "consecutive_failures", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("discovery_jobs", "max_retries", "INTEGER NOT NULL DEFAULT 3")
            self._ensure_column("email_drafts", "ai_generation_id", "TEXT")
            self._ensure_column("email_drafts", "validation_status", "TEXT NOT NULL DEFAULT 'pending'")
            self._ensure_column("email_drafts", "validation_issues", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column("outreach_campaigns", "execution_enabled", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("outreach_campaigns", "send_kill_switch", "INTEGER NOT NULL DEFAULT 1")

            # Phase 5.0 Production Hardening Columns
            self._ensure_column("audit_log", "request_id", "TEXT")
            self._ensure_column("email_drafts", "approved_version", "INTEGER")
            self._ensure_column("email_drafts", "approved_version_id", "TEXT")
            self._ensure_column("email_drafts", "request_id", "TEXT")
            self._ensure_column("ai_generation_records", "generation_attempt_id", "TEXT")
            self._ensure_column("ai_generation_records", "request_id", "TEXT")
            self._ensure_column("ai_generation_records", "retry_count", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("ai_generation_records", "started_at", "TEXT")
            self._ensure_column("ai_generation_records", "finished_at", "TEXT")
            self._ensure_column("ai_generation_records", "failure_code", "TEXT")

            cursor.execute("CREATE INDEX IF NOT EXISTS idx_candidate_discovery_run ON discovery_candidates(discovery_run_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_candidate_market ON discovery_candidates(market);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_candidate_score ON discovery_candidates(score);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_discovery_run_job ON discovery_runs(job_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_discovery_job_lease ON discovery_jobs(lease_until);")
            self._connection.commit()
        finally:
            cursor.close()

    def _ensure_column(self, table: str, column: str, col_type: str) -> None:
        cursor = self._connection.cursor()
        try:
            cursor.execute(f"PRAGMA table_info({table})")
            columns = [row["name"] for row in cursor.fetchall()]
            if column not in columns:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
                self._connection.commit()
        finally:
            cursor.close()

    @staticmethod
    def website_key(url: str) -> str:
        """Deterministic website key normalization stripping protocol, www, ports, paths, query, hash."""
        if not url:
            return ""
        cleaned = url.strip().lower()
        cleaned = re.sub(r"^https?://", "", cleaned)
        cleaned = re.sub(r"^www\.", "", cleaned)
        cleaned = cleaned.split("/")[0]
        cleaned = cleaned.split("?")[0]
        cleaned = cleaned.split("#")[0]
        cleaned = cleaned.split(":")[0]  # strip port
        return cleaned.strip()

    @staticmethod
    def normalize_email(email: str | None) -> str | None:
        if not email:
            return None
        cleaned = email.strip().lower()
        return cleaned if cleaned else None

    # --- Audit Logging ---
    def _insert_audit_cursor(
        self,
        cursor: sqlite3.Cursor,
        action: str,
        entity_type: str,
        entity_id: str,
        actor: str | None = None,
        details: Any = None,
        created_at: str | None = None,
        request_id: str | None = None,
    ) -> None:
        curr_ts = created_at or now()
        req_id = request_id or get_request_id()
        det_json = json.dumps(details, default=str) if not isinstance(details, str) else details
        cursor.execute(
            """
            INSERT INTO audit_log (id, action, entity_type, entity_id, actor, details, created_at, request_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (str(uuid4()), action, entity_type, str(entity_id), actor, det_json, curr_ts, req_id),
        )

    def audit(
        self,
        action: str,
        entity_type: str,
        entity_id: str,
        actor: str | None = None,
        request_id: str | None = None,
        **details: object,
    ) -> None:
        req_id = request_id or get_request_id()
        self._write(
            """
            INSERT INTO audit_log (id, action, entity_type, entity_id, actor, details, created_at, request_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (str(uuid4()), action, entity_type, str(entity_id), actor, json.dumps(details, default=str), now(), req_id),
        )

    def add_audit_event(
        self,
        action: str,
        entity_type: str,
        entity_id: str,
        actor: str | None = None,
        details: Any = None,
        request_id: str | None = None,
    ) -> str:
        aid = str(uuid4())
        curr_ts = now()
        req_id = request_id or get_request_id()
        det_json = json.dumps(details, default=str) if not isinstance(details, str) else details
        self._write(
            """
            INSERT INTO audit_log (id, action, entity_type, entity_id, actor, details, created_at, request_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (aid, action, entity_type, str(entity_id), actor, det_json, curr_ts, req_id),
        )
        return aid

    def list_audit_logs(
        self,
        limit: int = 100,
        offset: int = 0,
        action: str | None = None,
        entity_type: str | None = None,
        actor: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[sqlite3.Row]:
        query = "SELECT * FROM audit_log WHERE 1=1"
        params: list[Any] = []

        if action:
            query += " AND action = ?"
            params.append(action)
        if entity_type:
            query += " AND entity_type = ?"
            params.append(entity_type)
        if actor:
            query += " AND actor = ?"
            params.append(actor)
        if start_date:
            query += " AND created_at >= ?"
            params.append(start_date)
        if end_date:
            query += " AND created_at <= ?"
            params.append(end_date)

        query += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        return self._fetchall(query, tuple(params))

    def count_audit_logs(
        self,
        action: str | None = None,
        entity_type: str | None = None,
        actor: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> int:
        query = "SELECT COUNT(*) as count FROM audit_log WHERE 1=1"
        params: list[Any] = []

        if action:
            query += " AND action = ?"
            params.append(action)
        if entity_type:
            query += " AND entity_type = ?"
            params.append(entity_type)
        if actor:
            query += " AND actor = ?"
            params.append(actor)
        if start_date:
            query += " AND created_at >= ?"
            params.append(start_date)
        if end_date:
            query += " AND created_at <= ?"
            params.append(end_date)

        row = self._fetchone(query, tuple(params))
        return row["count"] if row else 0









