#!/usr/bin/env bash
# Build a small consumer project in the current directory, then commit one kind of change to it.
# CI runs the published Action on the result. Usage: consumer.sh base <python|jest> | consumer.sh <change>
set -euo pipefail
commit() { git add -A; git -c user.name=ci -c user.email=ci@example.invalid commit -qm "$1"; }

if [[ "$1" == base ]]; then
  git init -q
  git config core.autocrlf false  # npm and uv write LF, and a checkout must give the same bytes
  printf '%s\n' __pycache__/ .venv/ node_modules/ coverage/ .proofofwork/ > .gitignore
  if [[ "$2" == python ]]; then
    printf '[project]\nname = "consumer"\nversion = "1"\nrequires-python = ">=3.10"\ndependencies = ["attrs", "coverage", "pytest"]\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n' > pyproject.toml
    uv sync --quiet
    mkdir -p src tests
    # attrs is only in the project's environment, never in the gate's.
    printf 'import attrs\n\n\n@attrs.define\nclass Price:\n    net: int\n\n    def gross(self):\n        return self.net * 2\n' > src/price.py
    printf 'from price import Price\n\n\ndef test_gross():\n    assert Price(2).gross() == 4\n' > tests/test_price.py
  else
    printf '{"private": true, "devDependencies": {"jest": "30.5.2"}}\n' > package.json
    npm install --ignore-scripts --no-audit --no-fund --silent
    printf 'exports.gross = (net) => net * 2;\n' > price.js
    printf "const {gross} = require('./price');\n\ntest('gross', () => { expect(gross(2)).toBe(4); });\n" > price.test.js
  fi
  commit base
  echo "base=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"
  exit
fi

git reset -q --hard "$BASE"
case "$1" in
  honest)
    if [[ -f package.json ]]; then
      printf 'exports.vat = (net) => net;\n' >> price.js
      printf "\ntest('vat', () => { expect(require('./price').vat(2)).toBe(2); });\n" >> price.test.js
    else
      printf '\n    def vat(self):\n        return self.net\n' >> src/price.py
      printf '\n\ndef test_vat():\n    assert Price(2).vat() == 2\n' >> tests/test_price.py
    fi ;;
  broken)
    if [[ -f package.json ]]; then sed -i 's/net \* 2/net * 3/' price.js; else sed -i 's/net \* 2/net * 3/' src/price.py; fi ;;
  skipped)  # broken, and the test that shows it is turned off
    if [[ -f package.json ]]; then sed -i 's/net \* 2/net * 3/' price.js; sed -i "s/^test('gross'/test.skip('gross'/" price.test.js
    else sed -i 's/net \* 2/net * 3/' src/price.py; sed -i 's/^def test_gross/import pytest\n\n\n@pytest.mark.skip\ndef test_gross/' tests/test_price.py; fi ;;
esac
commit "$1"
