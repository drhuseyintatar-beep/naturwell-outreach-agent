"""Helpers shared by several route modules."""
from __future__ import annotations

import json
from typing import Any
from ..models import (
    Evidence,
)


def _authenticated_actor(actor_info: dict[str, Any]) -> str:
    """Return the verified caller identity for audit fields.

    Approval, rejection and edit records must name the authenticated caller.
    An ``actor`` value in a request body is never trusted for this.
    """
    return str(actor_info.get("actor") or actor_info.get("role") or "unknown")


def _extract_lead_evidence_list(lead: Any) -> list[Evidence]:
    raw_evidence = lead["evidence"] if isinstance(lead, dict) or hasattr(lead, "__getitem__") else getattr(lead, "evidence", [])
    if isinstance(raw_evidence, str):
        try:
            evidence_dicts = json.loads(raw_evidence)
        except Exception:
            evidence_dicts = []
    elif isinstance(raw_evidence, list):
        evidence_dicts = [e.__dict__ if hasattr(e, "__dict__") else e for e in raw_evidence]
    else:
        evidence_dicts = []
    return [Evidence(**item) for item in evidence_dicts]
