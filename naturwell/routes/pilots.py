"""Provider pilot endpoints (AI, search and discovery pilots)."""
from __future__ import annotations

import dataclasses
import json
import time
from typing import Any
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Request, status
from ..ai_providers import (
    AIGenerationRequest,
    OUTREACH_PROMPT_VERSION,
)
from ..auth import Permission, require_permission
from ..discovery import (
    DiscoveryMetrics,
    MockPublicDirectoryAdapter,
)
from ..logging import (
    get_request_id,
)
from ..models import (
    AIGenerationRecord,
    DiscoveryRun,
    ProviderPilotRun,
)
from ..rate_limiter import enforce_rate_limit
from ..repository import now
from ..schemas import (
    AIPilotTestRequest,
    AIPilotTestResponse,
    DiscoveryPilotRequest,
    DiscoveryPilotResponse,
    RealAIPilotRequest,
    RealAIPilotResponse,
    RealSearchPilotRequest,
    RealSearchPilotResponse,
    SearchPilotRequest,
    SearchPilotResponse,
)
from ..provider_gateway import ProviderException, registry

from .. import api as _api
from ._shared import _extract_lead_evidence_list

router = APIRouter()


@router.post("/ops/ai/pilot/test", response_model=AIPilotTestResponse)
def ops_ai_pilot_test(
    payload: AIPilotTestRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> AIPilotTestResponse:
    if not _api.settings.external_provider_mode:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="EXTERNAL_PROVIDER_MODE_DISABLED")
    if not _api.settings.ai_provider_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="AI_PROVIDER_DISABLED")
    if not _api.settings.live_ai_pilot_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="LIVE_AI_PILOT_DISABLED")

    draft_id = payload.draft_id
    try:
        draft_row = _api.repo.get_email_draft(draft_id)
        draft = dict(draft_row) if draft_row else {}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    lead = dict(_api.repo.get_lead(draft["lead_id"]))
    campaign = dict(_api.repo.get_outreach_campaign(draft["campaign_id"]))
    recipient = dict(_api.repo.get_campaign_recipient(draft["recipient_id"]))

    evidence_list = _extract_lead_evidence_list(lead)
    raw_rationale = lead["score_rationale"]
    if isinstance(raw_rationale, str):
        try:
            score_rationale = json.loads(raw_rationale)
        except Exception:
            score_rationale = []
    else:
        score_rationale = raw_rationale or []

    gen_request = AIGenerationRequest(
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        lead=lead,
        campaign=campaign,
        verified_evidence=evidence_list,
        search_context=f"Live AI Pilot test targeting {lead['market']} healthcare partner",
        qualification_rationale=score_rationale,
        preferred_language=payload.preferred_language or draft["language"],
    )

    started_at_ts = time.time()
    req_id = get_request_id()

    # Invoke real AI via gateway
    gen_result = _api.ai_provider.generate_outreach(gen_request)
    duration_ms = int((time.time() - started_at_ts) * 1000)

    val_issues = gen_result.validation_result.issues
    val_status = "passed" if gen_result.validation_result.is_valid else "validation_failed"

    draft_version = int(draft.get("version", 1))
    if gen_result.validation_result.is_valid:
        selected_sub = gen_result.subject_variants[0] if gen_result.subject_variants else draft["subject"]
        updated_row = _api.repo.update_email_draft(
            draft_id=draft_id,
            subject=selected_sub,
            selected_subject=selected_sub,
            body_text=gen_result.body_text,
            change_summary=f"Live AI Pilot ({gen_result.provider}/{gen_result.model})",
            actor=actor_info.get("actor", "system_admin"),
            force_new_version=True,
        )
        if isinstance(updated_row, (int, float)):
            draft_version = int(updated_row)
        elif updated_row is not None and hasattr(updated_row, "__getitem__"):
            draft_version = int(updated_row["version"])
        else:
            draft_version = draft_version + 1
    else:
        conn = _api.repo._connection
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE email_drafts SET validation_status = 'validation_failed', validation_issues = ? WHERE id = ?",
                (json.dumps(val_issues), draft_id),
            )
            conn.commit()
        finally:
            cursor.close()

    # Persist AIGenerationRecord
    rec_id = str(uuid4())
    record = AIGenerationRecord(
        id=rec_id,
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        provider=gen_result.provider,
        model=gen_result.model,
        prompt_version=gen_result.prompt_version,
        subject_variants=gen_result.subject_variants,
        body_text=gen_result.body_text,
        personalization_context=gen_result.personalization_context,
        evidence_references=gen_result.evidence_references,
        confidence_score=gen_result.confidence_score,
        validation_status="passed" if gen_result.validation_result.is_valid else "failed",
        validation_issues=val_issues,
        status="success" if gen_result.validation_result.is_valid else "needs_review",
        error_message=gen_result.error_message,
        generation_attempt_id=str(uuid4()),
        request_id=req_id,
        retry_count=0,
        started_at=now(),
        finished_at=now(),
        failure_code=None if gen_result.validation_result.is_valid else "VALIDATION_FAILED",
        created_at=now(),
        created_by=actor_info.get("actor", "system_admin"),
    )
    _api.repo.create_ai_generation_record(record)

    return AIPilotTestResponse(
        provider=gen_result.provider,
        model=gen_result.model,
        generation_id=rec_id,
        draft_version=draft_version,
        validation_status=val_status,
        validation_issues=val_issues,
        duration_ms=duration_ms,
        request_id=req_id,
        status="success" if gen_result.validation_result.is_valid else "validation_failed",
        timestamp=now(),
    )


