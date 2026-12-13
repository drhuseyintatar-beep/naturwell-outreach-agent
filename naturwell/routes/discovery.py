"""Discovery runs, scheduled discovery jobs and candidates."""
from __future__ import annotations

import json
from typing import Any
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Header, Query, status
from fastapi.responses import JSONResponse
from ..auth import Permission, require_permission
from ..discovery import (
    DiscoveryMetrics,
    get_search_provider,
)
from ..discovery_jobs import execute_discovery_job
from ..models import (
    DiscoveryCandidate,
    DiscoveryJob,
    DiscoveryRun,
    Evidence,
)
from ..rate_limiter import enforce_rate_limit
from ..schemas import (
    BatchPromoteResponse,
    BulkPromoteRequest,
    CandidateCreate,
    CandidatePromoteRequest,
    CandidatePromoteResponse,
    CandidateQualifyResponse,
    CandidateRejectRequest,
    CandidateReviewWorkspaceSummary,
    DiscoveryCandidateResponse,
    DiscoveryJobActionRequest,
    DiscoveryJobClaimRequest,
    DiscoveryJobClaimResponse,
    DiscoveryJobCreate,
    DiscoveryJobRecoverResponse,
    DiscoveryJobResponse,
    DiscoveryJobRunResponse,
    DiscoveryJobUpdate,
    DiscoveryRunExecutionResponse,
    DiscoveryRunRequest,
    DiscoveryRunResponse,
    DiscoveryRunSummaryResponse,
    RunCandidatesResponse,
)

from .. import api as _api
from ._shared import _authenticated_actor

router = APIRouter()


