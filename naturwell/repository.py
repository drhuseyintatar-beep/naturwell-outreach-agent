from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .logging import get_request_id, logger
from .models import (
    AIGenerationRecord,
    CampaignRecipient,
    DiscoveryCandidate,
    DiscoveryJob,
    DiscoveryRun,
    EmailDraft,
    EmailDraftVersion,
    Evidence,
    ExecutionIntent,
    LeadInput,
    OutreachCampaign,
    OutreachOrchestrationRun,
    OutreachReviewQueueItem,
    ProviderPilotRun,
    ValidationResult,
)

# Every status value the codebase writes for a draft that did not pass the
# hallucination guard. Approval must reject all of them, not only "failed".
FAILED_VALIDATION_STATUSES = frozenset({"failed", "validation_failed", "error"})


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_next_run(schedule: str, from_time: datetime | str | None = None) -> str | None:
    """Deterministically calculate next run ISO timestamp based on schedule."""
    if schedule == "manual":
        return None

    if from_time is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(from_time, str):
        clean_ts = from_time.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(clean_ts)
        except Exception:
            dt = datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    elif isinstance(from_time, datetime):
        dt = from_time
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = datetime.now(timezone.utc)

    if schedule == "daily":
        return (dt + timedelta(days=1)).isoformat()
    elif schedule == "weekly":
        return (dt + timedelta(days=7)).isoformat()
    return None


