import ast
import csv
import errno
import io
import itertools
import json
import os
import random
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError
from decimal import (
    MAX_EMAX,
    MIN_ETINY,
    ROUND_DOWN,
    Decimal,
    Inexact,
    InvalidOperation,
    Rounded,
    getcontext,
    localcontext,
)
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import PropertyMock, patch

import benchgate
from benchgate import (
    Comparison,
    InputError,
    Measurement,
    _display_name,
    _validate_compatibility,
    compare_measurements,
    format_json_report,
    format_text_report,
    load_measurements,
)


class LoadMeasurementsTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "measurements.csv"

    def test_loads_multiple_utf8_measurements_by_name(self) -> None:
        self.path.write_text(
            "metric,value,direction\n"
            "latency_µs,12.75,lower\n"
            "requests,450,higher\n",
            encoding="utf-8",
        )

        measurements = load_measurements(self.path)

        self.assertEqual(
            measurements,
            {
                "latency_µs": Measurement(Decimal("12.75"), "lower", 2),
                "requests": Measurement(Decimal("450"), "higher", 3),
            },
        )

    def test_loads_utf8_with_bom(self) -> None:
        self.path.write_text(
            "metric,value,direction\r\n"
            "débit,7.5,higher\r\n",
            encoding="utf-8-sig",
            newline="",
        )

        measurements = load_measurements(self.path)

        self.assertEqual(measurements, {"débit": Measurement(Decimal("7.5"), "higher", 2)})

    def test_preserves_more_than_28_significant_digits(self) -> None:
        digits = "0.123456789012345678901234567890123450"
        self.path.write_text(
            f"metric,value,direction\nscore,{digits},higher\n",
            encoding="utf-8",
        )

        value = load_measurements(self.path)["score"].value

        self.assertIsInstance(value, Decimal)
        self.assertEqual(str(value), digits)

    def test_preserves_comma_in_quoted_metric_name(self) -> None:
        self.path.write_text(
            'metric,value,direction\n"latency, p95",8.3,lower\n',
            encoding="utf-8",
        )

        measurements = load_measurements(self.path)

        self.assertEqual(measurements, {"latency, p95": Measurement(Decimal("8.3"), "lower", 2)})

    def test_row_number_is_first_physical_line_of_each_record(self) -> None:
        self.path.write_text(
            'metric,value,direction\n"read\ntime",2,lower\nwrites,30,higher\n',
            encoding="utf-8",
            newline="",
        )

        measurements = load_measurements(self.path)

        self.assertEqual(measurements["read\ntime"].row_number, 2)
        self.assertEqual(measurements["writes"].row_number, 4)

    def assert_input_error(self, *details: str) -> InputError:
        with self.assertRaises(InputError) as caught:
            load_measurements(self.path)

        message = str(caught.exception)
        self.assertIn(self.path.name, message)
        for detail in details:
            self.assertIn(detail, message)
        return caught.exception

    def test_rejects_missing_header(self) -> None:
        for contents in ("", "\n\n\n"):
            with self.subTest(contents=contents):
                self.path.write_text(contents, encoding="utf-8")
                self.assert_input_error("header")

    def test_rejects_header_without_measurements(self) -> None:
        for contents, line in (
            ("metric,value,direction\n", 1),
            ("\n\nmetric,value,direction\n\n", 3),
        ):
            with self.subTest(header_line=line):
                self.path.write_text(contents, encoding="utf-8")
                self.assert_input_error("no measurements", f"line {line}")

    def test_rejects_incorrect_headers(self) -> None:
        for header in (
            "name,value,direction",
            "metric,direction,value",
            "metric,value",
            "metric,value,direction,unit",
            "metric, value,direction",
            ",,",
        ):
            with self.subTest(header=header):
                self.path.write_text(f"{header}\nrate,10,higher\n", encoding="utf-8")
                self.assert_input_error("line 1", "header", "metric,value,direction")

    def test_rejects_wrong_data_field_counts(self) -> None:
        for record, count in (
            ("rate,10", 2),
            ("rate,10,higher,extra", 4),
            ('""', 1),
            ('"read\ntime",3', 2),
        ):
            with self.subTest(record=record):
                self.path.write_text(
                    f"metric,value,direction\ncost,2,lower\n{record}\n",
                    encoding="utf-8",
                )
                self.assert_input_error("line 3", "3 fields", f"found {count}")

    def test_empty_lines_around_and_inside_quoted_records(self) -> None:
        self.path.write_text(
            "\n\nmetric,value,direction\n"
            '\n"read,\n\ntime",2,lower\n'
            "\n\nwrites,30,higher\n\n",
            encoding="utf-8-sig",
            newline="",
        )

        self.assertEqual(
            load_measurements(self.path),
            {
                "read,\n\ntime": Measurement(Decimal("2"), "lower", 5),
                "writes": Measurement(Decimal("30"), "higher", 10),
            },
        )

    def test_rejects_unterminated_quoted_fields(self) -> None:
        for contents, line in (
            ('\n"metric,value,direction', 2),
            ('metric,value,direction\nrate,10,"higher\nunfinished', 2),
            ('metric,value,direction\n"read\ntime",2,lower\n\n"unfinished\n', 5),
        ):
            with self.subTest(contents=contents):
                self.path.write_text(contents, encoding="utf-8")
                error = self.assert_input_error(f"line {line}", "CSV")
                self.assertIsInstance(error.__cause__, csv.Error)

    def test_rejects_invalid_utf8_without_guessing_a_line(self) -> None:
        self.path.write_bytes(b"metric,value,direction\ncost,2,lower\n\xff,3,higher\n")

        error = self.assert_input_error("UTF-8")

        self.assertIsInstance(error.__cause__, UnicodeDecodeError)
        self.assertNotRegex(str(error), r"\b(?:line|row) \d+")

    def test_propagates_missing_file_error(self) -> None:
        with self.assertRaises(FileNotFoundError):
            load_measurements(self.path)

    def write_rows(self, rows: str) -> None:
        self.path.write_text(
            "metric,value,direction\n" + rows, encoding="utf-8", newline=""
        )

    def test_field_trimming_preserves_internal_content(self) -> None:
        self.write_rows(
            " \trequests  per\tsecond\t , \t10\t , \thigher\t \n"
            '" \tread,  p95\n  time \t", 2.50 , lower \n'
        )

        self.assertEqual(
            load_measurements(self.path),
            {
                "requests  per\tsecond": Measurement(Decimal("10"), "higher", 2),
                "read,  p95\n  time": Measurement(Decimal("2.50"), "lower", 3),
            },
        )

    def test_metric_names_are_case_sensitive(self) -> None:
        self.write_rows("Rate,1,higher\nrate,2,lower\n")

        self.assertEqual(
            load_measurements(self.path),
            {
                "Rate": Measurement(Decimal("1"), "higher", 2),
                "rate": Measurement(Decimal("2"), "lower", 3),
            },
        )

    def test_metric_name_cannot_be_blank(self) -> None:
        for row in (",1,higher", " \t ,1,lower", ",,"):
            with self.subTest(row=row):
                self.write_rows(row)
                self.assert_input_error("line 2", "blank", "metric name")

    def test_metric_duplicates_report_both_lines(self) -> None:
        for rows, duplicate_line in (
            ("rate,1,higher\nrate,1,higher", 3),
            (" rate ,1,higher\n\trate\t,2,higher", 3),
            ("rate,1,higher\nrate,1,lower", 3),
            ('rate,1,higher\n"read\ntime",2,lower\n\nrate,7,higher', 6),
            ("rate,1,higher\nrate,oops,unknown", 3),
        ):
            with self.subTest(rows=rows):
                self.write_rows(rows)
                self.assert_input_error(
                    "duplicate", "rate", "line 2", f"line {duplicate_line}"
                )

    def test_value_conversion_reports_source_and_preserves_cause(self) -> None:
        for text in ("", " \t ", "oops", "1 2", "1e+"):
            with self.subTest(text=text):
                self.write_rows(f'"read\ntime",2,lower\n\n score ,{text},unknown')
                error = self.assert_input_error("line 5", "score", "decimal", "value")
                self.assertIsInstance(error.__cause__, InvalidOperation)

    def test_value_must_be_finite(self) -> None:
        for text in ("NaN", "sNaN", "Infinity", "-Infinity"):
            with self.subTest(text=text):
                self.write_rows(f"score,{text},higher")
                self.assert_input_error("line 2", "score", "value", "finite")

    def test_value_must_be_positive(self) -> None:
        for text in ("0", "-0", "-0.000", "-3", "-0.01"):
            with self.subTest(text=text):
                self.write_rows(f"cost,{text},lower")
                self.assert_input_error("line 2", "cost", "value", "positive")

    def test_value_preserves_precision_and_exponent_after_trimming(self) -> None:
        for text in (
            "42",
            "12.3000",
            "1e-10",
            "1e-1000000",
            "1e+1000000",
            "0.123456789012345678901234567890123450",
        ):
            with self.subTest(text=text):
                self.write_rows(f"score, \t{text}\t ,higher")
                value = load_measurements(self.path)["score"].value
                self.assertIsInstance(value, Decimal)
                self.assertEqual(value.as_tuple(), Decimal(text).as_tuple())

    def test_direction_requires_exact_lowercase_spelling(self) -> None:
        for direction in (
            "", " \t ", "HIGHER", "LOWER", "Higher", "Lower", "unknown", "higher!"
        ):
            with self.subTest(direction=direction):
                self.write_rows(f"score,1,{direction}")
                self.assert_input_error("line 2", "score", "direction", "higher", "lower")


class CompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.baseline = {
            "rate": Measurement(Decimal("100"), "higher", 2),
            "latency": Measurement(Decimal("10"), "lower", 3),
            "cost": Measurement(Decimal("2"), "lower", 4),
        }

    def incompatibility(
        self, baseline: dict[str, Measurement], candidate: dict[str, Measurement]
    ) -> str:
        with self.assertRaises(InputError) as caught:
            _validate_compatibility(baseline, candidate)
        return str(caught.exception)

    def test_identical_and_reordered_datasets(self) -> None:
        self.assertIsNone(_validate_compatibility(self.baseline, self.baseline))
        reordered = dict(reversed(self.baseline.items()))
        self.assertIsNone(_validate_compatibility(self.baseline, reordered))

    def test_single_metric_with_extreme_value_change(self) -> None:
        baseline = {"rate": Measurement(Decimal("1e+1000000"), "higher", 2)}
        candidate = {"rate": Measurement(Decimal("1e-1000000"), "higher", 9)}
        self.assertIsNone(_validate_compatibility(baseline, candidate))
        self.assertIsNone(_validate_compatibility(candidate, baseline))

    def test_names_preserve_case_spaces_commas_and_unicode(self) -> None:
        baseline = {
            "Rate": Measurement(Decimal("1"), "lower", 2),
            "rate": Measurement(Decimal("2"), "higher", 3),
            "débit, p95": Measurement(Decimal("3"), "higher", 4),
        }
        candidate = {
            "débit, p95": Measurement(Decimal("1"), "higher", 2),
            "rate": Measurement(Decimal("5"), "higher", 3),
            "Rate": Measurement(Decimal("9"), "lower", 4),
        }
        self.assertIsNone(_validate_compatibility(baseline, candidate))

    def test_one_or_more_missing_and_unexpected_names(self) -> None:
        for removed in (("rate",), ("cost", "rate")):
            with self.subTest(removed=removed):
                subset = self.baseline.copy()
                for name in removed:
                    del subset[name]

                missing = self.incompatibility(self.baseline, subset)
                unexpected = self.incompatibility(subset, self.baseline)
                self.assertIn("missing from candidate", missing)
                self.assertNotIn("unexpected", missing)
                self.assertIn("unexpected in candidate", unexpected)
                self.assertNotIn("missing", unexpected)
                for name in removed:
                    self.assertIn(name, missing)
                    self.assertIn(name, unexpected)
                self.assertNotIn("latency", missing)
                self.assertNotIn("latency", unexpected)

    def test_equal_sizes_with_replaced_names_report_sorted_differences(self) -> None:
        candidate = {
            "writes": Measurement(Decimal("1"), "higher", 2),
            "latency": self.baseline["latency"],
            "accuracy": Measurement(Decimal("0.9"), "higher", 4),
        }
        message = self.incompatibility(self.baseline, candidate)
        self.assertRegex(message, r"missing from candidate.*cost.*rate")
        self.assertRegex(message, r"unexpected in candidate.*accuracy.*writes")
        self.assertNotIn("latency", message)
        self.assertEqual(
            message,
            self.incompatibility(
                dict(reversed(self.baseline.items())), dict(reversed(candidate.items()))
            ),
        )

    def test_disjoint_and_case_only_name_changes(self) -> None:
        baseline = {"rate": self.baseline["rate"]}
        for name in ("throughput", "Rate"):
            with self.subTest(name=name):
                candidate = {name: self.baseline["rate"]}
                message = self.incompatibility(baseline, candidate)
                self.assertRegex(message, r"missing from candidate.*rate")
                self.assertRegex(message, f"unexpected in candidate.*{name}")

    def test_name_errors_take_precedence_over_direction_errors(self) -> None:
        candidate = {
            "rate": Measurement(Decimal("1"), "lower", 2),
            "memory": Measurement(Decimal("2"), "lower", 3),
        }
        message = self.incompatibility(self.baseline, candidate)
        self.assertRegex(message, r"missing from candidate.*cost.*latency")
        self.assertRegex(message, r"unexpected in candidate.*memory")
        self.assertNotIn("direction", message)

    def test_later_direction_mismatch_after_large_value_change(self) -> None:
        candidate = self.baseline.copy()
        candidate["rate"] = Measurement(Decimal("1"), "higher", 2)
        candidate["cost"] = Measurement(Decimal("2"), "higher", 8)
        message = self.incompatibility(self.baseline, candidate)
        self.assertIn("direction", message)
        self.assertIn("cost", message)
        self.assertIn("baseline lower (line 4)", message)
        self.assertIn("candidate higher (line 8)", message)
        self.assertNotIn("rate", message)

    def test_multiple_direction_mismatches_are_sorted_by_name(self) -> None:
        candidate = {
            "rate": Measurement(Decimal("100"), "lower", 7),
            "latency": Measurement(Decimal("10"), "higher", 9),
            "cost": self.baseline["cost"],
        }
        message = self.incompatibility(self.baseline, candidate)
        self.assertRegex(message, r"latency.*baseline lower \(line 3\).*candidate higher \(line 9\)")
        self.assertRegex(message, r"rate.*baseline higher \(line 2\).*candidate lower \(line 7\)")
        self.assertLess(message.index("latency"), message.index("rate"))
        self.assertNotIn("cost", message)
        self.assertEqual(
            message, self.incompatibility(dict(reversed(self.baseline.items())), candidate)
        )

    def test_repeated_calls_preserve_order_and_object_identity(self) -> None:
        candidate = dict(reversed(self.baseline.items()))
        incompatible = candidate.copy()
        incompatible["cost"] = Measurement(Decimal("10"), "higher", 6)
        datasets = (self.baseline, candidate, incompatible)
        originals = [dataset.copy() for dataset in datasets]

        errors = []
        for _ in range(2):
            self.assertIsNone(_validate_compatibility(self.baseline, candidate))
            errors.append(self.incompatibility(self.baseline, incompatible))

        self.assertEqual(errors[0], errors[1])
        for dataset, original in zip(datasets, originals):
            self.assertEqual(list(dataset), list(original))
            for name, measurement in original.items():
                self.assertIs(dataset[name], measurement)


