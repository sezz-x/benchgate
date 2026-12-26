import ast
import csv
import io
import json
import re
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
