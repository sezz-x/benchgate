# Changelog

Notable changes to BenchGate are recorded in this file. Its structure is based on [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

No version has been released yet. This section describes the work completed so far.

### Added

- Command-line comparison of a baseline and a candidate CSV file, matched by metric name regardless of row order.
- A strict 5% rule for `higher` and `lower` metrics, where exactly 5% worse passes and each metric is judged separately.
- Exact decimal comparison for long values and very large or small exponents.
- Validation of CSV structure, metric names, values and directions, and of compatibility between the two files.
- An explicit ASCII number format that rejects underscores and non-ASCII digits.
- An aligned text report and a JSON report (`--json`), both sorted by metric name. JSON values are strings, to preserve precision.
- Exit codes for no regression (`0`), regression (`1`), invalid input or usage (`2`) and failed output (`3`).
- README, contribution guide and this changelog.
- GitHub Actions workflow configured to run both test suites on Linux and Windows with Python 3.11 to 3.14.
- Adopted the [zlib License](LICENSE).

### Fixed

- Failed or incomplete output of a report or help text is reported with exit code `3` instead of looking like a valid result.
- Usage errors keep exit code `2` and never write to stdout, even when stderr is closed, missing or full.
- File names, arguments and field values in error messages are escaped and shortened, so they cannot add misleading lines or flood the terminal.
- Different names stay distinguishable when the output encoding cannot represent all of their characters.
- Reading measurements no longer depends on or changes the caller's decimal context.
- Help and usage output work with the colored `argparse` output of Python 3.14, including when stdout is unavailable.
- Clarified in the README that BenchGate exits with code `3` when it detects a nonblocking output pipe.

### Testing

- Unit and regression tests for parsing, comparison, reports, error messages and output delivery, including real subprocesses with broken streams.
- Independent acceptance checks, kept separate from the unit tests.
- Regression tests for faults that deliberate code mutations showed were previously undetected: limited comparison precision, shortened text reports and altered carriage returns in metric names.
- All eight hosted GitHub Actions jobs passed on Ubuntu and Windows with Python 3.11, 3.12, 3.13 and 3.14.
