# Agent integration and check JSON schema

This contract ships in the unreleased 0.3.0 source. It does not change v0.2.0.

## Trust inputs and read-only Git

An agent-facing caller must pass a reviewed **full commit SHA** to `--base`, never
`HEAD`. Ordinary `--base HEAD` preserves trusted-local behavior: it may read the
working-tree `.proofofwork/baseline.json`. An explicit SHA reads the baseline from
that commit, even when the candidate lowers, raises or deletes its copy. Freeze
the reviewed SHA outside candidate control before invoking the gate.

The collector pins the policy commit (`--base`) and candidate commit (`HEAD`).
Detectors compare the working tree or staged index against their unique merge
base. A test added only on the policy branch is outside this diff. Deleting a
test present at the fork still blocks. Baselines, base coverage measurement and
suite configuration discovery stay tied to the policy commit. When `--suite-base`
names the same ref as `--base`, both use the same pinned commit.

Shallow checkouts work when the policy and candidate commits are identical or
one is a visible ancestor of the other. This covers ordinary `HEAD` checks,
the staged hook and a PR merge checkout with its base parent at `fetch-depth: 2`.
For diverged tips, a shallow boundary could hide another merge base even when
one fork is visible. The CLI returns 3 in that case and never fetches history.
The composite Action tries to unshallow only when the base is missing or neither
ancestor path is visible. Use `fetch-depth: 0` to supply full history up front.

Missing refs, unrelated commits and multiple merge bases also return 3.
The same applies when both sides changed a path differently, even on separate
lines. Merge or rebase onto the reviewed commit and rerun. Identical
tracked results need no reconciliation. A branch pass does not establish
compatibility with later upstream changes. Check the proposed merge before merging.

`--include-untracked` includes files returned by `git ls-files --others
--exclude-standard -z`. It is opt-in. Ignored files remain excluded. New files
receive the same language/test classification and detector passes as tracked files.
Collection reads raw bytes without filters, textconv, staging, or Git metadata
writes. Symlinks contribute their link text, not target contents. Unsupported file
types and unreadable inputs fail closed. `--staged` cannot combine with this flag:
staged checks continue to analyse only the index.

Stop candidate writers while checking. This flag does not freeze the whole
working tree or validate candidate-controlled ignore rules. The operator must
protect ignore policy if ignored files are relevant to verification.

For an externally isolated candidate with no committed coverage baseline:

```sh
proof-of-work check --root /candidate --base "$REVIEWED_BASE_SHA" \
  --include-untracked --suites-file /operator/suites.json \
  --coverage-policy test-only --db /operator-output/gate.db --json
```

The suites file uses the [configured-suite schema](configured-suites.md). It
overrides repository suite configuration and `--suite-base`. All required suites
still run. Missing/malformed external files fail closed, with no candidate fallback.
This mode reports exit-code evidence only and cannot bypass a committed coverage
floor. For required coverage, provision and commit a reviewed floor ahead of time,
omit `--suites-file`, and retain the default required coverage policy.

Base measurement (`--measure-base-coverage`) and staged execution still create
Git worktrees. They require writable Git metadata. Failure, including read-only
`.git`, produces a specific reason and exit 3. No local fallback or archive path
is provided. Unstaged checks with a pre-existing floor, and external exit-code
suites without a floor, do not need a worktree.

## Time and output limits

`check --time-budget SECONDS` accepts a positive integer. The default is 1800
seconds (30 minutes), shared across collection, preparation, base measurement,
all suites, reporting, cleanup and signing. The Python API uses
`engine.check(..., time_budget=1800)`. Each Git command still has a 60-second
limit. Individual command limits also apply. Raising the overall budget does
not extend those limits.

On budget exhaustion, rerun with a larger budget or reduce the cost of the
check. Exit 3 means the evidence is incomplete. A check cannot pass after its
deadline. The gate checks elapsed time between phases and limits subprocess
waits to the remaining time. Filesystem operations and mandatory cleanup can
delay return beyond the deadline. Use an external watchdog for a hard wall-clock
cutoff.

