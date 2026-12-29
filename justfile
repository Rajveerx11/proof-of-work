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
check: doctor lint whitespace test benchmark mutations js report package gate secrets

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
    uv run --frozen --no-sync python benchmark/score.py score benchmark/public --min-caught 44 --max-false-blocks 8 --max-seconds 300 --known-gaps benchmark/known-gaps.txt --since refs/remotes/origin/main

# Prove that the named regression tests catch each critical mutation
mutations:
    uv run --frozen --no-sync python benchmark/mutations.py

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

# Check the committed tree with both the reviewed origin/main engine and this branch's engine
gate:
    #!/usr/bin/env bash
    set -euo pipefail
    export GIT_NO_REPLACE_OBJECTS=1
    base="$(git rev-parse --verify 'refs/remotes/origin/main^{commit}')" || exit 3
    head="$(git rev-parse --verify HEAD)" || exit 3
    if ! git cat-file -e "$base:scripts/protected_gate.py"; then
      echo "Missing reviewed launcher. Land the launcher and CLI support on main first." >&2
      exit 3
    fi
    dir="$(mktemp -d)" || exit 3
    trap 'rm -rf "$dir"' EXIT
    # A throwaway clone that borrows this clone's objects: no hooks, and nothing to unregister afterwards.
    git clone --quiet --shared --no-checkout --template= . "$dir/reviewed" || exit 3
    git -C "$dir/reviewed" checkout --quiet --detach "$base" || exit 3
    python="$(uv python find --no-config --no-project --system --no-python-downloads 3.12)" || exit 3
    launcher="$dir/reviewed/scripts/protected_gate.py"
    # Put the pinned tools themselves on PATH. The gate and its tests refuse mise's shims.
    tools=()
    if command -v mise >/dev/null; then tools=(mise exec --); fi
    protected=0 candidate=0
    ${tools[@]+"${tools[@]}"} "$python" -I -S "$launcher" protected "$base" "$head" || protected=$?
    ${tools[@]+"${tools[@]}"} "$python" -I -S "$launcher" candidate "$base" "$head" || candidate=$?
    exit "$((protected > candidate ? protected : candidate))"

# Qualify this commit for release, three times. Needs the hidden benchmark, which is not in this repository
qualify $hidden:
    uv run --frozen --no-sync python scripts/release_evidence.py record "$hidden" "reports/v$(uv version --short)/results.json"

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
