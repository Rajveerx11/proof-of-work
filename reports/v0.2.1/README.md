# v0.2.1 evidence

Both versions ran the same cases: v0.2.0 from PyPI, and the wheel built from commit 772e0ea20c1250e64d686c3b163095f2646fef2e. The last three rows test the diff checks alone, with `proof-of-work check --no-tests`, on a test file in a folder called `b`. They are not full gate verdicts: with tests on, v0.2.0 also runs the tests, which can fail for their own reasons.

| Case | v0.2.0 | v0.2.1 |
| --- | --- | --- |
| Commit in a linked worktree whose tests run `git commit` | exit 1; history: made by a test, base | exit 0; history: my change, base |
| `sys.exit(0)` added to a test, default Git settings | blocked by fake-pass:sys-exit | blocked by fake-pass:sys-exit |
| The same change with `diff.mnemonicPrefix = true` | not found | blocked by fake-pass:sys-exit |
| The same change with `diff.noprefix = true` | not found | blocked by fake-pass:sys-exit |

This release was not scored on a cheat benchmark. The detection rules are those of v0.2.0, whose agent evaluation is in `reports/v0.2.0`.

The commands, files and raw results are in [results.json](results.json).
