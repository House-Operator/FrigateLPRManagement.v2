"""PlateTransferService — JSON export/import and the shared bulk-merge primitive.

``apply_records`` is the single dedup/merge path used by the JSON import *and*
the Frigate import, so both behave identically: plates are matched on their
normalized number, repeats inside the source are folded together, and an
existing plate is never duplicated.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.domain.models.audit import NewAuditLog
from app.domain.models.plate import NewPlate, Plate
from app.domain.models.user import User
from app.domain.policies.authz import ensure_role
from app.domain.ports.clock import Clock
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.services.plate_service import PlateService
from app.domain.values.enums import AuditAction, Role
from app.domain.values.plate_transfer import (
    DOCUMENT_VERSION,
    ImportReport,
    PlateDocument,
    PlateRecord,
    parse_plate_document,
)


def _fold(records: Sequence[PlateRecord]) -> tuple[list[PlateRecord], int]:
    """Collapse records sharing a normalized plate: first wins, labels are unioned."""
    folded: dict[str, PlateRecord] = {}
    dupes = 0
    for rec in records:
        prior = folded.get(rec.normalized)
        if prior is None:
            folded[rec.normalized] = rec
            continue
        dupes += 1
        labels = tuple(dict.fromkeys((*prior.allowed_labels, *rec.allowed_labels)))
        folded[rec.normalized] = prior.model_copy(update={"allowed_labels": labels})
    return list(folded.values()), dupes


def _to_new(rec: PlateRecord, actor_id: int | None) -> NewPlate:
    return NewPlate(
        plate_number=rec.plate_number,
        normalized_plate_number=rec.normalized,
        owner_name=rec.owner_name,
        apartment=rec.apartment,
        building=rec.building,
        enabled=rec.enabled,
        allowed_labels=rec.allowed_labels,
        user_owner_id=None,
        created_by=actor_id,
    )


def _changes(existing: Plate, rec: PlateRecord, *, overwrite: bool) -> dict[str, object]:
    if not overwrite:  # merge: only ever *add* labels, never touch other fields
        merged = tuple(dict.fromkeys((*existing.allowed_labels, *rec.allowed_labels)))
        return {} if merged == existing.allowed_labels else {"allowed_labels": merged}
    wanted: dict[str, object] = {
        "plate_number": rec.plate_number,
        "owner_name": rec.owner_name,
        "apartment": rec.apartment,
        "building": rec.building,
        "enabled": rec.enabled,
        "allowed_labels": rec.allowed_labels,
    }
    return {k: v for k, v in wanted.items() if getattr(existing, k) != v}


class PlateTransferService:
    def __init__(
        self, *, uow_factory: UnitOfWorkFactory, plates: PlateService, clock: Clock
    ) -> None:
        self._uow_factory = uow_factory
        self._plates = plates
        self._clock = clock

    # -- export -------------------------------------------------------------
    async def export_document(self, actor: User) -> PlateDocument:
        ensure_role(actor, Role.ADMIN)
        async with self._uow_factory() as uow:
            plates = await uow.plates.all()
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.PLATES_EXPORTED,
                    actor_id=actor.id,
                    notes=f"json plates={len(plates)}",
                )
            )
        return PlateDocument(
            version=DOCUMENT_VERSION,
            exported_at=self._clock.now(),
            plates=[
                PlateRecord(
                    plate_number=p.plate_number,
                    owner_name=p.owner_name,
                    apartment=p.apartment,
                    building=p.building,
                    enabled=p.enabled,
                    allowed_labels=p.allowed_labels,
                )
                for p in plates
            ],
        )

    # -- import -------------------------------------------------------------
    async def import_json(
        self, actor: User, raw: bytes, *, overwrite: bool = False
    ) -> ImportReport:
        ensure_role(actor, Role.ADMIN)
        document = parse_plate_document(raw)  # raises InvalidImport; nothing written yet
        return await self.apply_records(
            document.plates, actor_id=actor.id, overwrite=overwrite, source="json"
        )

    async def apply_records(
        self,
        records: Sequence[PlateRecord],
        *,
        actor_id: int | None,
        overwrite: bool,
        source: str,
    ) -> ImportReport:
        """Upsert ``records`` in ONE transaction (all-or-nothing) and refresh the cache."""
        unique, dupes = _fold(records)
        created = updated = unchanged = 0
        touched: list[str] = []
        async with self._uow_factory() as uow:
            for rec in unique:
                existing = await uow.plates.get_by_normalized(rec.normalized)
                if existing is None:
                    await uow.plates.create(_to_new(rec, actor_id))
                    created += 1
                    touched.append(rec.normalized)
                    continue
                changes = _changes(existing, rec, overwrite=overwrite)
                if not changes:
                    unchanged += 1
                    continue
                await uow.plates.update(existing.id, changes)
                updated += 1
                touched.append(rec.normalized)
            report = ImportReport(
                created=created, updated=updated, unchanged=unchanged, duplicates_merged=dupes
            )
            # Skip the audit row for no-op runs (the startup sync would spam it).
            if report.changed or source == "json":
                await uow.audit.record(
                    NewAuditLog(
                        action=AuditAction.PLATES_IMPORTED,
                        actor_id=actor_id,
                        notes=(
                            f"{source} created={created} updated={updated} "
                            f"unchanged={unchanged} duplicates_merged={dupes} "
                            f"overwrite={overwrite}"
                        ),
                    )
                )
        if touched:
            await self._plates.after_bulk_change(touched)
        return report
