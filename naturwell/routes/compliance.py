"""Unsubscribe, suppressions, audit and send logs, SMTP checks."""
from __future__ import annotations

import html
import json
import urllib.parse
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from ..auth import Permission, require_permission
from ..schemas import (
    AuditLogResponse,
    SendLogResponse,
    SuppressionCreate,
    SuppressionResponse,
)
from ..unsubscribe import verify_token as verify_unsubscribe_token

from .. import api as _api
from ._shared import _authenticated_actor

router = APIRouter()


def _unsubscribe_page(title: str, message: str, form_token: str | None = None, status_code: int = 200) -> HTMLResponse:
    form = ""
    if form_token:
        form = (
            f'<form method="post" action="/unsubscribe?t={html.escape(urllib.parse.quote(form_token))}">'
            '<button type="submit">Abmelden / Unsubscribe</button></form>'
        )
    body = (
        "<!DOCTYPE html><html lang=\"de\"><head><meta charset=\"utf-8\">"
        "<meta name=\"robots\" content=\"noindex\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;"
        "color:#1f2937}button{padding:.6rem 1.2rem;font-size:1rem;cursor:pointer}</style></head><body>"
        f"<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>{form}</body></html>"
    )
    return HTMLResponse(content=body, status_code=status_code)


@router.get("/unsubscribe", include_in_schema=False)
def unsubscribe_confirm_page(t: str = Query("", max_length=512)) -> HTMLResponse:
    # GET only shows a confirmation button: mail scanners that prefetch links
    # must not unsubscribe anyone. The POST below performs the opt-out.
    email = verify_unsubscribe_token(t, _api.settings.unsubscribe_secret)
    if not email:
        return _unsubscribe_page("Link ungültig / Invalid link", "Dieser Abmeldelink ist ungültig. This unsubscribe link is not valid.", status_code=400)
    return _unsubscribe_page(
        "Abmelden / Unsubscribe",
        f"{email} wird keine weiteren Nachrichten von Naturwell Healthcare erhalten. "
        f"{email} will not receive further messages from Naturwell Healthcare.",
        form_token=t,
    )


@router.post("/unsubscribe", include_in_schema=False)
def unsubscribe_execute(t: str = Query("", max_length=512)) -> HTMLResponse:
    # Serves both the confirmation form and RFC 8058 one-click POSTs from mail clients.
    email = verify_unsubscribe_token(t, _api.settings.unsubscribe_secret)
    if not email:
        return _unsubscribe_page("Link ungültig / Invalid link", "Dieser Abmeldelink ist ungültig. This unsubscribe link is not valid.", status_code=400)
    if not _api.repo.is_suppressed(email):
        _api.repo.add_suppression(email, "unsubscribe_link", "recipient")
    return _unsubscribe_page(
        "Abgemeldet / Unsubscribed",
        "Sie erhalten keine weiteren Nachrichten von uns. You will not receive further messages from us.",
    )


@router.post("/suppressions", status_code=status.HTTP_201_CREATED)
def create_suppression(
    item: SuppressionCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.LEAD_MANAGE)),
) -> dict[str, str]:
    try:
        _api.repo.add_suppression(item.email, item.reason, _authenticated_actor(actor_info))
        return {"status": "suppressed", "email": item.email.lower()}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/suppressions", response_model=list[SuppressionResponse])
def list_suppressions(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = _api.repo.list_suppressions(limit=limit, offset=offset)
    return [{"email": r["email"], "reason": r["reason"], "created_at": r["created_at"]} for r in rows]


@router.delete("/suppressions/{email}")
def delete_suppression(
    email: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    removed = _api.repo.remove_suppression(email, actor=actor_info.get("actor", "admin"))
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SUPPRESSION_NOT_FOUND")
    return {"status": "removed", "email": email.lower()}


@router.get("/audit-logs", response_model=list[AuditLogResponse])
@router.get("/audit-log", response_model=list[AuditLogResponse])
def list_audit_logs(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    action: str | None = None,
    entity_type: str | None = None,
    actor: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = _api.repo.list_audit_logs(
        limit=limit,
        offset=offset,
        action=action,
        entity_type=entity_type,
        actor=actor,
        start_date=start_date,
        end_date=end_date,
    )
    return [
        {
            "id": r["id"],
            "action": r["action"],
            "entity_type": r["entity_type"],
            "entity_id": r["entity_id"],
            "actor": r["actor"],
            "details": json.loads(r["details"]) if r["details"] else {},
            "created_at": r["created_at"],
            "request_id": r["request_id"] if "request_id" in r.keys() else None,
        }
        for r in rows
    ]


@router.get("/send-logs", response_model=list[SendLogResponse])
def list_send_logs(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = _api.repo.list_send_logs(limit=limit, offset=offset)
    return [
        {
            "id": r["id"],
            "draft_id": r["draft_id"],
            "lead_id": r["lead_id"],
            "recipient": r["recipient"],
            "mode": r["mode"],
            "status": r["status"],
            "error_code": r["error_code"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


@router.post("/smtp/verify")
def verify_smtp_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    return _api.mailer.verify_smtp()


@router.post("/smtp/send-internal-test")
def internal_test_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    return _api.mailer.send_internal_test()
