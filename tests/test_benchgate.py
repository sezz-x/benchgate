import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from benchgate import Measurement, load_measurements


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
