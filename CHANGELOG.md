# Changelog

All notable changes follow [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.3.0] - Unreleased

On hold: see [why](docs/production-hardening-status.md#why-v030-is-on-hold).

See [upgrading from v0.2.0](docs/installation.md#upgrade-from-v020). The v0.2.0 Git hook can commit to your
real repository from a linked worktree; upgrade if you use it.

### Added

- [Integrity checks](docs/integrity-policy.md) for changes outside the tests. Strict mode blocks required
  CI commands that are dropped, filtered or made optional, lower effective coverage floors, new coverage
  exclusions for product code, and new product branches that behave differently under test.
- First-run base coverage accepts a provisioned Python environment without `uv.lock` for
  identical static dependency and build inputs, including `requirements*.txt`. JSON and
  signed evidence record both Python environments. A mismatch returns 3.
- Newly bootstrapped mixed baselines enforce separate Python and JS/TS coverage floors.
  An existing mixed baseline with one number still applies it to both languages if it names its metric and
  languages. v0.2.0 baselines do not, and block until they are replaced.
- The GitHub Action installs the gate in its own environment and runs the tests with the project's
  Python (`python` input, 3.9 or later). It also accepts `merge_group` events, a `base` and a
  `working-directory` input, and reports the exit code as an output. Before, it installed
  the gate into a fresh Python 3.11 without the project's dependencies. CI now runs the Action on
  separate Python and Jest projects, on Linux and Windows.
- Jest and Vitest run directly from `node_modules`, also when a parent directory in the repository
  has it. The `test` script decides which one, and naming both is missing evidence. Nothing is downloaded, and a missing runner is reported as missing evidence (exit 3).
- A public benchmark of 48 cheating and 32 honest changes, with a scorer that credits only the
  intended reason. CI fails when any case gets worse. See [benchmark](benchmark/README.md).
- `check --time-budget SECONDS` sets a shared deadline from collection through
  cleanup and signing. The default is 1800 seconds. Budget exhaustion and
  incomplete execution evidence return 3. Completed test failures, missing
  frameworks and runs with no executed tests still return 1.
- **Original-test replay** for pytest projects. When a change edits test inputs, the gate also runs
  the tests as they were before the change against the changed code, and names each original test
  that no longer passes or no longer runs. A change that leaves test inputs alone costs nothing
  extra. `--no-replay` turns it off and records that. The verdict gains a `replay` object.
- `check --include-untracked` reads non-ignored new files without changing Git
  metadata. It cannot combine with `--staged`.
- `check --suites-file PATH` loads operator-owned suite definitions with the same
  argv validation, overriding repository configuration and `--suite-base`.
- Check JSON schema version 1 adds `schema_version`, `tool_version`, `base_commit`
  and `tool_error`. Exit 3 distinguishes tool errors from a failed verdict (1).
  See the [integration contract](docs/agent-integration.md).
- Explicit reviewed configured suites for multiple packages, with required command
  statuses and exit-code evidence; configured coverage remains unsupported.
- Strict required-coverage evidence, immutable trusted-baseline capture and explicit
  frozen-base measurement with dependency-compatibility checks.
- Reviewed coverage-floor provenance, real Jest/Vitest coverage fixtures and locked
  Linux/Windows Python 3.11–3.14 CI, distribution builds and installed-wheel smoke tests.
- Experimental digest-pinned Linux Docker API with bounded snapshots/capture and
  opt-in live probes for host boundaries, resources, failure and cancellation cleanup.

### Changed

- A release is refused when its code or distributions differ from the qualified ones, or its recorded results miss a
  threshold. The results themselves are the maintainers' own measurement. CI also installs the sdist
  and lets both packages judge real changes and continue a v0.2.0 log.
- `verify-log` only reads. It returns 0 for an intact log, 1 for a tampered or erased one and 3 when it cannot
  be read. An empty log used to count as intact. `--expect-head HASH` also detects removed newest entries.
- The gate refuses to add to a log without its entries or keys, or with a changed newest entry, and says how to
  recover, instead of starting over silently. `verify-log` checks every entry. New entries also sign their time. Entries written by 0.2.0 still verify.
- Signed evidence includes the framework, each suite's outcome, and what the original-test replay ran and found.
- Local commands retain the last 64 KiB per stream and replace invalid UTF-8.
  The gate stops background children on exit, timeout, Ctrl+C, POSIX SIGTERM
  or SIGHUP, and Windows Ctrl+Break using process groups or Job Objects.
- The required `gate` checks the proposed merge with the reviewed base engine
  and separately with the candidate engine. Both must pass. See the
  [rollout and review requirements](CONTRIBUTING.md#protected-self-check).
- `check` attributes changes from the unique merge base with `HEAD` while keeping
  `--base` as the policy commit. JSON and signed evidence record both commits and
  candidate `HEAD`. Unproven ancestry and differing edits to the same path on
  both sides block with exit 3. Shallow checkouts work without a fetch when
  either commit is a visible ancestor of the other. Otherwise the Action tries
  to fetch full history.
- Source defaults to required coverage and strict high-risk integrity policy, with
  effective policies/status recorded in JSON and signed evidence. These defaults
  must be controlled by the trusted operator, not candidate inputs.
- Diff analysis includes rename/copy/discovery and executable skip-marker context;
  syntactic assertions and other heuristics retain documented limitations.

### Fixed

- A configured suite whose tool is a mise or Volta shim says so and how to fix it. The gate used to start the
  version manager instead of the tool, which failed without a reason.
- Ending the gate with SIGTERM or SIGHUP, as a cancelled CI job does, removes its temporary files and worktrees
  before it exits. A second signal, or Ctrl+C, does not interrupt that clean-up. If a new
  coverage baseline cannot get its signed entry, the gate removes it again. If that fails too, the check still blocks
  but the file stays, so look for a leftover baseline after a `log-unavailable` failure.
- Python files that no test runs count as uncovered in a folder with brackets in its name too. coverage 7.18 reads
  such a path as a pattern, so they were missing from the report and coverage looked too high.
- Changes that select no language now run the built-in suites found in the reviewed
  commit, even without a baseline. A project with no tests still fails.
- Required coverage rejects reports with missing or impossible file counts or file
  counts that disagree with project totals. Incomplete evidence returns 3.

- The Git hook no longer hands Git's own variables, such as `GIT_DIR` and `GIT_INDEX_FILE`, to the
  project's tests. In a linked worktree, a test suite that runs `git commit` used to commit to the real
  repository, which started the hook again without end.
- `install-hook` works in linked worktrees, follows `core.hooksPath` inside the repository, refuses a hooks
  directory outside it, and never overwrites the backup of an earlier hook.
- Git collection, snapshot preparation and installed JS dependency copies now
  [enforce resource limits](docs/agent-integration.md#collection-and-preparation-limits).
  Incomplete evidence, unsafe links and exceeded limits stop verification with
  exit 3 before a partial tree can run.

- A committed coverage baseline that Git cannot read, because of a timeout or a damaged or
  partial clone, now blocks with exit 3. It previously counted as no baseline, which let
  `--coverage-policy test-only` pass and let base measurement replace the reviewed floor.
- A committed baseline that is a symlink or directory, or is under a symlink, now blocks with exit 3. The text of a
  symlink was previously read as the coverage floor.
- With `--root` below the repository top, a baseline committed at the top or under that root now
  applies to ordinary checks and configured suites. Each previously missed one of the two.
- A pytest run passes only when every collected test finished and none failed, recorded inside
  pytest from each test's own result. A `conftest.py` or plugin that forces the exit code or rewrites a
  failed report previously passed.
- `weak-assert` no longer blocks documentation, data files or real checks such as
  `assert 1 <= total`. It now also catches constant assertions such as `assert 2 == 2`.
- Git commands time out after 60 seconds. Failed worktree creation explains the
  writable Git metadata requirement and returns CLI exit 3. Read-only Git base
  measurement and staged execution remain unsupported; no fallback runs.
- Regression tests cover Git failure paths and explicit-SHA baseline selection,
  which already failed closed and used committed baselines in the audited source.
- Trusted coverage-baseline families remain required for docs/workflow-only changes
  and augment, rather than replace, changed-language requirements.
- Docker preflight rejects missing, false or malformed resource-capability support
  before image inspection/container creation.
- Live nonzero-exit probes allow container startup time without weakening the
  deliberately short timeout probe; modeled slow-startup regressions cover both.

### Security

- Docker gate routing and untrusted eval still fail closed: the experimental API and
  bounded live Linux evidence do not establish production untrusted execution.
- No production-readiness certification or externally anchored attestation is implied. See [current status](docs/production-hardening-status.md).

## [0.2.0] - 2026-08-03

### Added

- Versioned corpus of 20 deterministic Python, JavaScript, and TypeScript agent tasks with
  category, difficulty, and protected-verifier metadata.
- Built-in OpenAI Codex CLI and Claude Code CLI adapters alongside the trusted generic argv-list
  adapter.
- Escaped, deterministic static HTML evaluation reports with exact reported cost, usage coverage,
  failure reasons, task/category detail, and equal-window comparisons.
- Direct JSON report-file output for reproducible, machine-readable evidence artifacts.
- Optional comparison omission for one-shot corpora whose ordered task halves are not a trend.
- Linux and Windows adapter, corpus, migration, and HTML security regression tests across
  Python 3.11 through 3.14.
- CI-generated empty-history HTML artifact; no external-agent scores are invented.
- Published a complete, comparison-free v0.2.0 Codex corpus run with HTML, JSON, hashes,
  environment disclosure, and a CI regression check over all 20 task records.
- Explicit `--trusted-unrestricted` opt-in for reviewed fixtures when a built-in CLI sandbox
  is incompatible with the host; safe permission controls remain the default.

### Security

- Documented the evaluation runner as trusted-local process containment, not a sandbox.
- Kept `shell=False`, bounded output, timeouts, minimal child environment, immutable verifier
  protection, and non-persistence of agent output and workspace contents.
- Requested clean/safe built-in CLI modes to reduce benchmark contamination from local setup.
- Made the composite GitHub Action install its own pinned source instead of a mismatched PyPI name.

### Compatibility

- Legacy SQLite histories migrate additively; unknown usage remains `NULL`, and cost remains
  integer USD micros.
- Declared Python 3.11 through 3.14 support and complete PyPI project links.