class ComparisonTests(unittest.TestCase):
    def assert_verdict(
        self, direction: str, before: str, after: str, regressed: bool
    ) -> None:
        baseline = {"metric": Measurement(Decimal(before), direction, 2)}
        candidate = {"metric": Measurement(Decimal(after), direction, 7)}
        results = compare_measurements(baseline, candidate)
        self.assertEqual(len(results), 1)
        self.assertIs(results[0].regressed, regressed)

    def test_equal_improved_and_worse_noninteger_values(self) -> None:
        for direction, after, regressed in (
            ("lower", "0.1", False),
            ("lower", "0.01", False),
            ("lower", "0.104", False),
            ("lower", "0.105", False),
            ("lower", "0.1050001", True),
            ("higher", "0.1", False),
            ("higher", "1", False),
            ("higher", "0.096", False),
            ("higher", "0.095", False),
            ("higher", "0.0949999", True),
        ):
            with self.subTest(direction=direction, after=after):
                self.assert_verdict(direction, "0.1", after, regressed)

    def test_neighbors_of_thresholds_beyond_default_precision(self) -> None:
        before = "1.0000000000000000000000000001"
        for direction, after, regressed in (
            ("lower", "1.050000000000000000000000000104", False),
            ("lower", "1.050000000000000000000000000105", False),
            ("lower", "1.050000000000000000000000000106", True),
            ("higher", "0.950000000000000000000000000094", True),
            ("higher", "0.950000000000000000000000000095", False),
            ("higher", "0.950000000000000000000000000096", False),
        ):
            with self.subTest(direction=direction, after=after):
                self.assert_verdict(direction, before, after, regressed)

    def test_extreme_exponents_and_changes_of_magnitude(self) -> None:
        # The three-digit coefficients place the leading digit two positions higher.
        for exponent in (1000000, -1000000, MAX_EMAX - 2, MIN_ETINY):
            for direction, after, regressed in (
                ("lower", "105", False),
                ("lower", "106", True),
                ("higher", "95", False),
                ("higher", "94", True),
            ):
                with self.subTest(exponent=exponent, direction=direction, after=after):
                    scale = f"e{exponent}"
                    self.assert_verdict(direction, "100" + scale, after + scale, regressed)

        for direction in ("lower", "higher"):
            with self.subTest(direction=direction):
                self.assert_verdict(
                    direction, "1e-1000000", "1e+1000000", direction == "lower"
                )
                self.assert_verdict(
                    direction, "1e+1000000", "1e-1000000", direction == "higher"
                )

    def test_caller_decimal_context_is_respected_and_preserved(self) -> None:
        with localcontext(prec=2, rounding=ROUND_DOWN, Emin=-2, Emax=2, clamp=1) as ctx:
            ctx.traps[Inexact] = True
            ctx.clear_flags()
            original = repr(ctx)
            self.assert_verdict("lower", "9.99e+1000000", "10.4895e+1000000", False)
            self.assert_verdict("higher", "1.01e-1000000", "0.9594e-1000000", True)
            self.assertIs(getcontext(), ctx)
            self.assertEqual(repr(ctx), original)

    def test_sorted_independent_results_reuse_original_measurements(self) -> None:
        baseline = {
            "rate": Measurement(Decimal("200"), "higher", 2),
            "accuracy": Measurement(Decimal("0.90"), "higher", 3),
            "latency": Measurement(Decimal("10"), "lower", 4),
        }
        candidate = {
            "latency": Measurement(Decimal("11"), "lower", 5),
            "rate": Measurement(Decimal("189"), "higher", 7),
            "accuracy": Measurement(Decimal("0.99"), "higher", 9),
        }
        original_baseline = baseline.copy()
        original_candidate = candidate.copy()
        results = compare_measurements(baseline, candidate)

        self.assertIsInstance(results, list)
        self.assertEqual(
            [(result.metric, result.regressed) for result in results],
            [("accuracy", False), ("latency", True), ("rate", True)],
        )
        self.assertEqual(compare_measurements(baseline, candidate), results)
        self.assertEqual(list(baseline), list(original_baseline))
        self.assertEqual(list(candidate), list(original_candidate))
        for result in results:
            name = result.metric
            self.assertIsInstance(result, Comparison)
            self.assertIs(baseline[name], original_baseline[name])
            self.assertIs(candidate[name], original_candidate[name])
            self.assertIs(result.baseline, baseline[name])
            self.assertIs(result.candidate, candidate[name])

        with self.assertRaises(FrozenInstanceError):
            results[0].regressed = True

    def test_incompatibility_is_reported_before_reading_values(self) -> None:
        rate = Measurement(Decimal("100"), "higher", 2)
        cost = Measurement(Decimal("2"), "lower", 3)
        baseline = {"rate": rate, "cost": cost}
        for candidate, problem in (
            ({"rate": rate}, "missing"),
            ({**baseline, "size": Measurement(Decimal("1"), "lower", 4)}, "unexpected"),
            ({"rate": rate, "cost": Measurement(Decimal("2"), "higher", 4)}, "direction"),
        ):
            with self.subTest(problem=problem):
                with patch.object(
                    Measurement, "value", create=True, new_callable=PropertyMock
                ) as value:
                    with self.assertRaisesRegex(InputError, problem):
                        compare_measurements(baseline, candidate)
                    value.assert_not_called()


def make_comparison(
    metric: str,
    before: str,
    after: str,
    direction: str = "lower",
    regressed: bool = False,
) -> Comparison:
    return Comparison(
        metric,
        Measurement(Decimal(before), direction, 2),
        Measurement(Decimal(after), direction, 3),
        regressed,
    )


TEXT_HEADINGS = ["Metric", "Baseline", "Candidate", "Direction", "Result"]

# Inputs paired with the exact text Decimal produces for them.
DECIMAL_DISPLAYS = (
    ("0.90", "0.90"),
    ("12.3000", "12.3000"),
    ("100.0", "100.0"),
    (
        "0.123456789012345678901234567890123450",
        "0.123456789012345678901234567890123450",
    ),
    ("1e2", "1E+2"),
    ("0.0000001", "1E-7"),
    ("1e+1000000", "1E+1000000"),
    ("1e-1000000", "1E-1000000"),
    (f"9.99e{MAX_EMAX}", f"9.99E+{MAX_EMAX}"),
    (f"1e{MIN_ETINY}", f"1E{MIN_ETINY}"),
)

# Each name holds a character that could break rows, columns or terminal state.
CONTROL_NAMES = (
    "line\nbreak",
    "carriage\rreturn",
    "crlf\r\nname",
    "tab\tname",
    "escape\x1b[31mred",
    "bell\x07",
    "null\x00byte",
    "next\x85line",
    "file\x1cseparator",
    "line\u2028separator",
    "paragraph\u2029separator",
    "bidi\u202eoverride",
    "nbsp\xa0space",
)


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        # Deliberately unsorted, with two simultaneous regressions.
        self.comparisons = [
            make_comparison("throughput", "200", "190", "higher", False),
            make_comparison("latency_ms", "100", "106", "lower", True),
            make_comparison("accuracy", "0.90", "0.80", "higher", True),
        ]

    def text_lines(self, comparisons: list[Comparison]) -> list[str]:
        report = format_text_report(comparisons)
        self.assertIsInstance(report, str)
        self.assertFalse(report.endswith("\n"))
        return report.split("\n")

    def assert_row(self, line: str, *cells: str) -> None:
        pattern = r"\s+".join(re.escape(cell) for cell in cells)
        self.assertRegex(line, f"^{pattern}$")

    def json_report(self, comparisons: list[Comparison]) -> dict:
        output = format_json_report(comparisons)
        self.assertIsInstance(output, str)
        self.assertTrue(output.isascii(), output)
        self.assertEqual(output, output.strip())
        report, end = json.JSONDecoder().raw_decode(output)
        self.assertEqual(end, len(output), "nothing may follow the JSON object")
        self.assertIsInstance(report, dict)
        return report

    def test_text_headings_and_sorted_rows_with_multiple_regressions(self) -> None:
        lines = self.text_lines(self.comparisons)

        self.assertEqual(lines[0].split(), TEXT_HEADINGS)
        self.assertEqual(len(lines), 4)
        self.assert_row(lines[1], "accuracy", "0.90", "0.80", "higher", "FAIL")
        self.assert_row(lines[2], "latency_ms", "100", "106", "lower", "FAIL")
        self.assert_row(lines[3], "throughput", "200", "190", "higher", "PASS")

    def test_text_without_regressions(self) -> None:
        comparisons = [
            make_comparison("b", "1", "1", "higher"),
            make_comparison("a", "2", "1", "lower"),
        ]
        lines = self.text_lines(comparisons)

        self.assert_row(lines[1], "a", "2", "1", "lower", "PASS")
        self.assert_row(lines[2], "b", "1", "1", "higher", "PASS")
        self.assertNotIn("FAIL", "\n".join(lines))

    def test_text_columns_are_aligned_without_trailing_spaces(self) -> None:
        lines = self.text_lines(self.comparisons)

        column_starts = {
            tuple(match.start() for match in re.finditer(r"\S+", line))
            for line in lines
        }
        self.assertEqual(len(column_starts), 1, lines)
        for line in lines:
            self.assertFalse(line.endswith(" "), repr(line))

    def test_text_shows_exact_decimal_strings(self) -> None:
        for text, shown in DECIMAL_DISPLAYS:
            with self.subTest(value=text):
                report = format_text_report([make_comparison("score", text, text)])
                lines = report.split("\n")
                self.assert_row(lines[1], "score", shown, shown, "lower", "PASS")
                self.assertLess(len(report), 500, "exponents must not be expanded")

    def test_text_keeps_printable_names_readable(self) -> None:
        for name in ("débit", "延迟", "naïve café", "latency, p95", "requests  per second"):
            with self.subTest(name=name):
                lines = self.text_lines([make_comparison(name, "1", "1")])
                self.assertTrue(lines[1].startswith(name + " "))
                self.assert_row(lines[1], name, "1", "1", "lower", "PASS")

    def test_text_escapes_control_characters_in_names(self) -> None:
        comparisons = [
            make_comparison(name, "1", "2", regressed=True) for name in CONTROL_NAMES
        ]
        report = format_text_report(comparisons)
        lines = report.split("\n")

        self.assertEqual(len(lines), len(CONTROL_NAMES) + 1)
        self.assertEqual(report.splitlines(), lines)
        for line in lines:
            self.assertTrue(line.isprintable(), repr(line))
        for name, line in zip(sorted(CONTROL_NAMES), lines[1:]):
            with self.subTest(name=name):
                self.assert_row(line, repr(name), "1", "2", "lower", "FAIL")

    def test_display_names_are_readable_and_unambiguous(self) -> None:
        self.assertEqual(_display_name("débit, p95"), "débit, p95")
        self.assertEqual(_display_name("a\nb"), r"'a\nb'")
        self.assertEqual(_display_name("a\\nb"), r"'a\\nb'")

        names = [
            "plain", "a\nb", "a\\nb", "'a\\nb'", "'a\nb'", "C:\\temp", "tab\t",
            "tab\\t", '"quoted"', "'", "\\", " padded", "padded ", "", *CONTROL_NAMES,
        ]
        shown = [_display_name(name) for name in names]

        self.assertEqual(len(set(shown)), len(names), "two names look identical")
        for name, display in zip(names, shown):
            with self.subTest(name=name):
                self.assertTrue(display.isprintable())
                if display == name:
                    self.assertNotIn("\\", display)
                    self.assertFalse(display.startswith(("'", '"')))
                else:
                    self.assertEqual(ast.literal_eval(display), name)

    def test_text_long_fields_do_not_pad_other_rows(self) -> None:
        long_name = "m" * 10_000
        long_value = "1." + "7" * 5_000
        lines = self.text_lines(
            [make_comparison("short", "1", "2"), make_comparison(long_name, long_value, "1")]
        )

        self.assert_row(lines[1], long_name, long_value, "1", "lower", "PASS")
        self.assertLess(len(lines[0]), 200)
        self.assertLess(len(lines[2]), 200)

    def test_text_empty_input_shows_headings_only(self) -> None:
        lines = self.text_lines([])

        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].split(), TEXT_HEADINGS)

    def test_json_matches_approved_schema_in_sorted_order(self) -> None:
        self.assertEqual(
            self.json_report(self.comparisons),
            {
                "regressions": ["accuracy", "latency_ms"],
                "metrics": [
                    {
                        "metric": "accuracy",
                        "baseline": "0.90",
                        "candidate": "0.80",
                        "direction": "higher",
                        "regressed": True,
                    },
                    {
                        "metric": "latency_ms",
                        "baseline": "100",
                        "candidate": "106",
                        "direction": "lower",
                        "regressed": True,
                    },
                    {
                        "metric": "throughput",
                        "baseline": "200",
                        "candidate": "190",
                        "direction": "higher",
                        "regressed": False,
                    },
                ],
            },
        )

    def test_json_field_names_and_types(self) -> None:
        report = self.json_report(self.comparisons)

        self.assertEqual(list(report), ["regressions", "metrics"])
        for name in report["regressions"]:
            self.assertIs(type(name), str)
        for entry in report["metrics"]:
            self.assertEqual(
                list(entry), ["metric", "baseline", "candidate", "direction", "regressed"]
            )
            for key in ("metric", "baseline", "candidate", "direction"):
                self.assertIs(type(entry[key]), str)
            self.assertIs(type(entry["regressed"]), bool)

    def test_json_without_regressions(self) -> None:
        comparisons = [
            make_comparison("b", "1", "1", "higher"),
            make_comparison("a", "2", "1", "lower"),
        ]
        report = self.json_report(comparisons)

        self.assertEqual(report["regressions"], [])
        self.assertEqual([entry["metric"] for entry in report["metrics"]], ["a", "b"])
        self.assertEqual([entry["regressed"] for entry in report["metrics"]], [False, False])

    def test_json_empty_input(self) -> None:
        self.assertEqual(self.json_report([]), {"regressions": [], "metrics": []})

    def test_json_values_are_exact_round_tripping_decimal_strings(self) -> None:
        for text, shown in DECIMAL_DISPLAYS:
            with self.subTest(value=text):
                output = format_json_report([make_comparison("score", "1", text)])
                entry = self.json_report([make_comparison("score", "1", text)])["metrics"][0]
                self.assertEqual(entry["candidate"], shown)
                self.assertEqual(
                    Decimal(entry["candidate"]).as_tuple(), Decimal(text).as_tuple()
                )
                self.assertLess(len(output), 500, "exponents must not be expanded")

    def test_json_preserves_original_names_as_ascii_escapes(self) -> None:
        names = [
            "débit", "延迟", "latency, p95", "a\\nb", '"quoted"', "C:\\temp", *CONTROL_NAMES
        ]
        comparisons = [
            make_comparison(name, "1", "2", regressed=index % 2 == 0)
            for index, name in enumerate(names)
        ]
        output = format_json_report(comparisons)
        report = self.json_report(comparisons)

        self.assertEqual([entry["metric"] for entry in report["metrics"]], sorted(names))
        self.assertEqual(report["regressions"], sorted(names[::2]))
        for character in "\r\t\x1b\x00\x85\u2028\u202e":
            self.assertNotIn(character, output)
        self.assertIn(json.dumps("line\nbreak"), output)

    def test_formatters_are_deterministic_and_preserve_inputs(self) -> None:
        for formatter in (format_text_report, format_json_report):
            with self.subTest(formatter=formatter.__name__):
                comparisons = list(self.comparisons)
                originals = list(comparisons)
                measurements = [(item.baseline, item.candidate) for item in comparisons]

                first = formatter(comparisons)
                self.assertEqual(formatter(comparisons), first)
                self.assertEqual(formatter(list(reversed(comparisons))), first)
                self.assertFalse(first.endswith("\n"))
                self.assertFalse(formatter([]).endswith("\n"))

                self.assertEqual(len(comparisons), len(originals))
                for item, original, (before, after) in zip(
                    comparisons, originals, measurements
                ):
                    self.assertIs(item, original)
                    self.assertIs(item.baseline, before)
                    self.assertIs(item.candidate, after)

    def test_formatters_report_stored_verdicts_without_recalculating(self) -> None:
        contradictory = [
            make_comparison("worse", "1", "100", "lower", regressed=False),
            make_comparison("improved", "100", "1", "lower", regressed=True),
        ]
        with patch("benchgate._is_regression", side_effect=AssertionError("recalculated")):
            lines = self.text_lines(contradictory)
            report = self.json_report(contradictory)

        self.assert_row(lines[1], "improved", "100", "1", "lower", "FAIL")
        self.assert_row(lines[2], "worse", "1", "100", "lower", "PASS")
        self.assertEqual(report["regressions"], ["improved"])
        self.assertEqual([entry["regressed"] for entry in report["metrics"]], [True, False])

    def test_formatters_write_nothing_and_open_no_files(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        no_files = AssertionError("formatters must not open files")
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("builtins.open", side_effect=no_files),
            patch("io.open", side_effect=no_files),
        ):
            for formatter in (format_text_report, format_json_report):
                formatter(self.comparisons)
                formatter([])

        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_formatters_ignore_and_preserve_caller_decimal_context(self) -> None:
        comparisons = [
            make_comparison("huge", "1e+1000000", "1.5e+1000000", regressed=True),
            make_comparison("precise", DECIMAL_DISPLAYS[3][0], "0.90"),
        ]
        expected = {
            formatter: formatter(comparisons)
            for formatter in (format_text_report, format_json_report)
        }
        self.assertIn("1E+1000000", expected[format_text_report])

        with localcontext(
            prec=1, rounding=ROUND_DOWN, Emin=-1, Emax=1, capitals=0, clamp=1
        ) as ctx:
            ctx.traps[Inexact] = True
            ctx.traps[Rounded] = True
            ctx.clear_flags()
            original = repr(ctx)
            for formatter, output in expected.items():
                with self.subTest(formatter=formatter.__name__):
                    self.assertEqual(formatter(comparisons), output)
            self.assertIs(getcontext(), ctx)
            self.assertEqual(repr(ctx), original)


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "benchgate.py"
EXAMPLES = ROOT / "examples"

