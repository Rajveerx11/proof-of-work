# Installation, upgrades and local synchronization

## Choose the revision, not just the version label

The latest release is **v0.2.0**. v0.3.0 is [on hold](production-hardening-status.md#why-v030-is-on-hold): it has no tag,
release page or PyPI package yet, so the steps below that name it work only after its release. `main` already calls itself
0.3.0, so the version alone cannot prove which source revision is installed.
See the [current status](production-hardening-status.md) and [changelog](../CHANGELOG.md).

For the published release:

```sh
python -m pip install --upgrade proof-of-work-agent
```

The package is `proof-of-work-agent`; its command is `proof-of-work`. Python 3.11+
and Git are required. Runtime dependencies are cryptography and PyYAML. Test tools
and the repository's own test dependencies must be provisioned separately.

## Upgrade from v0.2.0

**If you use the v0.2.0 Git hook, upgrade first.** That hook passes Git's own variables on to your tests.
In a linked worktree, tests that run `git commit` then commit to your real repository, and each commit starts
the hook again. The hook file only starts the `proof-of-work` that Git finds on `PATH`, so upgrade that one:
run `proof-of-work check --help` in the shell you commit from. v0.3.0 lists `--measure-base-coverage`, and v0.2.0
does not.

| Change | What to do |
| --- | --- |
| A check without a trusted coverage baseline blocks. v0.2.0 only gave a notice. | In CI, add `--measure-base-coverage`. It compares with the base commit and writes nothing. For the hook, create a baseline once, with nothing staged or changed, with `proof-of-work check --staged --update-baseline`. |
| A baseline from v0.2.0 (`{"coverage": ...}`) blocks as `coverage-incomparable`, also with `--measure-base-coverage`. | [Replace it once](#replace-a-v020-baseline). |
| Weakened assertions, removed assertions or test functions, and new skips block when the detector recognizes them. v0.2.0 warned about some of them. Weaker CI checks are new findings. A removed parameter row of a test is not detected. | Review the finding. `--integrity-policy advisory` turns these findings into warnings. |
| When a change edits tests in a pytest project, the original tests run too. | Expect up to three more test runs. `--no-replay` turns it off and records that. |
| Exit code 3 means the gate could not finish. | Treat every code other than 0 as not verified. |
| The Action uses the project's own Python and `node_modules`. | Install the project's dependencies before the Action step. |

Existing evidence logs keep working: v0.3.0 verifies the old entries and continues the chain. Ordinary checks and
staged checks, such as the hook, keep separate logs. `verify-log` reads the one in `.proofofwork/`. For the other one,
run this at the top of the repository:

```sh
proof-of-work verify-log --db "$(git rev-parse --git-path proofofwork/log.db)"
```

### Replace a v0.2.0 baseline

See which kind you have with `git ls-files .proofofwork/baseline.json`.

**No output: the file is only on your computer.** Keep a copy, let the gate measure again, and compare the two
numbers yourself. Do this with nothing staged or changed: the gate then measures every language in the project, not
only the ones you are editing. The new one is kept inside `.git`, for the hook and other `--staged` checks:

```sh
mv .proofofwork/baseline.json baseline-v0.2.0.json
proof-of-work check --staged --update-baseline
```

Checks without `--staged` do not read that one. If you run them without `--measure-base-coverage`, also create theirs
with `proof-of-work check --update-baseline`.

A new baseline and the keys of a new log both need a file system with hard links. If your repository is on one without
them, such as exFAT, add `--measure-base-coverage` and `--db PATH`, where `PATH` is on a file system that has them. The
Git hook cannot work in such a repository, because it needs a baseline there.

**The path is printed: the file is committed.** A person does this once, in a new branch from a reviewed, clean main branch. The gate blocks these two commits,
because it still finds the old baseline, so `--no-verify` skips the hook for them:

```sh
git rm .proofofwork/baseline.json
git commit --no-verify -m "Remove the v0.2.0 coverage baseline"
proof-of-work check --update-baseline
git add -f .proofofwork/baseline.json
git commit --no-verify -m "Add the v0.3.0 coverage baseline"
```

Compare the new number with the old one: it is measured again, so a person has to review it. CI blocks
this one pull request for the same reason. Merge it after that review. Later changes are checked as usual.

### Go back to v0.2.0

v0.2.0 reports a log with v0.3.0 entries as tampered, because it does not know the new entry format.

1. Stop everything that can start the gate: hooks, agents and CI jobs.
2. Verify both logs with v0.3.0, as shown above.
3. Move `log.db`, `log.key` and `log.pub` out of `.proofofwork/`, with any `log.db-wal`, `log.db-shm` or
   `log.db-journal`. Do the same in the folder that `git rev-parse --git-path proofofwork` prints. If you pass
   `--db`, use that file and its folder instead: `NAME`, `NAME-wal`, `NAME-shm`, `NAME-journal`, and the same two
   key files. All logs in one folder share those keys and cannot be read or continued without them, so move every
   log in that folder together. `log.key` can sign new entries, so keep it private.
4. Install the exact version the way you installed v0.3.0: `python -m pip install proof-of-work-agent==0.2.0` in that
   environment, or `uv tool install --force proof-of-work-agent==0.2.0`. Then run `proof-of-work check --help` in the
   shell you commit from: v0.2.0 does not list `--measure-base-coverage`.
5. Do not use its Git hook in a linked worktree. The hook bug above comes back with it.

## Recommended: reviewed checkout and locked environment

Until v0.3.0 is released, choose a commit on [`main`](https://github.com/Rajveerx11/proof-of-work/commits/main), review it,
and put its full hash in place of `FULL_SHA` below. Use that full hash
in your own scripts. Commits before `86fa8f4`, such as the older checkpoint `3612633`, still have the v0.2.0 hook bug.

For a new checkout, pin the source **before installing dependencies**:

```sh
git clone https://github.com/Rajveerx11/proof-of-work.git
cd proof-of-work
git checkout --detach --no-overwrite-ignore FULL_SHA
git rev-parse HEAD
```

Compare the displayed HEAD with the hash you chose, and check that it has the hook fix:
`git merge-base --is-ancestor 86fa8f4 HEAD && echo fixed` prints `fixed`. Stop if either is wrong.
Only after that verification, install and run:

```sh
uv sync --locked --extra dev
uv run --frozen proof-of-work --help
uv run --frozen proof-of-work check --help
```

For an existing checkout, first inspect `git status --short --branch`. Continue
only on your intended `main` checkout with no tracked edits or unpublished commits.
Preserve unrelated files; do not use reset, clean, forced checkout or automatic
stashing to make synchronization succeed.

```sh
git fetch origin
git merge --ff-only --no-overwrite-ignore FULL_SHA
git rev-parse HEAD
```

Verify that HEAD is exactly the selected full SHA **before** running `uv sync`.
If this checkout is already ahead, merge may report "already up to date" without
selecting the older checkpoint: stop on that SHA mismatch rather than installing
an unreviewed revision or forcing a downgrade. After verification:

```sh
uv sync --locked --extra dev
uv run --frozen proof-of-work check --help
```

The explicit merge refuses divergence and refuses to overwrite ignored local
files that would become tracked, including an existing local baseline. Resolve
such collisions deliberately; do not silently replace a coverage floor or local
signing state. `uv sync` intentionally updates the checkout's `.venv`, not other
Python environments. `--locked` rejects an inconsistent manifest/lockfile;
`--frozen` runs against the selected lock without resolving a replacement.

These commands work in POSIX shells and PowerShell when Git and uv are installed.
On Windows, prefer the project's `.venv\Scripts\python.exe` over an unrelated
`python` alias. Git is the source of truth: sync each separate checkout explicitly,
never copy another machine's `.venv`, installed dependencies or `.proofofwork` state.

## Optional: standalone source CLI

A uv tool installation is isolated from the checkout. For this repository's
maintainer/test tools, export the lock from the **verified checkout above** and use
that same full reviewed SHA in the source requirement below. Replace the placeholder
path and ref; choose a new constraints-file location. Do not mix another revision's
constraints with the selected source commit.

```sh
uv export --frozen --extra dev --no-emit-project --no-hashes --output-file "PATH_TO_NEW_CONSTRAINTS.txt"
uv tool install --reinstall --constraints "PATH_TO_NEW_CONSTRAINTS.txt" "proof-of-work-agent[dev] @ git+https://github.com/Rajveerx11/proof-of-work.git@<full-reviewed-commit>"
uv tool list
proof-of-work check --help
```

Repeat with a new reviewed commit to upgrade; a pinned Git installation does not
silently follow a moving branch. The dev extra supplies the pinned pytest/coverage
and lint environment for this project. It does **not** install arbitrary consumer
project dependencies. The Python runner uses the interpreter that launches the
gate, unless `--test-python PATH` names the project's own one. For other repositories, pass
that option, or provision the gate and their test dependencies in the same trusted
environment. JS/TS checks also need Node/npm and installed
Jest/Vitest coverage tooling; configured suites need reviewed external executables.

Record the checkout SHA, `uv tool list`, and the installed distribution's
`direct_url.json` Git `commit_id` when verifying a source install. An editable
checkout installation instead records its local directory; use its Git SHA too.
Do not rely solely on the version label or an old command already on PATH. Reopen
PowerShell after a PATH change, or use the executable under `uv tool dir --bin`.

## First check and trust boundary

- Current source defaults to required coverage and strict integrity. A missing,
  invalid or incompatible trusted floor blocks; installation is not baseline approval.
- The checkout carries this project's reviewed committed floor. For another project,
  review its own [baseline/bootstrap or frozen-base measurement](coverage-policy.md).
  Never copy this project's numeric floor into a consumer repository.
- Stored baseline families select suites even for docs/workflow-only changes.
- `--no-tests` is detector-only evidence, not a verified test pass. Test-only and
  advisory policies are explicit trusted-operator decisions, not repair shortcuts.
- Do not reinstall hooks, regenerate keys, overwrite databases, bootstrap baselines
  or run external agents merely as an installation smoke test. `--help` and an
  empty-history report against a new temporary database need no provider credentials.
- Local gate/eval execution is trusted-only. Docker has bounded live Linux evidence,
  but `check --sandbox docker` and `eval run --untrusted` still fail closed. Installing
  the source does not enable production sandboxing. See [isolation](isolation.md).

For development validation, use the locked [contributor commands](../CONTRIBUTING.md).
Historical `reports/`, release notes and `plan/` documents do not define the
currently installed source contract.
