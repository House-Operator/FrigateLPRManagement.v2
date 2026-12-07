"""Convert a v1 ``plates`` CSV export into the v2 import JSON.

    uv run python scripts/csv_to_plates_json.py v1_plates.csv plates.json

The output holds real owner data and is gitignored (``/plates*.json``) — never
commit it. Rows are validated with the exact model the importer uses, so a file
this script writes is guaranteed to import.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

from app.domain.values.plate_transfer import PlateDocument, PlateRecord

_BLANK = {"", "-"}  # v1 used "-" for "no apartment / building"


def _labels(raw: str) -> tuple[str, ...]:
    """Parse a Postgres array literal: ``{a,b}`` / ``{"a b",c}`` / ``{}``."""
    inner = raw.strip().removeprefix("{").removesuffix("}")
    if not inner:
        return ()
    return tuple(next(csv.reader([inner], skipinitialspace=True)))


def _opt(raw: str) -> str | None:
    value = raw.strip()
    return None if value in _BLANK else value


def convert(src: Path) -> PlateDocument:
    records: list[PlateRecord] = []
    with src.open(newline="", encoding="utf-8") as fh:
        for line, row in enumerate(csv.DictReader(fh), start=2):
            try:
                records.append(
                    PlateRecord(
                        plate_number=row["plate_number"],
                        owner_name=row.get("owner_name", ""),
                        apartment=_opt(row.get("apartment", "")),
                        building=_opt(row.get("building", "")),
                        enabled=row.get("enabled", "t").strip().lower() in {"t", "true", "1"},
                        allowed_labels=_labels(row.get("allowed_labels", "")),
                    )
                )
            except ValueError as exc:
                sys.exit(f"{src}:{line}: {exc}")
    return PlateDocument(plates=records)


def main(argv: list[str]) -> None:
    if len(argv) != 3:
        sys.exit(__doc__)
    document = convert(Path(argv[1]))
    Path(argv[2]).write_text(document.model_dump_json(indent=2, exclude={"exported_at"}) + "\n")
    print(f"wrote {len(document.plates)} plates to {argv[2]}")


if __name__ == "__main__":
    main(sys.argv)
