"""Discovery runs, scheduled discovery jobs and their leases.

Mixin of naturwell.repository.Repository; relies on its connection helpers
(_write, _fetchone, _fetchall, _connection, audit).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from ..models import DiscoveryJob, DiscoveryRun
from .common import compute_next_run, now


class DiscoveryRunsMixin:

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
