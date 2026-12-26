"""Load benchmark measurements from CSV files."""

import csv
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class Measurement:
    """A benchmark value, its preferred direction, and its starting line."""

    value: Decimal
    direction: str
    row_number: int


def load_measurements(path: Path) -> dict[str, Measurement]:
    """Read a valid benchmark CSV and index its measurements by metric name."""
    measurements: dict[str, Measurement] = {}
    with path.open(encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.reader(csv_file)
        next(reader)  # Skip the header.
        previous_line = reader.line_num
        for metric, value, direction in reader:
            measurements[metric] = Measurement(
                value=Decimal(value),
                direction=direction,
                row_number=previous_line + 1,
            )
            previous_line = reader.line_num

    return measurements
