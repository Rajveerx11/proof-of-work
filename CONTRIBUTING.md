# Contributing to Proof-of-Work

Thanks for helping catch cheating agents. The project runs on one principle —
**facts over opinions, and the smallest change that works.** A contribution that adds a
real detection signal, kills a false positive, or makes the gate easier to adopt is
exactly what we want.

- [Ways to contribute](#ways-to-contribute)
- [Development setup](#development-setup)
- [The golden rule: no false positives without a test](#the-golden-rule-no-false-positives-without-a-test)
- [Adding a detector check](#adding-a-detector-check)
- [What stays out of the signed verdict](#what-stays-out-of-the-signed-verdict)
- [Pull requests](#pull-requests)
- [Reporting security issues](#reporting-security-issues)
- [License](#license)

## Ways to contribute

- **New detector checks** — catch a cheat class we miss.
- **Kill false positives** — a check that fires on honest code erodes trust and gets the
  whole tool disabled. Fixing that is as valuable as a new check.
- **The cheat corpus** — sanitized, real examples of agents gaming tests make every
  check sharper.
- **Language support** — today Python + JS/TS; add rules for more.
- **Docs, bug reports, adoption glue** — hooks, CI recipes, clearer errors.

Not sure where to start? Open an issue describing the cheat you want to catch, and we'll
figure out the smallest check that catches it.

## Development setup

```bash
git clone https://github.com/Rajveerx11/proof-of-work
cd proof-of-work
uv sync --locked --extra dev  # install the reviewed lockfile into .venv
uv run --frozen pytest -q     # CI: Linux + Windows x Python 3.11–3.14
uv run --frozen ruff check .  # use the project-pinned lint tool
```

With [just](https://just.systems) and [gitleaks](https://github.com/gitleaks/gitleaks), or
[mise](https://mise.jdx.dev) to install both, run `just setup` once, then `just check`. It runs those two plus
the real JavaScript tests, the package build, a secret scan and this project's own gate, in under a minute on a
recent laptop. It needs Linux or macOS. On Windows, use WSL or the `uv` commands above; CI covers native Windows.
Coding agents start with [AGENTS.md](AGENTS.md).

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), and Node.js 24 for the
JavaScript/TypeScript corpus and configured-suite integration tests. CI installs
Node explicitly on both operating systems. See [installation and checkout
synchronization](docs/installation.md) for upgrading an existing clone without
replacing local baselines, signing state or unrelated work.

CI also builds the wheel and source distribution, installs each in a fresh environment
outside the checkout, and lets it judge real changes. Tags run this same validation before
publishing.

### Releasing

1. Merge a pull request with the version, changelog, `RELEASE_NOTES_vX.Y.Z.md` and docs. It is the release candidate.
2. On that commit run `just qualify <hidden benchmark folder>`. It runs both benchmarks, the critical
   mutations, the tests and the build three times, and writes `reports/vX.Y.Z/`.
3. Merge a second pull request with only that folder. Its `build and validate distributions` check already
   compares the evidence with the distributions that GitHub's runner builds, before anything is final. Nothing can
   prove that the numbers were measured honestly: whoever merges this pull request vouches for them.
4. Tag that commit. The release workflow refuses to publish when anything outside the folder changed since
   the candidate, a threshold is missed, or the built distributions have other digests.

Optional provider/container integration suites are separate from default pytest
collection. Run [real JS provider tests](docs/coverage-policy.md#explicit-frozen-base-measurement)
with the installed Node/npm toolchain. The [live Docker probes](docs/isolation.md#opt-in-live-linux-probes)
require an explicitly selected, reviewed, already provisioned image; explicit
invocation without it fails, rather than skipping or pulling an image. Mocked Docker
tests are not containment evidence. No standalone typecheck is currently configured.

## The golden rule: no false positives without a test

Proof-of-Work is a **gate**. A check that blocks honest work gets the tool turned off — so
every non-trivial check ships with tests for **both**:

- a **positive** case — the cheat is caught, and
- a **negative** case — a legitimate look-alike is **not** flagged.

See `tests/test_detector.py` for the pattern: `sys.exit(1)` (a real failure) must not be
flagged as a fake pass, `db.skip(5)` must not read as a test skip, and so on.

## Adding a detector check

Checks are small, pure functions. To add one:

1. Create `proofofwork/core/detector/<your_check>.py`:

   ```python
   from ...types import Diff, Finding, Severity

   def check(diff: Diff, root: str) -> list[Finding]:
       findings = []
       for f in diff.files:
           # inspect f.added / f.removed (line text), f.is_test, f.language, f.status
           ...
       return findings
   ```

2. Register it in `ALL_CHECKS` in `proofofwork/core/detector/__init__.py`.
3. Emit `Finding(rule, severity, message, file=..., line=...)`. Choose severity carefully:
   - **`BLOCK`** — a hard cheat signal that fails the verdict on its own. Use only when
     you are confident it cannot fire on honest code.
   - **`WARN`** — suspicious; may require review. The source-tree strict integrity
     policy promotes its recognized high-risk WARN rules to BLOCK; other warnings
     do not fail alone. See [integrity policy](docs/integrity-policy.md).
4. Work from `DiffFile.added` / `.removed` line text — that's the information the check
   receives. Prefer the stdlib `ast` for deeper Python analysis.
5. Add the positive **and** negative tests (see the golden rule above).

Checks should return findings rather than raise. The engine catches detector
exceptions and emits a blocking `check-error` finding: analysis failure must not
silently pass the gate.

## What stays out of the signed verdict

The LLM judge (`proofofwork/judge/`) is **advisory only**. It may annotate a run, never
decide it. Keep its output as metadata — the verdict must stay deterministic and
reproducible from facts alone. PRs that let the judge influence `passed` will be declined.

## Pull requests

- Keep diffs small and focused — one concern per PR.
- **CI must pass**: tests on Linux/Windows x Python 3.11–3.14, plus pinned `ruff` and distribution validation.
- **The tool gates its own PRs.** `proof-of-work check` runs on your diff via
  [`.github/workflows/self-check.yml`](.github/workflows/self-check.yml) — if you touch
  tests, expect it to notice.
- An automated reviewer comments on PRs; address its findings or reply with why not.
- Write commit messages in the imperative mood ("add coverage-delta check", not "added").

### Protected self-check

The required `gate` job checks GitHub's proposed merge commit (`github.sha`).
It takes the launcher and enforcement flags from the reviewed PR base SHA.
First it installs that engine outside the merge tree using the base's locked
dependencies. It runs the tests in the candidate's own locked environment
via [`--test-python`](docs/agent-integration.md). Then a plain `proof-of-work check`
runs the candidate's own engine. **Both must pass.** The first step logs the engine commit,
candidate commit and Git tree ID. A changed checkout or incomplete verdict
returns 3. A completed negative verdict returns 1.

Locally, merge `origin/main` and commit your work before `just gate`. The recipe
uses the local remote-tracking ref and creates fresh environments. It requires
writable Git metadata and access to locked packages and build tooling. Only run
it on trusted changes. Checkout comparisons around installation and execution
can detect persistent edits and tracked file timestamp changes. They cannot prove
every intermediate state. Build hooks and tests still run as the same OS user
and can access host files. This is import separation, not process confinement.

**Review the workflow itself.** GitHub's `pull_request` event uses the workflow
from the proposed merge, so a PR can edit the steps that produce a check named
`gate`. Require code-owner approval in the branch ruleset for
`.github/workflows/`, `scripts/protected_gate.py` and the CODEOWNERS file itself,
and dismiss stale approvals on new pushes. A base launcher edit takes effect
only after merge. Keep candidate execution on `pull_request` with read-only
permissions and no secrets.

For initial rollout, review and land the launcher and CLI support first, then
enable the workflow and local recipe against that base. A missing launcher
stops the check. If the reviewed engine rejects an honest change, land the
detector fix and regression tests separately, then merge the updated base and
rerun both checks. There is no override in the PR.

## Reporting security issues

Please do **not** open public issues for vulnerabilities — see [SECURITY.md](SECURITY.md).

## License

By contributing, you agree that your contributions are licensed under the project's
[Apache License 2.0](LICENSE).
