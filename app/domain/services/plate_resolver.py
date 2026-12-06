"""PlateResolver — resolve a recognition against monitored plates.

cache (text) -> negative-cache short-circuit -> DB (text) -> label index.
Small, single-purpose; returns a typed ``MatchResult`` (no ``dict``).
"""

from __future__ import annotations

from app.domain.ports.cache import PlateCachePort
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.match import MatchResult, MatchVia
from app.domain.values.plate import NOT_MONITORED, CachedPlate


class PlateResolver:
    def __init__(
        self,
        *,
        cache: PlateCachePort,
        uow_factory: UnitOfWorkFactory,
        cache_ttl_s: int = 86_400,
    ) -> None:
        self._cache = cache
        self._uow_factory = uow_factory
        self._ttl = cache_ttl_s

    async def resolve(self, normalized: str, vehicle_name: str | None) -> MatchResult:
        text_match = await self._resolve_text(normalized)
        if text_match is not None:
            return MatchResult(normalized, text_match, MatchVia.TEXT)

        if vehicle_name:
            by_label = await self._cache.get_by_label(vehicle_name.lower())
            if by_label is not None:
                return MatchResult(normalized, by_label, MatchVia.LABEL)

        return MatchResult(normalized, None, MatchVia.NONE)

    async def _resolve_text(self, normalized: str) -> CachedPlate | None:
        hit = await self._cache.get(normalized)
        if isinstance(hit, CachedPlate):
            return hit
        if hit is NOT_MONITORED:
            return None  # negative cache: definitively not monitored by text

        # Cache miss — consult the database.
        async with self._uow_factory() as uow:
            plate = await uow.plates.get_by_normalized(normalized)
        if plate is not None and plate.enabled:
            cached = CachedPlate(
                plate_id=plate.id,
                normalized_plate_number=plate.normalized_plate_number,
                owner_name=plate.owner_name,
                allowed_labels=plate.allowed_labels,
                enabled=plate.enabled,
                user_owner_id=plate.user_owner_id,
            )
            await self._cache.store(cached, self._ttl)
            return cached

        await self._cache.store_negative(normalized, self._ttl)
        return None
