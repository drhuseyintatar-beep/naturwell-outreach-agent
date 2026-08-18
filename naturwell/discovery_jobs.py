from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from .discovery import (
    DiscoveryAdapter,
    DiscoveryMetrics,
    QualificationEngine,
    get_discovery_adapter,
)
from .models import DiscoveryRun
from .repository import Repository, compute_next_run, now


def is_transient_error(exc_or_reason: Exception | str) -> bool:
    """Classify whether an error is transient (retryable) or permanent."""
    if isinstance(exc_or_reason, Exception):
        msg = f"{type(exc_or_reason).__name__}: {str(exc_or_reason)}".lower()
    else:
        msg = str(exc_or_reason).lower()

    # Permanent failures
    permanent_keywords = [
        "invalid_state",
        "invalid_job_state",
        "job_is_paused",
        "job_is_disabled",
        "job_max_runs_reached",
        "invalid_query",
        "invalid_market",
        "invalid_config",
        "security_violation",
        "not_found",
        "duplicate_lead",
    ]
    if any(k in msg for k in permanent_keywords):
        return False

    # Transient failures
    transient_keywords = [
        "timeout",
        "timed out",
        "connection",
        "connectionerror",
        "connecterror",
        "temporary",
        "429",
        "500",
        "502",
        "503",
        "504",
        "rate_limit",
        "rate limit",
        "service_unavailable",
        "network",
        "socket",
        "systemic_failure",
    ]
    if any(k in msg for k in transient_keywords):
        return True

    if isinstance(exc_or_reason, ValueError):
        return False
    return True


def compute_retry_delay(attempt: int, base_delay: int = 60, max_delay: int = 3600) -> int:
    """Deterministic bounded exponential backoff delay in seconds."""
    if attempt <= 1:
        return min(base_delay, max_delay)
    delay = base_delay * (2 ** (attempt - 1))
    return min(delay, max_delay)


