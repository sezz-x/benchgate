# Contributing to BenchGate

Thank you for helping to improve BenchGate. Small, well-tested changes are the easiest to review. For a new feature or a change in behaviour, please discuss it with the maintainer first.

## Set up

You need Python 3.11 or newer and a checkout of this repository. There are no packages to install, and a virtual environment is optional.

Check that everything works by running both suites from the repository root:

```sh
python -B -m unittest discover -s tests
python -B -m unittest discover -s checks
```

The commands are the same in PowerShell. Use `python3` if your system has no `python` command.

## Know the repository

| Path | Purpose |
|---|---|
| `benchgate.py` | The complete application: loading, comparison, reports and command line |
| `tests/test_benchgate.py` | Unit and regression tests; extend these with your change |
| `checks/test_cli.py` | Independent acceptance checks; leave these unchanged |
| `examples/` | Sample data used by the documentation, tests and checks; leave these unchanged |
| `SPEC.md` | The agreed behaviour |
| `AGENTS.md` | Working agreement for coding assistants |

Read these two before changing code:

- **`SPEC.md`** decides what is correct. If your change would contradict it, agree on the specification change first.
- **`AGENTS.md`** states the project's engineering rules. Its test-first and minimal-change rules apply to everyone. Its limits on commits, pushes and installation are aimed at automated assistants.

## Make a change

1. **Write a focused failing test** in `tests/test_benchgate.py`. Run it and confirm that it fails because of the missing behaviour, not because of a typo or import error.
2. **Make the smallest change** to `benchgate.py` that makes it pass.
3. **Run the focused test, then both suites.**

Use `-k` to run one test class or method:

```sh
python -B -m unittest discover -s tests -k NumericGrammarTests
```

Do not weaken or delete an existing test to make a change pass. If a test conflicts with an agreed change in behaviour, explain that in the pull request.

### Coding conventions

- Use only the standard library, and keep the application in `benchgate.py`.
- Prefer small functions with descriptive names and type hints.
- Use comments to explain why something is done, not to repeat the code.
- Raise `InputError` for invalid user data, with a brief message. Let genuine programming errors surface.
- Pass file names and other untrusted text through the existing display helpers before adding them to a message, so that they stay on one line and have a limited length.
- Write through `_write_text`, not `print`, so that delivery failures are detected.

### Decimal arithmetic

Verdicts must be exact, including at the 5% limit and for very long numbers.

- Create `Decimal` values from the input text. Never convert measurements to `float`.
- Compare the original values, never rounded or formatted ones.
- Do not rely on the caller's decimal context, whose default precision is 28 digits, and do not change it. Use `localcontext` with enough precision for the operands.
- Test values just below, exactly at and just above a threshold, in both directions. Write the expected verdicts by hand or derive them with exact integers, not with the function being tested.

### Acceptance checks

`checks/` is a separate opinion on whether the application meets its specification. It is only useful if it stays independent, so do not edit it to suit an implementation. If you think a check is wrong, raise that separately.

## Expected skips

A skip is normal only when the platform lacks the feature under test:

| Tests | Run on | Skipped on |
|---|---|---|
| Full-disk output (1 test) | Linux with `/dev/full` | Other platforms, including Windows and macOS |
| Nonblocking pipes (2 tests) | Linux, macOS, and Windows with Python 3.12 or newer | Windows with Python 3.11 |

On Windows with Python 3.12 or newer, expect one skip. The acceptance checks should never be skipped.

## Report a bug

Please include:

- the exact command, and the smallest CSV files that show the problem;
- the exit code, and the complete stdout and stderr;
- what you expected, with the relevant part of `SPEC.md` if there is one;
- your operating system, shell and the output of `python --version`.

Replace confidential metric names and values with made-up ones, and check that the problem still occurs.

## Submit a pull request

1. Create a branch for one topic.
2. Make the change as described above, and leave unrelated edits out.
3. Update the documentation if users will notice a difference, and add an entry under `Unreleased` in `CHANGELOG.md`.
4. Run both suites.
5. Open a pull request that explains the problem, the solution, how the new test failed at first, and the test results with your platform and Python version.

Keep each commit to one logical change, with a short imperative summary. The existing history uses prefixes such as `fix:`, `feat:` and `test:`:

```text
fix: preserve exit 2 when usage errors cannot be written
```

If you used an AI assistant, please review and understand the result before submitting it. You are responsible for the change.
