import csv
import unittest
from dataclasses import FrozenInstanceError
from decimal import (
    MAX_EMAX,
    MIN_ETINY,
    ROUND_DOWN,
    Decimal,
    Inexact,
    InvalidOperation,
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
    _validate_compatibility,
    compare_measurements,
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