def _candidate_row_to_dict(row: Any) -> dict[str, Any]:
    evidence = json.loads(row["evidence"]) if row["evidence"] else []
    website_langs = json.loads(row["website_languages"]) if row["website_languages"] else []
    rationale = json.loads(row["score_rationale"]) if row["score_rationale"] else []

    score_val = row["score"] or 0
    status_val = row["status"]
    qual_reason = row["qualification_reason"] or ""

    review_summary = {
        "score": score_val,
        "qualification_status": status_val,
        "evidence_count": len(evidence),
        "has_contact_email": bool(row["contact_email"]),
        "has_company_name": bool(row["company_name"]),
        "has_website": bool(row["website_url"]),
        "review_ready": status_val in ("pending", "qualified"),
    }

    checks = {
        "valid_website": bool(row["website_url"] and len(row["website_url"]) >= 3),
        "valid_email": bool(row["contact_email"] and "@" in row["contact_email"]),
        "not_duplicate": bool("DUPLICATE" not in qual_reason),
        "not_suppressed": bool("SUPPRESSED" not in qual_reason),
        "has_evidence": bool(len(evidence) >= 1),
    }

    qual_rationale = {
        "score": score_val,
        "threshold": 50,
        "reason": qual_reason,
        "score_rationale": rationale,
        "checks": checks,
    }

    return {
        "id": row["id"],
        "candidate_id": row["id"],
        "company_name": row["company_name"],
        "website_url": row["website_url"],
        "website": row["website_url"],
        "website_key": row["website_key"],
        "market": row["market"],
        "sector": row["sector"],
        "contact_email": row["contact_email"],
        "email": row["contact_email"],
        "contact_name": row["contact_name"],
        "website_languages": website_langs,
        "audience_language": row["audience_language"],
        "language": row["audience_language"],
        "evidence": evidence,
        "discovery_source": row["discovery_source"],
        "discovery_run_id": row["discovery_run_id"] if "discovery_run_id" in row.keys() else None,
        "score": row["score"],
        "score_rationale": rationale,
        "status": row["status"],
        "qualification_status": row["status"],
        "qualification_reason": row["qualification_reason"],
        "promoted_lead_id": row["promoted_lead_id"],
        "discovered_at": row["discovered_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] if "updated_at" in row.keys() else None,
        "review_summary": review_summary,
        "qualification_rationale": qual_rationale,
    }


def _discovery_run_row_to_dict(row: Any) -> dict[str, Any]:
    rej_summary = json.loads(row["rejection_summary"]) if row["rejection_summary"] else {}
    err_summary = json.loads(row["error_summary"]) if row["error_summary"] else {}
    return {
        "id": row["id"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "status": row["status"],
        "adapter_type": row["adapter_type"],
        "query": row["query"],
        "market": row["market"],
        "requested_limit": row["requested_limit"],
        "search_depth": row["search_depth"],
        "fetch_impressum": bool(row["fetch_impressum"]),
        "auto_qualify": bool(row["auto_qualify"]),
        "discovered_count": row["discovered_count"],
        "fetched_count": row["fetched_count"],
        "candidate_count": row["candidate_count"],
        "qualified_count": row["qualified_count"],
        "rejected_count": row["rejected_count"],
        "promoted_count": row["promoted_count"],
        "robots_blocked_count": row["robots_blocked_count"],
        "ssrf_blocked_count": row["ssrf_blocked_count"],
        "fetch_error_count": row["fetch_error_count"],
        "timeout_count": row["timeout_count"],
        "duplicate_count": row["duplicate_count"],
        "rejection_summary": rej_summary,
        "error_summary": err_summary,
        "duration_ms": row["duration_ms"],
        "created_at": row["created_at"],
    }


def _discovery_job_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "job_id": row["id"],
        "name": row["name"],
        "query": row["query"],
        "market": row["market"],
        "adapter_type": row["adapter_type"],
        "requested_limit": row["requested_limit"],
        "search_depth": row["search_depth"],
        "fetch_impressum": bool(row["fetch_impressum"]),
        "auto_qualify": bool(row["auto_qualify"]),
        "state": row["state"],
        "schedule": row["schedule"],
        "max_runs": row["max_runs"],
        "run_count": row["run_count"],
        "last_run_id": row["last_run_id"],
        "last_run_at": row["last_run_at"],
        "next_run_at": row["next_run_at"],
        "locked_by": row["locked_by"] if "locked_by" in row.keys() else None,
        "lease_until": row["lease_until"] if "lease_until" in row.keys() else None,
        "consecutive_failures": row["consecutive_failures"] if "consecutive_failures" in row.keys() else 0,
        "max_retries": row["max_retries"] if "max_retries" in row.keys() else 3,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] if "updated_at" in row.keys() else None,
    }


