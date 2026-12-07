"""LoginThrottle — layered, lockout-resistant limits on password attempts.

Three independent fixed-window counters per attempt:

* per (account, client IP): short window — slows guessing from one source and
  does NOT let a remote attacker lock the real user out (their IP differs);
* per client IP, any account: stops one source spraying many accounts;
* per account, any IP, hourly: hard ceiling on distributed guessing. The worst case
  is a temporary password lockout — passkey sign-in is not subject to it.
"""

from __future__ import annotations

from app.domain.ports.cache import RateLimiterPort


class LoginThrottle:
    def __init__(
        self,
        limiter: RateLimiterPort,
        *,
        per_account_ip_per_minute: int,
        per_ip_per_minute: int,
        per_account_per_hour: int,
    ) -> None:
        self._limiter = limiter
        self._acct_ip = per_account_ip_per_minute
        self._ip = per_ip_per_minute
        self._acct_hour = per_account_per_hour

    async def allow_password_attempt(self, client_ip: str, email: str) -> bool:
        acct = email.strip().lower()[:254]
        # Evaluate every counter (no short-circuit) so one blocked bucket doesn't
        # stop the others from counting this attempt.
        checks = [
            await self._limiter.allow(f"login:ai:{acct}:{client_ip}", self._acct_ip, 60),
            await self._limiter.allow(f"login:ip:{client_ip}", self._ip, 60),
            await self._limiter.allow(f"login:acct:{acct}", self._acct_hour, 3600),
        ]
        return all(checks)

    async def allow_passkey_begin(self, client_ip: str, per_minute: int) -> bool:
        return await self._limiter.allow(f"passkey:begin:{client_ip}", per_minute, 60)
