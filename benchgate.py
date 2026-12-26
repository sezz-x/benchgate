"""Load benchmark CSV files, compare their measurements and format reports."""

import argparse
import csv
import errno
import json
import os
import stat
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import MAX_EMAX, MIN_EMIN, Decimal, InvalidOperation, localcontext
from functools import partial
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


@dataclass(frozen=True)
class Comparison:
    """A metric's original measurements and regression decision."""

    metric: str
    baseline: Measurement
    candidate: Measurement
    regressed: bool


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


def _parse_value(text: str, source: str) -> Decimal:
    """Parse a finite, strictly positive decimal without rounding."""
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise InputError(f"{source}: invalid decimal value {text!r}") from error

    if not value.is_finite():
        raise InputError(f"{source}: value must be finite")
    if value <= 0:
        raise InputError(f"{source}: value must be positive")
    return value


def load_measurements(path: Path) -> dict[str, Measurement]:
    """Validate a benchmark CSV and index its measurements by metric name."""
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
            location = f"{path}: line {row_number}"
            if len(fields) != 3:
                raise InputError(
                    f"{location}: expected 3 fields, found {len(fields)}"
                )

            metric, text, direction = (field.strip() for field in fields)
            if not metric:
                raise InputError(f"{location}: blank metric name")
            if metric in measurements:
                first_line = measurements[metric].row_number
                raise InputError(
                    f"{location}: duplicate metric {metric!r}, first seen on line {first_line}"
                )

            source = f"{location}: metric {metric!r}"
            value = _parse_value(text, source)
            if direction not in ("higher", "lower"):
                raise InputError(
                    f"{source}: invalid direction {direction!r}, expected 'higher' or 'lower'"
                )

            measurements[metric] = Measurement(
                value=value,
                direction=direction,
                row_number=row_number,
            )

    if not measurements:
        raise InputError(f"{path}: no measurements after header on line {header_line}")
    return measurements


def _validate_compatibility(
    baseline: dict[str, Measurement], candidate: dict[str, Measurement]
) -> None:
    """Require identical metric names and matching directions in both datasets."""
    baseline_names = baseline.keys()
    candidate_names = candidate.keys()
    if baseline_names != candidate_names:
        missing = sorted(baseline_names - candidate_names)
        unexpected = sorted(candidate_names - baseline_names)
        problems = []
        if missing:
            problems.append(f"missing from candidate: {missing}")
        if unexpected:
            problems.append(f"unexpected in candidate: {unexpected}")
        raise InputError("\n".join(problems))

    mismatches = [
        name
        for name, measurement in baseline.items()
        if measurement.direction != candidate[name].direction
    ]
    if not mismatches:
        return

    details = []
    for name in sorted(mismatches):
        before = baseline[name]
        after = candidate[name]
        details.append(
            f"direction mismatch for {name!r}: baseline {before.direction} "
            f"(line {before.row_number}), candidate {after.direction} "
            f"(line {after.row_number})"
        )
    raise InputError("\n".join(details))


def _is_regression(baseline: Measurement, candidate: Measurement) -> bool:
    """Apply the 5% rule to positive values without rounding the threshold."""
    before = baseline.value
    after = candidate.value
    lower_is_better = baseline.direction == "lower"

    # Leading digits two or more places apart imply a change by a factor over ten.
    gap = after.adjusted() - before.adjusted()
    if abs(gap) >= 2:
        return gap > 0 if lower_is_better else gap < 0

    # Scale both values together so the baseline is in [1, 10).
    # Multiplication by 1.05 or 0.95 adds at most three significant digits.
    precision = max(len(before.as_tuple().digits), len(after.as_tuple().digits)) + 3
    with localcontext(prec=precision, Emin=MIN_EMIN, Emax=MAX_EMAX, clamp=0):
        shift = -before.adjusted()
        scaled_before = before.scaleb(shift)
        scaled_after = after.scaleb(shift)
        if lower_is_better:
            return scaled_after > scaled_before * Decimal("1.05")
        return scaled_after < scaled_before * Decimal("0.95")


