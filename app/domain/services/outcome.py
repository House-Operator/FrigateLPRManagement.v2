"""Terminal garage-outcome sink: updates the recognition + writes the audit row.

Wired into the GarageController so the single recovery monitor reports the final
status (SUCCESS only when fully open) to the DB in its own short transaction.
"""

from __future__ import annotations

from app.domain.models.audit import NewAuditLog
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.enums import AuditAction, GarageActionStatus, OpenSource


class RecognitionOutcomeSink:
    def __init__(self, *, uow_factory: UnitOfWorkFactory) -> None:
        self._uow_factory = uow_factory

    async def record(
        self,
        *,
        recognition_id: int | None,
        status: GarageActionStatus,
        source: OpenSource,
        normalized: str,
        actor_id: int | None = None,
    ) -> None:
        action = (
            AuditAction.GARAGE_OPEN_AUTO
            if source is OpenSource.AUTO
            else AuditAction.GARAGE_OPEN_MANUAL
        )
        async with self._uow_factory() as uow:
            if recognition_id is not None:
                await uow.recognitions.set_garage_outcome(
                    recognition_id,
                    action if status is GarageActionStatus.SUCCESS else None,
                    status,
                )
            if status is GarageActionStatus.SUCCESS:
                await uow.audit.record(
                    NewAuditLog(
                        action=action,
                        actor_id=actor_id,
                        plate_number=normalized or None,
                        recognition_id=recognition_id,
                    )
                )

    async def record_close(self, *, actor_id: int | None = None) -> None:
        async with self._uow_factory() as uow:
            await uow.audit.record(
                NewAuditLog(action=AuditAction.GARAGE_CLOSE_MANUAL, actor_id=actor_id)
            )
