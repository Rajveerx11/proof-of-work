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
    git fetch --quiet origin +refs/heads/main:refs/remotes/origin/main
    git worktree add --no-track -b "$branch" "$dir" refs/remotes/origin/main
    (cd "$dir" && just setup)
    echo "Ready: $dir"

# Install pinned tools and locked dependencies
setup:
    if command -v mise >/dev/null; then mise install; fi
    uv sync --locked --extra dev --python 3.12

# Every pull request check that runs on one machine, in parallel. Commit first; it must pass before a task is done.
[parallel]
check: doctor lint whitespace test benchmark js report package gate secrets

# Confirm the lockfile is current and installed. If this fails, run `just setup`.
doctor:
    uv --version
    uv python find --no-python-downloads 3.12
    uv lock --check --offline
    uv sync --locked --extra dev --python 3.12 --check --offline

lint:
    uv run --frozen --no-sync python -m ruff check .

# Whitespace errors in this branch's commits and uncommitted changes
whitespace:
    git diff --check "$(git merge-base refs/remotes/origin/main HEAD)"

# These run beside the gate, so they leave the shared pytest cache alone
test:
    uv run --frozen --no-sync python -m pytest -q -p no:cacheprovider -n 4

# Score the gate against labeled cheating and honest changes. The known gaps must match exactly.
benchmark:
    uv run --frozen --no-sync python benchmark/score.py score benchmark/public --known-gaps benchmark/known-gaps.txt --since refs/remotes/origin/main

# Real Jest and Vitest coverage. Needs Node, npm and network access.
js:
    uv run --frozen --no-sync python -m pytest -q -p no:cacheprovider integration/test_js_coverage.py

# Render the empty-history HTML report, away from any local evaluation history
report:
    #!/usr/bin/env bash
    set -euo pipefail
    dir="$(mktemp -d)"
    trap 'rm -rf "$dir"' EXIT
    uv run --frozen --no-sync proof-of-work eval report --format html --db "$dir/eval-runs.db" --output "$dir/report.html"
    test -s "$dir/report.html"

# Build the distributions and test the installed wheel outside the checkout
package:
    uv build --clear
    bash .github/scripts/smoke-wheel.sh

# Run Proof-of-Work on this branch against the current origin/main, whose coverage floor and policy apply
gate:
    #!/usr/bin/env bash
    set -euo pipefail
    base="$(git rev-parse --verify 'refs/remotes/origin/main^{commit}')"
    if ! git merge-base --is-ancestor "$base" HEAD; then
      echo "This branch is behind origin/main. Merge origin/main, then rerun." >&2
      exit 1
    fi
    uv run --frozen --no-sync proof-of-work check --base "$base" --measure-base-coverage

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
    trees="$(git worktree list --porcelain | sed -n 's/^worktree //p')"
    while read -r tree; do
      [ -d "$tree" ] || continue
      used="$(git -C "$tree" rev-parse --path-format=absolute --git-path hooks/pre-push)"
      if [ "$used" != "$hook" ]; then
        echo "Git runs $used in $tree, not $hook. Check core.hooksPath there first." >&2
        exit 1
      fi
    done <<< "$trees"
    mkdir -p "$(dirname "$hook")"
    install -m 755 scripts/pre-push "$hook"
    echo "Push guard on: $hook"

status:
    git status -sb
