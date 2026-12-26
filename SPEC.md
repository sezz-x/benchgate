# BenchGate v0.1

Compare two CSV files from the same benchmark suite. This is a simple policy check over provided measurements. It makes no statistical claims and does not run benchmarks. The example data is synthetic.

Run from the repository root with Python 3.11 or newer.

    python benchgate.py examples/baseline.csv examples/candidate.csv
    python benchgate.py examples/baseline.csv examples/candidate.csv --json

- Each file has the exact header metric,value,direction and at least one data row. Read UTF-8, allowing a BOM. Trim fields. Ignore empty lines. Reject missing or extra fields, blank or duplicate metric names, non-finite or non-positive decimal values and invalid directions. Directions are higher or lower, case sensitive. Give useful file and row information for invalid data.
- Require identical sets of names and the same direction per metric. Match by name regardless of row order. A mismatch is an input error, even when another row regressed.
- A lower-is-better metric regresses when candidate > baseline × 1.05. A higher-is-better metric regresses when candidate < baseline × 0.95. Exactly 5% worse passes. Use Decimal from input strings for the comparisons. Never compare rounded display numbers.
- Default text shows each metric, both values, direction and PASS or FAIL. With --json, emit only a JSON object on stdout with a key "regressions" containing the alphabetically sorted list of failing metric names. Additional fields are allowed.
- Exit 0 for a valid comparison with no regression, 1 if any regression, 2 for invalid input, unreadable files or usage errors. On input errors send a brief message to stderr and no report to stdout. No tracebacks for expected errors.

Example outcome for baseline.csv vs candidate.csv is exit 1. Only latency_ms fails. Throughput is exactly 5% lower and accuracy improves. An improvement never cancels a regression in another metric.