Local commands retain the last 64 KiB of each output stream in memory. Invalid
UTF-8 is replaced. These tails are diagnostics only. Test reports and exit
statuses supply the evidence. On timeout, Ctrl+C or normal command exit, the
gate stops the command's POSIX process group or Windows Job Object before
waiting for output to close. On POSIX SIGTERM or SIGHUP and Windows Ctrl+Break,
the gate also stops the command tree before exiting with the signal's usual
status. A process that leaves its POSIX group can escape cleanup. Local
execution still requires trusted code.

Neura must provide confinement, disable network access, and protect the installed
gate, suite definitions, base SHA, tool PATH, dependencies and signing/log state.
Use an operator-owned `--db` path. Candidate tests remain executable untrusted code.
argv validation is not a sandbox. The local backend is still labelled
`trusted-local`. That label does not attest Neura's external sandbox. Do not pass
`--judge` in an offline integration. No new networking is introduced here.

`check --test-python PATH` selects a separate virtual environment's Python for
the built-in pytest, coverage and mutation runs, for the candidate and for a
measured base. Pass the path inside the environment, keeping the interpreter
symlink. The engine keeps its own interpreter. Configured suite commands are
unchanged. Omit the option to use the engine's Python as before.

When the diff selects no built-in language, the gate looks under the checked directory
in the pinned policy commit for pytest files and a `package.json` naming Jest or Vitest.
This includes docs, workflow, template and data changes. The trusted baseline adds its
languages to either selection. Configured suites keep their own selection rules.

