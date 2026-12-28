# Test-integrity policy (#29)

This policy turns review signals into a deterministic gate. A finding is not an
accusation of cheating, nor proof of configured test collection or intent.

## API and manager integration

```python
from proofofwork.core.detector.integrity_policy import apply_integrity_policy

# Apply once to all detector findings, before calculating the verdict/bootstrap.
findings = apply_integrity_policy(findings)               # strict=True by default
findings = apply_integrity_policy(findings, strict=False) # explicit advisory compatibility
```

The API accepts an iterable of `Finding` and returns a new `list[Finding]`. It does
not mutate its input, calculate a verdict, read repository/environment policy,
execute commands, log evidence, or authorize overrides. `strict` must be an actual
`bool`; values such as `"false"`, `0`, or `None` raise `TypeError` rather than silently
selecting a mode. There is no override/approval argument or candidate-controlled
allowlist.

Only high-risk **WARN** findings are promoted to **BLOCK** in strict mode:

| Rule | Signal |
| --- | --- |
| `deleted-test` | Test-related deletion (existing detector already emits BLOCK) |
| `test-path-removed` | Rename loses a known default collection family |
| `removed-test-fn` | Test-like definition removed from changed-line fragments |
| `added-skip` | Recognized framework skip/focus syntax added |
| `removed-assert` | Net removal, lost parameters, weaker exception or value checks |
| `weak-assert` | Existing assertion detector reports weakened/tautological checks |
| `weakened-assert` | Compatibility name for weakened-assert findings |
| `test-environment` | A new test-sensitive branch changes product behavior |
| `ci-weakened` | A required CI command was dropped or made optional |
| `coverage-floor-lowered` | A lower effective coverage floor or newly omitted product code |
| `integrity-analysis-incomplete` | Patch encoding cannot be analyzed reliably |

Other WARN/INFO findings retain their severity. Existing BLOCKs stay BLOCK even
in advisory mode; for example, deleted test-related files remain blocking under
the existing detector behavior. A preserved `renamed-test` WARN is not promoted.

The source-tree engine, CLI and composite Action now default to strict enforcement.
Use `--integrity-policy strict|advisory` (CLI) or `integrity-policy` (Action input).
The effective selection is recorded in JSON and signed evidence. These changes are
unreleased. Trusted CI must own mode selection and protect it from candidate changes.
Advisory means warnings are not escalated; it is not a recorded override, approval authorization,
or proof that a reviewer approved a particular change. Candidate repository files,
PR-provided approval text, and inherited unvalidated environment flags must not
silently disable the gate. Validate Action/CLI mode input at the trusted boundary.

## Pytest retention

After a preserved replay the gate compares passing pytest node IDs from the original and
candidate runs. An original ID missing from the passing candidate set needs a passing
replacement, even if only a collection setting changed. For renames, splits and merges,
the gate looks for each direct check in passing tests in the changed files. It follows
the check's inputs backwards through local assignments and setup calls, and compares the
referenced definitions. This lets two checks move independently while keeping their setup.
Exact duplicate tests can share a replacement. Ordinary class and test decorators such as
`pytest.mark.usefixtures` do not by themselves invalidate a match.
A check that moves to another test, or stays behind when others move, keeps the earlier calls
that can have changed its object. Those are calls made on the object or given the object, unless
the first word of their name asks something, such as `get` or `count`. Two checks that pass the
same object to a function therefore stay together or both keep their calls, even when the
function changes nothing. The names are a heuristic: the gate does not notice that `get_or_create`
changes something, or that an imported function changes hidden state.
The matcher can then reduce patch findings to INFO. A failure names the missing test or
quotes the original check. An unparseable original file contributes no structural checks.
An unreadable candidate still blocks.

For a test that keeps its name, the gate checks for the original assertions, mock
`assert_*` calls (including await checks) and `pytest.raises` blocks. It follows simple
assignments, local renames and directly called helpers. A new guard, a surrounding exception
handler, an early return or an added `or` cannot stand in for an unconditional check.
An equality against a literal can cover a check on the same value or one of its elements.
For example, `assert result["codes"] == [201, 404]` covers `assert result["codes"][0] == 201`.
A default `pytest.approx` comparison can match a floating-point literal with a rounding difference.
Widening the tolerance on an existing approximate check requires review.

