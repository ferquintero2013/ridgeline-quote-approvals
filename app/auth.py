"""Role-based access (challenge Part 3.3), simple version.

The caller is identified by the `X-User-Id` header and looked up in the approver list
from the reporting export (role, region). Stubbed: the header is trusted.

Production: SSO (OIDC) bearer tokens validated at the gateway, the user id and roles
taken from verified claims, and the user directory synced from HR/IdP instead of a CSV.
"""
from __future__ import annotations

from app.reporting import Approver, ReportingSnapshot


class AuthError(PermissionError):
    """401: the caller is not identified."""


class ForbiddenError(PermissionError):
    """403: identified, but not allowed to do this."""


def identify(user_id: str | None, snapshot: ReportingSnapshot) -> Approver:
    if not user_id:
        raise AuthError("missing X-User-Id header")
    user = snapshot.approvers.get(user_id.strip())
    if user is None:
        raise AuthError(f"unknown user {user_id!r}")
    return user