For first-run `--measure-base-coverage`, provision the project interpreter with pytest,
coverage and the project's dependencies. Static root Python inputs can omit `uv.lock`.
Dependency and build inputs including `requirements*.txt` must match byte for byte.
For changed inputs, provision and measure the reviewed base separately and commit a
reviewed floor. See [supported layouts](coverage-policy.md#explicit-frozen-base-measurement).
Before each Python measurement the gate records the interpreter version and installed
distribution names and versions in JSON and signed evidence. Missing or different
identities return 3. They do not prove the origin or contents of the installed files.

## Exit status

| Code | Meaning |
| --- | --- |
| 0 | A passing verdict was produced. Inspect evidence scope: `--no-tests` is detector-only. |
| 1 | The gate produced a failing verdict, such as a detector finding, test failure, no framework found, no tests run or rejected coverage policy. |
| 3 | The check could not complete: time budget exhausted, interrupted or missing execution evidence, Git failure/timeout, unusable arguments, suite input error from either source, missing snapshot dependencies, failed Git snapshot setup, log failure or uncaught internal exception. |

If a built-in runner leaves an unknown result (`tests.framework` is set and
`tests.passed` is null), the check returns 3. A completed run that skipped
every test returns 1.
An otherwise passing run with a missing, empty, malformed or inconsistent required
coverage report returns 3. File counts must agree with the project totals.

For caught tool errors, JSON retains `passed: false` and adds a nonempty
`tool_error`. Existing findings and reasons are retained where available. Argument
parser errors write usage/error text to stderr without a JSON object and return 3.
`--help` remains exit 0. Other subcommands keep their existing exit contracts.
Treat every nonzero exit, missing/malformed JSON, signal termination or external
timeout as failure. A failure may contain partial evidence, not a usable pass.

## Verify the evidence log

Keep the latest verdict's `entry_hash` outside the checkout and signing host.
To require that exact head, run

```sh
proof-of-work verify-log --expect-head "$saved_entry_hash"
```

The default file is `.proofofwork/log.db` under `--root`. Use `--db PATH` to
select another log. Verification reads only the database and adjacent `log.pub`.
It never creates a database, journal or key.

| Exit | Meaning |
| --- | --- |
| 0 | The nonempty chain verifies and matches the expected head if supplied. |
| 1 | The log is missing or empty, a link, digest or signature is invalid, or the head differs. |
| 3 | Verification could not read a consistent database, decode an entry or load the public key. Stop writers and retry if a SQLite journal is pending. |

Without an external head, deleting the newest rows can leave a valid prefix.
An older saved hash also differs after a legitimate append. Protect the public
key and saved hash independently. Anyone with the private key can sign a
replacement history. New rows sign the stored timestamp through the entry
hash. v0.2.0 rows still verify with their original hashes, which omit `ts`.

Appending checks the last entry and its link to the preceding hash under a
write lock. Use `verify-log` to check the whole history. If the keys are lost
or mismatched, restore the matching database and key pair. To deliberately
start over, stop writers and archive `log.db`, its SQLite sidecars, `log.key`
and `log.pub` together in a secure location before running another check.

## JSON schema version 1

`check --json` emits one object. All fields below are present. Consumers must
ignore unknown fields so additive updates remain compatible. Existing field
names and types are unchanged. `schema_version` versions this JSON contract.
`tool_version` identifies the installed distribution, not the candidate.

| Field | JSON type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1` |
| `tool_version` | string | Installed `proof-of-work-agent` version. `0.0.0+unknown` for an uninstalled source tree. |
| `base_commit` | string | Full resolved `--base` commit ID, retained for compatibility. |
| `policy_commit` | string | Alias of `base_commit`, the reviewed policy source. |
| `comparison_commit` | string | Unique merge base of the policy and candidate commits used for the diff. |
| `candidate_commit` | string | Captured `HEAD`. Local working-tree, staged and untracked edits are outside this commit ID. |
| `replay` | object | Original-test replay. See below. |
| `tool_error` | string | Empty for a completed verdict. Otherwise incomplete-check reason (exit 3). |
| `passed` | boolean | Gate decision. False on tool errors. |
| `reasons` | array of strings | Human-readable decision reasons. |
| `findings` | array of finding objects | Deterministic detector/policy results. |
| `tests` | test-result object | Execution and coverage evidence described below. |
| `mutation` | object | `ran` boolean, `survived` and `killed` integer or null, `tool` string. |
| `coverage_baseline` | number or null | Selected scalar floor or the minimum of separate language floors. |
| `coverage_baseline_source` | string | Commit, `measured:<commit>`, `trusted-local`, or empty. |
| `coverage_baseline_measurements` | object | Measured or stored per-language floors (`python`, `js`). An existing scalar applies to every listed family when this map is empty. |
| `python_environments` | object | For Python base measurement, `base` and `candidate` each have a `version` string and a sorted `distributions` array of [name, version] string pairs. Empty when unused, possibly partial on failure. |
| `judge` | object or null | Optional advisory metadata. Does not decide `passed`. |
| `entry_hash` | string | Recorded log hash, or empty when unavailable. |
| `coverage_policy` | string | `required` or `test-only`. |
| `integrity_policy` | string | `strict` or `advisory`. |
| `execution_mode` | string | `trusted-local`, `detector-only` or `unavailable`. |
| `coverage_status` | string | `verified`, `not-verified` or `not-run`. |

These commit fields are empty if collection fails. New signed log predicates
include the same fields. The changeset digest covers the three commit IDs and
collected changes. It does not attest an immutable working tree. Older entries
continue to verify without the new fields.

A finding object has string fields `rule`, `message`, `file`, `evidence` and
`severity` (`block`, `warn`, `info`), plus integer `line` (0 when unavailable).

The `replay` object always has `status`:

| `status` | Meaning |
| --- | --- |
| `not-needed` | No reviewed test input changed, so the suite that passed is the original one. |
| `preserved` | Every original test that passed before still passes on the changed code. |
| `regressed` | Some do not. `replay-regression` or `replay-lost-test` names them. |
| `no-original-tests` | The comparison commit has no tests to run. |
| `inconclusive` | Replay could not compare. The check exits 3. |
| `off` | `--no-replay` was used. |
| `not-run` | Replay does not apply: no tests ran, they failed, or the project uses configured suites or only JavaScript. |

When replay looked at the change it also has `commit`, `changed_inputs` and `regressions` (at most 100
each) and `runs`, the number of extra test runs. An inconclusive replay retains
the inputs and run count available when it stopped. The signed predicate binds
all five fields, using empty lists, an empty commit and zero runs when absent.
Unchanged inputs need zero extra runs. A clean replay needs one. A comparison
and confirmation can bring the total to three extra runs.

The test-result object has:

| Field | JSON type | Meaning |
| --- | --- | --- |
| `ran` | boolean | Whether a suite executed. |
| `passed` | boolean or null | Suite result, or unknown. |
| `coverage`, `js_coverage` | number or null | Percentage evidence when available. |
| `framework`, `raw` | string | Runner identity and bounded diagnostic output. |
| `failed_tests` | array | Up to 100 pytest node IDs that failed, including failures the project reported as passes. Empty for other runners. |
| `suite_base` | string | Resolved reviewed suite commit, or empty for external suites/default runners. |
| `evidence` | string | `exit-code` for configured suites, otherwise empty. |
| `required_suites`, `executed_suites` | array of strings | Configured suite IDs. |
| `suites` | array of objects | Each has `id`, `outcome`, `raw` strings and `exit_code` integer or null. |

Configured outcomes include `passed`, `failed`, `timeout`, `unknown`, `unavailable`
and `interrupted`. Empty strings, nulls and empty arrays are intentional absence
values. They do not establish successful verification.

The signed predicate also binds the gate's `tool_version`, both policies,
`framework`, `tests_passed`, `suite_base`, required and executed suite IDs,
and each suite's `id`, `outcome` and `exit_code`. It excludes raw output.
The signed lists of suite IDs, outcomes and `cheats_caught` show up to 100
items each. If any suite list exceeds 100, `suites_sha256` covers the full
object with keys `required_suites`, `executed_suites` and `suites`, with raw
output omitted, encoded as sorted, compact ASCII JSON.

## Collection and preparation limits

| Phase | Limits |
| --- | --- |
| Diff collection | 120 seconds, 25,000 paths, 32 MiB and 1,000,000 lines across Git output and untracked content |
| Each snapshot | 300 seconds for preparation, including dependency scans and copying. The checkout and installed `node_modules` each allow 2 GiB and 250,000 entries, including directories. |
| Frozen-base dependency comparison | 250,000 entries scanned per tree, with up to 32 MiB and 1,000,000 lines of dependency inputs per tree |

Collection and preparation count toward the shared check deadline. Each Git
command gets the least of 60 seconds, the remaining phase time and the remaining
check time. Mandatory worktree removal attempts share a two-second grace period
after the check deadline. Each command has a 128 KiB diagnostic limit.
Git output is checked as it arrives. The byte and line limits include full
context and the extra patch needed for copies. The same output limits apply to
Git snapshot listings. If an untracked file replaces a staged deletion and the
old and new line counts multiply to more than 4,000,000, stage the replacement
before retrying. This avoids a potentially quadratic comparison.

Snapshot preparation counts blob sizes before checkout and checks actual sizes
and paths afterward. Submodules remain unpopulated. A shorter regular file
requires a `working-tree-encoding` or `filter` attribute in the checkout's Git
attributes. Missing tracked files still block preparation. Git access warnings
for paths inside the repository or of uncertain location also block collection.

Snapshot links must be relative and stay inside the snapshot. They may point
to missing fixtures or parent directories. Installed package links must resolve
both before and after copying, within `node_modules` or to a workspace package
directory inside the tree. Junctions, special files and unreadable entries
block preparation.

Exceeding a limit returns exit 3 with a `tool_error`. Split the change, remove
unneeded generated files or prune unused installed packages, then retry.
These limits cover collection and preparation only. They do not cap Git's own
memory, disk expansion by checkout filters or the duration of a blocking
filesystem operation. Keep external resource limits in place for the full gate.
