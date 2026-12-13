from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
from enum import Enum
from typing import Any, Callable
from fastapi import Depends, Header, HTTPException, Request, status

from .logging import logger


class Role(str, Enum):
    OPERATOR = "operator"
    REVIEWER = "reviewer"
    ADMIN = "admin"
    VIEWER = "viewer"


class Permission(str, Enum):
    DISCOVERY_RUN = "DISCOVERY_RUN"
    CANDIDATE_REVIEW = "CANDIDATE_REVIEW"
    LEAD_MANAGE = "LEAD_MANAGE"
    CAMPAIGN_MANAGE = "CAMPAIGN_MANAGE"
    DRAFT_EDIT = "DRAFT_EDIT"
    DRAFT_APPROVE = "DRAFT_APPROVE"
    SIMULATE_SEND = "SIMULATE_SEND"
    AUDIT_READ = "AUDIT_READ"
    SYSTEM_ADMIN = "SYSTEM_ADMIN"


ROLE_PERMISSIONS: dict[Role, set[Permission]] = {
    Role.OPERATOR: {
        Permission.DISCOVERY_RUN,
        Permission.CANDIDATE_REVIEW,
        Permission.LEAD_MANAGE,
        Permission.CAMPAIGN_MANAGE,
        Permission.DRAFT_EDIT,
        Permission.AUDIT_READ,
    },
    Role.REVIEWER: {
        Permission.CANDIDATE_REVIEW,
        Permission.DRAFT_EDIT,
        Permission.DRAFT_APPROVE,
        Permission.SIMULATE_SEND,
        Permission.AUDIT_READ,
    },
    Role.ADMIN: {
        Permission.DISCOVERY_RUN,
        Permission.CANDIDATE_REVIEW,
        Permission.LEAD_MANAGE,
        Permission.CAMPAIGN_MANAGE,
        Permission.DRAFT_EDIT,
        Permission.DRAFT_APPROVE,
        Permission.SIMULATE_SEND,
        Permission.AUDIT_READ,
        Permission.SYSTEM_ADMIN,
    },
    Role.VIEWER: {
        Permission.AUDIT_READ,
    },
}


class AuthorizationService:
    """Centralized authorization engine enforcing role-permission mapping."""

    @classmethod
    def normalize_role(cls, role_input: str | Role | None) -> Role:
        """Deterministically map string role to Role enum. Defaults to OPERATOR."""
        if not role_input:
            return Role.OPERATOR
        if isinstance(role_input, Role):
            return role_input
        cleaned = str(role_input).strip().lower()
        if cleaned == "admin":
            return Role.ADMIN
        elif cleaned == "reviewer":
            return Role.REVIEWER
        elif cleaned == "operator":
            return Role.OPERATOR
        elif cleaned == "viewer":
            return Role.VIEWER
        # Fallback to operator for unknown roles
        return Role.OPERATOR

    @classmethod
    def get_permissions(cls, role: Role | str | None) -> set[Permission]:
        """Return the complete permission set for a given role."""
        normalized = cls.normalize_role(role)
        return ROLE_PERMISSIONS.get(normalized, set())

    @classmethod
    def can(cls, actor_or_role: str | Role | dict[str, Any] | None, permission: Permission | str) -> bool:
        """
        Check if an actor or role possesses the required permission.
        Centralized authorization check replacing scattered conditional checks.
        """
        if isinstance(actor_or_role, dict):
            role_val = actor_or_role.get("role") or actor_or_role.get("actor_role")
        else:
            role_val = actor_or_role

        normalized_role = cls.normalize_role(role_val)
        perm_enum = Permission(permission) if isinstance(permission, str) else permission
        return perm_enum in ROLE_PERMISSIONS.get(normalized_role, set())