@router.post("/ops/search/pilot", response_model=SearchPilotResponse)
def ops_search_pilot(
    payload: SearchPilotRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> SearchPilotResponse:
    if not _api.settings.external_provider_mode:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="EXTERNAL_PROVIDER_MODE_DISABLED")
    if not _api.settings.search_provider_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="SEARCH_PROVIDER_DISABLED")
    if not _api.settings.live_search_pilot_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="LIVE_SEARCH_PILOT_DISABLED")

    req_id = get_request_id()
    started_at_ts = time.time()
    bounded_limit = min(max(1, payload.limit), 10)

    from ..discovery import get_search_gateway
    search_gw = get_search_gateway(_api.settings, _api.repo)
    results = search_gw.search(query=payload.query, market=payload.market, limit=bounded_limit)
    duration_ms = int((time.time() - started_at_ts) * 1000)

    urls = [r.url if hasattr(r, "url") else str(r) for r in results]
    provider_name = _api.settings.search_provider or "mock"

    return SearchPilotResponse(
        provider=provider_name,
        request_id=req_id,
        duration_ms=duration_ms,
        result_count=len(urls),
        candidate_urls=urls,
        timestamp=now(),
    )


@router.post("/ops/discovery/pilot", response_model=DiscoveryPilotResponse)
def ops_discovery_pilot(
    payload: DiscoveryPilotRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> DiscoveryPilotResponse:
    if not _api.settings.external_provider_mode:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="EXTERNAL_PROVIDER_MODE_DISABLED")
    if not _api.settings.search_provider_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="SEARCH_PROVIDER_DISABLED")
    if not _api.settings.live_search_pilot_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="LIVE_SEARCH_PILOT_DISABLED")

    req_id = get_request_id()
    started_at_ts = time.time()
    bounded_limit = min(max(1, payload.limit), 10)

    if (_api.settings.search_provider or "mock") == "mock":
        discovery_engine = MockPublicDirectoryAdapter()
    else:
        from ..discovery import LiveWebDiscoveryAdapter, get_search_gateway
        search_gw = get_search_gateway(_api.settings, _api.repo)
        discovery_engine = LiveWebDiscoveryAdapter(
            search_provider=search_gw,
            max_pages_per_site=_api.settings.discovery_max_pages_per_site,
            rate_limit_delay=_api.settings.discovery_rate_limit_delay,
        )

    metrics = DiscoveryMetrics()
    candidates = discovery_engine.discover(
        query=payload.query,
        market=payload.market,
        limit=bounded_limit,
        metrics=metrics,
    )

    run_id = str(uuid4())
    run_rec = DiscoveryRun(
        id=run_id,
        started_at=now(),
        finished_at=now(),
        status="completed",
        adapter_type="live_pilot",
        query=payload.query,
        market=payload.market,
        requested_limit=bounded_limit,
        search_depth=1,
        fetch_impressum=True,
        auto_qualify=True,
        discovered_count=len(candidates),
        fetched_count=metrics.fetched_count,
        candidate_count=len(candidates),
        qualified_count=0,
        rejected_count=0,
        promoted_count=0,
        robots_blocked_count=metrics.robots_blocked_count,
        ssrf_blocked_count=metrics.ssrf_blocked_count,
        fetch_error_count=metrics.fetch_error_count,
        timeout_count=0,
        duplicate_count=metrics.duplicate_count,
        rejection_summary={},
        error_summary={},
        duration_ms=int((time.time() - started_at_ts) * 1000),
        created_at=now(),
    )
    _api.repo.create_discovery_run(run_rec)

    qualified_count = 0
    rejected_count = 0
    candidate_dicts = []

    for cand in candidates:
        status, score, rationale, reason = _api.qualification_engine.qualify_candidate(cand)
        updated_cand = dataclasses.replace(
            cand,
            status=status,
            score=score,
            score_rationale=rationale,
            qualification_reason=reason,
            discovery_run_id=run_id,
        )
        if status == "qualified":
            qualified_count += 1
        elif status == "rejected":
            rejected_count += 1
        try:
            _api.repo.add_candidate(updated_cand)
        except Exception:
            pass
        candidate_dicts.append({
            "id": updated_cand.id,
            "company_name": updated_cand.company_name,
            "website_url": updated_cand.website_url,
            "market": updated_cand.market,
            "score": updated_cand.score,
            "status": updated_cand.status,
            "qualification_reason": updated_cand.qualification_reason,
        })

    duration_ms = int((time.time() - started_at_ts) * 1000)
    provider_name = _api.settings.search_provider or "mock"

    return DiscoveryPilotResponse(
        run_id=run_id,
        provider=provider_name,
        request_id=req_id,
        duration_ms=duration_ms,
        discovered_count=len(candidates),
        qualified_count=qualified_count,
        rejected_count=rejected_count,
        candidates=candidate_dicts,
        timestamp=now(),
    )