def compare_measurements(
    baseline: dict[str, Measurement],
    candidate: dict[str, Measurement],
) -> list[Comparison]:
    """Validate compatibility and compare each metric in alphabetical order."""
    _validate_compatibility(baseline, candidate)
    results = []
    for name in sorted(baseline):
        before = baseline[name]
        after = candidate[name]
        results.append(Comparison(name, before, after, _is_regression(before, after)))
    return results


_TEXT_HEADINGS = ("Metric", "Baseline", "Candidate", "Direction", "Result")
# A column pads to at most this width, so one long field cannot widen every row.
_MAX_PADDED_WIDTH = 40
_COLUMN_GAP = "  "


def _sorted_by_metric(comparisons: list[Comparison]) -> list[Comparison]:
    """Return a new list ordered by original metric name."""
    return sorted(comparisons, key=lambda comparison: comparison.metric)


def _decimal_text(value: Decimal) -> str:
    """Return a Decimal's exact text with an uppercase exponent in any context."""
    with localcontext(capitals=1):
        return str(value)


def _display_name(name: str) -> str:
    """Show a plain printable name as is, and any other name as a quoted repr()."""
    is_plain = (
        bool(name)
        and name.isprintable()
        and name == name.strip()
        and "\\" not in name
        and not name.startswith(("'", '"'))
    )
    return name if is_plain else repr(name)


def _text_cells(comparison: Comparison) -> tuple[str, ...]:
    """Return one text-report row, using the stored regression decision."""
    return (
        _display_name(comparison.metric),
        _decimal_text(comparison.baseline.value),
        _decimal_text(comparison.candidate.value),
        comparison.baseline.direction,
        "FAIL" if comparison.regressed else "PASS",
    )


def format_text_report(comparisons: list[Comparison]) -> str:
    """Render aligned rows of metric, both values, direction and PASS or FAIL."""
    rows = [_TEXT_HEADINGS, *map(_text_cells, _sorted_by_metric(comparisons))]
    widths = [
        min(max(len(row[column]) for row in rows), _MAX_PADDED_WIDTH)
        for column in range(len(_TEXT_HEADINGS) - 1)
    ]
    lines = []
    for row in rows:
        padded = [cell.ljust(width) for cell, width in zip(row, widths)]
        lines.append(_COLUMN_GAP.join([*padded, row[-1]]))
    return "\n".join(lines)


def format_json_report(comparisons: list[Comparison]) -> str:
    """Serialize every comparison and the sorted failing names as one JSON object."""
    ordered = _sorted_by_metric(comparisons)
    report = {
        "regressions": [
            comparison.metric for comparison in ordered if comparison.regressed
        ],
        "metrics": [
            {
                "metric": comparison.metric,
                "baseline": _decimal_text(comparison.baseline.value),
                "candidate": _decimal_text(comparison.candidate.value),
                "direction": comparison.baseline.direction,
                "regressed": comparison.regressed,
            }
            for comparison in ordered
        ],
    }
    return json.dumps(report, ensure_ascii=True, allow_nan=False, indent=2)


EXIT_NO_REGRESSION = 0
EXIT_REGRESSION = 1
EXIT_INVALID_INPUT = 2
EXIT_OUTPUT_FAILURE = 3


def _build_parser() -> argparse.ArgumentParser:
    """Describe the command-line arguments."""
    options = {}
    if sys.version_info >= (3, 14) and (
        sys.stdout is None or getattr(sys.stdout, "closed", False)
    ):
        # The formatter probes stdout before argparse applies the parser's color flag.
        options["color"] = False
        options["formatter_class"] = partial(argparse.HelpFormatter, color=False)
    parser = argparse.ArgumentParser(
        description=(
            "Compare two benchmark CSV files and report each metric that is "
            "more than 5% worse in the candidate."
        ),
        epilog=(
            "Exit status: 0 no regression, 1 regression, 2 invalid input or usage, "
            "3 report output failed."
        ),
        allow_abbrev=False,
        **options,
    )
    parser.add_argument("baseline", type=Path, help="CSV file with reference measurements")
    parser.add_argument("candidate", type=Path, help="CSV file with measurements to check")
    parser.add_argument(
        "--json", action="store_true", help="print a JSON object instead of a table"
    )
    return parser


