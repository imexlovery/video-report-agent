#!/usr/bin/env bash
# Called in a disposable snapshot by Git, or a clean checkout by Actions.
set -euo pipefail
case ${1:-} in
    commit|push|ci) ;;
    *) echo "Usage: bash scripts/check.sh commit|push|ci" >&2; exit 2 ;;
esac

sync_args=(--locked --quiet)
if [[ $1 == ci ]]; then sync_args+=(--extra enhancement); fi
uv sync "${sync_args[@]}"
uv run --no-sync ruff check .
if [[ $1 == commit ]]; then
    uv run --no-sync pytest -q tests/test_readme.py
    exit
fi

uv build --wheel --out-dir .local/ci-dist
if [[ $1 == push ]]; then
    uv run --no-sync pytest -q tests/test_readme.py tests/test_report_modes.py tests/test_next_bridge.py
else
    uv run --no-sync pytest -q -rs
fi
