from __future__ import annotations

from enum import Enum
from typing import Any, Callable
from fastapi import Depends, Header, HTTPException, Request, status


class Role(str, Enum):
    OPERATOR = "operator"
    REVIEWER = "reviewer"
    ADMIN = "admin"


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


def get_actor_identity(
    x_actor_name: str | None = Header(None, alias="X-Actor-Name"),
    x_actor_role: str | None = Header(None, alias="X-Actor-Role"),
    x_user: str | None = Header(None, alias="X-User"),
    x_user_role: str | None = Header(None, alias="X-User-Role"),
    x_actor_identity: str | None = Header(None, alias="X-Actor-Identity"),
    authorization: str | None = Header(None, alias="Authorization"),
) -> dict[str, str]:
    """Extract actor name and role from request headers."""
    import os

    actor_name = x_actor_name or x_user or x_actor_identity
    explicit_role = x_actor_role or x_user_role

    if explicit_role:
        role = explicit_role.strip().lower()
        if not actor_name:
            actor_name = role
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip().lower()
        if "admin" in token:
            role = "admin"
        elif "reviewer" in token:
            role = "reviewer"
        elif "operator" in token:
            role = "operator"
        else:
            role = "operator"
        if not actor_name:
            actor_name = role
    else:
        # Default when no credentials / role headers supplied
        default_env = os.getenv("DEFAULT_USER_ROLE")
        if default_env:
            role = default_env.strip().lower()
        else:
            test_mode = os.getenv("TEST_MODE", "true").lower() in ("true", "1", "yes")
            role = "admin" if test_mode else "operator"
        if not actor_name:
            actor_name = "system" if role == "admin" else "operator"

    normalized_role = AuthorizationService.normalize_role(role).value

    return {
        "actor": actor_name,
        "role": normalized_role,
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