@router.post("/ops/ai/pilot/real", response_model=RealAIPilotResponse)
def ops_ai_pilot_real(
    payload: RealAIPilotRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> RealAIPilotResponse:
    # 1. Gate Checks: ALL gates must be true
    if not _api.settings.external_provider_mode or not _api.settings.ai_provider_enabled or not _api.settings.live_ai_pilot_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="PILOT_DISABLED: external_provider_mode, ai_provider_enabled, and live_ai_pilot_enabled must all be enabled.",
        )

    # 2. Hard Limits: bounded rate per actor
    actor_key = actor_info.get("actor") or (request.client.host if request.client else "system_admin")
    enforce_rate_limit(bucket="ai_pilot_real", limit=10, window_seconds=60, actor=actor_key)

    # 3. Provider selection and configuration check
    active_provider_name = _api.settings.ai_provider or "openai"
    provider_inst = registry.get_ai_provider(active_provider_name)
    if not provider_inst:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"PROVIDER_NOT_FOUND: AI provider '{active_provider_name}' is not registered.",
        )

    # 4. Check Circuit Breaker
    cb = registry.get_circuit_breaker("ai", active_provider_name)
    can_exec, cb_reason = cb.can_execute()
    if not can_exec:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"PROVIDER_CIRCUIT_OPEN: {cb_reason}",
        )

    draft_id = payload.draft_id
    try:
        draft_row = _api.repo.get_email_draft(draft_id)
        draft = dict(draft_row) if draft_row else {}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    lead = dict(_api.repo.get_lead(draft["lead_id"]))
    campaign = dict(_api.repo.get_outreach_campaign(draft["campaign_id"]))
    recipient = dict(_api.repo.get_campaign_recipient(draft["recipient_id"]))

    evidence_list = _extract_lead_evidence_list(lead)
    raw_rationale = lead.get("score_rationale", [])
    if isinstance(raw_rationale, str):
        try:
            score_rationale = json.loads(raw_rationale)
        except Exception:
            score_rationale = []
    else:
        score_rationale = raw_rationale or []

    gen_request = AIGenerationRequest(
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        lead=lead,
        campaign=campaign,
        verified_evidence=evidence_list,
        search_context=f"Controlled Real AI Pilot targeting {lead.get('market', 'DE')} healthcare partner",
        qualification_rationale=score_rationale,
        preferred_language=payload.preferred_language or draft.get("language", "de"),
    )

    started_at_ts = time.time()
    started_at_iso = now()
    req_id = get_request_id()

    # Record start audit
    start_audit_id = _api.repo.add_audit_event(
        action="real_ai_pilot_started",
        entity_type="draft",
        entity_id=draft_id,
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": active_provider_name,
            "draft_id": draft_id,
            "campaign_id": draft["campaign_id"],
            "request_id": req_id,
        }),
        request_id=req_id,
    )

    pilot_run_id = str(uuid4())
    generation_id = str(uuid4())

    try:
        gen_result = _api.ai_provider.generate_outreach(gen_request)
    except ProviderException as pe:
        duration_ms = int((time.time() - started_at_ts) * 1000)
        _api.repo.create_provider_pilot_run(
            ProviderPilotRun(
                id=pilot_run_id,
                provider_type="ai",
                provider_name=active_provider_name,
                operation="real_generation",
                status="failed",
                started_at=started_at_iso,
                finished_at=now(),
                latency_ms=duration_ms,
                request_count=1,
                result_count=0,
                token_usage={},
                estimated_cost=0.0,
                validation_status="error",
                error_code=pe.code,
                details={"error_message": pe.sanitized_message},
            )
        )
        _api.repo.add_audit_event(
            action="real_ai_pilot_failed",
            entity_type="draft",
            entity_id=draft_id,
            actor=actor_info.get("actor", "system_admin"),
            details=json.dumps({
                "provider": active_provider_name,
                "error_code": pe.code,
                "error_message": pe.sanitized_message,
                "duration_ms": duration_ms,
                "request_id": req_id,
            }),
            request_id=req_id,
        )
        status_code = status.HTTP_504_GATEWAY_TIMEOUT if pe.code == "PROVIDER_TIMEOUT" else (
            status.HTTP_429_TOO_MANY_REQUESTS if pe.code == "PROVIDER_RATE_LIMITED" else (
                status.HTTP_503_SERVICE_UNAVAILABLE if pe.code in ["PROVIDER_CIRCUIT_OPEN", "PROVIDER_UNAVAILABLE"] else status.HTTP_502_BAD_GATEWAY
            )
        )
        raise HTTPException(status_code=status_code, detail=f"{pe.code}: {pe.sanitized_message}")
    except Exception as exc:
        duration_ms = int((time.time() - started_at_ts) * 1000)
        _api.repo.create_provider_pilot_run(
            ProviderPilotRun(
                id=pilot_run_id,
                provider_type="ai",
                provider_name=active_provider_name,
                operation="real_generation",
                status="failed",
                started_at=started_at_iso,
                finished_at=now(),
                latency_ms=duration_ms,
                request_count=1,
                result_count=0,
                token_usage={},
                estimated_cost=0.0,
                validation_status="error",
                error_code="PROVIDER_ERROR",
                details={"error_message": str(exc)},
            )
        )
        _api.repo.add_audit_event(
            action="real_ai_pilot_failed",
            entity_type="draft",
            entity_id=draft_id,
            actor=actor_info.get("actor", "system_admin"),
            details=json.dumps({
                "provider": active_provider_name,
                "error_code": "PROVIDER_ERROR",
                "duration_ms": duration_ms,
                "request_id": req_id,
            }),
            request_id=req_id,
        )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"PROVIDER_ERROR: {str(exc)}")

    duration_ms = int((time.time() - started_at_ts) * 1000)
    val_issues = gen_result.validation_result.issues
    val_status = "passed" if gen_result.validation_result.is_valid else "validation_failed"

    # Deterministic token & cost accounting
    estimated_input_tokens = len(gen_request.search_context.split()) * 2 + 100
    estimated_output_tokens = len(gen_result.body_text.split()) * 2 + 20
    token_usage = {
        "input_tokens": estimated_input_tokens,
        "output_tokens": estimated_output_tokens,
        "total_tokens": estimated_input_tokens + estimated_output_tokens,
        "usage_status": "estimated",
    }
    estimated_cost = round((estimated_input_tokens * 0.0000015) + (estimated_output_tokens * 0.000002), 6)

    draft_version = int(draft.get("version", 1))
    if gen_result.validation_result.is_valid:
        selected_sub = gen_result.subject_variants[0] if gen_result.subject_variants else draft.get("subject", "")
        updated_row = _api.repo.update_email_draft(
            draft_id=draft_id,
            subject=selected_sub,
            selected_subject=selected_sub,
            body_text=gen_result.body_text,
            change_summary=f"Real AI Pilot ({gen_result.provider}/{gen_result.model})",
            actor=actor_info.get("actor", "system_admin"),
            force_new_version=True,
        )
        if isinstance(updated_row, (int, float)):
            draft_version = int(updated_row)
        elif updated_row is not None and hasattr(updated_row, "__getitem__"):
            draft_version = int(updated_row["version"])
        else:
            draft_version = draft_version + 1
    else:
        conn = _api.repo._connection
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE email_drafts SET validation_status = 'validation_failed', validation_issues = ? WHERE id = ?",
                (json.dumps(val_issues), draft_id),
            )
            conn.commit()
        except Exception:
            pass

    # Save generation record
    rec = AIGenerationRecord(
        id=generation_id,
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        provider=gen_result.provider,
        model=gen_result.model,
        prompt_version=OUTREACH_PROMPT_VERSION,
        subject_variants=gen_result.subject_variants,
        body_text=gen_result.body_text,
        personalization_context=gen_result.personalization_context,
        evidence_references=gen_result.evidence_references,
        confidence_score=gen_result.validation_result.confidence_score,
        validation_status="passed" if gen_result.validation_result.is_valid else "failed",
        validation_issues=val_issues,
        status="success" if gen_result.validation_result.is_valid else "needs_review",
        error_message=None if gen_result.validation_result.is_valid else "; ".join(val_issues),
        request_id=req_id,
        started_at=started_at_iso,
        finished_at=now(),
    )
    _api.repo.create_ai_generation_record(rec)

    # Persist pilot run
    _api.repo.create_provider_pilot_run(
        ProviderPilotRun(
            id=pilot_run_id,
            provider_type="ai",
            provider_name=gen_result.provider,
            operation="real_generation",
            status="success" if gen_result.validation_result.is_valid else "validation_failed",
            started_at=started_at_iso,
            finished_at=now(),
            latency_ms=duration_ms,
            request_count=1,
            result_count=1,
            token_usage=token_usage,
            estimated_cost=estimated_cost,
            validation_status=val_status,
            error_code=None if gen_result.validation_result.is_valid else "VALIDATION_FAILED",
            details={
                "model": gen_result.model,
                "draft_id": draft_id,
                "draft_version": draft_version,
                "validation_issues": val_issues,
            },
        )
    )

    audit_action = "real_ai_pilot_succeeded" if gen_result.validation_result.is_valid else "real_ai_pilot_validation_failed"
    audit_id = _api.repo.add_audit_event(
        action=audit_action,
        entity_type="draft",
        entity_id=draft_id,
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": gen_result.provider,
            "model": gen_result.model,
            "draft_id": draft_id,
            "draft_version": draft_version,
            "validation_status": val_status,
            "validation_issues": val_issues,
            "duration_ms": duration_ms,
            "token_usage": token_usage,
            "estimated_cost": estimated_cost,
            "request_id": req_id,
            "pilot_run_id": pilot_run_id,
        }),
        request_id=req_id,
    )

    return RealAIPilotResponse(
        status="success" if gen_result.validation_result.is_valid else "validation_failed",
        provider=gen_result.provider,
        model=gen_result.model,
        draft_id=draft_id,
        draft_version=draft_version,
        validation_status=val_status,
        validation_issues=val_issues,
        duration_ms=duration_ms,
        token_usage=token_usage,
        estimated_cost=estimated_cost,
        generation_id=generation_id,
        pilot_run_id=pilot_run_id,
        audit_id=audit_id,
        request_id=req_id,
        timestamp=now(),
    )