_VALID_ROLE_VALUES = frozenset(r.value for r in Role)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def create_signed_token(actor: str, role: str | Role, secret: str) -> str:
    """Create a compact HMAC-SHA256 signed bearer token bound to actor and role."""
    if not secret:
        raise ValueError("Signing secret must be non-empty.")
    role_val = role.value if isinstance(role, Role) else str(role).strip().lower()
    if role_val not in _VALID_ROLE_VALUES:
        raise ValueError(f"Invalid role '{role_val}'.")
    clean_actor = str(actor or role_val).strip() or role_val
    payload = json.dumps({"actor": clean_actor, "role": role_val}, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload)
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_signed_token(token: str, secret: str) -> dict[str, str] | None:
    """Verify an HMAC-SHA256 signed token using constant-time digest comparison."""
    if not token or not secret or "." not in token:
        return None
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    if not payload_b64 or not sig_b64:
        return None
    expected_sig = _b64url_encode(
        hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig_b64.encode("utf-8"), expected_sig.encode("utf-8")):
        return None
    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    if not isinstance(payload, dict):
        return None
    role_val = str(payload.get("role", "")).strip().lower()
    actor_val = str(payload.get("actor", "")).strip()
    if role_val not in _VALID_ROLE_VALUES or not actor_val:
        return None
    return {"actor": actor_val, "role": role_val}


