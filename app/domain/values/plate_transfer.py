"""Plate import/export document + sync reports.

The JSON document is **untrusted input** when imported: every field is
validated, bounded, and rejected (never coerced or truncated) when invalid, and
the whole import is all-or-nothing. Error messages never echo the offending
value back (they may be attacker-controlled).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
)

from app.domain.policies.normalize import normalize_plate
from app.domain.values.results import InvalidImport

DOCUMENT_VERSION: Literal[1] = 1
MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_PLATES = 10_000
MAX_LABELS_PER_PLATE = 50
MAX_PLATE_LEN = 32  # DB column width (plates.plate_number / normalized_plate_number)
MAX_LABEL_LEN = 100  # DB column width (plates.allowed_labels elements)
_MAX_REPORTED_ERRORS = 20


def clean_label(raw: str) -> str:
    """Canonical label form: stripped, lower-cased, printable, 1..100 chars."""
    value = raw.strip().lower()
    if not value:
        raise ValueError("label must not be empty")
    if len(value) > MAX_LABEL_LEN:
        raise ValueError(f"label longer than {MAX_LABEL_LEN} characters")
    if not value.isprintable():
        raise ValueError("label contains control characters")
    return value


def _printable(value: str) -> str:
    if not value.isprintable():
        raise ValueError("contains control characters")
    return value


_Label = Annotated[str, AfterValidator(clean_label)]
_Text = Annotated[str, AfterValidator(_printable)]


class PlateRecord(BaseModel):
    """One plate in the exchange format (JSON file *and* the Frigate mapping)."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    plate_number: _Text = Field(min_length=1, max_length=MAX_PLATE_LEN)
    owner_name: _Text = Field(default="", max_length=255)
    apartment: _Text | None = Field(default=None, max_length=64)
    building: _Text | None = Field(default=None, max_length=64)
    enabled: StrictBool = True
    allowed_labels: Annotated[tuple[_Label, ...], Field(max_length=MAX_LABELS_PER_PLATE)] = ()

    @field_validator("plate_number")
    @classmethod
    def _has_alphanumerics(cls, value: str) -> str:
        if not normalize_plate(value):
            raise ValueError("plate must contain at least one letter or digit")
        return value

    @field_validator("apartment", "building")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("allowed_labels")
    @classmethod
    def _dedupe_labels(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(value))

    @property
    def normalized(self) -> str:
        return normalize_plate(self.plate_number)


class PlateDocument(BaseModel):
    """The import/export envelope."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    exported_at: datetime | None = None
    plates: list[PlateRecord] = Field(default_factory=list, max_length=MAX_IMPORT_PLATES)


def parse_plate_document(raw: bytes) -> PlateDocument:
    """Validate untrusted JSON bytes into a ``PlateDocument`` or raise ``InvalidImport``."""
    if len(raw) > MAX_IMPORT_BYTES:
        raise InvalidImport(f"file too large (max {MAX_IMPORT_BYTES // 1024} KiB)")
    try:
        return PlateDocument.model_validate_json(raw)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False)
        ]
        more = len(problems) - _MAX_REPORTED_ERRORS
        shown = problems[:_MAX_REPORTED_ERRORS] + ([f"... and {more} more"] if more > 0 else [])
        raise InvalidImport("invalid plate file: " + "; ".join(shown)) from exc


@dataclass(frozen=True, slots=True)
class ImportReport:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    duplicates_merged: int = 0  # repeated plates inside the source, folded into one

    @property
    def changed(self) -> int:
        return self.created + self.updated


class SyncStatus(StrEnum):
    OK = "ok"
    SKIPPED = "skipped"  # Frigate not configured
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class FrigateSyncReport:
    status: SyncStatus
    detail: str = ""
    imported: ImportReport | None = None
    exported: int = 0  # plate entries newly written into Frigate's known_plates
    skipped_entries: tuple[str, ...] = ()  # Frigate entries we won't import (e.g. regexes)
    unlabeled: int = 0  # DB plates with no label — Frigate needs a name, so not exported
    already_in_frigate: int = 0  # DB plate/label pairs Frigate already had (deduplicated)
    restarted: bool = False  # Frigate was told to restart so the new plates take effect

    def summary(self) -> str:
        if self.status is not SyncStatus.OK:
            return f"{self.status.value}: {self.detail}"
        if self.restarted and self.imported is None and self.exported == 0:
            return "Frigate restart requested"
        parts: list[str] = []
        if self.imported is not None:
            i = self.imported
            parts.append(
                f"imported {i.created} new plates, {i.updated} gained labels, "
                f"{i.unchanged} already in DB (deduplicated)"
            )
        parts.append(
            f"exported {self.exported} new entries to Frigate, "
            f"{self.already_in_frigate} already in Frigate (deduplicated)"
        )
        if self.restarted:
            parts.append("Frigate restarted")
        if self.skipped_entries:
            parts.append(f"left {len(self.skipped_entries)} non-plain Frigate entries untouched")
        if self.unlabeled:
            parts.append(f"{self.unlabeled} unlabeled plates not exported")
        return "; ".join(parts)


@dataclass(frozen=True, slots=True)
class JsonImportResult:
    """JSON import outcome plus (optionally) the follow-up Frigate reconciliation."""

    report: ImportReport
    frigate: FrigateSyncReport | None = None  # None = reconciliation not requested
