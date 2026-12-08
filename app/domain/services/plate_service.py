"""PlateService — plate CRUD with write-through cache + label-index rebuild."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from app.domain.models.audit import NewAuditLog
from app.domain.models.plate import NewPlate, Plate, PlateUpdate
from app.domain.models.user import User
from app.domain.policies.authz import ensure_can_access_owned, ensure_role, scope_owner_filter
from app.domain.policies.normalize import normalize_plate
from app.domain.ports.cache import PlateCachePort
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.enums import AuditAction, Role
from app.domain.values.plate import CachedPlate
from app.domain.values.results import EntityNotFound


class PlateService:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        cache: PlateCachePort,
        cache_ttl_s: int = 86_400,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._cache = cache
        self._ttl = cache_ttl_s
        # Fire-and-forget hook after a plate is added/edited (e.g. push it to Frigate).
        self._on_change = on_change

    async def list(self, actor: User, *, limit: int = 50, offset: int = 0) -> list[Plate]:
        owner = scope_owner_filter(actor)
        async with self._uow_factory() as uow:
            return await uow.plates.list_all(owner_id=owner, limit=limit, offset=offset)

    async def count(self, actor: User) -> int:
        owner = scope_owner_filter(actor)
        async with self._uow_factory() as uow:
            return await uow.plates.count(owner_id=owner)

    async def get(self, actor: User, plate_id: int) -> Plate:
        async with self._uow_factory() as uow:
            plate = await uow.plates.get(plate_id)
        if plate is None:
            raise EntityNotFound("plate not found")
        ensure_can_access_owned(actor, plate.user_owner_id)
        return plate

    async def create(
        self,
        actor: User,
        *,
        plate_number: str,
        owner_name: str,
        apartment: str | None = None,
        building: str | None = None,
        enabled: bool = True,
        allowed_labels: tuple[str, ...] = (),
        user_owner_id: int | None = None,
    ) -> Plate:
        ensure_role(actor, Role.OPERATOR)
        owner = user_owner_id if actor.role is Role.ADMIN else actor.id
        data = NewPlate(
            plate_number=plate_number.strip(),
            normalized_plate_number=normalize_plate(plate_number),
            owner_name=owner_name.strip(),
            apartment=apartment,
            building=building,
            enabled=enabled,
            allowed_labels=tuple(label.lower() for label in allowed_labels),
            user_owner_id=owner,
            created_by=actor.id,
        )
        async with self._uow_factory() as uow:
            plate = await uow.plates.create(data)
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.PLATE_CREATED,
                    actor_id=actor.id,
                    plate_number=plate.plate_number,
                )
            )
        # Clear any negative-cache entry so a freshly-added plate is recognised
        # immediately instead of being masked for the negative TTL (v1-review C8).
        await self._invalidate(data.normalized_plate_number)
        await self._reindex()
        self._changed()
        return plate

    async def update(self, actor: User, plate_id: int, update: PlateUpdate) -> Plate:
        ensure_role(actor, Role.OPERATOR)
        changes = update.changed_fields()
        async with self._uow_factory() as uow:
            existing = await uow.plates.get(plate_id)
            if existing is None:
                raise EntityNotFound("plate not found")
            ensure_can_access_owned(actor, existing.user_owner_id)
            if "plate_number" in changes and changes["plate_number"] is not None:
                changes["normalized_plate_number"] = normalize_plate(changes["plate_number"])
            if "allowed_labels" in changes and changes["allowed_labels"] is not None:
                changes["allowed_labels"] = tuple(
                    label.lower() for label in changes["allowed_labels"]
                )
            plate = await uow.plates.update(plate_id, changes)
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.PLATE_UPDATED,
                    actor_id=actor.id,
                    plate_number=plate.plate_number,
                )
            )
        await self._invalidate(existing.normalized_plate_number)
        await self._reindex()
        self._changed()
        return plate

    async def delete(self, actor: User, plate_id: int) -> None:
        ensure_role(actor, Role.OPERATOR)
        async with self._uow_factory() as uow:
            existing = await uow.plates.get(plate_id)
            if existing is None:
                raise EntityNotFound("plate not found")
            ensure_can_access_owned(actor, existing.user_owner_id)
            await uow.plates.delete(plate_id)
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.PLATE_DELETED,
                    actor_id=actor.id,
                    plate_number=existing.plate_number,
                )
            )
        await self._invalidate(existing.normalized_plate_number)
        await self._reindex()

    async def after_bulk_change(self, normalized_numbers: Iterable[str]) -> None:
        """Refresh the cache after a bulk write (import/sync) done outside this service."""
        for normalized in normalized_numbers:
            await self._invalidate(normalized)
        await self._reindex()

    async def warm_cache(self) -> None:
        await self._reindex()

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    # -- cache maintenance --------------------------------------------------
    async def _reindex(self) -> None:
        async with self._uow_factory() as uow:
            plates = await uow.plates.all_enabled()
        cached = [
            CachedPlate(
                plate_id=p.id,
                normalized_plate_number=p.normalized_plate_number,
                owner_name=p.owner_name,
                allowed_labels=p.allowed_labels,
                enabled=p.enabled,
                user_owner_id=p.user_owner_id,
            )
            for p in plates
        ]
        await self._cache.reindex(cached)

    async def _invalidate(self, normalized: str) -> None:
        await self._cache.invalidate(normalized)
