# Original-test replay

A passing suite proves little when the same change edited the tests. Replay runs the tests as they were
before the change against the changed code, and names every test that used to pass and no longer does.

It runs by default for pytest projects, after the project's own suite has passed.

## What happens

1. The gate compares the change with the commit it started from (the merge base).
2. If no test input changed, the suite that just passed is the original one. Nothing runs again.
3. Otherwise the gate makes a clean copy of the changed code, puts the original test inputs back, removes
   the ones the change added, and runs that suite.
4. If every original test passes, replay is done. If not, the same suite also runs on the original code.
   Only tests that passed there count. A difference must show up twice before it is reported.

Test inputs are:

- files that pytest collects by default (`test_*.py` and `*_test.py`) and every `conftest.py`
- other files that match the project's `python_files` setting and define a test
- everything in a directory named `test` or `tests` that holds tests, such as data and snapshots
- the pytest settings in `pytest.toml`, `pytest.ini`, `pyproject.toml`, `tox.ini` or `setup.cfg`.
  Other settings in those files, such as dependencies, stay as the change left them.

## Results

| Finding | Meaning | Exit |
| --- | --- | --- |
| `replay-regression` | Original tests fail on the changed code. | 1 |
| `replay-lost-test` | Original tests passed before and are now skipped, expected to fail or missing. | 1 |
| `replay-existing-failure` | Original tests already failed before the change. For information only. | no effect |
| `replay-error` | Replay could not compare. See below. | 3 |

With `--integrity-policy advisory` the first two are warnings.

## When the behavior is meant to change

Replay cannot tell a weakened test from a new requirement, or from a function that moved: in each case
the old test fails and a new one passes. So it blocks, and a person decides. After reviewing the named tests, run that one check with
`--no-replay` (`replay: "false"` in the GitHub Action). The verdict and the signed log record that the
original tests were not checked. Do not let the agent that wrote the change make this choice.

## When replay cannot compare

These end with exit 3, because a guess would be worse:

- An original test gives different results in two identical runs.
- No original test passes on the original code. Usually a file that Git ignores is missing, because
  replay uses a clean copy.
- Original tests fail before and after, and the change also edits dependencies. The installed packages
  may not fit the original code.
- pytest crashes or times out.

## Limits

- A passing replay alone never excuses a removed test or assertion. The
  [integrity checks](integrity-policy.md#pytest-retention) also require matching checks in passing candidate tests.
- Test helpers outside a `test` or `tests` directory are treated as product code.
- It covers pytest. JavaScript, TypeScript and configured suites are not replayed yet.
- Replay runs under pytest. A separate detector checks for some ways product code can recognize tests.
- It runs locally with the same trust as the project's own tests. It is not isolation.