@router.post("/discovery/run", response_model=DiscoveryRunExecutionResponse)
def run_discovery_endpoint(
    payload: DiscoveryRunRequest,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> Any:
    endpoint_path = "/discovery/run"
    if idempotency_key:
        cached = _api.idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    actor_name = actor_info.get("actor", "system")
    enforce_rate_limit(actor=actor_name, bucket="discovery", limit=_api.settings.rate_limit_discovery_per_hour, window_seconds=3600)

    import time
    from ..repository import now

    start_perf = time.perf_counter()
    start_ts = now()
    run_id = str(uuid4())

    # 1. Create initial DiscoveryRun in 'running' state
    run_entity = DiscoveryRun(
        id=run_id,
        started_at=start_ts,
        status="running",
        adapter_type=payload.adapter_type,
        query=payload.query,
        market=payload.market,
        requested_limit=payload.limit,
        search_depth=payload.search_depth,
        fetch_impressum=payload.fetch_impressum,
        auto_qualify=payload.auto_qualify,
        created_at=start_ts,
    )
    _api.repo.create_discovery_run(run_entity)

    metrics = DiscoveryMetrics()
    max_limit = min(payload.limit, _api.settings.discovery_max_candidates_per_run)

    saved_ids: list[str] = []
    systemic_error = None

    try:
        search_prov = None
        if payload.search_provider:
            search_prov = get_search_provider(payload.search_provider, settings=_api.settings)

        adapter = _api.get_discovery_adapter(
            adapter_type=payload.adapter_type,
            settings=_api.settings,
            search_provider=search_prov,
        )

        if payload.adapter_type == "live":
            candidates = adapter.discover(
                query=payload.query,
                market=payload.market,
                limit=max_limit,
                search_depth=payload.search_depth,
                fetch_impressum=payload.fetch_impressum,
                metrics=metrics,
                dry_run=payload.dry_run,
            )
        else:
            candidates = adapter.discover(
                query=payload.query,
                market=payload.market,
                limit=max_limit,
                metrics=metrics,
            )

        if payload.dry_run:
            for cand in candidates:
                if payload.auto_qualify:
                    # Dry run: count the verdicts only. Candidates are frozen
                    # dataclasses and nothing is persisted, so they are not modified.
                    status_res, _score, _rationale, reason = _api.qualification_engine.qualify_candidate(cand)
                    if status_res == "qualified":
                        metrics.qualified_count += 1
                    else:
                        metrics.add_rejection(reason)
            saved_ids = []
        else:
            for cand in candidates:
                try:
                    cid = _api.repo.add_candidate(cand, run_id=run_id)
                    saved_ids.append(cid)
                    if payload.auto_qualify:
                        status_res, score, rationale, reason = _api.qualification_engine.qualify_candidate(cand)
                        _api.repo.update_candidate_qualification(cid, status_res, score, rationale, reason)
                        if status_res == "qualified":
                            metrics.qualified_count += 1
                        else:
                            metrics.add_rejection(reason)
                            if "DUPLICATE" in reason:
                                metrics.duplicate_count += 1
                except ValueError:
                    # Duplicate candidate in DB
                    metrics.duplicate_count += 1
                    metrics.add_rejection("DUPLICATE_CANDIDATE")

    except Exception as exc:
        systemic_error = str(exc)
        metrics.add_error(f"SYSTEMIC_FAILURE: {type(exc).__name__}")

    end_perf = time.perf_counter()
    duration_ms = int((end_perf - start_perf) * 1000)
    finish_ts = now()

    # Determine deterministic status
    if systemic_error is not None:
        final_status = "failed"
    elif metrics.robots_blocked_count > 0 or metrics.ssrf_blocked_count > 0 or metrics.fetch_error_count > 0 or metrics.timeout_count > 0:
        final_status = "partial"
    else:
        final_status = "completed"

    # Update DiscoveryRun in DB
    try:
        _api.repo.update_discovery_run(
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
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    _api.repo.audit(
        "discovery_dry_run" if payload.dry_run else "discovery_run",
        "discovery_run",
        run_id,
        actor=actor_name,
        adapter_type=payload.adapter_type,
        status=final_status,
        discovered=metrics.discovered_count,
        saved=len(saved_ids),
        qualified=metrics.qualified_count,
        dry_run=payload.dry_run,
    )

    res_dict = {
        "run_id": run_id,
        "status": final_status,
        "adapter_type": payload.adapter_type,
        "query": payload.query,
        "market": payload.market,
        "duration_ms": duration_ms,
        "summary": {
            "discovered": metrics.discovered_count,
            "fetched": metrics.fetched_count,
            "candidates": metrics.candidate_count,
            "qualified": metrics.qualified_count,
            "rejected": metrics.rejected_count,
            "promoted": metrics.promoted_count,
            "robots_blocked": metrics.robots_blocked_count,
            "ssrf_blocked": metrics.ssrf_blocked_count,
            "fetch_errors": metrics.fetch_error_count,
            "timeouts": metrics.timeout_count,
            "duplicates": metrics.duplicate_count,
            "queries_executed": metrics.queries_executed,
            "search_results_received": metrics.search_results_received,
            "unique_urls": metrics.unique_urls,
        },
        "rejection_summary": metrics.rejection_summary,
        "candidates_discovered": metrics.discovered_count,
        "candidates_saved": len(saved_ids),
        "candidates_qualified": metrics.qualified_count,
        "saved_candidate_ids": saved_ids,
        "dry_run": payload.dry_run,
    }

    if idempotency_key:
        req_hash = _api.idempotency_engine.compute_request_hash(payload.model_dump() if hasattr(payload, "model_dump") else payload.dict())
        _api.idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res_dict)

    return res_dict


@router.get("/discovery/runs", response_model=list[DiscoveryRunResponse])
def list_discovery_runs_endpoint(
    status_filter: str | None = Query(None, alias="status"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    if status_filter is not None and status_filter not in {"running", "completed", "partial", "failed"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="INVALID_STATUS_FILTER")
    try:
        rows = _api.repo.list_discovery_runs(limit=limit, offset=offset, status=status_filter)
        return [_discovery_run_row_to_dict(r) for r in rows]
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/discovery/runs/{run_id}", response_model=DiscoveryRunResponse)
def get_discovery_run_endpoint(
    run_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = _api.repo.get_discovery_run(run_id)
        return _discovery_run_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_RUN_NOT_FOUND")


@router.get("/discovery/runs/{run_id}/summary", response_model=DiscoveryRunSummaryResponse)
def get_discovery_run_summary_endpoint(
    run_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        return _api.repo.summarize_discovery_run(run_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_RUN_NOT_FOUND")


@router.get("/discovery/runs/{run_id}/candidates", response_model=RunCandidatesResponse)
def get_run_candidates_endpoint(
    run_id: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        counts, rows = _api.repo.get_run_candidates(run_id, limit=limit, offset=offset)
        return {
            "run_id": run_id,
            "candidate_count": counts["total"],
            "qualified_count": counts["qualified"],
            "rejected_count": counts["rejected"],
            "promoted_count": counts["promoted"],
            "candidates": [_candidate_row_to_dict(r) for r in rows],
            "pagination": {
                "limit": limit,
                "offset": offset,
                "total": counts["total"],
            },
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_RUN_NOT_FOUND")


@router.post("/discovery/jobs", status_code=status.HTTP_201_CREATED, response_model=DiscoveryJobResponse)
def create_discovery_job_endpoint(
    payload: DiscoveryJobCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    job = DiscoveryJob(
        id="",
        name=payload.name,
        query=payload.query,
        market=payload.market,
        adapter_type=payload.adapter_type,
        requested_limit=payload.requested_limit,
        search_depth=payload.search_depth,
        fetch_impressum=payload.fetch_impressum,
        auto_qualify=payload.auto_qualify,
        schedule=payload.schedule,  # type: ignore
        max_runs=payload.max_runs,
        max_retries=payload.max_retries,
    )
    try:
        job_id = _api.repo.create_discovery_job(job)
        row = _api.repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/discovery/jobs", response_model=list[DiscoveryJobResponse])
def list_discovery_jobs_endpoint(
    state: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    if state is not None and state not in {"active", "paused", "disabled"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="INVALID_JOB_STATE")
    try:
        rows = _api.repo.list_discovery_jobs(limit=limit, offset=offset, state=state)
        return [_discovery_job_row_to_dict(r) for r in rows]
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/discovery/jobs/{job_id}", response_model=DiscoveryJobResponse)
def get_discovery_job_endpoint(
    job_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = _api.repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")


@router.patch("/discovery/jobs/{job_id}", response_model=DiscoveryJobResponse)
def update_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobUpdate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    try:
        update_data = {k: v for k, v in payload.model_dump().items() if v is not None}
        if update_data:
            _api.repo.update_discovery_job(job_id, **update_data)
        row = _api.repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/discovery/jobs/{job_id}/pause", response_model=DiscoveryJobResponse)
def pause_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    actor = _authenticated_actor(actor_info)
    try:
        _api.repo.pause_discovery_job(job_id, actor=actor)
        row = _api.repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/discovery/jobs/{job_id}/resume", response_model=DiscoveryJobResponse)
def resume_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    actor = _authenticated_actor(actor_info)
    try:
        _api.repo.resume_discovery_job(job_id, actor=actor)
        row = _api.repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/discovery/jobs/{job_id}/disable", response_model=DiscoveryJobResponse)
def disable_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    actor = _authenticated_actor(actor_info)
    try:
        _api.repo.disable_discovery_job(job_id, actor=actor)
        row = _api.repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")


@router.post("/discovery/jobs/{job_id}/claim", response_model=DiscoveryJobClaimResponse)
def claim_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobClaimRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    try:
        claimed = _api.repo.claim_discovery_job(
            job_id,
            worker_id=payload.worker_id,
            lease_seconds=payload.lease_seconds,
        )
        if not claimed:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="JOB_ALREADY_CLAIMED_OR_NOT_ELIGIBLE")
        row = _api.repo.get_discovery_job(job_id)
        return {
            "job_id": job_id,
            "worker_id": payload.worker_id,
            "lease_until": row["lease_until"] or "",
            "claimed": True,
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/discovery/jobs/recover", response_model=DiscoveryJobRecoverResponse)
def recover_discovery_jobs_endpoint(
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    actor = _authenticated_actor(actor_info)
    return _api.repo.recover_expired_job_leases(actor=actor)


@router.get("/discovery/jobs/{job_id}/executions", response_model=list[DiscoveryRunResponse])
def list_job_executions_endpoint(
    job_id: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    try:
        rows = _api.repo.list_job_executions(job_id, limit=limit, offset=offset)
        return [_discovery_run_row_to_dict(r) for r in rows]
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")


@router.post("/discovery/jobs/{job_id}/run", response_model=DiscoveryJobRunResponse)
def run_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    # Here "actor" is the worker id that must match the job's lease holder (set
    # via /claim), not an approval identity, so the request may name it.
    actor = payload.actor if payload and payload.actor else _authenticated_actor(actor_info)
    try:
        res = execute_discovery_job(
            _api.repo,
            job_id,
            actor=actor,
            trigger="manual",
            adapter_override=_api.discovery_adapter,
            qualification_engine=_api.qualification_engine,
        )
        return res
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except ValueError as exc:
        err_str = str(exc)
        if err_str in {"JOB_IS_PAUSED", "JOB_IS_DISABLED", "JOB_ALREADY_RUNNING", "JOB_MAX_RUNS_REACHED", "JOB_CLAIM_FAILED"}:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=err_str)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err_str)


@router.post("/discovery/candidates", status_code=status.HTTP_201_CREATED, response_model=DiscoveryCandidateResponse)
def create_candidate_endpoint(
    item: CandidateCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    evidence_models = [
        Evidence(source_url=e.source_url, excerpt=e.excerpt, field=e.field)
        for e in item.evidence
    ]
    cand = DiscoveryCandidate(
        id="",
        company_name=item.company_name,
        website_url=item.website_url,
        market=item.market,
        sector=item.sector,
        contact_email=item.contact_email,
        contact_name=item.contact_name,
        website_languages=item.website_languages,
        audience_language=item.audience_language,
        evidence=evidence_models,
        discovery_source=item.discovery_source,
    )
    try:
        cid = _api.repo.add_candidate(cand)
        if item.auto_qualify:
            status_res, score, rationale, reason = _api.qualification_engine.qualify_candidate(cand)
            _api.repo.update_candidate_qualification(cid, status_res, score, rationale, reason)
        row = _api.repo.get_candidate(cid)
        return _candidate_row_to_dict(row)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/discovery/candidates/summary", response_model=CandidateReviewWorkspaceSummary)
def get_candidates_summary_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> dict[str, Any]:
    return _api.repo.summarize_candidates()


@router.get("/discovery/candidates", response_model=list[DiscoveryCandidateResponse])
def list_candidates_endpoint(
    status_filter: str | None = Query(None, alias="status"),
    qualification_status: str | None = Query(None),
    market: str | None = Query(None),
    discovery_source: str | None = Query(None),
    minimum_score: int | None = Query(None, alias="minimum_score", ge=0, le=100),
    maximum_score: int | None = Query(None, alias="maximum_score", ge=0, le=100),
    has_email: bool | None = Query(None),
    has_evidence: bool | None = Query(None),
    website: str | None = Query(None),
    email: str | None = Query(None),
    run_id: str | None = Query(None),
    discovery_run_id: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    sort_by: str = Query("score"),
    sort_direction: str = Query("desc"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> list[dict[str, Any]]:
    try:
        rows = _api.repo.list_candidates(
            status=status_filter,
            qualification_status=qualification_status,
            market=market,
            discovery_source=discovery_source,
            minimum_score=minimum_score,
            maximum_score=maximum_score,
            has_email=has_email,
            has_evidence=has_evidence,
            website=website,
            email=email,
            run_id=run_id,
            discovery_run_id=discovery_run_id,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_direction=sort_direction,
        )
        return [_candidate_row_to_dict(r) for r in rows]
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/discovery/candidates/{candidate_id}", response_model=DiscoveryCandidateResponse)
def get_candidate_endpoint(
    candidate_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> dict[str, Any]:
    try:
        row = _api.repo.get_candidate(candidate_id)
        _api.repo.audit(
            "candidate_reviewed",
            "candidate",
            candidate_id,
            actor=actor_info.get("actor", "operator"),
            status=row["status"],
            score=row["score"],
        )
        return _candidate_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CANDIDATE_NOT_FOUND")


@router.post("/discovery/candidates/{candidate_id}/qualify", response_model=CandidateQualifyResponse)
def qualify_candidate_endpoint(
    candidate_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> dict[str, Any]:
    try:
        cand_row = _api.repo.get_candidate(candidate_id)
        prev_status = cand_row["status"]
        status_res, score, rationale, reason = _api.qualification_engine.qualify_candidate(cand_row)
        _api.repo.update_candidate_qualification(candidate_id, status_res, score, rationale, reason)
        return {
            "candidate_id": candidate_id,
            "previous_status": prev_status,
            "new_status": status_res,
            "status": status_res,
            "score": score,
            "score_rationale": rationale,
            "qualification_reason": reason,
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CANDIDATE_NOT_FOUND")


@router.post("/discovery/candidates/{candidate_id}/reject", response_model=DiscoveryCandidateResponse)
def reject_candidate_endpoint(
    candidate_id: str,
    payload: CandidateRejectRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> dict[str, Any]:
    try:
        _api.repo.reject_candidate(candidate_id, actor=_authenticated_actor(actor_info), reason=payload.reason)
        row = _api.repo.get_candidate(candidate_id)
        return _candidate_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CANDIDATE_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/discovery/candidates/{candidate_id}/promote", response_model=CandidatePromoteResponse)
def promote_candidate_endpoint(
    candidate_id: str,
    payload: CandidatePromoteRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.LEAD_MANAGE)),
) -> dict[str, str]:
    try:
        lead_id = _api.repo.promote_candidate_to_lead(candidate_id, actor=_authenticated_actor(actor_info))
        return {"lead_id": lead_id, "candidate_id": candidate_id, "status": "promoted"}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CANDIDATE_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/discovery/candidates/promote-all", response_model=BatchPromoteResponse)
def promote_all_candidates_endpoint(
    payload: BulkPromoteRequest = BulkPromoteRequest(),
    actor_info: dict[str, str] = Depends(require_permission(Permission.LEAD_MANAGE)),
) -> dict[str, Any]:
    return _api.repo.bulk_promote_candidates(
        actor=_authenticated_actor(actor_info),
        limit=payload.limit,
        candidate_ids=payload.candidate_ids,
    )
