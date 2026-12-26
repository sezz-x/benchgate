"""Load benchmark measurements from CSV files."""

import csv
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TextIO


class InputError(ValueError):
    """The input file contains invalid benchmark data."""


@dataclass(frozen=True)
class Measurement:
    """A benchmark value, its preferred direction, and its starting line."""

    value: Decimal
    direction: str
    row_number: int


def _read_records(csv_file: TextIO) -> Iterator[tuple[int, list[str]]]:
    """Yield nonempty CSV records with their starting physical line numbers."""
    reader = csv.reader(csv_file, strict=True)
    start_line = 1
    try:
        for fields in reader:
            if fields:
                yield start_line, fields
            start_line = reader.line_num + 1
    except csv.Error as error:
        raise InputError(
            f"{csv_file.name}: line {start_line}: malformed CSV: {error}"
        ) from error
    except UnicodeDecodeError as error:
        raise InputError(f"{csv_file.name}: invalid UTF-8: {error.reason}") from error


def load_measurements(path: Path) -> dict[str, Measurement]:
    """Check the CSV structure and index measurements by metric name."""
    measurements: dict[str, Measurement] = {}
    with path.open(encoding="utf-8-sig", newline="") as csv_file:
        records = _read_records(csv_file)
        header = next(records, None)
        if header is None:
            raise InputError(f"{path}: missing CSV header")

        header_line, columns = header
        if columns != ["metric", "value", "direction"]:
            raise InputError(
                f"{path}: line {header_line}: expected header metric,value,direction"
            )

        for row_number, fields in records:
            if len(fields) != 3:
                raise InputError(
                    f"{path}: line {row_number}: expected 3 fields, found {len(fields)}"
                )
            metric, value, direction = fields
            measurements[metric] = Measurement(
                value=Decimal(value),
                direction=direction,
                row_number=row_number,
            )

    if not measurements:
        raise InputError(f"{path}: no measurements after header on line {header_line}")
    return measurements
