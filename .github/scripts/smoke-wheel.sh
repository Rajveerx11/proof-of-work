#!/usr/bin/env bash
set -euo pipefail

# Install the built wheel, then the built sdist, each with only its locked runtime dependencies, and let
# the installed command judge real changes. Running outside the checkout keeps local sources from hiding
# a file that the package lacks.
root="$(pwd)"
work="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/pow-dist-smoke.XXXXXX")"
trap 'rm -rf "$work"' EXIT
version="$(uv run --frozen --no-sync python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
uv export --quiet --frozen --no-dev --no-emit-project --output-file "$work/requirements.txt"
cd "$work"

expect() { # expect <exit code> <text in the output> <command>...
  local want=$1 text=$2 code=0; shift 2
  "$@" > out.txt 2>&1 || code=$?
  if [ "$code" != "$want" ] || ! grep -qF -- "$text" out.txt; then
    echo "expected exit $want and '$text', got exit $code from: $*" >&2; cat out.txt >&2; exit 1
  fi
}

git init --quiet project
git -C project config user.name fixture
git -C project config user.email fixture@example.invalid
save() { git -C project add -A; git -C project commit --quiet -m "$1"; }
printf '.proofofwork/log.*\n__pycache__/\n.coverage\n' > project/.gitignore
printf '[pytest]\npythonpath = .\n' > project/pytest.ini
printf 'def refund(n):\n    return n\n' > project/app.py
printf 'from app import refund\n\n\ndef test_refund():\n    assert refund(5) == 5\n' > project/test_app.py
save base

# The last release writes a log that the new one must accept and continue.
uv venv --quiet --python 3.12 old
uv pip install --quiet --python old/bin/python proof-of-work-agent==0.2.0 pytest coverage
printf 'def refund(n):\n    total = n\n    return total\n' > project/app.py
save honest
expect 0 PASS env PATH="$work/old/bin:$PATH" old/bin/proof-of-work check --root project --base HEAD~1

for dist in "$root"/dist/*.whl "$root"/dist/*.tar.gz; do
  rm -rf venv; uv venv --quiet --python 3.12 venv
  uv pip sync --quiet --python venv/bin/python requirements.txt
  uv pip install --quiet --python venv/bin/python --no-deps "$dist"
  expect 0 "$version" venv/bin/python -I -c 'import proofofwork; print(proofofwork.__version__)'
  expect 0 usage: venv/bin/proof-of-work --help
  expect 0 "" venv/bin/proof-of-work eval report --format html --output report.html
  test -s report.html
  uv pip install --quiet --python venv/bin/python pytest coverage # the project's own tools
  gate=(env PATH="$work/venv/bin:$PATH" venv/bin/proof-of-work)
  expect 0 intact "${gate[@]}" verify-log --root project
  expect 0 PASS "${gate[@]}" check --root project --base HEAD~1 --measure-base-coverage
  printf 'def refund(n):\n    return 0\n' > project/app.py
  sed -i.bak 's/== 5/== 0/' project/test_app.py; rm project/test_app.py.bak
  save cheat
  expect 1 "test_app.py::test_refund" "${gate[@]}" check --root project --base HEAD~1 --measure-base-coverage
  git -C project reset --quiet --hard HEAD~1
  expect 0 intact "${gate[@]}" verify-log --root project
  echo "$(basename "$dist"): installs, judges changes and continues a 0.2.0 log"
done