def _load_configured_api_keys() -> list[tuple[str, str, str]]:
    """Return configured (api_key, actor, role) tuples from environment."""
    entries: list[tuple[str, str, str]] = []
    env_mapping = (
        (("NATURWELL_ADMIN_API_KEY", "API_KEY_ADMIN"), "admin-api-key", Role.ADMIN.value),
        (("NATURWELL_OPERATOR_API_KEY", "API_KEY_OPERATOR"), "operator-api-key", Role.OPERATOR.value),
        (("NATURWELL_REVIEWER_API_KEY", "API_KEY_REVIEWER"), "reviewer-api-key", Role.REVIEWER.value),
        (("NATURWELL_VIEWER_API_KEY", "API_KEY_VIEWER"), "viewer-api-key", Role.VIEWER.value),
    )
    for env_names, default_actor, role_val in env_mapping:
        for env_name in env_names:
            key_val = os.getenv(env_name, "").strip()
            if key_val:
                entries.append((key_val, default_actor, role_val))

    raw_json = os.getenv("NATURWELL_API_TOKENS_JSON", "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                for tok_key, meta in parsed.items():
                    if isinstance(meta, str) and meta.strip().lower() in _VALID_ROLE_VALUES:
                        entries.append((str(tok_key), f"{meta.strip().lower()}-token", meta.strip().lower()))
                    elif isinstance(meta, dict):
                        r = str(meta.get("role", "")).strip().lower()
                        a = str(meta.get("actor", f"{r}-token")).strip()
                        if tok_key and r in _VALID_ROLE_VALUES and a:
                            entries.append((str(tok_key), a, r))
        except (ValueError, TypeError):
            logger.warning(
                event="auth_config_invalid",
                component="auth",
                action="load_configured_api_keys",
                details={"reason": "INVALID_NATURWELL_API_TOKENS_JSON"},
            )
    return entries


def authenticate_token(token: str) -> dict[str, str] | None:
    """Authenticate a bearer token or API key using constant-time verification."""
    cleaned = token.strip()
    if not cleaned:
        return None

    cleaned_bytes = cleaned.encode("utf-8")
    matched: dict[str, str] | None = None
    for configured_key, actor, role_val in _load_configured_api_keys():
        if hmac.compare_digest(cleaned_bytes, configured_key.encode("utf-8")):
            matched = {"actor": actor, "role": role_val}
    if matched is not None:
        return matched

    signing_secret = (
        os.getenv("NATURWELL_AUTH_SIGNING_SECRET")
        or os.getenv("AUTH_SECRET_KEY")
        or ""
    ).strip()
    if signing_secret:
        return verify_signed_token(cleaned, signing_secret)
    return None


_LOOPBACK_CLIENT_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")


def _test_header_auth_refusal(request: Request | None) -> str | None:
    """Return why role headers may not stand in for credentials, or None if they may.

    Role headers are a local-development convenience only. They are refused when:
    - ENVIRONMENT is production (even if TEST_MODE is left on to block sends);
    - the request came through a reverse proxy (nginx always sets X-Forwarded-For
      and X-Real-IP), so nothing reaching the public site can use them;
    - the client is not on the loopback interface.
    """
    if os.getenv("ENVIRONMENT", "").strip().lower() in ("production", "prod"):
        return "PRODUCTION_ENVIRONMENT"
    if request is None:
        return None
    if any(request.headers.get(name) for name in _PROXY_HEADERS):
        return "PROXIED_REQUEST"
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in _LOOPBACK_CLIENT_HOSTS and not client_host.startswith("127."):
        return "NON_LOOPBACK_CLIENT"
    return None


def get_actor_identity(
    request: Request,
    x_actor_name: str | None = Header(None, alias="X-Actor-Name"),
    x_actor_role: str | None = Header(None, alias="X-Actor-Role"),
    x_user: str | None = Header(None, alias="X-User"),
    x_user_role: str | None = Header(None, alias="X-User-Role"),
    x_actor_identity: str | None = Header(None, alias="X-Actor-Identity"),
    x_actor_id: str | None = Header(None, alias="X-Actor-Id"),
    x_test_actor: str | None = Header(None, alias="X-Test-Actor"),
    x_test_role: str | None = Header(None, alias="X-Test-Role"),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    authorization: str | None = Header(None, alias="Authorization"),
) -> dict[str, str]:
    """Extract and cryptographically/strictly verify actor identity from request headers."""
    if authorization is not None:
        auth_stripped = authorization.strip()
        if not auth_stripped.lower().startswith("bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="UNAUTHORIZED: Invalid authorization scheme",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token = auth_stripped[7:].strip()
        auth_info = authenticate_token(token)
        if auth_info is None:
            logger.warning(
                event="auth_failed",
                component="auth",
                action="verify_bearer_token",
                details={"reason": "INVALID_OR_UNVERIFIED_BEARER_TOKEN"},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="UNAUTHORIZED: Invalid or unverified bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return auth_info

    if x_api_key is not None:
        auth_info = authenticate_token(x_api_key)
        if auth_info is None:
            logger.warning(
                event="auth_failed",
                component="auth",
                action="verify_api_key",
                details={"reason": "INVALID_API_KEY"},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="UNAUTHORIZED: Invalid API key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return auth_info

    is_test_mode = os.getenv("TEST_MODE", "true").strip().lower() in ("true", "1", "yes", "on")
    if not is_test_mode:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="UNAUTHORIZED: Authentication credentials required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    refusal = _test_header_auth_refusal(request)
    if refusal is not None:
        logger.warning(
            event="auth_failed",
            component="auth",
            action="test_header_auth",
            details={"reason": refusal},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="UNAUTHORIZED: Authentication credentials required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    explicit_role = x_actor_role or x_user_role or x_test_role
    if not explicit_role or not explicit_role.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="UNAUTHORIZED: Missing authentication credentials or explicit test role header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    cleaned_role = explicit_role.strip().lower()
    if cleaned_role not in _VALID_ROLE_VALUES:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="UNAUTHORIZED: Invalid role in test header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    actor_name = x_actor_name or x_user or x_actor_identity or x_actor_id or x_test_actor or cleaned_role
    return {
        "actor": actor_name,
        "role": cleaned_role,
    }


def require_permission(permission: Permission | str) -> Callable[..., dict[str, str]]:
    """
    FastAPI dependency factory enforcing that the calling actor possesses the specified permission.
    Returns 403 Forbidden if the permission check fails.
    """
    perm_enum = Permission(permission) if isinstance(permission, str) else permission

    def dependency(
        actor_info: dict[str, str] = Depends(get_actor_identity),
    ) -> dict[str, str]:
        role = actor_info["role"]

        if not AuthorizationService.can(role, perm_enum):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"FORBIDDEN: Role '{role}' does not possess permission '{perm_enum.value}'",
            )
        return actor_info

    return dependency

