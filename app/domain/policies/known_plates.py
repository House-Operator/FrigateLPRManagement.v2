"""Pure mapping logic between Frigate ``lpr.known_plates`` and our plates.

Frigate shape: ``{name: [plate, ...]}`` — the *name* is what Frigate reports as
the recognized sub-label, i.e. our ``allowed_labels`` entry. Matching is on the
normalized plate (case / separators ignored); label keys match case-insensitively.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence

from pydantic import ValidationError

from app.domain.models.plate import Plate
from app.domain.policies.normalize import normalize_plate
from app.domain.values.plate_transfer import MAX_PLATE_LEN, PlateRecord

KnownPlates = Mapping[str, Sequence[str]]

# A "plain" plate: letters/digits with optional space/dash separators. Anything
# else (regex syntax, punctuation) is left alone — we never import or rewrite it.
_PLAIN_ENTRY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 \-]*[A-Za-z0-9])?")
FRIGATE_IMPORT_OWNER = "Frigate import"


def is_plain_entry(entry: str) -> bool:
    return bool(_PLAIN_ENTRY.fullmatch(entry)) and len(normalize_plate(entry)) <= MAX_PLATE_LEN


def records_from_known_plates(
    known: KnownPlates,
) -> tuple[list[PlateRecord], tuple[str, ...]]:
    """Frigate mapping -> one record per distinct plate (labels merged) + skipped entries."""
    labels_by_plate: dict[str, tuple[str, list[str]]] = {}
    skipped: list[str] = []
    for label, entries in known.items():
        for entry in entries:
            if not is_plain_entry(entry):
                skipped.append(f"{label}: {entry}")
                continue
            norm = normalize_plate(entry)
            raw, labels = labels_by_plate.setdefault(norm, (entry.strip(), []))
            if label not in labels:
                labels.append(label)
    records: list[PlateRecord] = []
    for raw, labels in labels_by_plate.values():
        try:
            records.append(
                PlateRecord(
                    plate_number=raw,
                    owner_name=FRIGATE_IMPORT_OWNER,
                    allowed_labels=tuple(labels),
                )
            )
        except ValidationError:  # e.g. an unusable label — skip, don't fail the sync
            skipped.append(f"{', '.join(labels)}: {raw}")
    return records, tuple(skipped)


def wanted_known_plates(plates: Iterable[Plate]) -> tuple[dict[str, list[str]], int]:
    """Enabled, labelled plates -> ``{label: [normalized, ...]}`` (+ unlabeled count)."""
    wanted: dict[str, list[str]] = {}
    unlabeled = 0
    for plate in plates:
        if not plate.enabled or not plate.normalized_plate_number:
            continue
        if not plate.allowed_labels:
            unlabeled += 1
            continue
        for label in plate.allowed_labels:
            bucket = wanted.setdefault(label, [])
            if plate.normalized_plate_number not in bucket:
                bucket.append(plate.normalized_plate_number)
    return wanted, unlabeled


def missing_known_plates(existing: KnownPlates, wanted: KnownPlates) -> dict[str, list[str]]:
    """What must be *added* to ``existing`` so it contains everything in ``wanted``.

    Returns ``{existing_key_or_new_label: [plates]}``; a label that already exists
    in Frigate (any case) keeps Frigate's own spelling. Never proposes removals.
    """
    key_by_folded = {str(k).casefold(): str(k) for k in existing}
    have: dict[str, set[str]] = {
        str(k): {normalize_plate(str(e)) for e in v} for k, v in existing.items()
    }
    out: dict[str, list[str]] = {}
    for label, plates in wanted.items():
        key = key_by_folded.get(label.casefold(), label)
        seen = have.get(key, set())
        for plate in plates:
            norm = normalize_plate(plate)
            if norm and norm not in seen and plate not in out.get(key, []):
                out.setdefault(key, []).append(plate)
    return out