@router.post("/ops/search/pilot/real", response_model=RealSearchPilotResponse)
def ops_search_pilot_real(
    payload: RealSearchPilotRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> RealSearchPilotResponse:
    # 1. Gate Checks: ALL gates must be true
    if not _api.settings.external_provider_mode or not _api.settings.search_provider_enabled or not _api.settings.live_search_pilot_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="PILOT_DISABLED: external_provider_mode, search_provider_enabled, and live_search_pilot_enabled must all be enabled.",
        )

    # 2. Hard Limits: exactly 1 search bounded to <= 10 results
    actor_key = actor_info.get("actor") or (request.client.host if request.client else "system_admin")
    enforce_rate_limit(bucket="search_pilot_real", limit=10, window_seconds=60, actor=actor_key)
    limit = min(payload.limit, 10)

    # 3. Provider check & explicit fail-closed validation when non-mock provider is selected
    active_search_provider_name = (_api.settings.search_provider or "mock").strip().lower()
    if active_search_provider_name != "mock" and (not _api.settings.search_api_key or not _api.settings.search_api_key.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"PROVIDER_NOT_CONFIGURED: External search provider '{active_search_provider_name}' requires NATURWELL_SEARCH_API_KEY.",
        )

    adapter_type_used = "mock" if active_search_provider_name == "mock" else "live"

    # 4. Check Circuit Breaker
    cb = registry.get_circuit_breaker("search", active_search_provider_name)
    can_exec, cb_reason = cb.can_execute()
    if not can_exec:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"PROVIDER_CIRCUIT_OPEN: {cb_reason}",
        )

    started_at_ts = time.time()
    started_at_iso = now()
    req_id = get_request_id()
    pilot_run_id = str(uuid4())

    _api.repo.add_audit_event(
        action="real_search_pilot_started",
        entity_type="search_query",
        entity_id=payload.query[:64],
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": active_search_provider_name,
            "adapter_type": adapter_type_used,
            "query": payload.query,
            "market": payload.market,
            "limit": limit,
            "request_id": req_id,
        }),
        request_id=req_id,
    )

    try:
        # Search Provider -> SSRF -> RobotsGuard -> SafeHttpFetcher -> EvidenceScraper -> QualificationEngine -> DiscoveryCandidate
        if adapter_type_used == "live":
            from ..discovery import get_search_gateway
            search_gw = get_search_gateway(_api.settings, _api.repo)
            pilot_adapter = _api.get_discovery_adapter(
                adapter_type="live",
                settings=_api.settings,
                search_provider=search_gw,
            )
        else:
            pilot_adapter = _api.get_discovery_adapter(
                adapter_type="mock",
                settings=_api.settings,
            )

        candidates = pilot_adapter.discover(
            query=payload.query,
            market=payload.market,
            limit=limit,
            search_depth=1,
            fetch_impressum=True,
        )
    except ProviderException as pe:
        duration_ms = int((time.time() - started_at_ts) * 1000)
        _api.repo.create_provider_pilot_run(
            ProviderPilotRun(
                id=pilot_run_id,
                provider_type="search",
                provider_name=active_search_provider_name,
                operation="real_search",
                status="failed",
                started_at=started_at_iso,
                finished_at=now(),
                latency_ms=duration_ms,
                request_count=1,
                result_count=0,
                token_usage={},
                estimated_cost=0.0,
                error_code=pe.code,
                details={"error_message": pe.sanitized_message},
            )
        )
        _api.repo.add_audit_event(
            action="real_search_pilot_failed",
            entity_type="search_query",
            entity_id=payload.query[:64],
            actor=actor_info.get("actor", "system_admin"),
            details=json.dumps({
                "provider": active_search_provider_name,
                "error_code": pe.code,
                "error_message": pe.sanitized_message,
                "duration_ms": duration_ms,
                "request_id": req_id,
            }),
            request_id=req_id,
        )
        status_code = status.HTTP_504_GATEWAY_TIMEOUT if pe.code == "PROVIDER_TIMEOUT" else (
            status.HTTP_429_TOO_MANY_REQUESTS if pe.code == "PROVIDER_RATE_LIMITED" else (
                status.HTTP_503_SERVICE_UNAVAILABLE if pe.code in ["PROVIDER_CIRCUIT_OPEN", "PROVIDER_UNAVAILABLE"] else status.HTTP_502_BAD_GATEWAY
            )
        )
        raise HTTPException(status_code=status_code, detail=f"{pe.code}: {pe.sanitized_message}")
    except Exception as exc:
        duration_ms = int((time.time() - started_at_ts) * 1000)
        _api.repo.create_provider_pilot_run(
            ProviderPilotRun(
                id=pilot_run_id,
                provider_type="search",
                provider_name=active_search_provider_name,
                operation="real_search",
                status="failed",
                started_at=started_at_iso,
                finished_at=now(),
                latency_ms=duration_ms,
                request_count=1,
                result_count=0,
                token_usage={},
                estimated_cost=0.0,
                error_code="PROVIDER_ERROR",
                details={"error_message": str(exc)},
            )
        )
        _api.repo.add_audit_event(
            action="real_search_pilot_failed",
            entity_type="search_query",
            entity_id=payload.query[:64],
            actor=actor_info.get("actor", "system_admin"),
            details=json.dumps({
                "provider": active_search_provider_name,
                "error_code": "PROVIDER_ERROR",
                "duration_ms": duration_ms,
                "request_id": req_id,
            }),
            request_id=req_id,
        )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"PROVIDER_ERROR: {str(exc)}")

    accepted_count = 0
    rejected_count = 0
    rejection_reasons = []
    candidate_ids = []
    evidence_count = 0

    run_id = str(uuid4())
    run_rec = DiscoveryRun(
        id=run_id,
        started_at=started_at_iso,
        finished_at=now(),
        status="completed",
        adapter_type="real_search_pilot",
        query=payload.query,
        market=payload.market,
        requested_limit=limit,
        search_depth=1,
        fetch_impressum=True,
        auto_qualify=False,
    )
    _api.repo.create_discovery_run(run_rec)

    for cand in candidates:
        st, sc, rat, reason = _api.qualification_engine.qualify_candidate(cand)
        updated_cand = dataclasses.replace(
            cand,
            status=st,
            score=sc,
            score_rationale=rat,
            qualification_reason=reason,
            discovery_run_id=run_id,
        )
        if st == "qualified":
            accepted_count += 1
        elif st == "rejected":
            rejected_count += 1
            if reason and reason not in rejection_reasons:
                rejection_reasons.append(reason)
        evidence_count += len(updated_cand.evidence or [])
        try:
            _api.repo.add_candidate(updated_cand)
            candidate_ids.append(updated_cand.id)
        except Exception:
            pass

    duration_ms = int((time.time() - started_at_ts) * 1000)

    _api.repo.create_provider_pilot_run(
        ProviderPilotRun(
            id=pilot_run_id,
            provider_type="search",
            provider_name=active_search_provider_name,
            operation="real_search",
            status="success",
            started_at=started_at_iso,
            finished_at=now(),
            latency_ms=duration_ms,
            request_count=1,
            result_count=len(candidates),
            token_usage={},
            estimated_cost=0.01,
            validation_status="qualified" if accepted_count > 0 else "none_qualified",
            error_code=None,
            details={
                "adapter_type": adapter_type_used,
                "query": payload.query,
                "market": payload.market,
                "accepted_count": accepted_count,
                "rejected_count": rejected_count,
                "rejection_reasons": rejection_reasons,
            },
        )
    )

    audit_id = _api.repo.add_audit_event(
        action="real_search_pilot_succeeded",
        entity_type="search_query",
        entity_id=payload.query[:64],
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": active_search_provider_name,
            "adapter_type": adapter_type_used,
            "query": payload.query,
            "market": payload.market,
            "result_count": len(candidates),
            "accepted_count": accepted_count,
            "rejected_count": rejected_count,
            "duration_ms": duration_ms,
            "pilot_run_id": pilot_run_id,
            "request_id": req_id,
        }),
        request_id=req_id,
    )

    return RealSearchPilotResponse(
        status="success",
        provider=active_search_provider_name,
        adapter_type=adapter_type_used,
        query=payload.query,
        market=payload.market,
        result_count=len(candidates),
        accepted_candidates=accepted_count,
        rejected_candidates=rejected_count,
        rejection_reasons=rejection_reasons,
        evidence_count=evidence_count,
        candidate_ids=candidate_ids,
        duration_ms=duration_ms,
        pilot_run_id=pilot_run_id,
        audit_id=audit_id,
        request_id=req_id,
        timestamp=now(),
    )
