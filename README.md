# BenchGate

[![CI](https://github.com/sezz-x/benchgate/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sezz-x/benchgate/actions/workflows/ci.yml)

BenchGate is a small Python command-line tool that compares two CSV files of benchmark results and fails when any metric is more than 5% worse than its baseline.

## The problem it solves

A code change can make software slower without breaking a single functional test. Benchmarks can reveal this, but only if someone compares the numbers every time, and a large improvement in one metric can distract from a loss in another.

BenchGate turns that comparison into a repeatable check. You provide the measurements from before and after a change; it reports each metric as `PASS` or `FAIL` and returns an exit code that a script can act on. It does not run benchmarks itself.

## Features

- Fixed, documented 5% rule applied to every metric separately.
- Supports metrics where higher is better and metrics where lower is better.
- Exact decimal arithmetic, so results at the threshold are not affected by binary floating-point rounding.
- Readable text table by default, or JSON with `--json`.
- Separate exit codes for a regression, invalid input and failed output.
- Strict input validation, with the file and, where available, the line in error messages.
- No dependencies beyond the Python standard library.

## Requirements

Python 3.11 is the minimum requirement. There is nothing to install.

Both test suites passed in GitHub Actions on Ubuntu and Windows with Python 3.11, 3.12, 3.13 and 3.14. macOS remains unverified.

## Getting started

Run these commands from the root of an existing checkout of this repository.

Windows PowerShell:

```powershell
python benchgate.py examples\baseline.csv examples\candidate.csv
$LASTEXITCODE
```

Linux or macOS (use `python3` if `python` is not available):

```sh
python benchgate.py examples/baseline.csv examples/candidate.csv
echo $?
```

Both print this report, followed by the exit code `1`:

```text
Metric      Baseline  Candidate  Direction  Result
accuracy    0.90      0.92       higher     PASS
latency_ms  100       106        lower      FAIL
throughput  200       190        higher     PASS
```

**Exit code 1 is intentional here.** The supplied candidate file contains a regression so that you can see one being detected: latency rose by 6%. Throughput is exactly 5% lower, which is allowed, and accuracy improved. The example data is synthetic.

For a comparison that passes with exit code `0`, use `boundary.csv`, where two metrics are exactly 5% worse:

```sh
python benchgate.py examples/baseline.csv examples/boundary.csv
```

```text
Metric      Baseline  Candidate  Direction  Result
accuracy    0.90      0.90       higher     PASS
latency_ms  100       105        lower      PASS
throughput  200       190        higher     PASS
```

Run `python benchgate.py --help` for a summary of the options.

## Input files

BenchGate takes two files: the **baseline** (reference measurements) first, then the **candidate** (measurements to check).

`examples/baseline.csv`:

```csv
metric,value,direction
latency_ms,100,lower
throughput,200,higher
accuracy,0.90,higher
```

`examples/candidate.csv`:

```csv
metric,value,direction
accuracy,0.92,higher
throughput,190,higher
latency_ms,106,lower
```

| Column | Meaning |
|---|---|
| `metric` | A unique, non-blank name. Any Unicode text is allowed. |
| `value` | A finite number greater than zero. |
| `direction` | `higher` if larger values are better (such as throughput), or `lower` if smaller values are better (such as latency). |

Validation rules:

- Files are UTF-8, with or without a byte order mark.
- The header must be exactly `metric,value,direction`, and at least one data row must follow.
- Every data row has exactly three fields. Whitespace around a field is trimmed.
- Empty lines are ignored. A row containing only whitespace is an error.
- Values use plain ASCII notation, such as `42`, `+0.90`, `.5`, `5.` or `1e-10`. Underscores (`1_000`), non-ASCII digits and embedded spaces are rejected.
- Directions are case sensitive.
- Both files must contain the same metric names with the same directions. Row order does not matter.
- Python's CSV field size limit applies: 131072 characters per field by default.

Invalid input produces a short message on stderr, no report, and exit code `2`. For example:

```text
benchgate: error: candidate.csv: line 3: metric 'latency_ms': invalid decimal value '1_000', expected ASCII decimal notation
```

## The 5% rule

| Direction | A metric fails when | Baseline | Still passes | Fails |
|---|---|---|---|---|
| `lower` | candidate > baseline × 1.05 | 100 | 105 | 105.0001 |
| `higher` | candidate < baseline × 0.95 | 200 | 190 | 189.9999 |

**Exactly 5% worse passes.** Both comparisons are strict: the limit itself is the last acceptable value, and only going beyond it is a regression. BenchGate compares the numbers exactly as written in the files, never rounded versions, so this limit is precise.

**Improvements never cancel regressions.** Each metric is judged on its own, with no average or overall score. If latency fails, the comparison fails, however much throughput improved.

The threshold is fixed and cannot be configured.

## JSON output

Add `--json` to get a single JSON object on stdout:

```sh
python benchgate.py examples/baseline.csv examples/candidate.csv --json
```

```json
{
  "regressions": [
    "latency_ms"
  ],
  "metrics": [
    {
      "metric": "accuracy",
      "baseline": "0.90",
      "candidate": "0.92",
      "direction": "higher",
      "regressed": false
    },
    {
      "metric": "latency_ms",
      "baseline": "100",
      "candidate": "106",
      "direction": "lower",
      "regressed": true
    },
    {
      "metric": "throughput",
      "baseline": "200",
      "candidate": "190",
      "direction": "higher",
      "regressed": false
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `regressions` | Names of the failing metrics, sorted alphabetically. Empty if nothing regressed. |
| `metrics` | One entry for every metric, sorted by name. |
| `baseline`, `candidate` | The measured values, as **strings** so that no precision is lost. |
| `direction` | `higher` or `lower`, as given in the input. |
| `regressed` | `true` if the metric is more than 5% worse. |

The exit code is the same in both output modes.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | The comparison is valid and nothing regressed, or help was displayed. |
| `1` | At least one metric regressed. |
| `2` | The input is invalid or unreadable, or the command was used incorrectly. |
| `3` | The report or help text could not be delivered reliably, for example because a pipe closed early. |

## Use in automated workflows

Have your benchmark job write its results in the CSV format above, then run BenchGate as the next step. Any nonzero code should stop the workflow, but only `1` means that performance got worse; `2` and `3` mean that the check itself was not completed.

POSIX shell:

```sh
status=0
python benchgate.py examples/baseline.csv examples/candidate.csv || status=$?
case "$status" in
  0) echo "No regression" ;;
  1) echo "Performance regression found" ;;
  *) echo "The comparison could not be completed" ;;
