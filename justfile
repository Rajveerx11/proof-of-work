# Local development. Keep lockfiles unchanged and test with the project environment.
default:
    @just --list

doctor:
    uv --version
    uv python find --no-python-downloads 3.12
    uv lock --check --offline

setup:
    uv sync --locked --extra dev --python 3.12

lint:
    uv run --frozen --no-sync python -m ruff check .

test:
    uv run --frozen --no-sync python -m pytest -q

check: doctor lint test
    git diff --check

status:
    git status -sb
