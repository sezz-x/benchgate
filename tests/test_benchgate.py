import csv
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from benchgate import InputError, Measurement, load_measurements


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