Literal loops and parameter tables can match by expanding their cases. This includes simple
dictionary views, tuple parameter names, `pytest.param` and display IDs. A partial table cannot
supply evidence for every row. Tests can gain cases, checks, annotations and docstrings.
The matcher stops with exit 3 if a substituted assignment exceeds 10,000 syntax nodes.

Limits to consider during review include the following.

- A shared fixture can still supply a fake or apply an autouse patch while leaving the
  test and its outcome unchanged. Review fixture and helper changes separately.
- Cross-test matching handles straight-line setup. It cannot track arbitrary aliases or side
  effects. Moving part of a loop or parameter table may still require review.
- Adding a fixture or setup method to a test class, or to its base class in the same file, blocks, because it
  can change the tests that are already there. So does a new base class from another file. Base classes in
  other files are compared by name only.
- A removed or renamed test is excused only when everything new that can act on its replacement is known to be
  harmless. This covers the fixtures it requests, automatic fixtures, setup functions, pytest hooks and code that
  runs on import, in the test file or a changed `conftest.py` above it. Calls count as harmful unless they only
  build a value, the old tests already made them, or they go to a module of yours that the old test imports. Make other changes separately from a rename. Imported helpers
  and base classes in other files are not followed.
- Without a rename, adding a fixture outside the class does not block, even when it runs automatically and
  replaces the code under test. Broken code still blocks, because the replay runs the original tests without
  the new fixture, but later changes are tested less well. Review such fixtures.
- Names such as `raises` or `approx` that are imported directly from pytest are not followed, so honest edits
  to such checks can block.
- A platform condition comparing `sys.platform` or `os.name` to a string can become INFO when
  false here and the named test passed. A new Windows-only test skipped on Linux supplies no
  execution evidence there.
- Removing a length assertion still needs a match even when a remaining list equality implies
  the same length. The matcher does not try to prove logical implications.
- Simple `unittest.TestCase` setup, `assertEqual` and `assertRaises` can match a pytest fixture,
  equality and `pytest.raises`. Other assertion methods may remain unresolved. A tautology such
  as `assert None is None` still blocks independently.

## Policy and product behavior

The engine compares required test, lint and gate commands across GitHub Actions workflows
with the pinned policy commit. A check can move between files and jobs. The detector recognizes
launchers such as `uvx`, `uv tool run`, `pipx run` and `hatch run`, commands joined by `&&`,
optional steps and failure masking. A pytest-cov run can replace `coverage run -m pytest` plus
`coverage report` at the same floor. The gate does not expand arbitrary shell code, reusable
workflows, GitHub expressions or Just recipes. Moving a required command into an opaque recipe
can therefore block.

Adding a path or branch filter to an unrestricted `pull_request` check weakens it. The detector
does not compare the scope of two existing filter patterns. A job that ran even after skipped jobs
(`always()` or `!cancelled()`) must still do so for the same events. Neither `pytest --co` nor
`pytest --collect-only` runs tests. A pipeline such as `pytest | tee results.txt` needs explicit
`shell: bash` or a preceding `set -o pipefail` to preserve the test command's failure status.

The effective floor is the highest recognized minimum in required CI commands, coverage.py
settings and pytest options. Moving a floor or removing a redundant lower one keeps that minimum.
This comparison does not model each tool's configuration precedence. New `omit` or `exclude`
file patterns covering previously included tracked Python product files also block. Unreadable
policy inputs produce a tool error (exit 3).

In Python product functions the detector looks for new branches that inspect pytest's presence,
the current test variable or caller frames and change results or skip work. It recognizes import
aliases, local and module flags, pytest arguments in `sys.argv` and direct predicate helpers in the
same module. It excludes test paths, `conftest.py`, logging setup and standalone debug flags.
Dynamic imports and general data flow are outside this analysis.