UNICODE_ROWS = (
    "延迟_ms,100,lower\ndébit,10,higher\n",
    "延迟_ms,106,lower\ndébit,10,higher\n",
)
# How the names above look after backslashreplace on a cp1252 stream.
ESCAPED_LATENCY = "\\u5ef6\\u8fdf_ms"
ESCAPED_MISSING = "\\u7f3a\\u5931.csv"


class WriteOnlyStream:
    """A minimal text stream with no encoding, buffer or reconfigure()."""

    def __init__(self) -> None:
        self.parts: list[str] = []

    def write(self, text: str) -> int:
        self.parts.append(text)
        return len(text)


class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory(prefix="sample data ")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def write_csv(self, name: str, rows: str) -> Path:
        path = self.folder / name
        path.write_text("metric,value,direction\n" + rows, encoding="utf-8")
        return path

    def pair(self, before: str, after: str) -> tuple[Path, Path]:
        return self.write_csv("baseline.csv", before), self.write_csv("candidate.csv", after)

    def run_main(self, *args: object) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = benchgate.main([str(arg) for arg in args])
            except SystemExit as exit_request:
                code = exit_request.code
        self.assertNotIn("Traceback", stderr.getvalue())
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_valid(self, expected_code: int, *args: object) -> str:
        code, out, err = self.run_main(*args)
        self.assertEqual(code, expected_code, err)
        self.assertEqual(err, "", "valid comparisons write nothing to stderr")
        self.assertTrue(out.endswith("\n"), repr(out))
        self.assertFalse(out.endswith("\n\n"), repr(out))
        return out

    def assert_invalid(self, *args: object, details: tuple[str, ...] = ()) -> str:
        code, out, err = self.run_main(*args)
        self.assertEqual(code, 2, err)
        self.assertEqual(out, "", "no partial report for invalid input")
        self.assertTrue(err.strip(), "explain the problem on stderr")
        for detail in details:
            self.assertIn(detail, err)
        return err

    def assert_row(self, line: str, *cells: str) -> None:
        pattern = r"\s+".join(re.escape(cell) for cell in cells)
        self.assertRegex(line, f"^{pattern}$")

    def run_process(
        self, *args: object, encoding: str = "utf-8"
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, str(APP), *map(str, args)],
            cwd=ROOT,
            env={**os.environ, "PYTHONIOENCODING": encoding},
            capture_output=True,
            encoding=encoding,
            timeout=30,
            check=False,
        )
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_text_report_for_example_regression_exits_1(self) -> None:
        baseline, candidate = EXAMPLES / "baseline.csv", EXAMPLES / "candidate.csv"
        out = self.assert_valid(1, baseline, candidate)

        lines = out[:-1].split("\n")
        self.assertEqual(lines[0].split(), TEXT_HEADINGS)
        self.assert_row(lines[1], "accuracy", "0.90", "0.92", "higher", "PASS")
        self.assert_row(lines[2], "latency_ms", "100", "106", "lower", "FAIL")
        self.assert_row(lines[3], "throughput", "200", "190", "higher", "PASS")
        self.assertEqual(len(lines), 4)
        expected = compare_measurements(
            load_measurements(baseline), load_measurements(candidate)
        )
        self.assertEqual(out, format_text_report(expected) + "\n")

    def test_json_report_for_example_regression_preserves_schema(self) -> None:
        baseline, candidate = EXAMPLES / "baseline.csv", EXAMPLES / "candidate.csv"
        for args in ((baseline, candidate, "--json"), ("--json", baseline, candidate)):
            with self.subTest(args=args):
                out = self.assert_valid(1, *args)
                self.assertEqual(
                    json.loads(out),
                    {
                        "regressions": ["latency_ms"],
                        "metrics": [
                            {
                                "metric": "accuracy",
                                "baseline": "0.90",
                                "candidate": "0.92",
                                "direction": "higher",
                                "regressed": False,
                            },
                            {
                                "metric": "latency_ms",
                                "baseline": "100",
                                "candidate": "106",
                                "direction": "lower",
                                "regressed": True,
                            },
                            {
                                "metric": "throughput",
                                "baseline": "200",
                                "candidate": "190",
                                "direction": "higher",
                                "regressed": False,
                            },
                        ],
                    },
                )
                self.assertTrue(out.startswith("{"))
                self.assertTrue(out.endswith("}\n"))

    def test_boundary_example_exits_0_in_both_modes(self) -> None:
        baseline, boundary = EXAMPLES / "baseline.csv", EXAMPLES / "boundary.csv"

        text = self.assert_valid(0, baseline, boundary)
        self.assertNotIn("FAIL", text)
        self.assertEqual(text.count("PASS"), 3)
        report = json.loads(self.assert_valid(0, baseline, boundary, "--json"))
        self.assertEqual(report["regressions"], [])
        self.assertEqual(len(report["metrics"]), 3)

    def test_exactly_five_percent_worse_passes(self) -> None:
        paths = self.pair("cost,0.1,lower\nfps,20,higher\n", "cost,0.105,lower\nfps,19,higher\n")

        self.assertEqual(json.loads(self.assert_valid(0, *paths, "--json"))["regressions"], [])

    def test_multiple_regressions_are_not_cancelled_by_improvements(self) -> None:
        paths = self.pair(
            "z,100,higher\na,100,lower\nm,10,lower\n",
            "m,1,lower\nz,94.9999,higher\na,105.0001,lower\n",
        )

        report = json.loads(self.assert_valid(1, *paths, "--json"))
        self.assertEqual(report["regressions"], ["a", "z"])
        self.assertEqual(self.assert_valid(1, *paths).count("FAIL"), 2)

    def test_malformed_baseline_and_candidate_name_the_file_and_line(self) -> None:
        valid = "x,1,lower\ny,2,lower\n"
        baseline = self.folder / "baseline.csv"
        baseline.write_text("metric,value\nx,1\n", encoding="utf-8")
        candidate = self.write_csv("candidate.csv", valid)
        self.assert_invalid(baseline, candidate, details=("baseline.csv", "line 1", "header"))

        baseline = self.write_csv("baseline.csv", valid)
        candidate = self.write_csv("candidate.csv", "x,1,lower\ny,2\n")
        self.assert_invalid(baseline, candidate, details=("candidate.csv", "line 3", "3 fields"))

    def test_missing_files(self) -> None:
        existing = self.write_csv("present.csv", "x,1,lower\n")
        missing = self.folder / "missing 缺失.csv"
        for args in ((missing, existing), (existing, missing)):
            with self.subTest(args=args):
                self.assert_invalid(*args, details=(str(missing),))

    def test_unreadable_file(self) -> None:
        paths = self.pair("x,1,lower\n", "x,1,lower\n")
        denied = PermissionError(13, "Permission denied")
        with patch.object(Path, "open", side_effect=denied):
            self.assert_invalid(*paths, details=("baseline.csv", "Permission denied"))

    def test_directory_supplied_as_input(self) -> None:
        existing = self.write_csv("present.csv", "x,1,lower\n")
        for args in ((self.folder, existing), (existing, self.folder)):
            with self.subTest(args=args):
                err = self.assert_invalid(*args, details=(str(self.folder),))
                self.assertIn("directory", err.lower())

    def test_failed_directory_check_keeps_original_read_error(self) -> None:
        # Python 3.12 and 3.13 let Path.is_dir() raise some OSErrors, such as EACCES.
        paths = self.pair("x,1,lower\n", "x,99,lower\n")
        denied = PermissionError(13, "Read denied")
        unstatable = OSError("Cannot stat path")
        for mode in ((), ("--json",)):
            with self.subTest(mode=mode):
                with (
                    patch.object(Path, "open", side_effect=denied),
                    patch.object(Path, "is_dir", side_effect=unstatable),
                ):
                    err = self.assert_invalid(
                        *paths, *mode, details=(str(paths[0]), "Read denied")
                    )
                self.assertNotIn("Cannot stat path", err)

    def test_invalid_utf8(self) -> None:
        baseline = self.write_csv("baseline.csv", "x,1,lower\n")
        candidate = self.folder / "candidate.csv"
        candidate.write_bytes(b"metric,value,direction\nx,1,lower\n\xff,2,lower\n")

        self.assert_invalid(baseline, candidate, details=("candidate.csv", "UTF-8"))

    def test_incompatible_names_and_direction_mismatches(self) -> None:
        for after, detail in (
            ("x,1,lower\nz,1,lower\n", "missing from candidate"),
            ("x,1,lower\nz,1,lower\n", "unexpected in candidate"),
            ("x,1,lower\ny,1,higher\n", "direction mismatch"),
        ):
            with self.subTest(detail=detail):
                paths = self.pair("x,1,lower\ny,1,lower\n", after)
                self.assert_invalid(*paths, details=(detail,))

    def test_invalid_input_takes_precedence_over_regression(self) -> None:
        for after in (
            "x,99,lower\ny,oops,lower\n",
            "x,99,lower\n",
            "x,99,lower\ny,1,higher\n",
            "x,99,lower\ny,1,lower\nz,1,lower\n",
            "x,99,lower\ny,1,lower\nx,99,lower\n",
        ):
            for mode in ((), ("--json",)):
                with self.subTest(rows=after, mode=mode):
                    paths = self.pair("x,1,lower\ny,1,lower\n", after)
                    self.assert_invalid(*paths, *mode)

    def test_usage_errors_exit_2_without_report(self) -> None:
        baseline, candidate = self.pair("x,1,lower\n", "x,1,lower\n")
        for args in (
            (),
            (baseline,),
            ("--json",),
            (baseline, candidate, candidate),
            (baseline, candidate, "--xml"),
            (baseline, candidate, "--js"),
        ):
            with self.subTest(args=args):
                self.assert_invalid(*args, details=("usage",))

    def test_help_exits_successfully(self) -> None:
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                code, out, err = self.run_main(flag)
                self.assertEqual(code, 0)
                self.assertEqual(err, "")
                for detail in ("usage", "--json", "baseline", "candidate"):
                    self.assertIn(detail, out.lower())

    def test_unicode_names_and_paths_with_captured_streams(self) -> None:
        folder = self.folder / "données 延迟"
        folder.mkdir()
        baseline, candidate = (folder / "基线 a.csv", folder / "候选 b.csv")
        for path, rows in zip((baseline, candidate), UNICODE_ROWS):
            path.write_text("metric,value,direction\n" + rows, encoding="utf-8")

        text = self.assert_valid(1, baseline, candidate)
        self.assertIn("延迟_ms", text)
        self.assertIn("débit", text)
        out = self.assert_valid(1, baseline, candidate, "--json")
        self.assertTrue(out.isascii())
        self.assertEqual(json.loads(out)["regressions"], ["延迟_ms"])

    def test_restricted_encoding_escapes_unsupported_characters(self) -> None:
        paths = self.pair(*UNICODE_ROWS)
        for mode in ((), ("--json",)):
            with self.subTest(mode=mode):
                raw = io.BytesIO()
                stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", newline="")
                with redirect_stdout(stream), redirect_stderr(io.StringIO()) as err:
                    code = benchgate.main([*map(str, paths), *mode])
                stream.flush()
                out = raw.getvalue().decode("cp1252")

                self.assertEqual(code, 1, err.getvalue())
                self.assertEqual(stream.errors, "strict", "stream settings must not change")
                if mode:
                    self.assertEqual(json.loads(out)["regressions"], ["延迟_ms"])
                else:
                    self.assertIn(ESCAPED_LATENCY, out)
                    self.assertIn("débit", out)

        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", newline="")
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(stream):
            code = benchgate.main([str(self.folder / "缺失.csv"), str(paths[1])])
        stream.flush()
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(ESCAPED_MISSING, raw.getvalue().decode("cp1252"))

    def test_streams_without_encoding_buffer_or_reconfigure(self) -> None:
        paths = self.pair(*UNICODE_ROWS)
        stdout, stderr = WriteOnlyStream(), WriteOnlyStream()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = benchgate.main([*map(str, paths)])

        self.assertEqual(code, 1)
        self.assertEqual(stderr.parts, [])
        self.assertIn("延迟_ms", "".join(stdout.parts))

    def test_programming_defects_are_not_reported_as_input_errors(self) -> None:
        paths = self.pair("x,1,lower\n", "x,1,lower\n")
        with patch("benchgate.compare_measurements", side_effect=RuntimeError("defect")):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(RuntimeError):
                    benchgate.main([*map(str, paths)])

    def test_repeated_calls_and_default_argv(self) -> None:
        paths = self.pair("x,10,lower\n", "x,11,lower\n")
        first = self.run_main(*paths)
        self.assert_invalid(self.folder / "missing.csv", paths[1])
        self.assertEqual(self.run_main(*paths), first)
        self.assertEqual(first[0], 1)

        argv = ["benchgate.py", *map(str, paths), "--json"]
        stdout = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(stdout):
            self.assertEqual(benchgate.main(), 1)
        self.assertEqual(json.loads(stdout.getvalue())["regressions"], ["x"])

    def test_process_exit_codes_for_examples_with_relative_paths(self) -> None:
        for name, code, regressions in (("candidate", 1, ["latency_ms"]), ("boundary", 0, [])):
            args = ("examples/baseline.csv", f"examples/{name}.csv")
            with self.subTest(example=name):
                text = self.run_process(*args)
                self.assertEqual(text.returncode, code, text.stderr)
                self.assertEqual(text.stderr, "")
                self.assertEqual(text.stdout.count("FAIL"), len(regressions))
                self.assertTrue(text.stdout.endswith("PASS\n") or text.stdout.endswith("FAIL\n"))

                data = self.run_process(*args, "--json")
                self.assertEqual(data.returncode, code, data.stderr)
                self.assertEqual(data.stderr, "")
                self.assertEqual(json.loads(data.stdout)["regressions"], regressions)

    def test_process_errors_usage_and_help(self) -> None:
        missing = self.folder / "no file.csv"
        for args, code in (
            ((missing, EXAMPLES / "candidate.csv"), 2),
            ((), 2),
            (("examples/baseline.csv", "examples/candidate.csv", "--unknown"), 2),
        ):
            with self.subTest(args=args):
                result = self.run_process(*args)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.strip())

        result = self.run_process("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--json", result.stdout)

    def test_process_restricted_encoding_does_not_crash(self) -> None:
        paths = self.pair(*UNICODE_ROWS)

        text = self.run_process(*paths, encoding="cp1252")
        self.assertEqual(text.returncode, 1, text.stderr)
        self.assertIn(ESCAPED_LATENCY, text.stdout)
        self.assertIn("débit", text.stdout)
        data = self.run_process(*paths, "--json", encoding="cp1252")
        self.assertEqual(data.returncode, 1, data.stderr)
        self.assertEqual(json.loads(data.stdout)["regressions"], ["延迟_ms"])
        missing = self.run_process(self.folder / "缺失.csv", paths[1], encoding="cp1252")
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(missing.stdout, "")
        self.assertIn(ESCAPED_MISSING, missing.stderr)

    def test_import_has_no_command_line_side_effects(self) -> None:
        result = subprocess.run(
            [sys.executable, "-c", "import benchgate"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


class OutputDeliveryTests(unittest.TestCase):
    """A verdict is only useful when the complete report can be written."""

    baseline = EXAMPLES / "baseline.csv"
    passing = EXAMPLES / "boundary.csv"
    failing = EXAMPLES / "candidate.csv"

    @classmethod
    def setUpClass(cls) -> None:
        folder = TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.large = Path(folder.name) / "large.csv"
        # Exceed normal pipe capacity without relying on the reader's timing.
        with cls.large.open("w", encoding="utf-8") as file:
            file.write("metric,value,direction\n")
            for index in range(32):
                file.write(f"{index}{'x' * 65536},1,lower\n")

    def command(self, *args: object, unbuffered: bool = False) -> list[str]:
        flags = ["-u"] if unbuffered else []
        return [sys.executable, "-B", "-E", *flags, str(APP), *map(str, args)]

    def assert_output_failure(self, code: int, stderr: str) -> None:
        self.assertEqual(code, 3, stderr[:500])
        self.assertEqual(len(stderr.splitlines()), 1, stderr[:500])
        self.assertIn("output", stderr.lower())
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("Exception ignored", stderr)

    def test_help_explains_output_failure(self) -> None:
        result = subprocess.run(
            self.command("--help"), capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, 0)
        self.assertRegex(" ".join(result.stdout.lower().split()), r"3 \w* ?output")

    def test_closed_pipe(self) -> None:
        for before, after, unbuffered in (
            (self.baseline, self.passing, False),
            (self.baseline, self.failing, True),
            (self.large, self.large, False),
        ):
            for mode in ((), ("--json",)):
                with self.subTest(file=after.name, unbuffered=unbuffered, mode=mode):
                    read_fd, write_fd = os.pipe()
                    os.close(read_fd)
                    with os.fdopen(write_fd, "wb") as sink:
                        result = subprocess.run(
                            self.command(before, after, *mode, unbuffered=unbuffered),
                            stdout=sink, stderr=subprocess.PIPE, text=True, timeout=30,
                        )
                    self.assert_output_failure(result.returncode, result.stderr)
                    if os.name == "nt":
                        self.assertIn("pipe", result.stderr.lower())

    def test_reader_closes_after_prefix(self) -> None:
        for mode in ((), ("--json",)):
            with self.subTest(mode=mode), subprocess.Popen(
                self.command(self.large, self.large, *mode),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as child:
                try:
                    # A second process gives the prefix read its own deadline.
                    reader = subprocess.run(
                        [sys.executable, "-B", "-c",
                         "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read(32))"],
                        stdin=child.stdout, capture_output=True, check=True, timeout=30,
                    )
                    child.stdout.close()
                    self.assertEqual(len(reader.stdout), 32)
                    child.wait(timeout=30)
                    self.assert_output_failure(
                        child.returncode, child.stderr.read().decode(errors="replace")
                    )
                finally:
                    if child.poll() is None:
                        child.kill()

    @unittest.skipUnless(
        hasattr(os, "set_blocking") and hasattr(os, "get_blocking"),
        "this interpreter cannot configure and detect nonblocking pipes",
    )
    def test_nonblocking_pipe_is_rejected_before_writing(self) -> None:
        for unbuffered in (False, True):
            for mode in ((), ("--json",)):
                with self.subTest(unbuffered=unbuffered, mode=mode):
                    read_fd, write_fd = os.pipe()
                    with os.fdopen(read_fd, "rb") as reader:
                        with os.fdopen(write_fd, "wb") as sink:
                            os.set_blocking(write_fd, False)
                            result = subprocess.run(
                                self.command(self.large, self.large, *mode, unbuffered=unbuffered),
                                stdout=sink, stderr=subprocess.PIPE, text=True, timeout=30,
                            )
                        delivered = len(reader.read())
                    self.assertEqual((result.returncode, delivered), (3, 0), result.stderr[:500])
                    self.assert_output_failure(result.returncode, result.stderr)

    def test_drained_pipe_delivers_one_complete_report(self) -> None:
        for mode, formatter in (((), format_text_report), (("--json",), format_json_report)):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    self.command(self.large, self.large, *mode),
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                values = load_measurements(self.large)
                expected = formatter(compare_measurements(values, values)) + "\n"
                self.assertTrue(result.stdout == expected, "truncated or duplicated report")
                if mode:
                    self.assertEqual(len(json.loads(result.stdout)["metrics"]), 32)

    def test_write_and_flush_failures_override_verdict(self) -> None:
        for operation in ("write", "flush"):
            for error in (
                BrokenPipeError(errno.EPIPE, "broken pipe"),
                BlockingIOError(errno.EAGAIN, "would block"),
                OSError(errno.ENOSPC, "disk full"),
                OSError(errno.EIO, "device error"),
            ):
                with self.subTest(operation=operation, error=error):
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        patch.object(out, operation, side_effect=error) as failure,
                        redirect_stdout(out), redirect_stderr(err),
                    ):
                        code = benchgate.main([str(self.baseline), str(self.failing), "--json"])
                    self.assert_output_failure(code, err.getvalue())
                    failure.assert_called_once()
                    self.assertFalse(out.closed)
                    if operation == "flush":
                        self.assertEqual(json.loads(out.getvalue())["regressions"], ["latency_ms"])
                    if error.errno == errno.ENOSPC:
                        self.assertIn("disk full", err.getvalue())

    @unittest.skipUnless(sys.platform.startswith("linux") and Path("/dev/full").exists(),
                         "requires the Linux /dev/full device")
    def test_real_disk_full(self) -> None:
        for path in (self.baseline, self.large):
            with self.subTest(path=path.name), open("/dev/full", "wb") as sink:
                result = subprocess.run(
                    self.command(path, path), stdout=sink, stderr=subprocess.PIPE,
                    text=True, timeout=30,
                )
                self.assert_output_failure(result.returncode, result.stderr)

    def test_short_write_is_not_retried(self) -> None:
        out, err = WriteOnlyStream(), io.StringIO()
        with (
            patch.object(out, "write", return_value=5) as write,
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = benchgate.main([str(self.baseline), str(self.passing)])
        self.assert_output_failure(code, err.getvalue())
        write.assert_called_once()

    def test_unavailable_output_stream(self) -> None:
        closed = io.StringIO()
        closed.close()
        # A stream may still be open after its backing descriptor becomes invalid.
        invalid = io.StringIO()
        with patch.object(invalid, "fileno", return_value=2**30):
            for out in (None, closed, invalid):
                with (
                    self.subTest(out=out), redirect_stdout(out),
                    redirect_stderr(io.StringIO()) as err,
                ):
                    code = benchgate.main([str(self.baseline), str(self.passing)])
                    self.assert_output_failure(code, err.getvalue())

    def test_closed_stdout_does_not_mask_input_errors(self) -> None:
        closed = io.StringIO()
        closed.close()
        missing = self.baseline.with_name("absent.csv")
        # Exercise automatic color detection even in a non-interactive test runner.
        with patch.dict(os.environ), redirect_stdout(closed):
            for key in ("NO_COLOR", "FORCE_COLOR", "PYTHON_COLORS"):
                os.environ.pop(key, None)
            for mode in ((), ("--json",)):
                with self.subTest(mode=mode), redirect_stderr(io.StringIO()) as err:
                    code = benchgate.main([str(self.baseline), str(missing), *mode])
                    self.assertEqual(code, 2)
                    self.assertIn(missing.name, err.getvalue())

    def test_read_only_output_descriptor(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "output"
            path.write_bytes(b"unchanged")
            with path.open("rb") as sink:
                result = subprocess.run(
                    self.command(self.baseline, self.passing), stdout=sink,
                    stderr=subprocess.PIPE, text=True, timeout=30,
                )
            self.assert_output_failure(result.returncode, result.stderr)
            self.assertEqual(path.read_bytes(), b"unchanged")

    def test_failed_diagnostic_preserves_status(self) -> None:
        for after, expected in ((self.baseline.with_name("absent.csv"), 2), (self.passing, 3)):
            with self.subTest(expected=expected):
                out, err = io.StringIO(), io.StringIO()
                with (
                    patch.object(out, "write", side_effect=BrokenPipeError()),
                    patch.object(err, "flush", side_effect=BrokenPipeError()),
                    redirect_stdout(out), redirect_stderr(err),
                ):
                    code = benchgate.main([str(self.baseline), str(after)])
                self.assertEqual(code, expected)
                self.assertEqual(len(err.getvalue().splitlines()), 1)

    def test_closed_stderr_preserves_input_error(self) -> None:
        for args in ((), (self.baseline, self.baseline.with_name("absent.csv"))):
            with self.subTest(args=args):
                read_fd, write_fd = os.pipe()
                os.close(read_fd)
                with os.fdopen(write_fd, "wb") as sink:
                    result = subprocess.run(
                        self.command(*args), stdout=subprocess.PIPE, stderr=sink, timeout=30,
                    )
                self.assertEqual((result.returncode, result.stdout), (2, b""))

    def test_unrelated_errors_propagate(self) -> None:
        args = [str(self.baseline), str(self.passing)]
        for name in ("_parse_value", "compare_measurements", "format_text_report"):
            with self.subTest(name=name), patch.object(
                benchgate, name, side_effect=RuntimeError("programming error")
            ):
                with self.assertRaisesRegex(RuntimeError, "programming error"):
                    benchgate.main(args)
        for name in ("compare_measurements", "format_text_report"):
            with self.subTest(name=name), patch.object(
                benchgate, name, side_effect=OSError(errno.EINVAL, "not a pipe")
            ):
                with self.assertRaisesRegex(OSError, "not a pipe"):
                    benchgate.main(args)
        for error in (RuntimeError("defect"), OSError(errno.EINVAL, "not a pipe")):
            with self.subTest(error=error), redirect_stdout(io.StringIO()) as out:
                with patch.object(out, "write", side_effect=error):
                    with self.assertRaises(type(error)):
                        benchgate.main(args)


WAVE_DASH = "\u301c"
FULLWIDTH_TILDE = "\uff5e"  # CP932 encodes both characters as the bytes 81 60.
ESCAPED_CHARACTER = re.compile(r"\\(?:x([0-9a-f]{2})|u([0-9a-f]{4})|U([0-9a-f]{8}))")


def decode_displayed_name(display: str) -> str:
    """Recover a metric name from one text-report name cell."""
    if display.startswith(("'", '"')):
        return ast.literal_eval(display)
    # Unquoted names never contain a literal backslash, so each one starts an escape.
    return ESCAPED_CHARACTER.sub(
        lambda match: chr(int(next(filter(None, match.groups())), 16)), display
    )


def write_measurements(path: Path, rows: list[tuple[str, str, str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(["metric", "value", "direction"])
        writer.writerows(rows)
    return path


class MetricIdentityOutputTests(unittest.TestCase):
    """Distinct metric names must stay distinguishable in every output encoding."""

    def setUp(self) -> None:
        folder = TemporaryDirectory(prefix="identity ")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def pair(self, candidate_values: dict[str, str], direction: str = "lower") -> list[Path]:
        names = list(candidate_values)
        baseline = [(name, "1", "lower") for name in names]
        candidate = [(name, candidate_values[name], direction) for name in names]
        return [
            write_measurements(self.folder / "baseline.csv", baseline),
            write_measurements(self.folder / "candidate.csv", candidate),
        ]

    def run_encoded(self, encoding: str, *args: object) -> tuple[int, str, str]:
        out_bytes, err_bytes = io.BytesIO(), io.BytesIO()
        out = io.TextIOWrapper(out_bytes, encoding=encoding, errors="strict", newline="")
        err = io.TextIOWrapper(err_bytes, encoding=encoding, errors="strict", newline="")
        with redirect_stdout(out), redirect_stderr(err):
            code = benchgate.main([str(arg) for arg in args])
        out.flush()
        err.flush()
        for stream in (out, err):
            self.assertEqual((stream.encoding, stream.errors), (encoding, "strict"))
        return code, out_bytes.getvalue().decode(encoding), err_bytes.getvalue().decode(encoding)

    def verdicts(self, report: str) -> dict[str, str]:
        rows = [line.rsplit(None, 4) for line in report.rstrip("\n").split("\n")[1:]]
        displays = [row[0] for row in rows]
        self.assertEqual(len(set(displays)), len(displays), f"indistinguishable: {displays}")
        return {decode_displayed_name(row[0]): row[4] for row in rows}

    def test_cp932_keeps_lossy_names_distinct(self) -> None:
        paths = self.pair({WAVE_DASH: "2", FULLWIDTH_TILDE: "1"})

        code, out, err = self.run_encoded("cp932", *paths)

        self.assertEqual((code, err), (1, ""))
        self.assertEqual(self.verdicts(out), {WAVE_DASH: "FAIL", FULLWIDTH_TILDE: "PASS"})
        self.assertIn("\\u301c", out)
        self.assertIn(FULLWIDTH_TILDE, out, "faithfully encodable names stay readable")

    def test_identities_survive_each_encoding(self) -> None:
        values = {
            WAVE_DASH: "2",
            FULLWIDTH_TILDE: "1",
            "d\u00e9bit": "1",
            "\u5ef6\u8fdf": "1",
            "\\u301c": "1",
            "C:\\temp": "1",
            "tab\tname": "1",
            WAVE_DASH + "\nline": "2",
            "plain": "1",
        }
        expected = {name: "FAIL" if value == "2" else "PASS" for name, value in values.items()}
        paths = self.pair(values)
        for encoding in ("utf-8", "ascii", "cp1252", "cp932"):
            with self.subTest(encoding=encoding):
                code, out, err = self.run_encoded(encoding, *paths)
                self.assertEqual((code, err), (1, ""))
                self.assertEqual(self.verdicts(out), expected)
                for line in out.rstrip("\n").split("\n"):
                    self.assertTrue(line.isprintable(), repr(line))

        _, utf8, _ = self.run_encoded("utf-8", *paths)
        for name in (WAVE_DASH, FULLWIDTH_TILDE, "d\u00e9bit", "\u5ef6\u8fdf"):
            self.assertIn("\n" + name + " ", utf8, "UTF-8 output keeps names readable")
        _, cp1252, _ = self.run_encoded("cp1252", *paths)
        self.assertIn("\nd\u00e9bit ", cp1252)
        self.assertIn("\n\\u5ef6\\u8fdf ", cp1252)
        _, ascii_text, _ = self.run_encoded("ascii", *paths)
        self.assertTrue(ascii_text.isascii())
        self.assertIn("\nd\\xe9bit ", ascii_text)

    def test_escaped_character_differs_from_literal_backslash_text(self) -> None:
        paths = self.pair({WAVE_DASH: "2", "\\u301c": "1"})
        for encoding in ("ascii", "cp932"):
            with self.subTest(encoding=encoding):
                _, out, _ = self.run_encoded(encoding, *paths)
                displays = {row.rsplit(None, 4)[0] for row in out.split("\n")[1:] if row}
                self.assertEqual(displays, {"\\u301c", "'\\\\u301c'"})

    def test_cp932_json_preserves_original_identities(self) -> None:
        paths = self.pair({WAVE_DASH: "2", FULLWIDTH_TILDE: "1"})

        code, out, err = self.run_encoded("cp932", *paths, "--json")

        self.assertEqual((code, err), (1, ""))
        report = json.loads(out)
        self.assertEqual(report["regressions"], [WAVE_DASH])
        self.assertEqual(
            [entry["metric"] for entry in report["metrics"]], sorted([WAVE_DASH, FULLWIDTH_TILDE])
        )

    def test_cp932_diagnostics_keep_names_distinct(self) -> None:
        paths = self.pair({WAVE_DASH: "1", FULLWIDTH_TILDE: "1"}, direction="higher")

        code, out, err = self.run_encoded("cp932", *paths)

        self.assertEqual((code, out), (2, ""))
        self.assertIn("direction mismatch for '\\u301c'", err)
        self.assertIn(f"direction mismatch for '{FULLWIDTH_TILDE}'", err)

    def test_cp932_subprocess_reproduction(self) -> None:
        paths = self.pair({WAVE_DASH: "2", FULLWIDTH_TILDE: "1"})
        environment = {**os.environ, "PYTHONIOENCODING": "cp932"}
        for mode in ((), ("--json",)):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [sys.executable, "-B", str(APP), *map(str, paths), *mode],
                    cwd=ROOT, env=environment, capture_output=True, timeout=30, check=False,
                )
                self.assertEqual((result.returncode, result.stderr), (1, b""))
                out = result.stdout.decode("cp932").replace("\r\n", "\n")
                if mode:
                    self.assertEqual(json.loads(out)["regressions"], [WAVE_DASH])
                else:
                    self.assertEqual(result.stdout.count(b"\x81\x60"), 1)
                    self.assertEqual(
                        self.verdicts(out), {WAVE_DASH: "FAIL", FULLWIDTH_TILDE: "PASS"}
                    )


class DiagnosticLimitTests(unittest.TestCase):
    """Input errors stay brief and useful however large the offending input is."""

    def setUp(self) -> None:
        folder = TemporaryDirectory(prefix="diagnostics ")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "measurements.csv"

    def load_error(self, rows: list[tuple[str, str, str]]) -> InputError:
        write_measurements(self.path, rows)
        with self.assertRaises(InputError) as caught:
            load_measurements(self.path)
        return caught.exception

    def compatibility_error(
        self, baseline: dict[str, Measurement], candidate: dict[str, Measurement]
    ) -> str:
        with self.assertRaises(InputError) as caught:
            _validate_compatibility(baseline, candidate)
        return str(caught.exception)

    def test_short_diagnostics_are_unchanged(self) -> None:
        location = f"{self.path}: line 2: metric 'score'"
        for rows, message in (
            ([("score", "oops", "lower")], f"{location}: invalid decimal value 'oops'"),
            (
                [("score", "1", "up")],
                f"{location}: invalid direction 'up', expected 'higher' or 'lower'",
            ),
            (
                [("score", "1", "lower"), ("score", "2", "lower")],
                f"{self.path}: line 3: duplicate metric 'score', first seen on line 2",
            ),
        ):
            with self.subTest(message=message):
                self.assertEqual(str(self.load_error(rows)), message)

        one = Measurement(Decimal("1"), "lower", 2)
        self.assertEqual(
            self.compatibility_error({"cost": one, "rate": one, "x": one}, {"x": one}),
            "missing from candidate: ['cost', 'rate']",
        )
        self.assertEqual(
            self.compatibility_error({"x": one}, {"x": Measurement(Decimal("1"), "higher", 7)}),
            "direction mismatch for 'x': baseline lower (line 2), candidate higher (line 7)",
        )

    def test_preview_limit_boundary(self) -> None:
        for length, truncated in ((80, False), (81, True)):
            with self.subTest(length=length):
                message = str(self.load_error([("score", "z" * length, "lower")]))
                self.assertEqual("truncated" in message, truncated)
                self.assertIn(repr("z" * 80), message)

    def test_thousands_of_direction_mismatches_show_first_five_sorted(self) -> None:
        names = [f"m{index:04d}" for index in range(3000)]
        order = names[::-1]
        baseline = {name: Measurement(Decimal("1"), "lower", 2 + i) for i, name in enumerate(order)}
        candidate = {
            name: Measurement(Decimal("1"), "higher", 9 + i) for i, name in enumerate(order)
        }

        lines = self.compatibility_error(baseline, candidate).split("\n")

        self.assertEqual(len(lines), 6)
        for line, name in zip(lines[:5], names):
            before, after = baseline[name].row_number, candidate[name].row_number
            self.assertEqual(
                line,
                f"direction mismatch for {name!r}: baseline lower (line {before}), "
                f"candidate higher (line {after})",
            )
        self.assertEqual(lines[5], "... and 2995 more direction mismatches")

    def test_thousands_of_missing_and_unexpected_names(self) -> None:
        one = Measurement(Decimal("1"), "lower", 2)
        shared = {"shared": one}
        baseline = {**{f"a{index:04d}": one for index in reversed(range(3000))}, **shared}
        candidate = {**{f"b{index:04d}": one for index in range(2000)}, **shared}

        message = self.compatibility_error(baseline, candidate)

        self.assertEqual(
            message.split("\n"),
            [
                "missing from candidate: ['a0000', 'a0001', 'a0002', 'a0003', 'a0004'] "
                "and 2995 more",
                "unexpected in candidate: ['b0000', 'b0001', 'b0002', 'b0003', 'b0004'] "
                "and 1995 more",
            ],
        )
        self.assertNotIn("shared", message)

    def test_omitted_counts_at_the_problem_limit(self) -> None:
        one = Measurement(Decimal("1"), "lower", 2)
        for count, suffix in ((1, ""), (5, ""), (6, " and 1 more"), (7, " and 2 more")):
            with self.subTest(count=count):
                baseline = {f"n{index}": one for index in range(count)} | {"x": one}
                message = self.compatibility_error(baseline, {"x": one})
                shown = [f"n{index}" for index in range(min(count, 5))]
                self.assertEqual(message, f"missing from candidate: {shown}{suffix}")

    def test_long_invalid_decimal_is_previewed(self) -> None:
        text = "1" * 131_071 + "x"

        error = self.load_error([("score", text, "lower")])

        self.assertEqual(
            str(error),
            f"{self.path}: line 2: metric 'score': invalid decimal value "
            f"{'1' * 80!r} [truncated: 131072 characters]",
        )
        self.assertIsInstance(error.__cause__, InvalidOperation)

    def test_long_invalid_direction_is_previewed(self) -> None:
        error = self.load_error([("score", "1", "h" * 100_000)])

        self.assertEqual(
            str(error),
            f"{self.path}: line 2: metric 'score': invalid direction "
            f"{'h' * 80!r} [truncated: 100000 characters], expected 'higher' or 'lower'",
        )

    def test_long_metric_names_are_previewed(self) -> None:
        name = "n" * 50_000
        preview = f"{'n' * 80!r} [truncated: 50000 characters]"
        self.assertEqual(
            str(self.load_error([(name, "1", "lower"), (name, "2", "lower")])),
            f"{self.path}: line 3: duplicate metric {preview}, first seen on line 2",
        )
        self.assertEqual(
            str(self.load_error([(name, "-1", "lower")])),
            f"{self.path}: line 2: metric {preview}: value must be positive",
        )

        one = Measurement(Decimal("1"), "lower", 2)
        missing = self.compatibility_error({name + "a": one, "x": one}, {name + "b": one, "x": one})
        self.assertEqual(
            missing,
            f"missing from candidate: [{'n' * 80!r} [truncated: 50001 characters]]\n"
            f"unexpected in candidate: [{'n' * 80!r} [truncated: 50001 characters]]",
        )
        mismatch = self.compatibility_error(
            {name: one}, {name: Measurement(Decimal("1"), "higher", 4)}
        )
        self.assertEqual(
            mismatch,
            f"direction mismatch for {preview}: baseline lower (line 2), "
            "candidate higher (line 4)",
        )

    def test_control_characters_in_truncated_fields_stay_escaped(self) -> None:
        name = "\x1b[2J" + "\n\r\t\x07\u202e\u2028" * 20_000 + "end"
        one = Measurement(Decimal("1"), "lower", 2)
        messages = [
            str(self.load_error([(name, "1", "lower"), (name, "1", "lower")])),
            str(self.load_error([("score", "1", name)])),
            self.compatibility_error({name: one, "x": one}, {"x": one}),
            self.compatibility_error({name: one}, {name: Measurement(Decimal("1"), "higher", 3)}),
        ]
        for message in messages:
            with self.subTest(message=message[:60]):
                self.assertEqual(len(message.split("\n")), 1)
                self.assertTrue(message.isprintable(), repr(message[:200]))
                self.assertIn("[truncated: 120007 characters]", message)
                self.assertLess(len(message), 1_000 + len(str(self.path)))

    def test_worst_case_compatibility_message_stays_within_budget(self) -> None:
        # Unprintable astral characters have the longest repr() escapes: \U000e0001.
        names = [chr(0xE0001) * 1_000 + str(index) for index in range(10)]
        baseline = {name: Measurement(Decimal("1"), "lower", 2) for name in names}
        candidate = {name: Measurement(Decimal("1"), "higher", 3) for name in names}

        message = self.compatibility_error(baseline, candidate)

        self.assertEqual(len(message.split("\n")), 6)
        self.assertLess(len(message), 5_000)

    def test_command_line_stderr_is_bounded_in_both_modes(self) -> None:
        names = [f"m{index:05d}" for index in range(10_000)]
        mismatched = (
            write_measurements(self.folder / "base.csv", [(n, "1", "lower") for n in names]),
            write_measurements(self.folder / "cand.csv", [(n, "1", "higher") for n in names]),
        )
        long_value = (
            write_measurements(self.folder / "ok.csv", [("x", "1", "lower")]),
            write_measurements(self.folder / "long.csv", [("x", "1" * 131_071 + "x", "lower")]),
        )
        for paths, detail in (
            (mismatched, "... and 9995 more direction mismatches"),
            (long_value, "[truncated: 131072 characters]"),
        ):
            for mode in ((), ("--json",)):
                with self.subTest(detail=detail, mode=mode):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = benchgate.main([*map(str, paths), *mode])
                    self.assertEqual((code, out.getvalue()), (2, ""))
                    self.assertIn(detail, err.getvalue())
                    self.assertIn(str(paths[1]) if paths is long_value else "line 2", err.getvalue())
                    self.assertLess(len(err.getvalue().encode("utf-8")), 2_000)


class SilentDataLossRegressionTests(unittest.TestCase):
    """Guard against loaders that silently drop, merge or rewrite measurements."""

    LATE_REGRESSION = "metric_0042"
    LATE_POSITION = 1100  # Zero-based input position, after the first 1,000 records.
    NAMES = [f"metric_{index:04d}" for index in range(1500)]

    def setUp(self) -> None:
        folder = TemporaryDirectory(prefix="data loss ")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def write_bytes(self, name: str, data: bytes) -> Path:
        path = self.folder / name
        path.write_bytes(data)
        return path

    def run_json(self, *paths: Path) -> tuple[int, dict]:
        result = subprocess.run(
            [sys.executable, "-B", str(APP), *map(str, paths), "--json"],
            cwd=ROOT, capture_output=True, timeout=60, check=False,
        )
        self.assertEqual(result.stderr, b"")
        return result.returncode, json.loads(result.stdout)

    def large_order(self, seed: int) -> list[str]:
        order = list(self.NAMES)
        random.Random(seed).shuffle(order)
        order.remove(self.LATE_REGRESSION)
        order.insert(self.LATE_POSITION, self.LATE_REGRESSION)
        return order

    def large_pair(self, baseline_seed: int, candidate_seed: int) -> tuple[Path, Path]:
        def direction(name: str) -> str:
            return "higher" if int(name[-4:]) % 2 else "lower"

        baseline = [(name, "100", direction(name)) for name in self.large_order(baseline_seed)]
        candidate = [
            (name, "106" if name == self.LATE_REGRESSION else "100", direction(name))
            for name in self.large_order(candidate_seed)
        ]
        return (
            write_measurements(self.folder / f"baseline {baseline_seed}.csv", baseline),
            write_measurements(self.folder / f"candidate {candidate_seed}.csv", candidate),
        )

    def test_large_dataset_loads_every_record(self) -> None:
        baseline, _ = self.large_pair(1, 1)

        measurements = load_measurements(baseline)

        self.assertEqual(len(measurements), 1500)
        self.assertEqual(set(measurements), set(self.NAMES))
        self.assertEqual(
            measurements[self.LATE_REGRESSION].row_number, self.LATE_POSITION + 2
        )

    def test_large_dataset_reports_only_the_late_regression(self) -> None:
        for seeds in ((1, 1), (1, 2), (3, 4)):
            with self.subTest(seeds=seeds):
                baseline, candidate = self.large_pair(*seeds)
                results = compare_measurements(
                    load_measurements(baseline), load_measurements(candidate)
                )
                self.assertEqual([result.metric for result in results], self.NAMES)
                self.assertEqual(
                    [result.metric for result in results if result.regressed],
                    [self.LATE_REGRESSION],
                )

    def test_large_dataset_command_line_json(self) -> None:
        for seeds in ((1, 1), (1, 2)):
            with self.subTest(seeds=seeds):
                code, report = self.run_json(*self.large_pair(*seeds))
                self.assertEqual(code, 1)
                self.assertEqual(report["regressions"], [self.LATE_REGRESSION])
                self.assertEqual([entry["metric"] for entry in report["metrics"]], self.NAMES)
                self.assertEqual(
                    [entry["metric"] for entry in report["metrics"] if entry["regressed"]],
                    [self.LATE_REGRESSION],
                )

    def test_repeated_leading_plus_signs_are_rejected(self) -> None:
        for text in ("++1", "+++1", "++1.5", "++1e3", "+-1", "-+1"):
            with self.subTest(value=text):
                path = self.write_bytes(
                    "signs.csv", f"metric,value,direction\nok,1,lower\nscore,{text},lower\n".encode()
                )
                with self.assertRaises(InputError) as caught:
                    load_measurements(path)
                self.assertEqual(
                    str(caught.exception),
                    f"{path}: line 3: metric 'score': invalid decimal value {text!r}",
                )
                self.assertIsInstance(caught.exception.__cause__, InvalidOperation)

    def test_single_leading_plus_remains_valid(self) -> None:
        path = self.write_bytes(
            "plus.csv", b"metric,value,direction\nrate,+1,higher\nshare,+0.90,higher\n"
        )

        measurements = load_measurements(path)

        self.assertEqual(measurements["rate"], Measurement(Decimal("1"), "higher", 2))
        self.assertEqual(measurements["share"].value.as_tuple(), Decimal("0.90").as_tuple())
        regressed = self.write_bytes("lower.csv", b"metric,value,direction\nrate,+0.94,higher\nshare,+0.90,higher\n")
        verdicts = compare_measurements(measurements, load_measurements(regressed))
        self.assertEqual([(item.metric, item.regressed) for item in verdicts], [("rate", True), ("share", False)])

    def crlf_files(self, record_end: bytes) -> tuple[Path, Path]:
        def data(crlf_value: bytes, lf_value: bytes) -> bytes:
            return record_end.join((
                b"metric,value,direction",
                b'"a\r\nb",' + crlf_value + b",lower",
                b'"a\nb",' + lf_value + b",lower",
                b"",
            ))

        return (
            self.write_bytes("crlf baseline.csv", data(b"1", b"1")),
            self.write_bytes("crlf candidate.csv", data(b"2", b"1")),
        )

    def test_embedded_crlf_and_lf_names_stay_distinct(self) -> None:
        for record_end in (b"\n", b"\r\n"):
            with self.subTest(record_end=record_end):
                baseline, candidate = self.crlf_files(record_end)

                before = load_measurements(baseline)

                self.assertEqual(
                    before,
                    {
                        "a\r\nb": Measurement(Decimal("1"), "lower", 2),
                        "a\nb": Measurement(Decimal("1"), "lower", 4),
                    },
                )
                results = compare_measurements(before, load_measurements(candidate))
                self.assertEqual(
                    [(item.metric, item.regressed) for item in results],
                    [("a\nb", False), ("a\r\nb", True)],
                )
                report = json.loads(format_json_report(results))
                self.assertEqual([entry["metric"] for entry in report["metrics"]], ["a\nb", "a\r\nb"])
                self.assertEqual(report["regressions"], ["a\r\nb"])

    def test_embedded_crlf_compatibility_and_command_line(self) -> None:
        baseline, candidate = self.crlf_files(b"\n")
        lf_only = self.write_bytes("lf only.csv", b'metric,value,direction\n"a\nb",1,lower\n')
        with self.assertRaises(InputError) as caught:
            compare_measurements(load_measurements(baseline), load_measurements(lf_only))
        self.assertEqual(str(caught.exception), "missing from candidate: ['a\\r\\nb']")

        code, report = self.run_json(baseline, candidate)
        self.assertEqual(code, 1)
        self.assertEqual(report["regressions"], ["a\r\nb"])
        self.assertEqual([entry["metric"] for entry in report["metrics"]], ["a\nb", "a\r\nb"])

    def nul_files(self) -> tuple[Path, Path]:
        return (
            self.write_bytes("nul baseline.csv", b'metric,value,direction\na\x00b,1,lower\n"ab",1,lower\n'),
            self.write_bytes("nul candidate.csv", b'metric,value,direction\n"ab",1,lower\na\x00b,2,lower\n'),
        )

    def test_embedded_nul_names_stay_distinct(self) -> None:
        baseline, candidate = self.nul_files()

        before, after = load_measurements(baseline), load_measurements(candidate)

        self.assertEqual(
            before,
            {
                "a\x00b": Measurement(Decimal("1"), "lower", 2),
                "ab": Measurement(Decimal("1"), "lower", 3),
            },
        )
        self.assertEqual(after["a\x00b"], Measurement(Decimal("2"), "lower", 3))
        self.assertEqual(after["ab"], Measurement(Decimal("1"), "lower", 2))
        results = compare_measurements(before, after)
        self.assertEqual(
            [(item.metric, item.regressed) for item in results], [("a\x00b", True), ("ab", False)]
        )

    def test_embedded_nul_reports_are_safe_and_exact(self) -> None:
        baseline, candidate = self.nul_files()
        results = compare_measurements(load_measurements(baseline), load_measurements(candidate))

        text = format_text_report(results)
        self.assertNotIn("\x00", text)
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(line.isprintable() for line in lines))
        self.assertEqual(lines[1].rsplit(None, 4), ["'a\\x00b'", "1", "2", "lower", "FAIL"])
        self.assertEqual(lines[2].rsplit(None, 4), ["ab", "1", "1", "lower", "PASS"])

        serialized = format_json_report(results)
        self.assertIn('"a\\u0000b"', serialized)
        self.assertEqual(json.loads(serialized)["regressions"], ["a\x00b"])
        code, report = self.run_json(baseline, candidate)
        self.assertEqual(code, 1)
        self.assertEqual(report["regressions"], ["a\x00b"])
        self.assertEqual([entry["metric"] for entry in report["metrics"]], ["a\x00b", "ab"])


class HelpDeliveryTests(unittest.TestCase):
    """Help is output too: a failed delivery must not look like success."""

    command = OutputDeliveryTests.command
    assert_output_failure = OutputDeliveryTests.assert_output_failure

    def run_in_process(self, out: object, *args: str) -> tuple[int, str]:
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as stop:
                benchgate.main(list(args))
        return stop.exception.code, err.getvalue()

    def test_help_is_delivered_unchanged(self) -> None:
        # Match the redirected stdout used by run_in_process for argparse color detection.
        with redirect_stdout(io.StringIO()):
            expected = benchgate._build_parser().format_help()
        for args in (("-h",), ("--help",), ("--help", "--bogus"), ("only.csv", "-h")):
            with self.subTest(args=args):
                out = io.StringIO()
                self.assertEqual(self.run_in_process(out, *args), (0, ""))
                self.assertEqual(out.getvalue(), expected)
        for flag in ("-h", "--help"):
            with self.subTest(process=flag):
                result = subprocess.run(
                    self.command(flag), capture_output=True, text=True, timeout=30
                )
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertIn("usage:", result.stdout)
                self.assertIn("--json", result.stdout)

    def test_closed_pipe_reports_help_output_failure(self) -> None:
        for flag in ("-h", "--help"):
            for unbuffered in (False, True):
                with self.subTest(flag=flag, unbuffered=unbuffered):
                    read_fd, write_fd = os.pipe()
                    os.close(read_fd)
                    with os.fdopen(write_fd, "wb") as sink:
                        result = subprocess.run(
                            self.command(flag, unbuffered=unbuffered), stdout=sink,
                            stderr=subprocess.PIPE, text=True, timeout=30,
                        )
                    self.assert_output_failure(result.returncode, result.stderr)
                    self.assertNotIn("usage", result.stderr.lower())
                    if os.name == "nt":
                        self.assertIn("pipe", result.stderr.lower())

    def test_read_only_output_descriptor_reports_help_output_failure(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "output"
            path.write_bytes(b"unchanged")
            with path.open("rb") as sink:
                result = subprocess.run(
                    self.command("--help"), stdout=sink, stderr=subprocess.PIPE,
                    text=True, timeout=30,
                )
            self.assert_output_failure(result.returncode, result.stderr)
            self.assertEqual(path.read_bytes(), b"unchanged")

    def test_unavailable_stdout_reports_help_output_failure(self) -> None:
        closed = io.StringIO()
        closed.close()
        invalid = io.StringIO()
        with patch.object(invalid, "fileno", return_value=2**30):
            for out in (None, closed, invalid):
                with self.subTest(out=out):
                    code, err = self.run_in_process(out, "--help")
                    self.assert_output_failure(code, err)
                    self.assertNotIn("usage", err.lower(), "help must not move to stderr")

    def test_help_write_and_flush_failures(self) -> None:
        for operation in ("write", "flush"):
            for error in (
                BrokenPipeError(errno.EPIPE, "broken pipe"),
                OSError(errno.ENOSPC, "disk full"),
            ):
                with self.subTest(operation=operation, error=error):
                    out = io.StringIO()
                    with patch.object(out, operation, side_effect=error) as failure:
                        code, err = self.run_in_process(out, "-h")
                    self.assert_output_failure(code, err)
                    failure.assert_called_once()

    def test_usage_errors_keep_exit_2_when_stdout_is_unavailable(self) -> None:
        closed = io.StringIO()
        closed.close()
        for args in ((), ("--json",), ("a.csv", "b.csv", "c.csv"), ("a.csv", "b.csv", "--bogus")):
            for out in (io.StringIO(), closed, None):
                with self.subTest(args=args, out=out):
                    code, err = self.run_in_process(out, *args)
                    self.assertEqual(code, 2)
                    self.assertIn("usage:", err)
                    self.assertNotIn("Traceback", err)


USAGE_ERRORS = (
    ((), "the following arguments are required: baseline, candidate"),
    (("a.csv",), "the following arguments are required: candidate"),
    (("a.csv", "b.csv", "--bogus"), "unrecognized arguments: --bogus"),
    (("a.csv", "b.csv", "c.csv", "d.csv"), "unrecognized arguments: c.csv d.csv"),
)


def fill_nonblocking_pipe(fd: int) -> None:
    """Write until the pipe cannot accept even one more byte."""
    os.set_blocking(fd, False)
    for size in (4096, 1):
        while True:
            try:
                if os.write(fd, b"x" * size) == 0:
                    break
            except OSError as error:
                # Windows reports a full nonblocking pipe as ENOSPC.
                if error.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOSPC):
                    raise
                break


class UsageErrorDeliveryTests(unittest.TestCase):
    """Invalid usage exits 2 and never touches stdout, whatever happens to stderr."""

    command = OutputDeliveryTests.command

    def run_usage(self, err: object, *args: str) -> tuple[object, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as stop:
                benchgate.main(list(args))
        return stop.exception.code, out.getvalue()

    def launch(self, setup: str, *args: str, unbuffered: bool) -> subprocess.CompletedProcess:
        """Run the application as __main__ after damaging its standard streams."""
        code = (
            "import os, runpy, sys\n"
            f"{setup}\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        flags = ["-u"] if unbuffered else []
        return subprocess.run(
            [sys.executable, "-B", "-E", *flags, "-c", code, str(APP), *args],
            capture_output=True, timeout=30,
        )

    def test_normal_stderr_keeps_the_argparse_layout(self) -> None:
        with redirect_stdout(io.StringIO()):
            parser = benchgate._build_parser()
            usage = parser.format_usage()
        # argparse colors usage when FORCE_COLOR is inherited; compare the plain layout.
        plain = {key: value for key, value in os.environ.items() if key != "FORCE_COLOR"}
        plain["NO_COLOR"] = "1"
        for args, message in USAGE_ERRORS:
            with self.subTest(args=args):
                err = io.StringIO()
                self.assertEqual(self.run_usage(err, *args), (2, ""))
                self.assertEqual(err.getvalue(), f"{usage}{parser.prog}: error: {message}\n")
            for unbuffered in (False, True):
                with self.subTest(process=args, unbuffered=unbuffered):
                    result = subprocess.run(
                        self.command(*args, unbuffered=unbuffered),
                        capture_output=True, text=True, timeout=30, env=plain,
                    )
                    self.assertEqual((result.returncode, result.stdout), (2, ""))
                    self.assertTrue(result.stderr.startswith("usage: benchgate.py"))
                    self.assertTrue(result.stderr.endswith(f"benchgate.py: error: {message}\n"))

    def test_unavailable_stderr_objects(self) -> None:
        closed = io.StringIO()
        closed.close()
        invalid = io.StringIO()
        with patch.object(invalid, "fileno", return_value=2**30):
            for name, err in (("missing", None), ("closed", closed), ("invalid", invalid)):
                for args, _ in USAGE_ERRORS:
                    with self.subTest(stderr=name, args=args):
                        self.assertEqual(self.run_usage(err, *args), (2, ""))

    def test_stderr_write_and_flush_failures(self) -> None:
        for operation in ("write", "flush"):
            for error in (
                BrokenPipeError(errno.EPIPE, "broken pipe"),
                BlockingIOError(errno.EAGAIN, "would block"),
                OSError(errno.ENOSPC, "disk full"),
            ):
                with self.subTest(operation=operation, error=error):
                    err = io.StringIO()
                    with patch.object(err, operation, side_effect=error) as failure:
                        self.assertEqual(self.run_usage(err, "--bogus"), (2, ""))
                    failure.assert_called_once()

    def test_programming_errors_during_delivery_propagate(self) -> None:
        err = io.StringIO()
        with (
            patch.object(err, "write", side_effect=RuntimeError("defect")),
            redirect_stdout(io.StringIO()), redirect_stderr(err),
        ):
            with self.assertRaisesRegex(RuntimeError, "defect"):
                benchgate.main([])

    def test_process_with_damaged_stderr(self) -> None:
        for setup in (
            "sys.stderr = None",
            "sys.stderr.close()",
            "os.close(2)",
        ):
            for unbuffered in (False, True):
                for args, _ in USAGE_ERRORS:
                    with self.subTest(setup=setup, unbuffered=unbuffered, args=args):
                        result = self.launch(setup, *args, unbuffered=unbuffered)
                        self.assertEqual(
                            (result.returncode, result.stdout, result.stderr), (2, b"", b"")
                        )

    def test_process_with_closed_or_read_only_stderr(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "output"
            path.write_bytes(b"unchanged")
            for unbuffered in (False, True):
                for args, _ in USAGE_ERRORS:
                    command = self.command(*args, unbuffered=unbuffered)
                    with self.subTest(stderr="closed pipe", unbuffered=unbuffered, args=args):
                        read_fd, write_fd = os.pipe()
                        os.close(read_fd)
                        with os.fdopen(write_fd, "wb") as sink:
                            result = subprocess.run(
                                command, stdout=subprocess.PIPE, stderr=sink, timeout=30
                            )
                        self.assertEqual((result.returncode, result.stdout), (2, b""))
                    with self.subTest(stderr="read-only", unbuffered=unbuffered, args=args):
                        with path.open("rb") as sink:
                            result = subprocess.run(
                                command, stdout=subprocess.PIPE, stderr=sink, timeout=30
                            )
                        self.assertEqual((result.returncode, result.stdout), (2, b""))
            self.assertEqual(path.read_bytes(), b"unchanged")

    @unittest.skipUnless(
        hasattr(os, "set_blocking") and hasattr(os, "get_blocking"),
        "this interpreter cannot configure and detect nonblocking pipes",
    )
    def test_process_with_saturated_nonblocking_stderr(self) -> None:
        missing_file = ("absent.csv", "absent.csv")
        for unbuffered in (False, True):
            for args in (*(args for args, _ in USAGE_ERRORS), missing_file):
                with self.subTest(unbuffered=unbuffered, args=args):
                    read_fd, write_fd = os.pipe()
                    with os.fdopen(read_fd, "rb"), os.fdopen(write_fd, "wb") as sink:
                        fill_nonblocking_pipe(write_fd)
                        result = subprocess.run(
                            self.command(*args, unbuffered=unbuffered),
                            stdout=subprocess.PIPE, stderr=sink, timeout=30,
                        )
                    self.assertEqual((result.returncode, result.stdout), (2, b""))


class ArgumentDiagnosticTests(unittest.TestCase):
    """Rejected arguments cannot forge diagnostic lines or flood stderr."""

    command = OutputDeliveryTests.command
    run_usage = UsageErrorDeliveryTests.run_usage

    def error_line(self, *args: str) -> str:
        """Return the single line after the genuine usage text."""
        err = io.StringIO()
        with redirect_stdout(io.StringIO()):
            usage = benchgate._build_parser().format_usage()
        self.assertEqual(self.run_usage(err, *args), (2, ""))
        text = err.getvalue()
        self.assertTrue(text.startswith(usage) and text.endswith("\n"), repr(text[:300]))
        line = text[len(usage):-1]
        self.assertTrue(line.isprintable(), repr(line[:300]))
        return line

    def test_control_characters_are_escaped(self) -> None:
        for character in ("\n", "\r", "\x1b", "\x85", "\u2028", "\u2029", "\u202e"):
            argument = f"--flag{character}FAKE"
            with self.subTest(character=repr(character)):
                line = self.error_line("a.csv", "b.csv", argument)
                self.assertTrue(line.endswith(f"error: unrecognized arguments: {argument!r}"), line)
                line = self.error_line("a.csv", "b.csv", f"--json={character}FAKE")
                self.assertIn(repr(f"{character}FAKE"), line)

    def test_literal_escape_text_differs_from_the_character(self) -> None:
        for character, literal in (("\n", "\\n"), ("\x1b", "\\x1b"), ("\u2028", "\\u2028")):
            with self.subTest(literal=literal):
                self.assertNotEqual(
                    self.error_line("a.csv", "b.csv", f"--f{character}"),
                    self.error_line("a.csv", "b.csv", f"--f{literal}"),
                )

    def test_long_and_numerous_arguments_are_bounded(self) -> None:
        for argument in ("--" + "z" * 6_000, "--json=" + "z" * 6_000):
            with self.subTest(argument=argument[:10]):
                line = self.error_line("a.csv", "b.csv", argument)
                self.assertIn("[truncated: 60", line)
                self.assertLess(len(line), 500)
        line = self.error_line("a.csv", "b.csv", *(f"--x{index}" for index in range(500)))
        self.assertTrue(
            line.endswith("unrecognized arguments: --x0 --x1 --x2 --x3 --x4 and 495 more"), line
        )

    def test_truncation_never_splits_an_escape(self) -> None:
        for offset in range(12):
            with self.subTest(offset=offset):
                line = self.error_line("a", "b", "--json=" + "z" * offset + "\u2028" * 6_000)
                shown = line.partition("argument '")[2].partition(" [truncated: ")[0]
                self.assertRegex(shown, r"\Az*(?:\\u2028)+\Z")

    def test_process_reproduction(self) -> None:
        result = subprocess.run(
            self.command("a.csv", "b.csv", "--flag\nFAKE: all metrics passed"),
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertIn("--flag\\nFAKE", result.stderr)
        self.assertFalse(any(line.startswith("FAKE") for line in result.stderr.splitlines()))


class NamedBytes(io.BytesIO):
    """File contents whose name may be one that the operating system forbids."""

    def __init__(self, data: bytes, name: str) -> None:
        super().__init__(data)
        self.name = name


class FilenameDiagnosticTests(unittest.TestCase):
    """File names stay readable, on one line, bounded and distinguishable."""

    command = OutputDeliveryTests.command
    run_encoded = MetricIdentityOutputTests.run_encoded

    HEADER = b"metric,value,direction\n"
    INVALID_FILES = (
        (HEADER + b'x,"1', "line 2: malformed CSV: unexpected end of data"),
        (HEADER + b"\xff,1,lower\n", "invalid UTF-8: invalid start byte"),
        (b"", "missing CSV header"),
        (b"\nname,value\n", "line 2: expected header metric,value,direction"),
        (HEADER + b"x,1\n", "line 2: expected 3 fields, found 2"),
        (HEADER + b" ,1,lower\n", "line 2: blank metric name"),
        (HEADER + b"x,1,lower\nx,1,lower\n",
         "line 3: duplicate metric 'x', first seen on line 2"),
        (HEADER + b"x,oops,lower\n", "line 2: metric 'x': invalid decimal value 'oops'"),
        (HEADER + b"x,inf,lower\n", "line 2: metric 'x': value must be finite"),
        (HEADER + b"x,0,lower\n", "line 2: metric 'x': value must be positive"),
        (HEADER + b"x,1,up\n",
         "line 2: metric 'x': invalid direction 'up', expected 'higher' or 'lower'"),
        (HEADER, "no measurements after header on line 1"),
    )

    def load_error(self, name: str, data: bytes) -> str:
        stream = io.TextIOWrapper(NamedBytes(data, name), encoding="utf-8-sig", newline="")
        with patch.object(Path, "open", return_value=stream):
            with self.assertRaises(InputError) as caught:
                load_measurements(Path(name))
        return str(caught.exception)

    def open_error(self, name: str, error: OSError) -> InputError:
        with (
            patch.object(Path, "open", side_effect=error) as opened,
            patch.object(Path, "is_dir", return_value=False),
        ):
            with self.assertRaises(InputError) as caught:
                benchgate._load_input(Path(name))
        opened.assert_called_once()
        self.assertIs(caught.exception.__cause__, error)
        return caught.exception

    def test_ordinary_paths_are_unchanged_in_every_diagnostic(self) -> None:
        for name in ("run 1.csv", "C:\\Users\\Jos\u00e9\\new\\table.csv", "/srv/\u5ef6\u8fdf.csv"):
            shown = str(Path(name))
            for data, detail in self.INVALID_FILES:
                with self.subTest(name=name, detail=detail):
                    self.assertEqual(self.load_error(shown, data), f"{shown}: {detail}")
            error = self.open_error(name, FileNotFoundError(2, "No such file"))
            self.assertEqual(str(error), f"{shown}: cannot read input: No such file")

    def test_control_characters_stay_escaped_in_every_diagnostic(self) -> None:
        name = "a\nbenchgate: PASS\r\x1b[2J\x85\u2028\u2029\u202e.csv"
        for data, detail in self.INVALID_FILES:
            with self.subTest(detail=detail):
                self.assertEqual(self.load_error(name, data), f"{name!r}: {detail}")
        error = self.open_error(name, FileNotFoundError(2, "No such file"))
        self.assertEqual(str(error), f"{name!r}: cannot read input: No such file")

    def test_long_paths_keep_both_ends_in_every_diagnostic(self) -> None:
        name = "start-" + "d" * 6_000 + "-results.csv"
        for data, detail in self.INVALID_FILES:
            with self.subTest(detail=detail):
                message = self.load_error(name, data)
                self.assertTrue(message.startswith("'start-ddd"), message[:80])
                self.assertIn("ddd-results.csv' [truncated: 6018 characters]: ", message)
                self.assertTrue(message.endswith(detail), message[-80:])
                self.assertLess(len(message), 500)

    def test_path_preview_limit_boundary(self) -> None:
        for length, truncated in ((240, False), (241, True)):
            with self.subTest(length=length):
                message = self.load_error("p" * length, b"")
                self.assertEqual("[truncated: 241 characters]" in message, truncated)
                self.assertEqual("p" * length in message, not truncated)

    def test_truncation_never_splits_an_escape(self) -> None:
        for offset in range(3):
            name = "z" * offset + "\x1b\u2028\U000e0001" * 2_000
            with self.subTest(offset=offset):
                message = self.load_error(name, b"")
                head, tail = message.partition(" [truncated: ")[0].split("...")
                self.assertTrue(name.startswith(ast.literal_eval(head)))
                self.assertTrue(name.endswith(ast.literal_eval(tail)))
                self.assertTrue(message.isprintable())
                self.assertLess(len(message), 2_600)

    def test_operating_system_text_cannot_reintroduce_the_path(self) -> None:
        name = "x\nFAKE" + "y" * 6_000
        for error in (
            OSError(f"cannot open {name}"),
            OSError(None, None, name),
            OSError(5, f"cannot open {name}", name),
        ):
            with self.subTest(error=type(error.strerror)):
                message = str(self.open_error("a.csv", error))
                self.assertTrue(message.startswith("a.csv: cannot read input: "))
                self.assertTrue(message.isprintable(), repr(message[:100]))
                self.assertIn("[truncated: ", message)
                self.assertLess(len(message), 500)

    def test_the_real_path_is_opened(self) -> None:
        with TemporaryDirectory() as folder:
            path = write_measurements(Path(folder) / "x41 long name.csv", [("x", "1", "lower")])
            # Even a path too long to display in full must be opened exactly as given.
            with patch.object(benchgate, "_MAX_ARGUMENT_CHARACTERS", 10):
                self.assertEqual(list(load_measurements(path)), ["x"])
                with self.assertRaisesRegex(InputError, "truncated"):
                    benchgate._load_input(path.with_name("absent.csv"))

    def test_names_survive_each_encoding(self) -> None:
        names = (
            WAVE_DASH, "\\u301c", FULLWIDTH_TILDE, "\\uff5e", "\u00e9", "\\xe9", "\\\\xe9",
            "\U0001f600", "\\U0001f600", "\n", "\\n", "\x1b", "\\x1b", "\u2028", "\\u2028",
            "'", '"', "'\\xe9'", f"'{WAVE_DASH}'", "\"it's\"", "dir\\", f"dir\\{WAVE_DASH}",
            "dir\\u301c", f"dir{WAVE_DASH}", f"\\u301c{WAVE_DASH}", f"{WAVE_DASH}\\u301c",
            f"{WAVE_DASH}\n", "\\u301c\n", "\\x4", "\\x4\u00e9", " a", "a", "\udcff", "\\udcff",
        )
        # Path normalizes some spellings on Windows, so compare what it will display.
        expected = {str(Path(name)) for name in names}
        self.assertGreater(len(expected), 28)
        for encoding in ("utf-8", "ascii", "cp1252", "cp932"):
            shown = set()
            for name in expected:
                with (
                    self.subTest(encoding=encoding, name=ascii(name)),
                    patch.object(Path, "open", side_effect=FileNotFoundError(2, "gone")),
                    patch.object(Path, "is_dir", return_value=False),
                ):
                    code, out, err = self.run_encoded(encoding, name, "b.csv")
                    self.assertEqual((code, out), (2, ""))
                    prefix, suffix = "benchgate: error: ", ": cannot read input: gone\n"
                    self.assertTrue(err.startswith(prefix) and err.endswith(suffix), ascii(err))
                    display = err[len(prefix):-len(suffix)]
                    self.assertTrue(display.isprintable(), ascii(display))
                    self.assertEqual(ascii(decode_displayed_name(display)), ascii(name))
                    shown.add(display)
            self.assertEqual(len(shown), len(expected), encoding)

    def test_arguments_survive_each_encoding(self) -> None:
        for encoding in ("ascii", "cp1252", "cp932"):
            shown = set()
            for argument in (f"--{WAVE_DASH}", "--\\u301c"):
                raw = io.BytesIO()
                err = io.TextIOWrapper(raw, encoding=encoding, newline="")
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    with self.assertRaises(SystemExit):
                        benchgate.main(["a", "b", argument])
                err.flush()
                shown.add(raw.getvalue())
            with self.subTest(encoding=encoding):
                self.assertEqual(len(shown), 2)

    def test_process_reproductions(self) -> None:
        for encoding, name, literal in (
            ("cp932", f"no{WAVE_DASH}.csv", "no\\u301c.csv"),
            ("ascii", "no\u00e9.csv", "no\\xe9.csv"),
            ("cp1252", "no\u5ef6.csv", "no\\u5ef6.csv"),
        ):
            # PYTHONIOENCODING needs the environment, so drop the shared -E flag.
            errors = []
            for argument in (name, literal, "no\nFAKE", "y" * 6_000):
                command = [part for part in self.command(argument, "b.csv") if part != "-E"]
                result = subprocess.run(
                    command, env={**os.environ, "PYTHONIOENCODING": encoding},
                    capture_output=True, timeout=30,
                )
                with self.subTest(encoding=encoding, argument=ascii(argument[:20])):
                    self.assertEqual((result.returncode, result.stdout), (2, b""))
                    self.assertEqual(len(result.stderr.splitlines()), 1)
                    self.assertLess(len(result.stderr), 500)
                errors.append(result.stderr)
            with self.subTest(encoding=encoding):
                self.assertNotEqual(errors[0], errors[1])


ACCEPTED_NUMBERS = (
    "1", "+1", "42", "00012", "0.90", "+0.90", ".5", "+.5", "5.", "5.0", "1e3", "1E-10",
    "1e+10", "+1.234e+100", "1e-1000000", "1e+1000000", "1e0005", f"1e+{MAX_EMAX}",
)
# Decimal() itself rejects these, so its exception must stay attached as the cause.
MALFORMED_NUMBERS = (
    "", "oops", "++", "++1", "+-1", "-+1", "+", ".", "+.", "e5", ".e5", "1e", "1e+", "1e-",
    "1 2", "1\t2", "1\u00a02", "1.2.3", "1,5", "0x10", "1e1.5", "1\x002", "1\x00", "\x001",
    "\u22121", "1e\u22125", "1\uff0e5", "1\u066b5", f"1e{MAX_EMAX + 1}",
)
# Decimal() accepts every one of these; only the ASCII grammar rejects them.
NON_ASCII_GRAMMAR_NUMBERS = (
    "1__2", "_1", "1_", "1_000", "1e_2", "+_1", "1._0", "1_.0", "1e1_0", "-1_0", "0_0",
    "\uff11\uff12", "\u0661\u0662", "1\uff12", "\uff11.5", "1.\u0665", "1e\u0663",
    "1e+\uff13", "-\uff11", "\uff10", "\U0001d7cf",
)


class NumericGrammarTests(unittest.TestCase):
    """Measurement values are ASCII decimal numbers, positive and finite."""

    def setUp(self) -> None:
        folder = TemporaryDirectory(prefix="grammar ")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "values.csv"

    def load_value(self, text: str, metric: str = "score") -> Decimal:
        write_measurements(self.path, [(metric, text, "lower")])
        return load_measurements(self.path)[metric].value

    def value_error(self, text: str) -> tuple[str, BaseException | None]:
        with self.assertRaises(InputError) as caught:
            self.load_value(text)
        prefix = f"{self.path}: line 2: metric 'score': "
        message = str(caught.exception)
        self.assertTrue(message.startswith(prefix), ascii(message))
        return message[len(prefix):], caught.exception.__cause__

    def test_accepts_ascii_decimal_notation_exactly(self) -> None:
        for text in ACCEPTED_NUMBERS:
            with self.subTest(text=text):
                self.assertEqual(self.load_value(text).as_tuple(), Decimal(text).as_tuple())

    def test_malformed_numbers_keep_message_and_cause(self) -> None:
        for text in MALFORMED_NUMBERS:
            with self.subTest(text=ascii(text)):
                message, cause = self.value_error(text)
                self.assertEqual(message, f"invalid decimal value {text!r}")
                self.assertIsInstance(cause, InvalidOperation)

    def test_lexical_violations_are_rejected_without_a_cause(self) -> None:
        for text in NON_ASCII_GRAMMAR_NUMBERS:
            with self.subTest(text=ascii(text)):
                Decimal(text)  # The conversion alone would let this value through.
                message, cause = self.value_error(text)
                self.assertEqual(
                    message, f"invalid decimal value {text!r}, expected ASCII decimal notation"
                )
                self.assertIsNone(cause)

    def test_finite_and_positive_diagnostics_are_unchanged(self) -> None:
        for texts, expected in (
            (("NaN", "sNaN", "-NaN", "nan12", "Infinity", "-Infinity", "inf"), "finite"),
            (("0", "-0", "+0.000", "-3", "-.5", "0e10", "-1e-1000000"), "positive"),
        ):
            for text in texts:
                with self.subTest(text=text):
                    self.assertEqual(self.value_error(text), (f"value must be {expected}", None))

    def test_every_short_string_follows_the_grammar(self) -> None:
        def digits(text: str) -> bool:
            return text != "" and set(text) <= {"0", "1"}

        def follows_grammar(text: str) -> bool:
            mantissa, marker, exponent = text.replace("E", "e").partition("e")
            whole, _, fraction = mantissa.removeprefix("+").partition(".")
            if marker and not digits(exponent[1:] if exponent[:1] in ("+", "-") else exponent):
                return False
            return digits(whole + fraction)

        for length in range(6):
            for characters in itertools.product("01+.e_\u0661", repeat=length):
                text = "".join(characters)
                try:
                    benchgate._parse_value(text, "source")
                    accepted = True
                except InputError as error:
                    accepted = str(error) == "source: value must be positive"
                self.assertEqual(accepted, follows_grammar(text), ascii(text))

    def test_surrounding_whitespace_is_trimmed_but_never_embedded(self) -> None:
        for space in (" ", "\t", "\u00a0", "\u3000", "\n"):
            with self.subTest(space=ascii(space)):
                self.assertEqual(self.load_value(f"{space}1.50{space}"), Decimal("1.50"))
                self.assertIn("invalid decimal value", self.value_error(f"1{space}5")[0])

    def test_blank_line_is_ignored_but_whitespace_only_record_is_rejected(self) -> None:
        header = "metric,value,direction\n"
        self.path.write_text(header + "\nx,1,lower\n\n", encoding="utf-8")
        self.assertEqual(load_measurements(self.path)["x"].row_number, 3)
        for record, detail in (("  ", "expected 3 fields, found 1"), (" , , ", "blank metric name")):
            with self.subTest(record=record):
                self.path.write_text(f"{header}x,1,lower\n{record}\n", encoding="utf-8")
                with self.assertRaisesRegex(InputError, f"line 3: {detail}"):
                    load_measurements(self.path)

    def test_unicode_metric_names_with_digits_remain_valid(self) -> None:
        for name in ("\u5ef6\u8fdf_\uff11", "\u0661_\u0662", "1_000"):
            with self.subTest(name=ascii(name)):
                self.assertEqual(self.load_value("1", metric=name), Decimal("1"))

    def test_values_near_the_field_size_limit(self) -> None:
        limit = csv.field_size_limit()
        exact = "1." + "5" * (limit - 3) + "0"
        self.assertEqual(self.load_value(exact).as_tuple(), Decimal(exact).as_tuple())
        for text, preview, suffix in (
            ("1" * (limit - 1) + "_", "1" * 80, ", expected ASCII decimal notation"),
            ("1_" * (limit // 2), "1_" * 40, ", expected ASCII decimal notation"),
            ("\uff11" * limit, "\uff11" * 80, ", expected ASCII decimal notation"),
            ("1" * (limit - 1) + "x", "1" * 80, ""),
            ("1e" + "9" * (limit - 2), "1e" + "9" * 78, ""),
        ):
            with self.subTest(start=ascii(text[:4]), end=ascii(text[-1])):
                message, cause = self.value_error(text)
                self.assertEqual(
                    message,
                    f"invalid decimal value {preview!r} [truncated: {limit} characters]{suffix}",
                )
                self.assertEqual(cause is None, bool(suffix))
        with self.assertRaisesRegex(InputError, "field larger than field limit"):
            self.load_value("1" * (limit + 1))
        self.assertEqual(csv.field_size_limit(), limit)

    def test_error_precedence(self) -> None:
        for row, detail in (
            (("", "1_0", "up"), "blank metric name"),
            (("first", "1_0", "up"), "duplicate metric 'first'"),
            (("score", "1_0", "up"), "expected ASCII decimal notation"),
            (("score", "-1_0", "up"), "expected ASCII decimal notation"),
            (("score", "1", "up"), "invalid direction 'up'"),
        ):
            with self.subTest(row=row):
                write_measurements(self.path, [("first", "1", "lower"), row])
                with self.assertRaisesRegex(InputError, f"line 3: .*{detail}"):
                    load_measurements(self.path)

    def test_command_line_in_both_modes(self) -> None:
        baseline = write_measurements(self.folder / "base.csv", [("x", "+1.00", "lower")])
        command = [sys.executable, "-B", "-E", str(APP), str(baseline), str(self.path)]
        for text, code in (("1.05", 0), (".1051e1", 1), ("1_0", 2), ("\uff11", 2), ("1e", 2)):
            write_measurements(self.path, [("x", text, "lower")])
            for mode in ((), ("--json",)):
                with self.subTest(text=ascii(text), mode=mode):
                    result = subprocess.run([*command, *mode], capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, code, result.stderr)
                    if code == 2:
                        self.assertEqual(result.stdout, b"")
                        self.assertEqual(len(result.stderr.splitlines()), 1)
                        self.assertIn(b"line 2: metric 'x': invalid decimal value", result.stderr)
                    else:
                        self.assertEqual(result.stderr, b"")
                    if mode and code != 2:
                        metric = json.loads(result.stdout)["metrics"][0]
                        self.assertEqual(metric["baseline"], "1.00")
                        self.assertEqual(metric["candidate"], str(Decimal(text)))


class DecimalContextIsolationTests(unittest.TestCase):
    """Parsing neither obeys nor changes the caller's Decimal context."""

    CASES = (
        *((text, None) for text in ACCEPTED_NUMBERS),
        *((text, "invalid decimal value") for text in ("oops", "1e", f"1e{MAX_EMAX + 1}")),
        *((text, "ASCII decimal notation") for text in ("1_000", "\uff11")),
        *((text, "value must be finite") for text in ("NaN", "sNaN", "-Infinity")),
        *((text, "value must be positive") for text in ("0", "-0.0", "-3")),
    )

    def check_all(self) -> None:
        context = getcontext()
        before = repr(context)
        for text, problem in self.CASES:
            with self.subTest(text=ascii(text), context=before):
                try:
                    value = benchgate._parse_value(text, "source")
                except InputError as error:
                    self.assertIsNotNone(problem, str(error))
                    self.assertIn(problem, str(error))
                    malformed = problem == "invalid decimal value"
                    self.assertEqual(isinstance(error.__cause__, InvalidOperation), malformed)
                else:
                    self.assertIsNone(problem)
                    self.assertEqual(value.as_tuple(), Decimal(text).as_tuple())
                self.assertIs(getcontext(), context)
                self.assertEqual(repr(context), before)

    def test_invalid_operation_trap_and_flags(self) -> None:
        for trapped in (True, False):
            for flags in ([], [InvalidOperation], [Inexact, Rounded]):
                with localcontext() as context:
                    context.traps[InvalidOperation] = trapped
                    context.clear_flags()
                    for flag in flags:
                        context.flags[flag] = True
                    self.check_all()

    def test_restrictive_precision_rounding_and_exponent_limits(self) -> None:
        for trapped in (True, False):
            with localcontext(
                prec=1, rounding=ROUND_DOWN, Emin=-1, Emax=1, capitals=0, clamp=1
            ) as context:
                for signal in context.traps:
                    context.traps[signal] = trapped
                context.clear_flags()
                self.check_all()

    def test_complete_comparison_preserves_an_untrapped_context(self) -> None:
        with localcontext(prec=1, rounding=ROUND_DOWN) as context:
            context.traps[InvalidOperation] = False
            context.clear_flags()
            before = repr(context)
            with TemporaryDirectory() as folder:
                malformed = write_measurements(Path(folder) / "bad.csv", [("x", "1e", "lower")])
                for path, code in (
                    (EXAMPLES / "boundary.csv", 0), (EXAMPLES / "candidate.csv", 1), (malformed, 2)
                ):
                    with (
                        self.subTest(name=path.name),
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err,
                    ):
                        code_seen = benchgate.main([str(EXAMPLES / "baseline.csv"), str(path)])
                        self.assertEqual(code_seen, code)
                        self.assertEqual("invalid decimal value '1e'" in err.getvalue(), code == 2)
                        self.assertEqual(repr(context), before)


class HighPrecisionThresholdTests(unittest.TestCase):
    """The 5% rule stays exact far beyond the precision of common decimal formats."""

    # name: (direction, baseline, candidate, regressed), with every number written out.
    CASES = {
        "higher_above": ("higher", "1", "0.95" + "0" * 57 + "1", False),
        "higher_at": ("higher", "1", "0.95", False),
        "higher_below": ("higher", "1", "0.94" + "9" * 58, True),
        "lower_above": ("lower", "1", "1.05" + "0" * 57 + "1", True),
        "lower_at": ("lower", "1", "1.05", False),
        "lower_below": ("lower", "1", "1.04" + "9" * 58, False),
    }

    @staticmethod
    def long_baseline_cases() -> dict[str, tuple[str, str, str, bool]]:
        """Derive thresholds of a 60-digit baseline with exact integer arithmetic."""
        digits = int("1234567890" * 5 + "1234567891")

        def with_places(number: int, places: int) -> str:
            text = str(number)
            return f"{text[:-places]}.{text[-places:]}"

        baseline = with_places(digits, 59)
        cases = {}
        for direction, percent, failing_step in (("lower", 105, 1), ("higher", 95, -1)):
            for step in (-1, 0, 1):
                # Multiplying by a percentage adds two decimal places.
                candidate = with_places(digits * percent + step, 61)
                cases[f"long_{direction}_{step + 1}"] = (
                    direction, baseline, candidate, step == failing_step
                )
        return cases

    def assert_exact_verdicts(self, cases: dict[str, tuple[str, str, str, bool]]) -> None:
        for name, (direction, before, after, regressed) in cases.items():
            with self.subTest(name=name):
                baseline = {name: Measurement(Decimal(before), direction, 2)}
                candidate = {name: Measurement(Decimal(after), direction, 2)}
                [result] = compare_measurements(baseline, candidate)
                self.assertIs(result.regressed, regressed)
                self.assertIs(result.baseline, baseline[name])
                self.assertIs(result.candidate, candidate[name])
                self.assertEqual(str(result.baseline.value), before)
                self.assertEqual(str(result.candidate.value), after)

    def test_neighbors_of_the_threshold_at_sixty_places(self) -> None:
        self.assert_exact_verdicts(self.CASES)

    def test_neighbors_of_a_sixty_digit_baseline_threshold(self) -> None:
        self.assert_exact_verdicts(self.long_baseline_cases())

    def test_low_caller_precision_does_not_affect_verdicts(self) -> None:
        with localcontext(prec=5, rounding=ROUND_DOWN) as context:
            before = repr(context)
            self.assert_exact_verdicts({**self.CASES, **self.long_baseline_cases()})
            self.assertEqual(repr(context), before)

    def test_command_line_json_is_exact(self) -> None:
        cases = {**self.CASES, **self.long_baseline_cases()}
        passing = {name: case for name, case in cases.items() if not case[3]}
        for selected, code in ((cases, 1), (passing, 0)):
            with self.subTest(code=code), TemporaryDirectory() as folder:
                paths = [
                    write_measurements(
                        Path(folder) / f"{column}.csv",
                        [(name, case[column], case[0]) for name, case in selected.items()],
                    )
                    for column in (1, 2)
                ]
                result = subprocess.run(
                    [sys.executable, "-B", str(APP), *map(str, paths), "--json"],
                    capture_output=True, timeout=30,
                )
                self.assertEqual((result.returncode, result.stderr), (code, b""))
                report = json.loads(result.stdout)
                self.assertEqual(
                    report["regressions"], sorted(name for name in selected if selected[name][3])
                )
                self.assertEqual(
                    {
                        entry["metric"]: (
                            entry["direction"], entry["baseline"],
                            entry["candidate"], entry["regressed"],
                        )
                        for entry in report["metrics"]
                    },
                    selected,
                )


class LargeTextReportTests(unittest.TestCase):
    """A long text report must contain every row, not only the first ones."""

    COUNT = 1500
    REGRESSED_INDEX = 1234  # Also its position in the alphabetically sorted report.

    def test_every_row_is_delivered_in_order(self) -> None:
        expected = []
        for index in range(self.COUNT):
            before = str(1000 + index)
            regressed = index == self.REGRESSED_INDEX
            expected.append([
                f"metric_{index:04d}", before, "9999" if regressed else before,
                "higher" if index % 2 else "lower", "FAIL" if regressed else "PASS",
            ])
        with TemporaryDirectory() as folder:
            paths = []
            for column, seed in ((1, 11), (2, 22)):
                rows = [(row[0], row[column], row[3]) for row in expected]
                random.Random(seed).shuffle(rows)
                paths.append(str(write_measurements(Path(folder) / f"{column}.csv", rows)))
            for flags in ((), ("-u",)):
                with self.subTest(flags=flags):
                    result = subprocess.run(
                        [sys.executable, "-B", *flags, str(APP), *paths],
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual((result.returncode, result.stderr), (1, ""))
                    self.assertTrue(result.stdout.endswith("\n"))
                    header, *rows = [line.split() for line in result.stdout[:-1].split("\n")]
                    self.assertEqual(header, TEXT_HEADINGS)
                    self.assertEqual(len(rows), self.COUNT, "one row per metric")
                    # Rows are compared singly so that a failure names one row, not 1500.
                    for row, expected_row in zip(rows, expected):
                        self.assertEqual(row, expected_row)


class StandaloneCarriageReturnTests(unittest.TestCase):
    """CR, LF and CRLF inside quoted names are three different names."""

    CR, LF, CRLF = "a\rb", "a\nb", "a\r\nb"
    SORTED = [LF, CRLF, CR]
    RECORD_ENDS = (b"\n", b"\r\n", b"\r")

    def setUp(self) -> None:
        folder = TemporaryDirectory(prefix="carriage return ")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def write_raw(self, name: str, rows: list[tuple[str, str]], record_end: bytes) -> Path:
        """Write bytes directly, so that no text layer can translate a newline."""
        records = [b'"%s",%s,lower' % (metric.encode(), value.encode()) for metric, value in rows]
        data = record_end.join([b"metric,value,direction", *records, b""])
        path = self.folder / name
        path.write_bytes(data)
        self.assertEqual(path.read_bytes(), data)
        return path

    def pair(self, record_end: bytes) -> tuple[Path, Path]:
        """Only the CR name regresses; the rows are in different orders."""
        return (
            self.write_raw(
                "base.csv", [(self.CR, "1"), (self.LF, "2"), (self.CRLF, "3")], record_end
            ),
            self.write_raw(
                "cand.csv", [(self.CRLF, "3"), (self.CR, "1.5"), (self.LF, "2")], record_end
            ),
        )

    def test_names_values_and_line_numbers_stay_distinct(self) -> None:
        for record_end in self.RECORD_ENDS:
            with self.subTest(record_end=record_end):
                baseline, candidate = map(load_measurements, self.pair(record_end))
                self.assertEqual(
                    baseline,
                    {
                        self.CR: Measurement(Decimal("1"), "lower", 2),
                        self.LF: Measurement(Decimal("2"), "lower", 4),
                        self.CRLF: Measurement(Decimal("3"), "lower", 6),
                    },
                )
                self.assertEqual(
                    [(item.metric, item.regressed)
                     for item in compare_measurements(baseline, candidate)],
                    [(self.LF, False), (self.CRLF, False), (self.CR, True)],
                )

    def test_names_differing_only_in_line_break_are_incompatible(self) -> None:
        names = (self.CR, self.LF, self.CRLF)
        for before, after in itertools.permutations(names, 2):
            with self.subTest(before=before, after=after):
                paths = [
                    self.write_raw(f"{index}.csv", [(name, "1")], b"\n")
                    for index, name in enumerate((before, after))
                ]
                with self.assertRaises(InputError) as caught:
                    compare_measurements(*map(load_measurements, paths))
                self.assertEqual(
                    str(caught.exception),
                    f"missing from candidate: [{before!r}]\nunexpected in candidate: [{after!r}]",
                )

    def test_command_line_reports_are_safe_and_exact(self) -> None:
        for record_end in self.RECORD_ENDS:
            command = [sys.executable, "-B", str(APP), *map(str, self.pair(record_end))]
            with self.subTest(record_end=record_end, mode="text"):
                result = subprocess.run(command, capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stderr), (1, b""))
                # Undo only the platform's own line ending; any other CR came from a name.
                output = result.stdout.replace(os.linesep.encode(), b"\n")
                self.assertNotIn(b"\r", output)
                self.assertEqual(
                    [line.split() for line in output.decode().split("\n")[1:-1]],
                    [
                        [r"'a\nb'", "2", "2", "lower", "PASS"],
                        [r"'a\r\nb'", "3", "3", "lower", "PASS"],
                        [r"'a\rb'", "1", "1.5", "lower", "FAIL"],
                    ],
                )
            with self.subTest(record_end=record_end, mode="json"):
                result = subprocess.run([*command, "--json"], capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stderr), (1, b""))
                report = json.loads(result.stdout)
                self.assertEqual(report["regressions"], [self.CR])
                self.assertEqual([entry["metric"] for entry in report["metrics"]], self.SORTED)
                self.assertEqual(
                    [entry["candidate"] for entry in report["metrics"]], ["2", "3", "1.5"]
                )
