# Local development. Keep lockfiles unchanged and test with the project environment.

# Use the tool versions pinned in mise.toml when mise is installed.
export PATH := home_directory() / ".local/share/mise/shims" + ":" + env("PATH")

# List commands
default:
    @just --list --unsorted

# Start a task: new worktree and branch from the latest main, ready to work in
task $branch:
    #!/usr/bin/env bash
    set -euo pipefail
    git check-ref-format --branch "$branch" >/dev/null
    dir="$HOME/.worktrees/proof-of-work/$branch"
    git fetch --quiet origin main
    git worktree add --no-track -b "$branch" "$dir" origin/main
    (cd "$dir" && just setup)
    echo "Ready: $dir"

# Install pinned tools and locked dependencies
setup:
    if command -v mise >/dev/null; then mise install; fi
    uv sync --locked --extra dev --python 3.12

# Every CI check that runs on one machine, in parallel. Commit first; it must pass before a task is done.
[parallel]
check: doctor lint whitespace test js package gate secrets

doctor:
    uv --version
    uv python find --no-python-downloads 3.12
    uv lock --check --offline

lint:
    uv run --frozen --no-sync python -m ruff check .

# Whitespace errors in this branch's commits and uncommitted changes
whitespace:
    git diff --check "$(git merge-base origin/main HEAD)"

test:
    uv run --frozen --no-sync python -m pytest -q

# Real Jest and Vitest coverage. Needs Node, npm and network access.
js:
    uv run --frozen --no-sync python -m pytest -q integration/test_js_coverage.py

# Build the distributions and test the installed wheel outside the checkout
package:
    uv build --clear
    bash .github/scripts/smoke-wheel.sh

# Run Proof-of-Work on this branch. The merge base stops newer work on main looking like deletions.
gate:
    uv run --frozen --no-sync proof-of-work check --base "$(git merge-base origin/main HEAD)" --measure-base-coverage

# Scan this branch's history and tracked or staged changes for secrets (not untracked files)
secrets:
    gitleaks git --no-banner --redact --log-opts='--diff-merges=first-parent HEAD'
    gitleaks git --pre-commit --no-banner --redact
    gitleaks git --pre-commit --staged --no-banner --redact

# Block direct pushes to main from every worktree of this clone, whatever branch it is on
guard-on:
    #!/usr/bin/env bash
    set -euo pipefail
    hook="$(git rev-parse --path-format=absolute --git-common-dir)/hooks/pre-push"
    if [ -e "$hook" ] && ! cmp -s scripts/pre-push "$hook"; then
      echo "A different pre-push hook exists at $hook. Combine them by hand, or delete it and rerun." >&2
      exit 1
    fi
    if git config core.hooksPath >/dev/null; then
      echo "core.hooksPath is set, so git would ignore this hook. Unset it first." >&2
      exit 1
    fi
    install -D -m 755 scripts/pre-push "$hook"
    echo "Push guard on: $hook"

status:
    git status -sb