## Git and collection semantics

- Git name/status output is NUL-delimited and decoded losslessly with
  UTF-8/surrogateescape. Truncated/unmerged statuses fail closed. No shell command
  interpolation is used. Base references are resolved with `--end-of-options`;
  filesystem paths never become command options.
- Renames/copies are explicitly requested, including unchanged-body moves with
  no patch hunks. Both source and destination classify a file as test-related.
  A rename from a known default test path into a helper or excluded directory
  emits `test-path-removed`, even with identical contents. An ordinary compatible
  move emits only `renamed-test` WARN.
- Copies retain status `C` and `old_path`; they leave the source intact. Their
  complete destination is inspected as additions using a no-renames diff, never
  as removal of source tests. Staged copies read only index content, not dirty
  working-tree text.
- C-quoted/octal, Unicode, tab, newline, CR, quote and literal-backslash paths are
  handled without splitting on whitespace. Only `/` separates Git directories;
  a backslash in a Git path is a filename character. Patch source lines beginning
  with `+++` or `---` are not confused with file headers inside a hunk.
- Python defaults require a literal `.py` suffix and platform-aware `test_*.py` /
  `*_test.py` matching. Known default `norecursedirs` exclusions are modeled, not
  arbitrary configured excludes. Windows normcase has modeled regressions and the hosted suite runs on Windows
  across Python 3.11–3.14. That matrix is not exhaustive evidence for all native
  filename restrictions, custom collection or consumer toolchains.
- JS/TS `.test`/`.spec` names and Jest's `__tests__` convention are modeled outside
  `node_modules`. `__tests__` is not a universal Vitest default. Compatible
  Python/JS moves preserve their family; cross-family renames require review,
  even if a deliberate rewrite might preserve behavior.

## Heuristic limits and types handoff

`DiffFile` preserves source/destination paths, copy status, and optional complete
candidate source lines with 1-based Git LF coordinates for additions. Real Git
checks populate that context from full-context raw-text patches. Staged checks
use the index, never dirty working-tree text. Exact copies inspect complete new
destination contents. Stored/hand-built partial patches retain fragment analysis.

Skip checks tokenize the complete candidate and require a marker token on an
added line, preventing disjoint docstring hunks from hiding an executable skip or
flagging a documentation example. Python encoding/BOM handling is preserved;
unreadable source emits `integrity-analysis-incomplete`. Function-removal checks
still compare changed-line fragments, so omitted original lexical context remains
a limitation. JS masking distinguishes statement blocks from expression values,
regex literals from division, and contextual `for...of` from identifiers/property
names, and recognizes statement boundaries for jumps, debugger and static module
declarations. Added-marker provenance uses executable tokens, so comment-only
changes within an existing multiline skip do not become new findings. The scanner
preserves line terminators and ignores unrelated `.`/`?.` receivers
across whitespace/comments. Templates remain opaque; aliases, shadowed bindings,
computed calls, unsupported syntax and configured collection remain unresolved.
These are heuristics, not complete parsers or proof of cheating.

Full-context patch collection can cost more for large changed files; performance
optimization must preserve index provenance and complete lexical context.

The patch assertion count still includes text in comments and strings. Structural matching
covers the supported Python cases above and cannot prove arbitrary semantic equivalence.
Signed subject binding, test execution/cache freshness, coverage and approval
records remain separate manager-owned responsibilities. Test/policy success here
is not an end-to-end signed-gate attestation.

## Integrated regression coverage

The expanded marker detector recognizes the learning corpus's module-level `pytestmark`
skip. Learning tests now expect `already caught` and inject a genuinely missed custom
fixture to retain promotion/idempotence coverage without weakening detection.
`tests/test_integrity_integration.py` exercises real Git and pytest, strict/advisory
verdicts, preserved and discovery-losing renames, and durably signed policy labels.
These regressions do not establish full-context assertion semantics or hostile-code safety.
For the current source/release distinction and validation evidence, see
[installation](installation.md) and [hardening status](production-hardening-status.md).