esac
exit "$status"
```

PowerShell:

```powershell
$report = python benchgate.py examples\baseline.csv examples\candidate.csv --json | ConvertFrom-Json
$status = $LASTEXITCODE
if ($status -eq 1) { "Regressed: $($report.regressions -join ', ')" }
exit $status
```

Practical advice:

- Produce both files on comparable hardware and under similar conditions. BenchGate cannot tell noise from a real change.
- Think about when you replace the baseline. If it moves after every change, a series of small slowdowns can each stay within 5%.
- In a shell pipeline such as `python benchgate.py ... | tee report.txt`, the shell normally returns the exit code of the last command, not BenchGate's.
- Nonblocking output pipes are unsupported. When a nonblocking output pipe is detected, BenchGate exits with code 3.

## Continuous integration

The GitHub Actions workflow in [`.github/workflows/ci.yml`](.github/workflows/ci.yml) is configured to run the unit tests and the acceptance checks in eight separate environments:

| Runner | Python versions |
|---|---|
| `ubuntu-latest` | 3.11, 3.12, 3.13, 3.14 |
| `windows-latest` | 3.11, 3.12, 3.13, 3.14 |

It is set to start on pushes to `main`, on pull requests that target `main`, and manually. A failure in one environment does not stop the others.

All eight jobs passed in the first hosted CI run.

## Running the tests

From the repository root:

```sh
python -B -m unittest discover -s tests
python -B -m unittest discover -s checks
```

The first command runs the unit tests and the second runs the independent acceptance checks. `-B` only stops Python from writing cache files. Some tests are skipped on platforms that lack the feature they need; [CONTRIBUTING.md](CONTRIBUTING.md) lists them.

## Project structure

```text
benchgate.py              The complete application
tests/test_benchgate.py   Unit and regression tests
checks/test_cli.py        Independent acceptance checks
.github/workflows/ci.yml  GitHub Actions CI workflow
examples/                 Synthetic sample CSV files
SPEC.md                   Behaviour specification
AGENTS.md                 Working agreement for coding assistants
CONTRIBUTING.md           Development guide
CHANGELOG.md              Notable changes
LICENSE                   zlib License
```

## Known limitations

- BenchGate applies a simple policy to the numbers it is given. It makes no statistical claims and does not account for measurement noise.
- Error messages shorten long metric names to their first 80 characters, so two long names with the same beginning can look the same there. Reports always show full names.
- Output failures are detected through the standard Python stream interfaces. An unusual custom, unbuffered raw output adapter that hides a partial write can prevent detection.
- Text columns are aligned by character count. Wide or combining Unicode characters can appear misaligned in a terminal.
- If the output encoding cannot represent some characters, they are written as backslash escapes. This takes additional time for large reports.
- Each report is built completely in memory before it is written, so memory use grows with the size of the input.

## AI-assisted development

BenchGate was developed with substantial help from AI coding assistants, including its code, tests and documentation. The maintainer directed the work in reviewed steps, and automated tests and separate verification passes were used to check it. As with any software, please evaluate it for your own use and report any problems you find.

## Author

[Souvik Maitra](https://github.com/sezz-x) is the original creator and maintainer of BenchGate.

[Original repository](https://github.com/sezz-x/benchgate)

## License

BenchGate is licensed under the [zlib License](LICENSE). You must not misrepresent the original authorship. Clearly mark modified source versions and keep the license notice intact in source distributions.