class DiscoveryJobWorker:
    """Hardened execution worker for scheduled and manual DiscoveryJobs with lease management and retry policy."""

    def __init__(
        self,
        repo: Repository,
        worker_id: str | None = None,
        lease_seconds: int = 300,
        adapter_override: DiscoveryAdapter | None = None,
        qualification_engine: QualificationEngine | None = None,
        base_retry_delay: int = 60,
        max_retry_delay: int = 3600,
    ):
        self.repo = repo
        self.worker_id = worker_id or f"worker-{uuid4().hex[:8]}"
        self.lease_seconds = lease_seconds
        self.adapter = adapter_override
        self.engine = qualification_engine
        self.base_retry_delay = base_retry_delay
        self.max_retry_delay = max_retry_delay

    def execute_job(
        self,
        job_id: str,
        trigger: str = "worker",
        actor: str | None = None,
        current_time: str | None = None,
    ) -> dict[str, Any]:
        """Atomically claim and execute a DiscoveryJob with retry and lease lifecycle."""
        effective_actor = actor or self.worker_id
        curr_ts = current_time or now()

        # 1. State pre-validation
        job = self.repo.get_discovery_job(job_id)
        state = job["state"]
        if state == "paused":
            raise ValueError("JOB_IS_PAUSED")
        if state == "disabled":
            raise ValueError("JOB_IS_DISABLED")

        max_runs = job["max_runs"]
        run_count = job["run_count"]
        if max_runs is not None and run_count >= max_runs:
            self.repo.disable_discovery_job(job_id, actor="system")
            raise ValueError("JOB_MAX_RUNS_REACHED")

        # 2. Atomic claim
        claimed = self.repo.claim_discovery_job(
            job_id,
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            current_time=curr_ts,
        )
        if not claimed:
            current_job = self.repo.get_discovery_job(job_id)
            if current_job["lease_until"] and current_job["lease_until"] > curr_ts and current_job["locked_by"] != self.worker_id:
                raise ValueError("JOB_ALREADY_RUNNING")
            active_run = self.repo._fetchone("SELECT id FROM discovery_runs WHERE job_id = ? AND status = 'running'", (job_id,))
            if active_run:
                raise ValueError("JOB_ALREADY_RUNNING")
            raise ValueError("JOB_CLAIM_FAILED")

        # 3. Create DiscoveryRun
        run_id = str(uuid4())
        start_ts = now()
        adapter_type = job["adapter_type"]
        query = job["query"]
        market = job["market"]
        requested_limit = job["requested_limit"]
        search_depth = job["search_depth"]
        fetch_impressum = bool(job["fetch_impressum"])
        auto_qualify = bool(job["auto_qualify"])
        consecutive_failures = job["consecutive_failures"] or 0
        max_retries = job["max_retries"] if job["max_retries"] is not None else 3

        run = DiscoveryRun(
            id=run_id,
            started_at=start_ts,
            status="running",
            adapter_type=adapter_type,
            query=query,
            market=market,
            requested_limit=requested_limit,
            search_depth=search_depth,
            fetch_impressum=fetch_impressum,
            auto_qualify=auto_qualify,
            job_id=job_id,
        )
        self.repo.create_discovery_run_for_job(run, job_id=job_id, actor=effective_actor)

        # 4. Pipeline Execution
        metrics = DiscoveryMetrics()
        adapter = self.adapter or get_discovery_adapter(adapter_type)
        engine = self.engine or QualificationEngine(self.repo)

        start_perf = time.perf_counter()
        saved_ids: list[str] = []
        systemic_error: Exception | None = None

        try:
            candidates = adapter.discover(
                query=query,
                market=market,
                limit=requested_limit,
                search_depth=search_depth,
                fetch_impressum=fetch_impressum,
                metrics=metrics,
            )

            for cand in candidates:
                try:
                    cid = self.repo.add_candidate(cand, run_id=run_id)
                    metrics.candidate_count += 1
                    saved_ids.append(cid)
                    if auto_qualify:
                        status_res, score, rationale, reason = engine.qualify_candidate(cand)
                        self.repo.update_candidate_qualification(cid, status_res, score, rationale, reason)
                        if status_res == "qualified":
                            metrics.qualified_count += 1
                        else:
                            metrics.add_rejection(reason)
                            if "DUPLICATE" in reason:
                                metrics.duplicate_count += 1
                except ValueError:
                    metrics.duplicate_count += 1
                    metrics.add_rejection("DUPLICATE_CANDIDATE")

        except Exception as exc:
            systemic_error = exc
            metrics.add_error(f"SYSTEMIC_FAILURE: {type(exc).__name__}")

        end_perf = time.perf_counter()
        duration_ms = int((end_perf - start_perf) * 1000)
        finish_ts = now()

        # 5. Determine final status & retry decision
        retry_decision: str | None = None
        error_type: str | None = None

        if systemic_error is not None:
            final_status = "failed"
            error_type = type(systemic_error).__name__
            is_transient = is_transient_error(systemic_error)
            if is_transient and consecutive_failures + 1 <= max_retries:
                new_failures = consecutive_failures + 1
                retry_delay = compute_retry_delay(new_failures, self.base_retry_delay, self.max_retry_delay)
                try:
                    clean_fin = finish_ts.replace("Z", "+00:00")
                    fin_dt = datetime.fromisoformat(clean_fin)
                except Exception:
                    fin_dt = datetime.now(timezone.utc)
                if fin_dt.tzinfo is None:
                    fin_dt = fin_dt.replace(tzinfo=timezone.utc)
                next_run = (fin_dt + timedelta(seconds=retry_delay)).isoformat()
                retry_decision = f"RETRY_SCHEDULED_ATTEMPT_{new_failures}"
            else:
                new_failures = consecutive_failures + 1
                retry_decision = "NO_RETRY_PERMANENT" if not is_transient else "MAX_RETRIES_EXCEEDED"
                next_run = compute_next_run(job["schedule"]) if job["state"] == "active" else None
        elif (
            metrics.robots_blocked_count > 0
            or metrics.ssrf_blocked_count > 0
            or metrics.fetch_error_count > 0
            or metrics.timeout_count > 0
        ):
            final_status = "partial"
            new_failures = 0
            next_run = compute_next_run(job["schedule"]) if job["state"] == "active" else None
        else:
            final_status = "completed"
            new_failures = 0
            next_run = compute_next_run(job["schedule"]) if job["state"] == "active" else None

        # 6. Finalize DiscoveryRun
        self.repo.update_discovery_run(
            run_id,
            finished_at=finish_ts,
            status=final_status,
            discovered_count=metrics.discovered_count,
            fetched_count=metrics.fetched_count,
            candidate_count=metrics.candidate_count,
            qualified_count=metrics.qualified_count,
            rejected_count=metrics.rejected_count,
            promoted_count=metrics.promoted_count,
            robots_blocked_count=metrics.robots_blocked_count,
            ssrf_blocked_count=metrics.ssrf_blocked_count,
            fetch_error_count=metrics.fetch_error_count,
            timeout_count=metrics.timeout_count,
            duplicate_count=metrics.duplicate_count,
            rejection_summary=metrics.rejection_summary,
            error_summary=metrics.error_summary,
            duration_ms=duration_ms,
        )

        # 7. Update Job metadata & release lease
        new_run_count = run_count + 1
        update_kwargs: dict[str, Any] = {
            "last_run_id": run_id,
            "last_run_at": finish_ts,
            "run_count": new_run_count,
            "next_run_at": next_run,
            "consecutive_failures": new_failures,
            "locked_by": None,
            "lease_until": None,
        }

        if max_runs is not None and new_run_count >= max_runs:
            update_kwargs["state"] = "disabled"
            update_kwargs["next_run_at"] = None

        self.repo.update_discovery_job(job_id, **update_kwargs)

        # 8. Audit specific job events
        if retry_decision and "RETRY_SCHEDULED" in retry_decision:
            self.repo.audit(
                "discovery_job_retry_scheduled",
                "discovery_job",
                job_id,
                actor=effective_actor,
                attempt=new_failures,
                next_run_at=next_run,
                reason=error_type,
            )
        elif final_status == "completed":
            self.repo.audit(
                "discovery_job_completed",
                "discovery_job",
                job_id,
                actor=effective_actor,
                run_id=run_id,
                candidates_discovered=metrics.discovered_count,
                candidates_qualified=metrics.qualified_count,
            )
        elif final_status == "partial":
            self.repo.audit(
                "discovery_job_partial",
                "discovery_job",
                job_id,
                actor=effective_actor,
                run_id=run_id,
                candidates_discovered=metrics.discovered_count,
                candidates_qualified=metrics.qualified_count,
            )
        elif final_status == "failed":
            self.repo.audit(
                "discovery_job_failed",
                "discovery_job",
                job_id,
                actor=effective_actor,
                run_id=run_id,
                error_type=error_type,
                retry_decision=retry_decision,
            )

        return {
            "job_id": job_id,
            "run_id": run_id,
            "status": final_status,
            "attempt": new_failures if new_failures > 0 else 1,
            "duration_ms": duration_ms,
            "candidates_discovered": metrics.discovered_count,
            "candidates_saved": len(saved_ids),
            "candidates_qualified": metrics.qualified_count,
            "error_type": error_type,
            "retry_decision": retry_decision,
            "next_run_at": next_run,
        }

    def run_due_jobs_once(
        self,
        now_iso: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Find and execute due discovery jobs sequentially/safely."""
        curr_ts = now_iso or now()
        due_jobs = self.repo.get_due_discovery_jobs(current_time=curr_ts)
        results: list[dict[str, Any]] = []

        for job in due_jobs[:limit]:
            job_id = job["id"]
            try:
                res = self.execute_job(job_id, trigger="scheduled", current_time=curr_ts)
                results.append(res)
            except ValueError as exc:
                results.append({
                    "job_id": job_id,
                    "status": "skipped",
                    "reason": str(exc),
                })
        return results


def execute_discovery_job(
    repo: Repository,
    job_id: str,
    actor: str = "system",
    trigger: str = "manual",
    adapter_override: DiscoveryAdapter | None = None,
    qualification_engine: QualificationEngine | None = None,
    base_retry_delay: int = 60,
    max_retry_delay: int = 3600,
) -> dict[str, Any]:
    """Execute a single DiscoveryJob creating and finalizing a linked DiscoveryRun with duplicate run and lease protection."""
    worker = DiscoveryJobWorker(
        repo=repo,
        worker_id=actor,
        adapter_override=adapter_override,
        qualification_engine=qualification_engine,
        base_retry_delay=base_retry_delay,
        max_retry_delay=max_retry_delay,
    )
    return worker.execute_job(job_id, trigger=trigger, actor=actor)


def run_due_jobs(
    repo: Repository,
    now_iso: str | None = None,
    actor: str = "scheduler",
    adapter_override: DiscoveryAdapter | None = None,
    qualification_engine: QualificationEngine | None = None,
    base_retry_delay: int = 60,
    max_retry_delay: int = 3600,
) -> list[dict[str, Any]]:
    """Deterministic scheduler execution loop for due discovery jobs."""
    worker = DiscoveryJobWorker(
        repo=repo,
        worker_id=actor,
        adapter_override=adapter_override,
        qualification_engine=qualification_engine,
        base_retry_delay=base_retry_delay,
        max_retry_delay=max_retry_delay,
    )
    return worker.run_due_jobs_once(now_iso=now_iso)

