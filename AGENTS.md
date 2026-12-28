# Proof-of-Work

A gate that catches AI coding agents faking finished work. It reads the Git diff, re-runs the real tests
and signs a pass or fail verdict. Python 3.11+, public repository, published on PyPI as `proof-of-work-agent`.

- `proofofwork/core/` diff parsing, detectors, test runner, suites and the experimental Docker sandbox.
- `proofofwork/engine.py` turns findings into a verdict. `proofofwork/log/` signs and stores it.
- `proofofwork/interfaces/` CLI, Git hook and GitHub Action. `proofofwork/eval/` and `tasks/` benchmark agents.
- `tests/` default suite. `integration/` real Jest, Vitest and Docker tests, run explicitly.
- `benchmark/` labeled cheating and honest changes that score the gate. `known-gaps.txt` must match the score.

Read before changing: `CONTRIBUTING.md` (detector rules), `docs/production-hardening-status.md` (what is and
is not finished), `docs/agent-integration.md` (the JSON and exit-code contract that other tools rely on).

## Commands

- `just task <branch>` creates a worktree from the latest `main` and installs dependencies.
- `just check` runs lint, tests, the benchmark, real JS tests, the package build, this project's own gate and a secret scan.
  Commit first: the gate's diff and the secret scan leave out untracked files.
- `just test`, `just gate` and the other steps also run alone. CI adds Windows and Python 3.11 to 3.14.
- `just guard-on` installs an optional local hook, once per clone, that blocks pushes to `main`.
- When you add a CI step that can run locally, add it to `just check`.

## Working alongside other agents

- One task = one worktree = one branch = one pull request. Never edit in the main checkout; it is the owner's.
- Before starting new work, run `gh pr list`. If it overlaps an open pull request, stop and tell the owner.
  Reviewing or continuing a pull request you were given is fine.
- The pull request description holds the goal, status and handoff. Keep it current; do not add status files.
- Run `just secrets` before every push. Before asking to merge, `git fetch origin`, merge `origin/main`,
  and run `just check`.
- A different agent reviews each pull request. The owner merges, or tells an agent to, once CI and the review
  both cover the latest commit.
- Git stashes are shared by all worktrees. Commit work in progress to your branch instead.

## Rules

- Done means `just check` passes. If it cannot, say why. Never skip, delete or weaken a test to get green.
- Never get past our own gate with `--no-tests`, `--integrity-policy advisory`, `--coverage-policy test-only`
  or a new baseline. If a finding is wrong, fix the detector and add a test for the honest case.
- Every detector change needs a test that catches the cheat and a test that leaves honest code alone.
- Every bug fix comes with a test that fails without the fix.
- Facts decide the verdict. The LLM judge stays advisory and never changes `passed`.
- Uncertainty blocks. Missing, stale or unreadable evidence must never become a pass.
- Only the owner approves changes to `.proofofwork/baseline.json`, `docs/coverage-baseline-provenance.json`,
  published `reports/`, runtime dependencies, versions, tags and releases. A pushed `v*` tag starts the PyPI release.
- Local runs are not isolated. Never point the gate or `eval run` at a repository you do not trust, and never
  describe the Docker sandbox as finished.
- Everything here is public: code, issues, pull requests and CI logs. Keep private projects, personal details and
  local paths out. Report vulnerabilities the way `SECURITY.md` says, never in a public issue.
- Never commit secrets or `.proofofwork/log.*`. Never bypass the push guard or Git hooks.

When an agent repeats a mistake, propose a test or one line here. The owner approves it.