def _load_input(path: Path) -> dict[str, Measurement]:
    """Load one command-line input, reporting file-system failures as input errors."""
    try:
        return load_measurements(path)
    except OSError as error:
        # Before Python 3.14, is_dir() can raise too; keep the original error then.
        try:
            is_directory = path.is_dir()
        except OSError:
            is_directory = False
        reason = "is a directory" if is_directory else (error.strerror or str(error))
        raise InputError(f"{path}: cannot read input: {reason}") from error


def _discard_failed_buffer(stream: TextIO, fd: int | None) -> None:
    """Keep the CLI's shutdown flush from retrying a failed standard descriptor."""
    if __name__ != "__main__":
        return
    if (stream is sys.__stdout__ and fd == 1) or (stream is sys.__stderr__ and fd == 2):
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), fd)


def _write_text(stream: TextIO | None, text: str) -> str | None:
    """Write once and flush, returning a diagnostic reason on delivery failure."""
    if stream is None or getattr(stream, "closed", False):
        return "stream unavailable"
    encoding = getattr(stream, "encoding", None)
    if encoding:
        text = text.encode(encoding, errors="backslashreplace").decode(encoding)

    try:
        fd = stream.fileno()
    except (AttributeError, OSError):
        fd = None  # Write-only streams and StringIO need no descriptor.

    windows_pipe = False
    try:
        if fd is not None:
            # Windows supports get_blocking only on pipes, starting in Python 3.12.
            windows_pipe = os.name == "nt" and stat.S_ISFIFO(os.fstat(fd).st_mode)
            get_blocking = getattr(os, "get_blocking", None)
            # An unbuffered text wrapper can claim a full write after losing bytes.
            if get_blocking and (os.name != "nt" or windows_pipe) and not get_blocking(fd):
                return "nonblocking output is unsupported"
        if text and stream.write(text) != len(text):
            raise OSError("incomplete write")
        flush = getattr(stream, "flush", None)
        if flush is not None:
            flush()
    except OSError as error:
        # Windows can report EINVAL when the pipe's reader has already gone.
        if error.errno == errno.EINVAL and not windows_pipe:
            raise
        _discard_failed_buffer(stream, fd)
        if isinstance(error, BrokenPipeError) or error.errno == errno.EINVAL:
            return "pipe closed or unavailable"
        return error.strerror or str(error) or type(error).__name__
    return None


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return its exit status."""
    try:
        arguments = _build_parser().parse_args(argv)
    except SystemExit as request:
        if request.code == EXIT_INVALID_INPUT:
            # argparse wrote the usage message itself. Finish its buffered output.
            _write_text(sys.stderr, "")
        raise
    try:
        comparisons = compare_measurements(
            _load_input(arguments.baseline), _load_input(arguments.candidate)
        )
    except InputError as error:
        _write_text(sys.stderr, f"benchgate: error: {error}\n")
        return EXIT_INVALID_INPUT

    formatter = format_json_report if arguments.json else format_text_report
    report = formatter(comparisons) + "\n"
    failure = _write_text(sys.stdout, report)
    if failure is not None:
        _write_text(sys.stderr, f"benchgate: report output failed: {failure}\n")
        return EXIT_OUTPUT_FAILURE
    if any(comparison.regressed for comparison in comparisons):
        return EXIT_REGRESSION
    return EXIT_NO_REGRESSION


if __name__ == "__main__":
    raise SystemExit(main())
