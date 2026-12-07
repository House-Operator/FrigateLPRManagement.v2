"""Session policy (pure): cap privileged roles on password-only sessions."""

from __future__ import annotations

from dataclasses import replace

from app.domain.models.user import User
from app.domain.values.enums import Role
from app.domain.values.session import AuthMethod


def effective_user(
    user: User, method: AuthMethod, *, require_passkey_for_privileged: bool
) -> tuple[User, bool]:
    """Return ``(user, restricted)``.

    When the policy is on, an OPERATOR/ADMIN who signed in with a password only is
    treated as a VIEWER for this session (``restricted=True``) — the door and the
    admin surface need a phishing-resistant, user-verified passkey. Viewers are
    unaffected, and the account page stays reachable to enrol a passkey.
    """
    if (
        require_passkey_for_privileged
        and method is not AuthMethod.PASSKEY
        and user.role.satisfies(Role.OPERATOR)
    ):
        return replace(user, role=Role.VIEWER), True
    return user, False