class Repository:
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

    # --- Leads ---
    def add_lead(self, lead: LeadInput) -> str:
        normalized_email = self.normalize_email(lead.contact_email)
        if normalized_email and self.is_suppressed(normalized_email):
            raise ValueError("SUPPRESSED_RECIPIENT")

        norm_key = self.website_key(lead.website_url)
        if not norm_key:
            raise ValueError("INVALID_WEBSITE_URL")

        lead_id = str(uuid4())
        try:
            self._write(
                """
                INSERT INTO leads (
                    id, company_name, website_url, website_key, market, sector,
                    contact_email, contact_name, website_languages, audience_language,
                    evidence, score, score_rationale, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'new', ?)
                """,
                (
                    lead_id,
                    lead.company_name.strip(),
                    lead.website_url.strip(),
                    norm_key,
                    lead.market.strip().upper(),
                    lead.sector.strip(),
                    normalized_email,
                    lead.contact_name.strip() if lead.contact_name else None,
                    json.dumps(lead.website_languages),
                    lead.audience_language.strip().lower() if lead.audience_language else None,
                    json.dumps([e.__dict__ for e in lead.evidence]),
                    now(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("DUPLICATE_LEAD") from exc

        self.audit(
            "lead_created",
            "lead",
            lead_id,
            actor="system",
            company_name=lead.company_name,
            market=lead.market,
            evidence_count=len(lead.evidence),
        )
        return lead_id

    def get_lead(self, lead_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM leads WHERE id=?", (lead_id,))
        if not row:
            raise KeyError("LEAD_NOT_FOUND")
        return row

    def list_leads(self, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall("SELECT * FROM leads ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))

    def update_lead_score(self, lead_id: str, score: int, rationale: list[str]) -> None:
        self.get_lead(lead_id)
        self._write(
            "UPDATE leads SET score=?, score_rationale=? WHERE id=?",
            (score, json.dumps(rationale), lead_id),
        )

    # --- Campaigns ---
    def add_campaign(self, name: str, market: str = "DE") -> str:
        cid = str(uuid4())
        self._write(
            "INSERT INTO campaigns VALUES (?, ?, ?, 'draft', ?)",
            (cid, name.strip(), market.strip().upper(), now()),
        )
        self.audit("campaign_created", "campaign", cid, actor="operator", name=name, market=market)
        return cid

    def get_campaign(self, campaign_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        if not row:
            raise KeyError("CAMPAIGN_NOT_FOUND")
        return row

    def list_campaigns(self, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall("SELECT * FROM campaigns ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))

    # --- Suppressions ---
    def add_suppression(self, email: str, reason: str = "opt_out", actor: str = "operator") -> None:
        norm = self.normalize_email(email)
        if not norm:
            raise ValueError("INVALID_EMAIL")
        self._write("INSERT OR REPLACE INTO suppressions VALUES (?, ?, ?)", (norm, reason, now()))
        self.audit("suppressed", "recipient", norm, actor, reason=reason)

    def remove_suppression(self, email: str, actor: str = "operator") -> bool:
        norm = self.normalize_email(email)
        if not norm or not self.is_suppressed(norm):
            return False
        self._write("DELETE FROM suppressions WHERE email=?", (norm,))
        self.audit("suppression_removed", "recipient", norm, actor)
        return True

    def is_suppressed(self, email: str | None) -> bool:
        norm = self.normalize_email(email)
        if not norm:
            return False
        return bool(self._fetchone("SELECT 1 FROM suppressions WHERE email=?", (norm,)))

    def list_suppressions(self, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall("SELECT * FROM suppressions ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))

    # --- Drafts ---
    def create_draft(
        self,
        lead_id: str,
        campaign_id: str,
        language: str,
        subjects: list[str],
        body: str,
        evidence: list[Evidence],
    ) -> str:
        did = str(uuid4())
        default_selected_subject = subjects[0] if subjects else ""
        self._write(
            "INSERT INTO drafts VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', NULL, NULL, NULL, ?)",
            (
                did,
                lead_id,
                campaign_id,
                language,
                json.dumps(subjects),
                default_selected_subject,
                body,
                json.dumps([e.__dict__ for e in evidence]),
                now(),
            ),
        )
        self.audit(
            "draft_created",
            "draft",
            did,
            actor="system",
            lead_id=lead_id,
            campaign_id=campaign_id,
            language=language,
            subject_count=len(subjects),
        )
        return did

    def get_draft(self, draft_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM drafts WHERE id=?", (draft_id,))
        if not row:
            raise KeyError("DRAFT_NOT_FOUND")
        return row

    def list_drafts(self, status: str | None = None, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        if status:
            return self._fetchall(
                "SELECT * FROM drafts WHERE status=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (status, limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM drafts ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )

    def update_draft(
        self,
        draft_id: str,
        subjects: list[str] | None = None,
        body: str | None = None,
        selected_subject: str | None = None,
        actor: str = "operator",
    ) -> None:
        draft = self.get_draft(draft_id)
        if draft["status"] not in {"draft", "rejected"}:
            raise ValueError("CANNOT_EDIT_APPROVED_OR_SENT_DRAFT")

        new_subjects = json.dumps(subjects) if subjects is not None else draft["subjects"]
        new_body = body if body is not None else draft["body"]
        new_selected = selected_subject if selected_subject is not None else draft["selected_subject"]

        self._write(
            "UPDATE drafts SET subjects=?, body=?, selected_subject=?, status='draft', approved_by=NULL, approved_at=NULL WHERE id=?",
            (new_subjects, new_body, new_selected, draft_id),
        )
        self.audit("draft_updated", "draft", draft_id, actor, selected_subject=new_selected)

    def approve_draft(self, draft_id: str, actor: str) -> None:
        if not actor or not actor.strip():
            raise ValueError("ACTOR_REQUIRED")
        draft = self.get_draft(draft_id)
        if draft["status"] == "sent":
            raise ValueError("DRAFT_ALREADY_SENT")
        self._write(
            "UPDATE drafts SET status='approved', approved_by=?, approved_at=?, rejection_reason=NULL WHERE id=?",
            (actor.strip(), now(), draft_id),
        )
        self.audit("draft_approved", "draft", draft_id, actor.strip())

    def reject_draft(self, draft_id: str, actor: str, reason: str | None = None) -> None:
        if not actor or not actor.strip():
            raise ValueError("ACTOR_REQUIRED")
        draft = self.get_draft(draft_id)
        if draft["status"] == "sent":
            raise ValueError("CANNOT_REJECT_SENT_DRAFT")
        self._write(
            "UPDATE drafts SET status='rejected', approved_by=NULL, approved_at=NULL, rejection_reason=? WHERE id=?",
            (reason.strip() if reason else None, draft_id),
        )
        self.audit("draft_rejected", "draft", draft_id, actor.strip(), reason=reason)

    # --- Discovery Candidates ---
    def add_candidate(self, candidate: DiscoveryCandidate, run_id: str | None = None) -> str:
        norm_key = self.website_key(candidate.website_url)
        if not norm_key:
            raise ValueError("INVALID_WEBSITE_URL")

        cid = candidate.id or str(uuid4())
        normalized_email = self.normalize_email(candidate.contact_email)
        now_ts = now()
        disc_run_id = run_id or candidate.discovery_run_id
        created_ts = candidate.created_at or now_ts
        updated_ts = candidate.updated_at or created_ts

        try:
            self._write(
                """
                INSERT INTO discovery_candidates (
                    id, company_name, website_url, website_key, market, sector,
                    contact_email, contact_name, website_languages, audience_language,
                    evidence, discovery_source, discovery_run_id, score, score_rationale,
                    status, qualification_reason, promoted_lead_id, discovered_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    candidate.company_name.strip(),
                    candidate.website_url.strip(),
                    norm_key,
                    candidate.market.strip().upper(),
                    candidate.sector.strip(),
                    normalized_email,
                    candidate.contact_name.strip() if candidate.contact_name else None,
                    json.dumps(candidate.website_languages),
                    candidate.audience_language.strip().lower() if candidate.audience_language else None,
                    json.dumps([e.__dict__ for e in candidate.evidence]),
                    candidate.discovery_source,
                    disc_run_id,
                    candidate.score,
                    json.dumps(candidate.score_rationale) if candidate.score_rationale else None,
                    candidate.status,
                    candidate.qualification_reason,
                    candidate.promoted_lead_id,
                    candidate.discovered_at or now_ts,
                    created_ts,
                    updated_ts,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("DUPLICATE_CANDIDATE") from exc

        self.audit(
            "candidate_discovered",
            "candidate",
            cid,
            actor="discovery",
            company_name=candidate.company_name,
            source=candidate.discovery_source,
            discovery_run_id=disc_run_id,
        )
        return cid

    def get_candidate(self, candidate_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM discovery_candidates WHERE id=?", (candidate_id,))
        if not row:
            raise KeyError("CANDIDATE_NOT_FOUND")
        return row

    def list_candidates(
        self,
        status: str | None = None,
        qualification_status: str | None = None,
        market: str | None = None,
        discovery_source: str | None = None,
        minimum_score: int | None = None,
        maximum_score: int | None = None,
        has_email: bool | None = None,
        has_evidence: bool | None = None,
        website: str | None = None,
        email: str | None = None,
        run_id: str | None = None,
        discovery_run_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        sort_by: str = "score",
        sort_direction: str = "desc",
    ) -> list[sqlite3.Row]:
        # Strict sorting whitelist check
        allowed_sort_fields = {"created_at", "updated_at", "score", "status", "company_name", "discovered_at"}
        if sort_by not in allowed_sort_fields:
            raise ValueError(f"INVALID_SORT_FIELD: {sort_by}")

        direction = sort_direction.lower()
        if direction not in ("asc", "desc"):
            raise ValueError(f"INVALID_SORT_DIRECTION: {sort_direction}")

        bounded_limit = min(max(1, limit), 100)

        conditions: list[str] = []
        params: list[Any] = []

        effective_status = status or qualification_status
        if effective_status:
            conditions.append("status = ?")
            params.append(effective_status.strip().lower())

        if market:
            conditions.append("market = ?")
            params.append(market.strip().upper())

        if discovery_source:
            conditions.append("discovery_source = ?")
            params.append(discovery_source.strip())

        if minimum_score is not None:
            conditions.append("score >= ?")
            params.append(int(minimum_score))

        if maximum_score is not None:
            conditions.append("score <= ?")
            params.append(int(maximum_score))

        if has_email is True:
            conditions.append("contact_email IS NOT NULL AND contact_email != ''")
        elif has_email is False:
            conditions.append("(contact_email IS NULL OR contact_email = '')")

        if has_evidence is True:
            conditions.append("evidence IS NOT NULL AND evidence != '[]' AND evidence != ''")
        elif has_evidence is False:
            conditions.append("(evidence IS NULL OR evidence = '[]' OR evidence = '')")

        if website:
            conditions.append("(website_url LIKE ? OR website_key LIKE ?)")
            w_pat = f"%{website.strip()}%"
            params.extend([w_pat, w_pat])

        if email:
            conditions.append("contact_email LIKE ?")
            params.append(f"%{email.strip().lower()}%")

        effective_run_id = run_id or discovery_run_id
        if effective_run_id:
            conditions.append("discovery_run_id = ?")
            params.append(effective_run_id.strip())

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        
        if sort_by == "score":
            order_clause = f"ORDER BY (score IS NULL), score {direction.upper()}, created_at DESC"
        else:
            order_clause = f"ORDER BY {sort_by} {direction.upper()}"

        query = f"SELECT * FROM discovery_candidates {where_clause} {order_clause} LIMIT ? OFFSET ?"
        params.extend([bounded_limit, offset])

        return self._fetchall(query, tuple(params))

    def summarize_candidates(self) -> dict[str, Any]:
        """Aggregate workspace candidate counts, queues, and score distribution."""
        row = self._fetchone(
            """
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending,
                SUM(CASE WHEN status = 'qualified' THEN 1 ELSE 0 END) as qualified,
                SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) as rejected,
                SUM(CASE WHEN status = 'promoted' THEN 1 ELSE 0 END) as promoted,
                SUM(CASE WHEN contact_email IS NOT NULL AND contact_email != '' THEN 1 ELSE 0 END) as has_email_count,
                SUM(CASE WHEN evidence IS NOT NULL AND evidence != '[]' AND evidence != '' THEN 1 ELSE 0 END) as has_evidence_count,
                SUM(CASE WHEN score >= 0 AND score < 50 THEN 1 ELSE 0 END) as score_0_49,
                SUM(CASE WHEN score >= 50 AND score < 70 THEN 1 ELSE 0 END) as score_50_69,
                SUM(CASE WHEN score >= 70 AND score < 85 THEN 1 ELSE 0 END) as score_70_84,
                SUM(CASE WHEN score >= 85 THEN 1 ELSE 0 END) as score_85_100
            FROM discovery_candidates
            """
        )
        if not row:
            return {
                "total": 0, "pending": 0, "qualified": 0, "rejected": 0, "promoted": 0,
                "ready_for_review": 0, "has_contact_email_count": 0, "has_evidence_count": 0,
                "score_distribution": {"0_49": 0, "50_69": 0, "70_84": 0, "85_100": 0},
                "queue_distribution": {"READY_FOR_REVIEW": 0, "QUALIFIED": 0, "REJECTED": 0, "PENDING": 0, "PROMOTED": 0},
            }

        tot = row["total"] or 0
        pend = row["pending"] or 0
        qual = row["qualified"] or 0
        rej = row["rejected"] or 0
        prom = row["promoted"] or 0
        ready_review = pend + qual

        return {
            "total": tot,
            "pending": pend,
            "qualified": qual,
            "rejected": rej,
            "promoted": prom,
            "ready_for_review": ready_review,
            "has_contact_email_count": row["has_email_count"] or 0,
            "has_evidence_count": row["has_evidence_count"] or 0,
            "score_distribution": {
                "0_49": row["score_0_49"] or 0,
                "50_69": row["score_50_69"] or 0,
                "70_84": row["score_70_84"] or 0,
                "85_100": row["score_85_100"] or 0,
            },
            "queue_distribution": {
                "READY_FOR_REVIEW": ready_review,
                "QUALIFIED": qual,
                "REJECTED": rej,
                "PENDING": pend,
                "PROMOTED": prom,
            },
        }

    def update_candidate_qualification(
        self,
        candidate_id: str,
        status: str,
        score: int,
        rationale: list[str],
        reason: str,
    ) -> None:
        self.get_candidate(candidate_id)
        now_ts = now()
        self._write(
            "UPDATE discovery_candidates SET status=?, score=?, score_rationale=?, qualification_reason=?, updated_at=? WHERE id=?",
            (status, score, json.dumps(rationale), reason, now_ts, candidate_id),
        )
        self.audit(
            "candidate_qualified",
            "candidate",
            candidate_id,
            actor="system",
            status=status,
            score=score,
            reason=reason,
        )

    def reject_candidate(self, candidate_id: str, actor: str = "operator", reason: str = "NOT_RELEVANT") -> None:
        """Reject a candidate manually by operator with idempotency check."""
        cand = self.get_candidate(candidate_id)
        if cand["status"] == "promoted":
            raise ValueError("CANNOT_REJECT_PROMOTED_CANDIDATE")
        clean_reason = reason.strip() if reason else "NOT_RELEVANT"
        if cand["status"] == "rejected" and cand["qualification_reason"] == clean_reason:
            # Idempotent re-rejection with same reason
            return
        now_ts = now()
        self._write(
            "UPDATE discovery_candidates SET status='rejected', qualification_reason=?, updated_at=? WHERE id=?",
            (clean_reason, now_ts, candidate_id),
        )
        self.audit("candidate_rejected", "candidate", candidate_id, actor=actor, reason=clean_reason)

    def promote_candidate_to_lead(self, candidate_id: str, actor: str = "operator") -> str:
        """Promote a qualified candidate into an official Lead in the leads table."""
        candidate = self.get_candidate(candidate_id)
        if candidate["status"] == "promoted":
            return candidate["promoted_lead_id"]

        if candidate["status"] != "qualified":
            raise ValueError("ONLY_QUALIFIED_CANDIDATES_CAN_BE_PROMOTED")

        raw_evidence = json.loads(candidate["evidence"]) if candidate["evidence"] else []
        evidence_objs = [Evidence(**e) for e in raw_evidence]
        raw_langs = json.loads(candidate["website_languages"]) if candidate["website_languages"] else []

        lead_input = LeadInput(
            company_name=candidate["company_name"],
            website_url=candidate["website_url"],
            market=candidate["market"],
            sector=candidate["sector"],
            contact_email=candidate["contact_email"],
            contact_name=candidate["contact_name"],
            website_languages=raw_langs,
            audience_language=candidate["audience_language"],
            evidence=evidence_objs,
        )

        now_ts = now()
        try:
            lead_id = self.add_lead(lead_input)
        except ValueError as exc:
            # If lead already exists, link and mark promoted
            if "DUPLICATE_LEAD" in str(exc):
                existing_row = self._fetchone("SELECT id FROM leads WHERE website_key=?", (self.website_key(candidate["website_url"]),))
                if existing_row:
                    lead_id = existing_row["id"]
                    self._write(
                        "UPDATE discovery_candidates SET status='promoted', promoted_lead_id=?, updated_at=? WHERE id=?",
                        (lead_id, now_ts, candidate_id),
                    )
                    return lead_id
            raise

        if candidate["score"] is not None:
            rationale = json.loads(candidate["score_rationale"]) if candidate["score_rationale"] else []
            self.update_lead_score(lead_id, candidate["score"], rationale)

        self._write(
            "UPDATE discovery_candidates SET status='promoted', promoted_lead_id=?, updated_at=? WHERE id=?",
            (lead_id, now_ts, candidate_id),
        )
        self.audit("candidate_promoted", "candidate", candidate_id, actor=actor, lead_id=lead_id)
        return lead_id

    def bulk_promote_candidates(
        self,
        actor: str = "operator",
        limit: int = 100,
        candidate_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Batch promote qualified candidates safely with bounded limit."""
        max_limit = min(max(1, limit), 100)

        if candidate_ids is not None:
            target_ids = candidate_ids[:max_limit]
            placeholders = ",".join(["?"] * len(target_ids))
            rows = self._fetchall(f"SELECT * FROM discovery_candidates WHERE id IN ({placeholders})", tuple(target_ids)) if target_ids else []
        else:
            rows = self.list_candidates(status="qualified", limit=max_limit)

        promoted: list[dict[str, str]] = []
        promoted_ids: list[str] = []
        skipped_ids: list[str] = []
        reasons: dict[str, int] = {}
        skipped_count = 0
        rejected_count = 0
        failed_count = 0

        for r in rows:
            cid = r["id"]
            if r["status"] != "qualified":
                skipped_count += 1
                skipped_ids.append(cid)
                if r["status"] == "rejected":
                    rejected_count += 1
                reason_key = "ALREADY_PROMOTED" if r["status"] == "promoted" else f"SKIPPED_{r['status'].upper()}"
                reasons[reason_key] = reasons.get(reason_key, 0) + 1
                continue

            try:
                lead_id = self.promote_candidate_to_lead(cid, actor=actor)
                promoted.append({"candidate_id": cid, "lead_id": lead_id})
                promoted_ids.append(cid)
            except ValueError as exc:
                failed_count += 1
                skipped_ids.append(cid)
                err_str = str(exc)
                reasons[err_str] = reasons.get(err_str, 0) + 1
            except Exception as exc:
                failed_count += 1
                skipped_ids.append(cid)
                err_name = type(exc).__name__
                reasons[err_name] = reasons.get(err_name, 0) + 1

        return {
            "requested": len(rows),
            "promoted": len(promoted),
            "skipped": skipped_count,
            "rejected": rejected_count,
            "failed": failed_count,
            "errors": failed_count,
            "promoted_leads": promoted,
            "promoted_candidate_ids": promoted_ids,
            "skipped_candidate_ids": skipped_ids,
            "reasons": reasons,
            "promoted_count": len(promoted),  # backward compatibility
        }

    def promote_all_qualified(self, actor: str = "operator") -> list[dict[str, str]]:
        """Batch promote all currently qualified candidates returning list of promoted items."""
        res = self.bulk_promote_candidates(actor=actor, limit=100)
        return res["promoted_leads"]

    def get_run_candidates(
        self,
        run_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[dict[str, int], list[sqlite3.Row]]:
        """Retrieve candidates for a specific run along with summary counts."""
        self.get_discovery_run(run_id)  # verifies existence or raises KeyError
        bounded_limit = min(max(1, limit), 100)

        counts_row = self._fetchone(
            """
            SELECT 
                COUNT(*) as total,
                SUM(CASE WHEN status='qualified' THEN 1 ELSE 0 END) as qualified,
                SUM(CASE WHEN status='rejected' THEN 1 ELSE 0 END) as rejected,
                SUM(CASE WHEN status='promoted' THEN 1 ELSE 0 END) as promoted,
                SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) as pending
            FROM discovery_candidates
            WHERE discovery_run_id=?
            """,
            (run_id,),
        )

        candidate_counts = {
            "total": counts_row["total"] if counts_row and counts_row["total"] is not None else 0,
            "qualified": counts_row["qualified"] if counts_row and counts_row["qualified"] is not None else 0,
            "rejected": counts_row["rejected"] if counts_row and counts_row["rejected"] is not None else 0,
            "promoted": counts_row["promoted"] if counts_row and counts_row["promoted"] is not None else 0,
            "pending": counts_row["pending"] if counts_row and counts_row["pending"] is not None else 0,
        }

        rows = self._fetchall(
            "SELECT * FROM discovery_candidates WHERE discovery_run_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (run_id, bounded_limit, offset),
        )
        return candidate_counts, rows

    # --- Send Log ---
    def log_send(
        self,
        draft_id: str | None,
        lead_id: str | None,
        recipient: str,
        mode: str,
        status: str,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        result = {
            "id": str(uuid4()),
            "draft_id": draft_id,
            "lead_id": lead_id,
            "recipient": recipient,
            "mode": mode,
            "status": status,
            "error_code": error_code,
            "created_at": now(),
        }
        self._write(
            "INSERT INTO send_log VALUES (:id, :draft_id, :lead_id, :recipient, :mode, :status, :error_code, :created_at)",
            result,
        )
        self.audit(
            "send_attempt",
            "draft" if draft_id else "smtp-test",
            draft_id or "smtp-test",
            actor=None,
            recipient=recipient,
            mode=mode,
            status=status,
            error_code=error_code,
        )
        return result

    def list_send_logs(self, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall("SELECT * FROM send_log ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))

    # --- Discovery Runs ---
    def create_discovery_run(self, run: DiscoveryRun) -> str:
        run_id = run.id or str(uuid4())
        ts = run.created_at or now()

        if run.status not in {"running", "completed", "partial", "failed"}:
            raise ValueError("INVALID_STATUS")

        # Validate non-negative metrics
        for field in [
            "discovered_count", "fetched_count", "candidate_count", "qualified_count",
            "rejected_count", "promoted_count", "robots_blocked_count", "ssrf_blocked_count",
            "fetch_error_count", "timeout_count", "duplicate_count", "duration_ms",
        ]:
            val = getattr(run, field, 0)
            if val is not None and val < 0:
                raise ValueError("NEGATIVE_METRIC_NOT_ALLOWED")

        rej_summary = self._sanitize_summary_dict(run.rejection_summary)
        err_summary = self._sanitize_summary_dict(run.error_summary)

        self._write(
            """
            INSERT INTO discovery_runs (
                id, started_at, finished_at, status, adapter_type, query, market,
                requested_limit, search_depth, fetch_impressum, auto_qualify,
                discovered_count, fetched_count, candidate_count, qualified_count,
                rejected_count, promoted_count, robots_blocked_count, ssrf_blocked_count,
                fetch_error_count, timeout_count, duplicate_count, rejection_summary,
                error_summary, duration_ms, created_at, job_id
            ) VALUES (
                :id, :started_at, :finished_at, :status, :adapter_type, :query, :market,
                :requested_limit, :search_depth, :fetch_impressum, :auto_qualify,
                :discovered_count, :fetched_count, :candidate_count, :qualified_count,
                :rejected_count, :promoted_count, :robots_blocked_count, :ssrf_blocked_count,
                :fetch_error_count, :timeout_count, :duplicate_count, :rejection_summary,
                :error_summary, :duration_ms, :created_at, :job_id
            )
            """,
            {
                "id": run_id,
                "started_at": run.started_at or ts,
                "finished_at": run.finished_at,
                "status": run.status,
                "adapter_type": run.adapter_type,
                "query": run.query,
                "market": run.market,
                "requested_limit": run.requested_limit,
                "search_depth": run.search_depth,
                "fetch_impressum": 1 if run.fetch_impressum else 0,
                "auto_qualify": 1 if run.auto_qualify else 0,
                "discovered_count": run.discovered_count,
                "fetched_count": run.fetched_count,
                "candidate_count": run.candidate_count,
                "qualified_count": run.qualified_count,
                "rejected_count": run.rejected_count,
                "promoted_count": run.promoted_count,
                "robots_blocked_count": run.robots_blocked_count,
                "ssrf_blocked_count": run.ssrf_blocked_count,
                "fetch_error_count": run.fetch_error_count,
                "timeout_count": run.timeout_count,
                "duplicate_count": run.duplicate_count,
                "rejection_summary": rej_summary,
                "error_summary": err_summary,
                "duration_ms": run.duration_ms,
                "created_at": ts,
                "job_id": getattr(run, "job_id", None),
            },
        )
        self.audit(
            "discovery_run_created",
            "discovery_run",
            run_id,
            actor="system",
            adapter_type=run.adapter_type,
            query=run.query,
            market=run.market,
        )
        return run_id

    def create_discovery_run_for_job(self, run: DiscoveryRun, job_id: str, actor: str = "system") -> str:
        """Atomically verify no other running run exists for job_id and insert the new run."""
        run_id = run.id or str(uuid4())
        ts = run.created_at or now()

        if run.status not in {"running", "completed", "partial", "failed"}:
            raise ValueError("INVALID_STATUS")

        rej_summary = self._sanitize_summary_dict(run.rejection_summary)
        err_summary = self._sanitize_summary_dict(run.error_summary)

        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT id FROM discovery_runs WHERE job_id = ? AND status = 'running'", (job_id,))
            active = cursor.fetchone()
            if active:
                conn.rollback()
                self.audit("discovery_job_run_skipped", "discovery_job", job_id, actor=actor, reason="ALREADY_RUNNING")
                raise ValueError("JOB_ALREADY_RUNNING")

            cursor.execute(
                """
                INSERT INTO discovery_runs (
                    id, started_at, finished_at, status, adapter_type, query, market,
                    requested_limit, search_depth, fetch_impressum, auto_qualify,
                    discovered_count, fetched_count, candidate_count, qualified_count,
                    rejected_count, promoted_count, robots_blocked_count, ssrf_blocked_count,
                    fetch_error_count, timeout_count, duplicate_count, rejection_summary,
                    error_summary, duration_ms, created_at, job_id
                ) VALUES (
                    :id, :started_at, :finished_at, :status, :adapter_type, :query, :market,
                    :requested_limit, :search_depth, :fetch_impressum, :auto_qualify,
                    :discovered_count, :fetched_count, :candidate_count, :qualified_count,
                    :rejected_count, :promoted_count, :robots_blocked_count, :ssrf_blocked_count,
                    :fetch_error_count, :timeout_count, :duplicate_count, :rejection_summary,
                    :error_summary, :duration_ms, :created_at, :job_id
                )
                """,
                {
                    "id": run_id,
                    "started_at": run.started_at or ts,
                    "finished_at": run.finished_at,
                    "status": run.status,
                    "adapter_type": run.adapter_type,
                    "query": run.query,
                    "market": run.market,
                    "requested_limit": run.requested_limit,
                    "search_depth": run.search_depth,
                    "fetch_impressum": 1 if run.fetch_impressum else 0,
                    "auto_qualify": 1 if run.auto_qualify else 0,
                    "discovered_count": run.discovered_count,
                    "fetched_count": run.fetched_count,
                    "candidate_count": run.candidate_count,
                    "qualified_count": run.qualified_count,
                    "rejected_count": run.rejected_count,
                    "promoted_count": run.promoted_count,
                    "robots_blocked_count": run.robots_blocked_count,
                    "ssrf_blocked_count": run.ssrf_blocked_count,
                    "fetch_error_count": run.fetch_error_count,
                    "timeout_count": run.timeout_count,
                    "duplicate_count": run.duplicate_count,
                    "rejection_summary": rej_summary,
                    "error_summary": err_summary,
                    "duration_ms": run.duration_ms,
                    "created_at": ts,
                    "job_id": job_id,
                },
            )
            self._insert_audit_cursor(
                cursor=cursor,
                action="discovery_job_run_requested",
                entity_type="discovery_job",
                entity_id=job_id,
                actor=actor,
                details={
                    "run_id": run_id,
                    "actor": actor,
                    "adapter_type": run.adapter_type,
                },
                created_at=ts,
            )
            conn.commit()
            return run_id
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def get_discovery_run(self, run_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM discovery_runs WHERE id = ?", (run_id,))
        if not row:
            raise KeyError("DISCOVERY_RUN_NOT_FOUND")
        return row

    def update_discovery_run(self, run_id: str, **kwargs: Any) -> None:
        if not kwargs:
            return

        # Validate metrics
        for field in [
            "discovered_count", "fetched_count", "candidate_count", "qualified_count",
            "rejected_count", "promoted_count", "robots_blocked_count", "ssrf_blocked_count",
            "fetch_error_count", "timeout_count", "duplicate_count", "duration_ms",
        ]:
            if field in kwargs and kwargs[field] is not None:
                val = kwargs[field]
                if not isinstance(val, (int, float)) or int(val) < 0:
                    raise ValueError("NEGATIVE_METRIC_NOT_ALLOWED")

        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM discovery_runs WHERE id = ?", (run_id,))
            curr = cursor.fetchone()
            if not curr:
                conn.rollback()
                raise KeyError("DISCOVERY_RUN_NOT_FOUND")

            curr_status = curr["status"]

            # Validate state machine transition & idempotency
            if "status" in kwargs:
                new_status = kwargs["status"]
                if new_status not in {"running", "completed", "partial", "failed"}:
                    conn.rollback()
                    raise ValueError("INVALID_STATUS")

                if curr_status in {"completed", "partial", "failed"}:
                    if new_status != curr_status:
                        conn.rollback()
                        raise ValueError("INVALID_STATE_TRANSITION")
                    else:
                        # Idempotent re-finalization with the exact same terminal state:
                        # Do not alter timestamps, metrics, or re-emit audit events
                        conn.rollback()
                        return

            # If already terminal, protect finished_at and duration_ms from overwriting
            if curr_status in {"completed", "partial", "failed"}:
                if "finished_at" in kwargs and curr["finished_at"]:
                    kwargs.pop("finished_at")
                if "duration_ms" in kwargs and curr["duration_ms"]:
                    kwargs.pop("duration_ms")

            set_clauses = []
            params: dict[str, Any] = {"id": run_id}

            for key, val in kwargs.items():
                if key in {"rejection_summary", "error_summary"}:
                    val = self._sanitize_summary_dict(val)
                elif key in {"fetch_impressum", "auto_qualify"} and isinstance(val, bool):
                    val = 1 if val else 0
                set_clauses.append(f"{key} = :{key}")
                params[key] = val

            if set_clauses:
                query = f"UPDATE discovery_runs SET {', '.join(set_clauses)} WHERE id = :id"
                cursor.execute(query, params)

            # Audit event on finalization inside same atomic transaction
            if "status" in kwargs and kwargs["status"] in {"completed", "partial", "failed"} and curr_status == "running":
                self._insert_audit_cursor(
                    cursor=cursor,
                    action=f"discovery_run_{kwargs['status']}",
                    entity_type="discovery_run",
                    entity_id=run_id,
                    actor="system",
                    details={"status": kwargs["status"]},
                    created_at=now(),
                )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def recover_stale_discovery_runs(self, max_age_seconds: int = 3600, actor: str = "system") -> list[str]:
        """Recover orphan runs stuck in 'running' state past max_age_seconds."""
        if max_age_seconds <= 0:
            max_age_seconds = 3600

        now_dt = datetime.now(timezone.utc)
        running_rows = self._fetchall("SELECT * FROM discovery_runs WHERE status = 'running'")
        recovered_ids: list[str] = []

        for row in running_rows:
            started_str = row["started_at"] or row["created_at"]
            if not started_str:
                continue
            try:
                clean_ts = started_str.replace("Z", "+00:00")
                started_dt = datetime.fromisoformat(clean_ts)
                if started_dt.tzinfo is None:
                    started_dt = started_dt.replace(tzinfo=timezone.utc)
            except Exception:
                continue

            elapsed = (now_dt - started_dt).total_seconds()
            if elapsed >= max_age_seconds:
                run_id = row["id"]
                err_summary = json.loads(row["error_summary"]) if row["error_summary"] else {}
                err_summary["STALE_RUN_RECOVERED"] = err_summary.get("STALE_RUN_RECOVERED", 0) + 1
                finish_ts = now()
                duration_ms = int(elapsed * 1000)

                self._write(
                    """
                    UPDATE discovery_runs 
                    SET status = 'failed',
                        finished_at = :finished_at,
                        duration_ms = :duration_ms,
                        error_summary = :error_summary
                    WHERE id = :id AND status = 'running'
                    """,
                    {
                        "id": run_id,
                        "finished_at": finish_ts,
                        "duration_ms": duration_ms,
                        "error_summary": json.dumps(err_summary),
                    },
                )
                self.audit(
                    "discovery_run_recovered",
                    "discovery_run",
                    run_id,
                    actor=actor,
                    reason="STALE_RUN_TIMEOUT",
                    age_seconds=int(elapsed),
                )
                recovered_ids.append(run_id)

        return recovered_ids

    def _sanitize_summary_dict(self, summary: Any) -> str:
        """Ensure rejection/error summary is bounded, well-formatted JSON dictionary."""
        if summary is None:
            return "{}"
        if isinstance(summary, str):
            try:
                parsed = json.loads(summary)
                if isinstance(parsed, dict):
                    summary = parsed
                else:
                    return "{}"
            except Exception:
                return "{}"
        if isinstance(summary, dict):
            clean = {}
            for k, v in list(summary.items())[:100]:
                clean_k = str(k)[:64]
                try:
                    clean_v = int(v)
                    if clean_v >= 0:
                        clean[clean_k] = clean_v
                except (ValueError, TypeError):
                    continue
            return json.dumps(clean)
        return "{}"

    def list_discovery_runs(self, limit: int = 50, offset: int = 0, status: str | None = None) -> list[sqlite3.Row]:
        bounded_limit = min(max(1, limit), 100)
        if status:
            clean_status = status.strip().lower()
            if clean_status not in {"running", "completed", "partial", "failed"}:
                raise ValueError(f"INVALID_STATUS: {status}")
            return self._fetchall(
                "SELECT * FROM discovery_runs WHERE status = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (clean_status, bounded_limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM discovery_runs ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (bounded_limit, offset),
        )

    def summarize_discovery_run(self, run_id: str) -> dict[str, Any]:
        row = self.get_discovery_run(run_id)
        rejection_summary = json.loads(row["rejection_summary"]) if row["rejection_summary"] else {}
        error_summary = json.loads(row["error_summary"]) if row["error_summary"] else {}

        # Query candidate status distribution for this run
        dist_row = self._fetchone(
            """
            SELECT 
                SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) as pending,
                SUM(CASE WHEN status='qualified' THEN 1 ELSE 0 END) as qualified,
                SUM(CASE WHEN status='rejected' THEN 1 ELSE 0 END) as rejected,
                SUM(CASE WHEN status='promoted' THEN 1 ELSE 0 END) as promoted
            FROM discovery_candidates
            WHERE discovery_run_id=?
            """,
            (run_id,),
        )
        candidate_status_dist = {
            "pending": (dist_row["pending"] or 0) if dist_row and dist_row["pending"] is not None else 0,
            "qualified": (dist_row["qualified"] or 0) if dist_row and dist_row["qualified"] is not None else 0,
            "rejected": (dist_row["rejected"] or 0) if dist_row and dist_row["rejected"] is not None else 0,
            "promoted": (dist_row["promoted"] or 0) if dist_row and dist_row["promoted"] is not None else 0,
        }

        return {
            "run_id": row["id"],
            "status": row["status"],
            "adapter_type": row["adapter_type"],
            "query": row["query"],
            "market": row["market"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_ms": row["duration_ms"],
            "summary": {
                "discovered": row["discovered_count"],
                "fetched": row["fetched_count"],
                "candidates": row["candidate_count"],
                "qualified": row["qualified_count"],
                "rejected": row["rejected_count"],
                "promoted": row["promoted_count"],
                "robots_blocked": row["robots_blocked_count"],
                "ssrf_blocked": row["ssrf_blocked_count"],
                "fetch_errors": row["fetch_error_count"],
                "timeouts": row["timeout_count"],
                "duplicates": row["duplicate_count"],
            },
            "rejection_summary": rejection_summary,
            "error_summary": error_summary,
            "candidate_status_distribution": candidate_status_dist,
        }

    # --- Discovery Jobs ---
    def create_discovery_job(self, job: DiscoveryJob) -> str:
        job_id = job.id if job.id else str(uuid4())
        ts = now()
        next_run = job.next_run_at if job.next_run_at is not None else compute_next_run(job.schedule)

        self._write(
            """
            INSERT INTO discovery_jobs (
                id, name, query, market, adapter_type, requested_limit, search_depth,
                fetch_impressum, auto_qualify, state, schedule, max_runs, run_count,
                last_run_id, last_run_at, next_run_at, locked_by, lease_until,
                consecutive_failures, max_retries, created_at, updated_at
            ) VALUES (
                :id, :name, :query, :market, :adapter_type, :requested_limit, :search_depth,
                :fetch_impressum, :auto_qualify, :state, :schedule, :max_runs, :run_count,
                :last_run_id, :last_run_at, :next_run_at, :locked_by, :lease_until,
                :consecutive_failures, :max_retries, :created_at, :updated_at
            )
            """,
            {
                "id": job_id,
                "name": job.name,
                "query": job.query,
                "market": job.market,
                "adapter_type": job.adapter_type,
                "requested_limit": job.requested_limit,
                "search_depth": job.search_depth,
                "fetch_impressum": 1 if job.fetch_impressum else 0,
                "auto_qualify": 1 if job.auto_qualify else 0,
                "state": job.state,
                "schedule": job.schedule,
                "max_runs": job.max_runs,
                "run_count": job.run_count,
                "last_run_id": job.last_run_id,
                "last_run_at": job.last_run_at,
                "next_run_at": next_run,
                "locked_by": job.locked_by,
                "lease_until": job.lease_until,
                "consecutive_failures": job.consecutive_failures,
                "max_retries": job.max_retries,
                "created_at": job.created_at or ts,
                "updated_at": job.updated_at,
            },
        )
        self.audit(
            "discovery_job_created",
            "discovery_job",
            job_id,
            actor="system",
            name=job.name,
            schedule=job.schedule,
            state=job.state,
        )
        return job_id

    def get_discovery_job(self, job_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM discovery_jobs WHERE id = ?", (job_id,))
        if not row:
            raise KeyError("DISCOVERY_JOB_NOT_FOUND")
        return row

    def list_discovery_jobs(self, limit: int = 50, offset: int = 0, state: str | None = None) -> list[sqlite3.Row]:
        bounded_limit = min(max(1, limit), 100)
        if state:
            clean_state = state.strip().lower()
            if clean_state not in {"active", "paused", "disabled"}:
                raise ValueError(f"INVALID_JOB_STATE: {state}")
            return self._fetchall(
                "SELECT * FROM discovery_jobs WHERE state = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (clean_state, bounded_limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM discovery_jobs ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (bounded_limit, offset),
        )

    def update_discovery_job(self, job_id: str, **kwargs: Any) -> None:
        curr = self.get_discovery_job(job_id)
        if not kwargs:
            return

        curr_state = curr["state"]
        if "state" in kwargs:
            new_state = kwargs["state"]
            if new_state not in {"active", "paused", "disabled"}:
                raise ValueError(f"INVALID_JOB_STATE: {new_state}")

            if curr_state == "disabled" and new_state != "disabled":
                raise ValueError("INVALID_STATE_TRANSITION: Cannot resume disabled job")

        set_clauses = []
        params: dict[str, Any] = {"id": job_id, "updated_at": now()}

        for key, val in kwargs.items():
            if key in {"fetch_impressum", "auto_qualify"} and isinstance(val, bool):
                val = 1 if val else 0
            set_clauses.append(f"{key} = :{key}")
            params[key] = val
        set_clauses.append("updated_at = :updated_at")

        query = f"UPDATE discovery_jobs SET {', '.join(set_clauses)} WHERE id = :id"
        self._write(query, params)

    def pause_discovery_job(self, job_id: str, actor: str = "operator") -> None:
        curr = self.get_discovery_job(job_id)
        if curr["state"] == "disabled":
            raise ValueError("INVALID_STATE_TRANSITION: Cannot pause disabled job")
        if curr["state"] == "paused":
            return  # Idempotent
        self.update_discovery_job(job_id, state="paused")
        self.audit("discovery_job_paused", "discovery_job", job_id, actor=actor)

    def resume_discovery_job(self, job_id: str, actor: str = "operator") -> None:
        curr = self.get_discovery_job(job_id)
        if curr["state"] == "disabled":
            raise ValueError("INVALID_STATE_TRANSITION: Cannot resume disabled job")
        if curr["state"] == "active":
            return  # Idempotent
        next_run = compute_next_run(curr["schedule"])
        self.update_discovery_job(job_id, state="active", next_run_at=next_run)
        self.audit("discovery_job_resumed", "discovery_job", job_id, actor=actor)

    def disable_discovery_job(self, job_id: str, actor: str = "operator") -> None:
        curr = self.get_discovery_job(job_id)
        if curr["state"] == "disabled":
            return  # Idempotent
        self.update_discovery_job(job_id, state="disabled", next_run_at=None, locked_by=None, lease_until=None)
        self.audit("discovery_job_disabled", "discovery_job", job_id, actor=actor)

    def get_due_discovery_jobs(self, current_time: str | None = None) -> list[sqlite3.Row]:
        curr_ts = current_time or now()
        return self._fetchall(
            """
            SELECT * FROM discovery_jobs 
            WHERE state = 'active' 
              AND next_run_at IS NOT NULL 
              AND next_run_at <= :curr_ts
              AND (lease_until IS NULL OR lease_until <= :curr_ts)
            ORDER BY next_run_at ASC, id ASC
            """,
            {"curr_ts": curr_ts},
        )

    def claim_discovery_job(
        self,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 300,
        current_time: str | None = None,
    ) -> bool:
        """Atomically claim a lease for worker_id on a job using BEGIN IMMEDIATE."""
        if lease_seconds <= 0:
            lease_seconds = 300
        curr_ts = current_time or now()
        clean_ts = curr_ts.replace("Z", "+00:00")
        try:
            curr_dt = datetime.fromisoformat(clean_ts)
        except Exception:
            curr_dt = datetime.now(timezone.utc)
        if curr_dt.tzinfo is None:
            curr_dt = curr_dt.replace(tzinfo=timezone.utc)

        lease_until_dt = curr_dt + timedelta(seconds=lease_seconds)
        lease_until_ts = lease_until_dt.isoformat()

        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM discovery_jobs WHERE id = ?", (job_id,))
            job = cursor.fetchone()
            if not job:
                conn.rollback()
                raise KeyError("DISCOVERY_JOB_NOT_FOUND")

            if job["state"] != "active":
                conn.rollback()
                return False

            # Check if an active, unexpired lease by another worker exists
            if job["lease_until"] and job["lease_until"] > curr_ts and job["locked_by"] and job["locked_by"] != worker_id:
                conn.rollback()
                return False

            # Check if an active running DiscoveryRun exists for this job
            cursor.execute("SELECT id FROM discovery_runs WHERE job_id = ? AND status = 'running'", (job_id,))
            active_run = cursor.fetchone()
            if active_run:
                conn.rollback()
                return False

            cursor.execute(
                """
                UPDATE discovery_jobs 
                SET locked_by = :worker_id,
                    lease_until = :lease_until,
                    updated_at = :updated_at
                WHERE id = :id
                """,
                {
                    "id": job_id,
                    "worker_id": worker_id,
                    "lease_until": lease_until_ts,
                    "updated_at": curr_ts,
                },
            )

            self._insert_audit_cursor(
                cursor=cursor,
                action="discovery_job_claimed",
                entity_type="discovery_job",
                entity_id=job_id,
                actor=worker_id,
                details={
                    "worker_id": worker_id,
                    "lease_until": lease_until_ts,
                    "lease_seconds": lease_seconds,
                },
                created_at=curr_ts,
            )
            conn.commit()
            return True
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def release_discovery_job_lease(self, job_id: str, worker_id: str | None = None) -> bool:
        """Atomically release worker lease on a job."""
        conn = self._connection
        cursor = conn.cursor()
        curr_ts = now()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM discovery_jobs WHERE id = ?", (job_id,))
            job = cursor.fetchone()
            if not job:
                conn.rollback()
                raise KeyError("DISCOVERY_JOB_NOT_FOUND")

            if worker_id and job["locked_by"] and job["locked_by"] != worker_id:
                if job["lease_until"] and job["lease_until"] > curr_ts:
                    conn.rollback()
                    return False

            cursor.execute(
                """
                UPDATE discovery_jobs 
                SET locked_by = NULL,
                    lease_until = NULL,
                    updated_at = :updated_at
                WHERE id = :id
                """,
                {"id": job_id, "updated_at": curr_ts},
            )
            conn.commit()
            return True
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def recover_expired_job_leases(self, current_time: str | None = None, actor: str = "system") -> dict[str, list[str]]:
        """Recover expired job leases and orphan runs whose worker timed out or crashed."""
        curr_ts = current_time or now()
        recovered_job_ids: list[str] = []
        recovered_run_ids: list[str] = []

        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                "SELECT * FROM discovery_jobs WHERE lease_until IS NOT NULL AND lease_until <= ?",
                (curr_ts,),
            )
            expired_jobs = cursor.fetchall()
            for job in expired_jobs:
                job_id = job["id"]
                worker_id = job["locked_by"]

                # Find any stuck running runs for this job
                cursor.execute(
                    "SELECT id, error_summary FROM discovery_runs WHERE job_id = ? AND status = 'running'",
                    (job_id,),
                )
                stuck_runs = cursor.fetchall()
                for run_row in stuck_runs:
                    r_id = run_row["id"]
                    err_summary = json.loads(run_row["error_summary"]) if run_row["error_summary"] else {}
                    err_summary["LEASE_EXPIRED_RECOVERED"] = err_summary.get("LEASE_EXPIRED_RECOVERED", 0) + 1
                    cursor.execute(
                        """
                        UPDATE discovery_runs 
                        SET status = 'failed',
                            finished_at = :finished_at,
                            error_summary = :error_summary
                        WHERE id = :id AND status = 'running'
                        """,
                        {
                            "id": r_id,
                            "finished_at": curr_ts,
                            "error_summary": json.dumps(err_summary),
                        },
                    )
                    self._insert_audit_cursor(
                        cursor=cursor,
                        action="discovery_run_recovered",
                        entity_type="discovery_run",
                        entity_id=r_id,
                        actor=actor,
                        details={"reason": "LEASE_EXPIRED_RECOVERED", "worker_id": worker_id},
                        created_at=curr_ts,
                    )
                    recovered_run_ids.append(r_id)

                # Clear lease on the job
                cursor.execute(
                    "UPDATE discovery_jobs SET locked_by = NULL, lease_until = NULL, updated_at = :updated_at WHERE id = :id",
                    {"id": job_id, "updated_at": curr_ts},
                )
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="discovery_job_lease_expired",
                    entity_type="discovery_job",
                    entity_id=job_id,
                    actor=actor,
                    details={"worker_id": worker_id, "expired_lease_until": job["lease_until"]},
                    created_at=curr_ts,
                )
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="discovery_job_recovered",
                    entity_type="discovery_job",
                    entity_id=job_id,
                    actor=actor,
                    details={"worker_id": worker_id, "action": "lease_cleared"},
                    created_at=curr_ts,
                )
                recovered_job_ids.append(job_id)

            conn.commit()
            return {"recovered_jobs": recovered_job_ids, "recovered_runs": recovered_run_ids}
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def list_job_executions(self, job_id: str, limit: int = 50, offset: int = 0) -> list[sqlite3.Row]:
        """List discovery runs associated with a specific job."""
        self.get_discovery_job(job_id)  # Validate job exists
        bounded_limit = min(max(1, limit), 100)
        return self._fetchall(
            "SELECT * FROM discovery_runs WHERE job_id = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (job_id, bounded_limit, offset),
        )

    # ========================================================================
    # Phase 4.2: Outreach Campaigns, Recipients, Drafts & Versioning
    # ========================================================================

    def create_outreach_campaign(self, campaign: OutreachCampaign, lead_ids: list[str] | None = None) -> str:
        """Transaction-safe creation of an outreach campaign and associated recipient records."""
        lead_ids = lead_ids or []
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            # Validate lead IDs
            seen_lead_ids: set[str] = set()
            seen_emails: set[str] = set()
            recipients_to_insert: list[tuple[str, str, str, str, str, str, str, str]] = []

            for lid in lead_ids:
                if lid in seen_lead_ids:
                    raise ValueError(f"DUPLICATE_LEAD_IN_CAMPAIGN: {lid}")
                seen_lead_ids.add(lid)

                # Check if this ID is a raw candidate
                cursor.execute("SELECT id, promoted_lead_id FROM discovery_candidates WHERE id = ?", (lid,))
                cand_row = cursor.fetchone()
                if cand_row:
                    raise ValueError("CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT")

                cursor.execute("SELECT * FROM leads WHERE id = ?", (lid,))
                lead_row = cursor.fetchone()
                if not lead_row:
                    raise ValueError(f"LEAD_NOT_FOUND: {lid}")

                email = (lead_row["contact_email"] or "").strip().lower()
                if not email:
                    raise ValueError(f"LEAD_MISSING_EMAIL: {lid}")
                if email in seen_emails:
                    raise ValueError(f"DUPLICATE_EMAIL_IN_CAMPAIGN: {email}")
                seen_emails.add(email)

                # Check suppression
                cursor.execute("SELECT email FROM suppressions WHERE LOWER(email) = ?", (email,))
                if cursor.fetchone():
                    raise ValueError(f"RECIPIENT_SUPPRESSED: {email}")

                rec_id = str(uuid4())
                company_name = lead_row["company_name"]
                contact_name = lead_row["contact_name"]
                recipients_to_insert.append((
                    rec_id,
                    campaign.id,
                    lid,
                    email,
                    company_name,
                    contact_name,
                    "queued",
                    curr_ts,
                ))

            # Insert campaign
            cursor.execute(
                """
                INSERT INTO outreach_campaigns (
                    id, name, description, market, language, status,
                    created_at, updated_at, created_by, approved_at, approved_by,
                    execution_enabled, send_kill_switch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign.id,
                    campaign.name,
                    campaign.description,
                    campaign.market,
                    campaign.language,
                    campaign.status,
                    campaign.created_at or curr_ts,
                    campaign.updated_at or curr_ts,
                    campaign.created_by,
                    campaign.approved_at,
                    campaign.approved_by,
                    1 if campaign.execution_enabled else 0,
                    1 if campaign.send_kill_switch else 0,
                ),
            )

            # Insert recipients
            for r_data in recipients_to_insert:
                cursor.execute(
                    """
                    INSERT INTO campaign_recipients (
                        id, campaign_id, lead_id, email, company_name,
                        contact_name, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (r_data[0], r_data[1], r_data[2], r_data[3], r_data[4], r_data[5], r_data[6], r_data[7], r_data[7]),
                )

            # Audit log
            self._insert_audit_cursor(
                cursor=cursor,
                action="campaign_created",
                entity_type="outreach_campaign",
                entity_id=campaign.id,
                actor=campaign.created_by,
                details={
                    "name": campaign.name,
                    "market": campaign.market,
                    "language": campaign.language,
                    "recipient_count": len(recipients_to_insert),
                },
                created_at=curr_ts,
            )

            for r_data in recipients_to_insert:
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="campaign_recipient_added",
                    entity_type="campaign_recipient",
                    entity_id=r_data[0],
                    actor=campaign.created_by,
                    details={
                        "campaign_id": campaign.id,
                        "lead_id": r_data[2],
                        "email": r_data[3],
                    },
                    created_at=curr_ts,
                )

            conn.commit()
            return campaign.id
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def get_outreach_campaign(self, campaign_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM outreach_campaigns WHERE id = ?", (campaign_id,))
        if not row:
            raise KeyError(f"CAMPAIGN_NOT_FOUND: {campaign_id}")
        return row

    def list_outreach_campaigns(self, limit: int = 50, offset: int = 0, status: str | None = None) -> list[sqlite3.Row]:
        bounded_limit = min(max(1, limit), 100)
        if status:
            return self._fetchall(
                "SELECT * FROM outreach_campaigns WHERE status = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (status, bounded_limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM outreach_campaigns ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (bounded_limit, offset),
        )
    def update_outreach_campaign(
        self,
        campaign_id: str,
        name: str | None = None,
        description: str | None = None,
        market: str | None = None,
        language: str | None = None,
        execution_enabled: bool | None = None,
        send_kill_switch: bool | None = None,
        actor: str = "operator",
    ) -> sqlite3.Row:
        current = self.get_outreach_campaign(campaign_id)
        if current["status"] in ("completed", "cancelled"):
            raise ValueError(f"CANNOT_UPDATE_TERMINAL_CAMPAIGN: {current['status']}")

        updates: list[str] = []
        params: list[Any] = []
        changes: dict[str, Any] = {}

        if name is not None and name.strip():
            updates.append("name = ?")
            params.append(name.strip())
            changes["name"] = name.strip()
        if description is not None:
            updates.append("description = ?")
            params.append(description.strip() if description else None)
            changes["description"] = description
        if market is not None and market.strip():
            updates.append("market = ?")
            params.append(market.strip().upper())
            changes["market"] = market.strip().upper()
        if language is not None and language.strip():
            updates.append("language = ?")
            params.append(language.strip().lower())
            changes["language"] = language.strip().lower()
        if execution_enabled is not None:
            updates.append("execution_enabled = ?")
            params.append(1 if execution_enabled else 0)
            changes["execution_enabled"] = execution_enabled
        if send_kill_switch is not None:
            updates.append("send_kill_switch = ?")
            params.append(1 if send_kill_switch else 0)
            changes["send_kill_switch"] = send_kill_switch

        if not updates:
            return current

        curr_ts = now()
        updates.append("updated_at = ?")
        params.append(curr_ts)
        params.append(campaign_id)

        sql = f"UPDATE outreach_campaigns SET {', '.join(updates)} WHERE id = ?"
        self._write(sql, tuple(params))
        self.audit("campaign_updated", "outreach_campaign", campaign_id, actor=actor, **changes)
        return self.get_outreach_campaign(campaign_id)

    def change_outreach_campaign_status(self, campaign_id: str, new_status: str, actor: str = "operator") -> sqlite3.Row:
        valid_transitions = {
            "draft": {"review", "cancelled"},
            "review": {"approved", "draft", "cancelled"},
            "approved": {"running", "cancelled"},
            "running": {"paused", "completed"},
            "paused": {"running", "cancelled"},
            "completed": set(),
            "cancelled": set(),
        }

        current = self.get_outreach_campaign(campaign_id)
        current_status = current["status"]

        if current_status == new_status:
            return current

        allowed = valid_transitions.get(current_status, set())
        if new_status not in allowed:
            raise ValueError(f"INVALID_CAMPAIGN_STATUS_TRANSITION: {current_status} -> {new_status}")

        curr_ts = now()
        if new_status == "approved":
            self._write(
                "UPDATE outreach_campaigns SET status = ?, updated_at = ?, approved_at = ?, approved_by = ? WHERE id = ?",
                (new_status, curr_ts, curr_ts, actor, campaign_id),
            )
        else:
            self._write(
                "UPDATE outreach_campaigns SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, curr_ts, campaign_id),
            )

        self.audit(
            "campaign_status_changed",
            "outreach_campaign",
            campaign_id,
            actor=actor,
            from_status=current_status,
            to_status=new_status,
        )
        return self.get_outreach_campaign(campaign_id)

    def get_outreach_campaign_summary(self, campaign_id: str) -> dict[str, Any]:
        self.get_outreach_campaign(campaign_id)
        rows = self._fetchall(
            "SELECT status, COUNT(*) as count FROM campaign_recipients WHERE campaign_id = ? GROUP BY status",
            (campaign_id,),
        )
        status_counts = {r["status"]: r["count"] for r in rows}
        total = sum(status_counts.values())

        return {
            "campaign_id": campaign_id,
            "total_recipients": total,
            "queued": status_counts.get("queued", 0),
            "drafted": status_counts.get("drafted", 0),
            "in_review": status_counts.get("review", 0),
            "approved": status_counts.get("approved", 0),
            "simulated": status_counts.get("sent_simulated", 0),
            "rejected": status_counts.get("rejected", 0),
            "failed": status_counts.get("failed", 0),
        }

    # --- Campaign Recipients ---

    def add_campaign_recipient(self, recipient: CampaignRecipient) -> str:
        self.get_outreach_campaign(recipient.campaign_id)
        # Check if lead is a raw candidate
        cand = self._fetchone("SELECT id FROM discovery_candidates WHERE id = ?", (recipient.lead_id,))
        if cand:
            raise ValueError("CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT")
        self.get_lead(recipient.lead_id)

        email = recipient.email.strip().lower()
        if self.is_suppressed(email):
            raise ValueError(f"RECIPIENT_SUPPRESSED: {email}")

        curr_ts = now()
        self._write(
            """
            INSERT INTO campaign_recipients (
                id, campaign_id, lead_id, email, company_name,
                contact_name, status, created_at, updated_at, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recipient.id,
                recipient.campaign_id,
                recipient.lead_id,
                email,
                recipient.company_name,
                recipient.contact_name,
                recipient.status,
                recipient.created_at or curr_ts,
                recipient.updated_at or curr_ts,
                recipient.last_error,
            ),
        )
        self.audit(
            "campaign_recipient_added",
            "campaign_recipient",
            recipient.id,
            campaign_id=recipient.campaign_id,
            lead_id=recipient.lead_id,
            email=email,
        )
        return recipient.id

    def get_campaign_recipient(self, recipient_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM campaign_recipients WHERE id = ?", (recipient_id,))
        if not row:
            raise KeyError(f"RECIPIENT_NOT_FOUND: {recipient_id}")
        return row

    def get_campaign_recipient_by_email(self, campaign_id: str, email: str | None) -> sqlite3.Row | None:
        norm = self.normalize_email(email)
        if not norm:
            return None
        return self._fetchone(
            "SELECT * FROM campaign_recipients WHERE campaign_id = ? AND LOWER(email) = ?",
            (campaign_id, norm),
        )

    def list_campaign_recipients(
        self, campaign_id: str, limit: int = 100, offset: int = 0, status: str | None = None
    ) -> list[sqlite3.Row]:
        self.get_outreach_campaign(campaign_id)
        bounded_limit = min(max(1, limit), 200)
        if status:
            return self._fetchall(
                "SELECT * FROM campaign_recipients WHERE campaign_id = ? AND status = ? ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
                (campaign_id, status, bounded_limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM campaign_recipients WHERE campaign_id = ? ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
            (campaign_id, bounded_limit, offset),
        )

    def update_campaign_recipient_status(self, recipient_id: str, status: str, last_error: str | None = None) -> sqlite3.Row:
        current = self.get_campaign_recipient(recipient_id)
        valid_transitions = {
            "queued": {"drafted", "skipped"},
            "drafted": {"review"},
            "review": {"approved", "rejected", "skipped"},
            "approved": {"sent_simulated", "failed"},
            "sent_simulated": set(),
            "rejected": set(),
            "skipped": set(),
            "failed": set(),
        }
        current_status = current["status"]
        if current_status == status:
            return current

        allowed = valid_transitions.get(current_status, set())
        if status not in allowed:
            raise ValueError(f"INVALID_RECIPIENT_STATUS_TRANSITION: {current_status} -> {status}")

        curr_ts = now()
        self._write(
            "UPDATE campaign_recipients SET status = ?, updated_at = ?, last_error = ? WHERE id = ?",
            (status, curr_ts, last_error, recipient_id),
        )
        return self.get_campaign_recipient(recipient_id)

    # --- Email Drafts & Versioning ---

    def create_email_draft(self, draft: EmailDraft) -> str:
        """Create email draft and persist initial version 1."""
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            # Ensure recipient exists
            cursor.execute("SELECT * FROM campaign_recipients WHERE id = ?", (draft.recipient_id,))
            rec_row = cursor.fetchone()
            if not rec_row:
                raise KeyError(f"RECIPIENT_NOT_FOUND: {draft.recipient_id}")

            # Check if draft already exists for this recipient
            cursor.execute("SELECT id FROM email_drafts WHERE recipient_id = ?", (draft.recipient_id,))
            existing = cursor.fetchone()
            if existing:
                raise ValueError(f"DRAFT_ALREADY_EXISTS_FOR_RECIPIENT: {draft.recipient_id}")

            variants_json = json.dumps(draft.subject_variants)
            context_json = json.dumps(draft.personalization_context)

            cursor.execute(
                """
                INSERT INTO email_drafts (
                    id, campaign_id, recipient_id, lead_id, subject,
                    subject_variants, selected_subject, body_text, language,
                    personalization_context, status, version, created_at,
                    updated_at, approved_at, approved_by, rejected_at,
                    rejected_by, rejection_reason, validation_status, validation_issues
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.id,
                    draft.campaign_id,
                    draft.recipient_id,
                    draft.lead_id,
                    draft.subject,
                    variants_json,
                    draft.selected_subject or draft.subject,
                    draft.body_text,
                    draft.language,
                    context_json,
                    draft.status,
                    draft.version,
                    draft.created_at or curr_ts,
                    draft.updated_at or curr_ts,
                    draft.approved_at,
                    draft.approved_by,
                    draft.rejected_at,
                    draft.rejected_by,
                    draft.rejection_reason,
                    draft.validation_status,
                    json.dumps(draft.validation_issues),
                ),
            )

            # Insert initial version 1
            ver_id = str(uuid4())
            cursor.execute(
                """
                INSERT INTO email_draft_versions (
                    id, draft_id, version, subject, body_text,
                    change_summary, created_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ver_id,
                    draft.id,
                    draft.version,
                    draft.subject,
                    draft.body_text,
                    "Initial draft generation",
                    curr_ts,
                    "system",
                ),
            )

            # Update recipient status to review
            if rec_row["status"] in ("queued", "drafted"):
                cursor.execute(
                    "UPDATE campaign_recipients SET status = 'review', updated_at = ? WHERE id = ?",
                    (curr_ts, draft.recipient_id),
                )

            # Audit log
            self._insert_audit_cursor(
                cursor=cursor,
                action="draft_generated",
                entity_type="email_draft",
                entity_id=draft.id,
                actor="system",
                details={
                    "campaign_id": draft.campaign_id,
                    "recipient_id": draft.recipient_id,
                    "language": draft.language,
                    "version": draft.version,
                },
                created_at=curr_ts,
            )

            conn.commit()
            return draft.id
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def get_email_draft(self, draft_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
        if not row:
            raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")
        return row

    def get_email_draft_by_recipient(self, recipient_id: str) -> sqlite3.Row | None:
        return self._fetchone("SELECT * FROM email_drafts WHERE recipient_id = ?", (recipient_id,))

    def list_email_drafts(
        self, campaign_id: str, limit: int = 100, offset: int = 0, status: str | None = None
    ) -> list[sqlite3.Row]:
        self.get_outreach_campaign(campaign_id)
        bounded_limit = min(max(1, limit), 200)
        if status:
            return self._fetchall(
                "SELECT * FROM email_drafts WHERE campaign_id = ? AND status = ? ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
                (campaign_id, status, bounded_limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM email_drafts WHERE campaign_id = ? ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
            (campaign_id, bounded_limit, offset),
        )

    def update_email_draft(
        self,
        draft_id: str,
        subject: str | None = None,
        selected_subject: str | None = None,
        body_text: str | None = None,
        change_summary: str | None = None,
        actor: str = "operator",
        force_new_version: bool = False,
    ) -> sqlite3.Row:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            cursor.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
            current = cursor.fetchone()
            if not current:
                raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")

            if current["status"] == "simulated":
                raise ValueError("CANNOT_EDIT_SIMULATED_DRAFT")

            cur_subject = current["subject"]
            cur_body = current["body_text"]
            cur_selected = current["selected_subject"]
            cur_ver = current["version"]

            new_subject = subject.strip() if subject is not None else cur_subject
            new_body = body_text if body_text is not None else cur_body
            new_selected = selected_subject.strip() if selected_subject is not None else (new_subject if subject is not None else cur_selected)

            content_changed = (new_subject != cur_subject) or (new_body != cur_body) or force_new_version

            if content_changed:
                next_version = cur_ver + 1
                new_status = "edited" if current["status"] != "review" else "review"
                # If was approved or rejected, moving to review/edited
                if current["status"] in ("approved", "rejected"):
                    new_status = "edited"

                cursor.execute(
                    """
                    UPDATE email_drafts
                    SET subject = ?, selected_subject = ?, body_text = ?,
                        version = ?, status = ?, approved_at = NULL, approved_by = NULL,
                        approved_version = NULL, approved_version_id = NULL,
                        validation_status = 'pending', validation_issues = '[]', updated_at = ?
                    WHERE id = ?
                    """,
                    (new_subject, new_selected, new_body, next_version, new_status, curr_ts, draft_id),
                )

                # Persist new version
                ver_id = str(uuid4())
                cursor.execute(
                    """
                    INSERT INTO email_draft_versions (
                        id, draft_id, version, subject, body_text,
                        change_summary, created_at, created_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ver_id,
                        draft_id,
                        next_version,
                        new_subject,
                        new_body,
                        change_summary or "Draft content updated",
                        curr_ts,
                        actor,
                    ),
                )

                # Update recipient status if was approved/rejected
                cursor.execute(
                    "UPDATE campaign_recipients SET status = 'review', updated_at = ? WHERE id = ?",
                    (curr_ts, current["recipient_id"]),
                )

                # Audit logs
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="draft_updated",
                    entity_type="email_draft",
                    entity_id=draft_id,
                    actor=actor,
                    details={"version": next_version, "summary": change_summary},
                    created_at=curr_ts,
                )
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="draft_version_created",
                    entity_type="email_draft_version",
                    entity_id=ver_id,
                    actor=actor,
                    details={"draft_id": draft_id, "version": next_version},
                    created_at=curr_ts,
                )
            elif new_selected != cur_selected:
                cursor.execute(
                    "UPDATE email_drafts SET selected_subject = ?, updated_at = ? WHERE id = ?",
                    (new_selected, curr_ts, draft_id),
                )
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="draft_updated",
                    entity_type="email_draft",
                    entity_id=draft_id,
                    actor=actor,
                    details={"selected_subject": new_selected},
                    created_at=curr_ts,
                )

            conn.commit()
            return self.get_email_draft(draft_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def create_email_draft_version(self, version: EmailDraftVersion) -> str:
        curr_ts = now()
        self._write(
            """
            INSERT INTO email_draft_versions (
                id, draft_id, version, subject, body_text,
                change_summary, created_at, created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version.id,
                version.draft_id,
                version.version,
                version.subject,
                version.body_text,
                version.change_summary,
                version.created_at or curr_ts,
                version.created_by,
            ),
        )
        self.audit(
            "draft_version_created",
            "email_draft_version",
            version.id,
            actor=version.created_by,
            draft_id=version.draft_id,
            version=version.version,
        )
        return version.id

    def list_email_draft_versions(self, draft_id: str) -> list[sqlite3.Row]:
        self.get_email_draft(draft_id)
        return self._fetchall(
            "SELECT * FROM email_draft_versions WHERE draft_id = ? ORDER BY version ASC",
            (draft_id,),
        )

    def approve_email_draft(self, draft_id: str, actor: str) -> sqlite3.Row:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            cursor.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
            draft = cursor.fetchone()
            if not draft:
                raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")

            if draft["status"] == "approved":
                conn.commit()
                return draft

            if draft["status"] not in ("generated", "edited", "review"):
                raise ValueError(f"INVALID_DRAFT_STATUS_FOR_APPROVAL: {draft['status']}")

            if not (draft["subject"] or "").strip():
                raise ValueError("CANNOT_APPROVE_EMPTY_SUBJECT")
            if not (draft["body_text"] or "").strip():
                raise ValueError("CANNOT_APPROVE_EMPTY_BODY")

            # Check Hallucination / Validation guard
            val_status = draft["validation_status"] if "validation_status" in draft.keys() else "pending"
            if val_status in FAILED_VALIDATION_STATUSES:
                issues = draft["validation_issues"] if "validation_issues" in draft.keys() else "[]"
                raise ValueError(f"CANNOT_APPROVE_FAILED_VALIDATION: Draft failed hallucination validation: {issues}")

            # Check suppression
            cursor.execute("SELECT * FROM campaign_recipients WHERE id = ?", (draft["recipient_id"],))
            rec = cursor.fetchone()
            if not rec:
                raise KeyError(f"RECIPIENT_NOT_FOUND: {draft['recipient_id']}")

            cursor.execute("SELECT email FROM suppressions WHERE LOWER(email) = ?", (rec["email"].lower(),))
            if cursor.fetchone():
                raise ValueError(f"RECIPIENT_SUPPRESSED: {rec['email']}")

            # Resolve matching draft version ID
            cursor.execute(
                "SELECT id FROM email_draft_versions WHERE draft_id = ? AND version = ?",
                (draft_id, draft["version"]),
            )
            ver_row = cursor.fetchone()
            ver_id = ver_row["id"] if ver_row else None
            req_id = get_request_id()

            cursor.execute(
                """
                UPDATE email_drafts
                SET status = 'approved', approved_at = ?, approved_by = ?,
                    approved_version = ?, approved_version_id = ?, request_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (curr_ts, actor, draft["version"], ver_id, req_id, curr_ts, draft_id),
            )

            cursor.execute(
                "UPDATE campaign_recipients SET status = 'approved', updated_at = ? WHERE id = ?",
                (curr_ts, draft["recipient_id"]),
            )

            self._insert_audit_cursor(
                cursor=cursor,
                action="draft_approved",
                entity_type="email_draft",
                entity_id=draft_id,
                actor=actor,
                details={
                    "recipient_id": draft["recipient_id"],
                    "approved_version": draft["version"],
                    "approved_version_id": ver_id,
                },
                created_at=curr_ts,
                request_id=req_id,
            )

            conn.commit()
            return self.get_email_draft(draft_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def reject_email_draft(self, draft_id: str, actor: str, reason: str) -> sqlite3.Row:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            cursor.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
            draft = cursor.fetchone()
            if not draft:
                raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")

            if draft["status"] == "rejected":
                conn.commit()
                return draft

            if draft["status"] == "simulated":
                raise ValueError("CANNOT_REJECT_SIMULATED_DRAFT")

            cursor.execute(
                """
                UPDATE email_drafts
                SET status = 'rejected', rejected_at = ?, rejected_by = ?,
                    rejection_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (curr_ts, actor, reason, curr_ts, draft_id),
            )

            cursor.execute(
                "UPDATE campaign_recipients SET status = 'rejected', updated_at = ?, last_error = ? WHERE id = ?",
                (curr_ts, f"Draft rejected: {reason}", draft["recipient_id"]),
            )

            self._insert_audit_cursor(
                cursor=cursor,
                action="draft_rejected",
                entity_type="email_draft",
                entity_id=draft_id,
                actor=actor,
                details={"reason": reason, "recipient_id": draft["recipient_id"]},
                created_at=curr_ts,
            )

            conn.commit()
            return self.get_email_draft(draft_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def simulate_send_email_draft(self, draft_id: str, actor: str = "operator") -> dict[str, Any]:
        """Test-mode send simulation. Real SMTP is NEVER invoked."""
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            cursor.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
            draft = cursor.fetchone()
            if not draft:
                raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")

            if draft["status"] != "approved":
                raise ValueError(f"APPROVAL_REQUIRED_BEFORE_SIMULATION: current status is {draft['status']}")

            if "approved_version" in draft.keys() and draft["approved_version"] is not None:
                if draft["approved_version"] != draft["version"]:
                    raise ValueError(
                        f"APPROVAL_VERSION_MISMATCH: Draft was approved for version {draft['approved_version']} but current version is {draft['version']}"
                    )

            cursor.execute("SELECT * FROM campaign_recipients WHERE id = ?", (draft["recipient_id"],))
            rec = cursor.fetchone()
            if not rec:
                raise KeyError(f"RECIPIENT_NOT_FOUND: {draft['recipient_id']}")

            recipient_email = rec["email"].strip().lower()

            cursor.execute("SELECT email FROM suppressions WHERE LOWER(email) = ?", (recipient_email,))
            if cursor.fetchone():
                cursor.execute(
                    "UPDATE campaign_recipients SET status = 'failed', last_error = 'RECIPIENT_SUPPRESSED', updated_at = ? WHERE id = ?",
                    (curr_ts, draft["recipient_id"]),
                )
                conn.commit()
                raise ValueError(f"RECIPIENT_SUPPRESSED: {recipient_email}")

            cursor.execute(
                "UPDATE email_drafts SET status = 'simulated', updated_at = ? WHERE id = ?",
                (curr_ts, draft_id),
            )

            cursor.execute(
                "UPDATE campaign_recipients SET status = 'sent_simulated', updated_at = ? WHERE id = ?",
                (curr_ts, draft["recipient_id"]),
            )

            # Insert send log entry
            log_id = str(uuid4())
            cursor.execute(
                """
                INSERT INTO send_log (
                    id, draft_id, lead_id, recipient, mode, status, error_code, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (log_id, draft_id, draft["lead_id"], recipient_email, "simulated", "sent_simulated", None, curr_ts),
            )

            msg_id = f"sim-{uuid4()}"
            self._insert_audit_cursor(
                cursor=cursor,
                action="outreach_send_simulated",
                entity_type="email_draft",
                entity_id=draft_id,
                actor=actor,
                details={
                    "campaign_id": draft["campaign_id"],
                    "recipient_id": draft["recipient_id"],
                    "recipient": recipient_email,
                    "message_id": msg_id,
                    "simulated_version": draft["version"],
                },
                created_at=curr_ts,
            )

            conn.commit()
            return {
                "simulation": True,
                "sent": False,
                "recipient": recipient_email,
                "message_id": msg_id,
                "draft_id": draft_id,
                "timestamp": curr_ts,
            }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    # =========================================================================
    # Phase 4.3: AI Outreach Intelligence Engine Methods
    # =========================================================================

    def create_ai_generation_record(self, record: AIGenerationRecord) -> str:
        """Persists an AI generation record and links it to the email draft."""
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()
            rec_id = record.id or str(uuid4())

            cursor.execute(
                """
                INSERT INTO ai_generation_records (
                    id, draft_id, campaign_id, recipient_id, lead_id, provider, model,
                    prompt_version, subject_variants, body_text, personalization_context,
                    evidence_references, confidence_score, validation_status, validation_issues,
                    status, error_message, created_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec_id,
                    record.draft_id,
                    record.campaign_id,
                    record.recipient_id,
                    record.lead_id,
                    record.provider,
                    record.model,
                    record.prompt_version,
                    json.dumps(record.subject_variants),
                    record.body_text,
                    json.dumps(record.personalization_context),
                    json.dumps(record.evidence_references),
                    record.confidence_score,
                    record.validation_status,
                    json.dumps(record.validation_issues),
                    record.status,
                    record.error_message,
                    record.created_at or curr_ts,
                    record.created_by,
                ),
            )

            # Update email draft with latest validation status and AI link
            cursor.execute(
                """
                UPDATE email_drafts
                SET ai_generation_id = ?, validation_status = ?, validation_issues = ?, updated_at = ?
                WHERE id = ?
                """,
                (rec_id, record.validation_status, json.dumps(record.validation_issues), curr_ts, record.draft_id),
            )

            self._insert_audit_cursor(
                cursor=cursor,
                action="ai_generation_completed",
                entity_type="email_draft",
                entity_id=record.draft_id,
                actor=record.created_by,
                details={
                    "generation_id": rec_id,
                    "campaign_id": record.campaign_id,
                    "provider": record.provider,
                    "model": record.model,
                    "prompt_version": record.prompt_version,
                    "validation_status": record.validation_status,
                    "confidence_score": record.confidence_score,
                },
                created_at=curr_ts,
            )

            conn.commit()
            return rec_id
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def get_ai_generation_record(self, record_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM ai_generation_records WHERE id = ?", (record_id,))
        if not row:
            raise KeyError(f"AI_GENERATION_RECORD_NOT_FOUND: {record_id}")
        return row

    def get_latest_ai_generation_for_draft(self, draft_id: str) -> sqlite3.Row | None:
        return self._fetchone(
            "SELECT * FROM ai_generation_records WHERE draft_id = ? ORDER BY created_at DESC LIMIT 1",
            (draft_id,),
        )

    def list_ai_generations_for_draft(self, draft_id: str) -> list[sqlite3.Row]:
        return self._fetchall(
            "SELECT * FROM ai_generation_records WHERE draft_id = ? ORDER BY created_at DESC",
            (draft_id,),
        )

    def count_ai_generations_for_draft(self, draft_id: str) -> int:
        row = self._fetchone("SELECT COUNT(*) AS count FROM ai_generation_records WHERE draft_id = ?", (draft_id,))
        return row["count"] if row else 0

    def count_ai_generations_for_campaign(self, campaign_id: str) -> int:
        row = self._fetchone("SELECT COUNT(*) AS count FROM ai_generation_records WHERE campaign_id = ?", (campaign_id,))
        return row["count"] if row else 0

    def update_email_draft_validation(
        self, draft_id: str, validation_status: str, validation_issues: list[str]
    ) -> sqlite3.Row:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()
            cursor.execute(
                """
                UPDATE email_drafts
                SET validation_status = ?, validation_issues = ?, updated_at = ?
                WHERE id = ?
                """,
                (validation_status, json.dumps(validation_issues), curr_ts, draft_id),
            )
            self._insert_audit_cursor(
                cursor=cursor,
                action="ai_generation_validated",
                entity_type="email_draft",
                entity_id=draft_id,
                actor="operator",
                details={"validation_status": validation_status, "issues": validation_issues},
                created_at=curr_ts,
            )
            conn.commit()
            return self.get_email_draft(draft_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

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

    def create_review_queue_item(self, item: OutreachReviewQueueItem) -> str:
        item_id = item.id or str(uuid4())
        c_at = item.created_at or now()
        u_at = item.updated_at or c_at
        v_issues = json.dumps(item.validation_issues or [])
        self._write(
            """
            INSERT INTO outreach_review_queue (
                id, draft_id, campaign_id, recipient_id, lead_id, priority_score,
                priority_band, status, validation_status, validation_issues, assigned_to,
                decision_by, decision_at, decision_reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(draft_id) DO UPDATE SET
                priority_score = excluded.priority_score,
                priority_band = excluded.priority_band,
                status = excluded.status,
                validation_status = excluded.validation_status,
                validation_issues = excluded.validation_issues,
                updated_at = excluded.updated_at
            """,
            (
                item_id,
                item.draft_id,
                item.campaign_id,
                item.recipient_id,
                item.lead_id,
                item.priority_score,
                item.priority_band,
                item.status,
                item.validation_status,
                v_issues,
                item.assigned_to,
                item.decision_by,
                item.decision_at,
                item.decision_reason,
                c_at,
                u_at,
            ),
        )
        return item_id

    def get_review_queue_item(self, item_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM outreach_review_queue WHERE id = ?", (item_id,))
        if not row:
            raise KeyError("REVIEW_QUEUE_ITEM_NOT_FOUND")
        return row

    def get_review_queue_item_by_draft(self, draft_id: str) -> sqlite3.Row | None:
        return self._fetchone("SELECT * FROM outreach_review_queue WHERE draft_id = ?", (draft_id,))

    def list_review_queue_items(
        self,
        status: str | None = None,
        campaign_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        conditions: list[str] = []
        params: list[Any] = []
        if status:
            conditions.append("status = ?")
            params.append(status)
        if campaign_id:
            conditions.append("campaign_id = ?")
            params.append(campaign_id)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        query = f"SELECT * FROM outreach_review_queue {where_clause} ORDER BY priority_score DESC, created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        return self._fetchall(query, tuple(params))

    def update_review_queue_item_status(
        self,
        item_id: str,
        status: str,
        actor: str,
        reason: str | None = None,
    ) -> None:
        row = self.get_review_queue_item(item_id)
        if not row:
            raise KeyError("REVIEW_QUEUE_ITEM_NOT_FOUND")
        now_ts = now()
        self._write(
            """
            UPDATE outreach_review_queue
            SET status = ?, decision_by = ?, decision_at = ?, decision_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, actor, now_ts, reason, now_ts, item_id),
        )

    def save_orchestrated_lead(
        self,
        recipient: CampaignRecipient,
        draft: EmailDraft,
        review_item: OutreachReviewQueueItem,
    ) -> None:
        norm_email = (recipient.email or "").strip().lower()
        if self.is_suppressed(norm_email):
            raise ValueError(f"RECIPIENT_SUPPRESSED: {norm_email}")

        conn = self._connection
        cursor = conn.cursor()
        curr_ts = now()
        try:
            cursor.execute("BEGIN IMMEDIATE")

            cursor.execute("SELECT id FROM discovery_candidates WHERE id = ?", (recipient.lead_id,))
            if cursor.fetchone():
                raise ValueError("CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT")

            rec_created = recipient.created_at or curr_ts
            rec_updated = recipient.updated_at or rec_created

            # 1. Recipient (mapped to real campaign_recipients schema)
            cursor.execute(
                """
                INSERT INTO campaign_recipients (
                    id, campaign_id, lead_id, email, company_name,
                    contact_name, status, created_at, updated_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    recipient.id,
                    recipient.campaign_id,
                    recipient.lead_id,
                    norm_email,
                    recipient.company_name,
                    recipient.contact_name,
                    recipient.status,
                    rec_created,
                    rec_updated,
                    recipient.last_error,
                ),
            )

            draft_created = draft.created_at or curr_ts
            draft_updated = draft.updated_at or draft_created

            # 2. Draft (mapped to real email_drafts schema + initial version row)
            cursor.execute(
                """
                INSERT INTO email_drafts (
                    id, campaign_id, recipient_id, lead_id, subject,
                    subject_variants, selected_subject, body_text, language,
                    personalization_context, status, version, created_at,
                    updated_at, approved_at, approved_by, approved_version,
                    approved_version_id, request_id, rejected_at, rejected_by,
                    rejection_reason, validation_status, validation_issues
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.id,
                    draft.campaign_id,
                    draft.recipient_id,
                    draft.lead_id,
                    draft.subject,
                    json.dumps(draft.subject_variants or []),
                    draft.selected_subject or draft.subject,
                    draft.body_text,
                    draft.language,
                    json.dumps(draft.personalization_context or {}),
                    draft.status,
                    draft.version,
                    draft_created,
                    draft_updated,
                    draft.approved_at,
                    draft.approved_by,
                    draft.approved_version,
                    draft.approved_version_id,
                    draft.request_id,
                    draft.rejected_at,
                    draft.rejected_by,
                    draft.rejection_reason,
                    review_item.validation_status or "passed",
                    json.dumps(review_item.validation_issues or []),
                ),
            )

            cursor.execute(
                """
                INSERT INTO email_draft_versions (
                    id, draft_id, version, subject, body_text,
                    change_summary, created_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    draft.id,
                    draft.version,
                    draft.subject,
                    draft.body_text,
                    "Initial orchestrated draft",
                    draft_created,
                    "orchestrator",
                ),
            )

            q_created = review_item.created_at or curr_ts
            q_updated = review_item.updated_at or q_created

            # 3. Review Item (all OutreachReviewQueueItem fields preserved)
            cursor.execute(
                """
                INSERT INTO outreach_review_queue (
                    id, draft_id, campaign_id, recipient_id, lead_id,
                    priority_score, priority_band, status,
                    validation_status, validation_issues,
                    assigned_to, decision_by, decision_at, decision_reason,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_item.id,
                    review_item.draft_id,
                    review_item.campaign_id,
                    review_item.recipient_id,
                    review_item.lead_id,
                    review_item.priority_score,
                    review_item.priority_band,
                    review_item.status,
                    review_item.validation_status,
                    json.dumps(review_item.validation_issues or []),
                    review_item.assigned_to,
                    review_item.decision_by,
                    review_item.decision_at,
                    review_item.decision_reason,
                    q_created,
                    q_updated,
                ),
            )

            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            raise
        except ValueError:
            conn.rollback()
            raise
        finally:
            cursor.close()

    def create_execution_intent(self, intent: ExecutionIntent) -> str:
        intent_id = intent.id or str(uuid4())
        curr_ts = now()
        e_snap = json.dumps(intent.eligibility_snapshot)
        self._write(
            """
            INSERT INTO execution_intents (
                id, campaign_id, recipient_id, draft_id, approval_id, created_at,
                status, policy_version, eligibility_snapshot, simulation_only,
                provider, idempotency_key, executed_at, error_code, requested_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                intent_id,
                intent.campaign_id,
                intent.recipient_id,
                intent.draft_id,
                intent.approval_id,
                intent.created_at or curr_ts,
                intent.status,
                intent.policy_version,
                e_snap,
                1 if intent.simulation_only else 0,
                intent.provider,
                intent.idempotency_key,
                intent.executed_at,
                intent.error_code,
                intent.requested_by
            ),
        )
        return intent_id

    def get_execution_intent(self, intent_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM execution_intents WHERE id = ?", (intent_id,))
        if not row:
            raise KeyError("EXECUTION_INTENT_NOT_FOUND")
        return row

    def get_execution_intent_by_idempotency_key(self, idempotency_key: str) -> sqlite3.Row | None:
        return self._fetchone("SELECT * FROM execution_intents WHERE idempotency_key = ?", (idempotency_key,))

    def list_execution_intents(self, limit: int = 50, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall(
            "SELECT * FROM execution_intents ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset)
        )

    def get_or_create_execution_intent(self, intent: ExecutionIntent) -> tuple[sqlite3.Row, bool]:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            if intent.idempotency_key:
                cursor.execute(
                    "SELECT * FROM execution_intents WHERE idempotency_key = ?",
                    (intent.idempotency_key,)
                )
                row = cursor.fetchone()
                if row:
                    conn.rollback()
                    return row, False

            # Insert new
            intent_id = intent.id or str(uuid4())
            curr_ts = now()
            e_snap = json.dumps(intent.eligibility_snapshot)
            cursor.execute(
                """
                INSERT INTO execution_intents (
                    id, campaign_id, recipient_id, draft_id, approval_id, created_at,
                    status, policy_version, eligibility_snapshot, simulation_only,
                    provider, idempotency_key, executed_at, error_code, requested_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    intent_id,
                    intent.campaign_id,
                    intent.recipient_id,
                    intent.draft_id,
                    intent.approval_id,
                    intent.created_at or curr_ts,
                    intent.status,
                    intent.policy_version,
                    e_snap,
                    1 if intent.simulation_only else 0,
                    intent.provider,
                    intent.idempotency_key,
                    intent.executed_at,
                    intent.error_code,
                    intent.requested_by
                )
            )
            # Fetch the newly inserted
            cursor.execute("SELECT * FROM execution_intents WHERE id = ?", (intent_id,))
            new_row = cursor.fetchone()
            conn.commit()
            return new_row, True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            cursor.close()

    def claim_execution_intent_for_send(self, intent_id: str) -> bool:
        """Atomically reserve the right to transmit a live intent (no daily cap)."""
        return self.reserve_live_send(intent_id) is None

    def reserve_live_send(self, intent_id: str, daily_cap: int | None = None) -> str | None:
        """Atomically reserve the right to transmit a live intent.

        Returns None when the caller won the claim and may contact SMTP, else
        the blocking code: ``SEND_ALREADY_IN_PROGRESS`` or, when ``daily_cap``
        is given and that many live intents were created in the last 24 hours,
        ``DAILY_SEND_CAP_REACHED``. The cap is checked under the same write lock
        as the claim, so concurrent sends cannot overshoot it.

        Moves the intent to ``sending`` only if it is still ``created`` or
        ``eligible`` and no other intent for the same recipient is ``sending``
        or ``executed``. ``BEGIN IMMEDIATE`` takes SQLite's write lock before
        the check, so two concurrent requests cannot both pass it: exactly one
        caller gets True and may contact SMTP.
        """
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            cursor.execute("SELECT recipient_id, status FROM execution_intents WHERE id = ?", (intent_id,))
            row = cursor.fetchone()
            if not row or row["status"] not in ("created", "eligible"):
                conn.rollback()
                return "SEND_ALREADY_IN_PROGRESS"
            cursor.execute(
                """
                SELECT 1 FROM execution_intents
                WHERE recipient_id = ? AND id != ? AND status IN ('sending', 'executed')
                LIMIT 1
                """,
                (row["recipient_id"], intent_id),
            )
            if cursor.fetchone():
                conn.rollback()
                return "SEND_ALREADY_IN_PROGRESS"
            if daily_cap is not None:
                since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
                cursor.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM execution_intents
                    WHERE id != ? AND status IN ('sending', 'executed') AND created_at >= ?
                    """,
                    (intent_id, since),
                )
                if cursor.fetchone()["cnt"] >= daily_cap:
                    conn.rollback()
                    return "DAILY_SEND_CAP_REACHED"
            cursor.execute(
                "UPDATE execution_intents SET status = 'sending' WHERE id = ? AND status IN ('created', 'eligible')",
                (intent_id,),
            )
            claimed = cursor.rowcount == 1
            conn.commit()
            return None if claimed else "SEND_ALREADY_IN_PROGRESS"
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()

    def update_execution_intent_status(
        self,
        intent_id: str,
        status: str,
        executed_at: str | None = None,
        error_code: str | None = None,
    ) -> None:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT status FROM execution_intents WHERE id = ?", (intent_id,))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                raise KeyError("EXECUTION_INTENT_NOT_FOUND")

            curr_status = row["status"]
            if curr_status == status:
                conn.rollback()
                return

            # Terminal states: simulated, executed, failed, cancelled, blocked
            terminal_states = {"simulated", "executed", "failed", "cancelled", "blocked"}
            if curr_status in terminal_states:
                conn.rollback()
                raise ValueError("TERMINAL_STATE_IMMUTABLE")

            # Validate transitions
            allowed = False
            if curr_status == "created" and status in ("eligible", "blocked", "cancelled"):
                allowed = True
            elif curr_status == "eligible" and status in ("simulated", "executed", "failed", "cancelled", "blocked"):
                allowed = True
            elif curr_status == "sending" and status in ("executed", "failed"):
                # Set only by claim_execution_intent_for_send; resolves to the SMTP outcome.
                allowed = True

            if not allowed:
                conn.rollback()
                raise ValueError("INVALID_STATE_TRANSITION")

            cursor.execute(
                """
                UPDATE execution_intents
                SET status = ?, executed_at = ?, error_code = ?
                WHERE id = ?
                """,
                (status, executed_at, error_code, intent_id)
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            cursor.close()









