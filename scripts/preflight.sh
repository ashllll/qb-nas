#!/usr/bin/env bash
# Local mirror of .github/workflows/gates.yml; cross-platform (Linux / macOS / Windows Git Bash).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

MODE=full
case "${1:-}" in
  "") ;;
  --fast) MODE=fast ;;
  --staged) MODE=staged ;;
  -h | --help)
    echo "usage: $0 [--fast|--staged]"
    exit 0
    ;;
  *)
    echo "unknown argument: $1" >&2
    echo "usage: $0 [--fast|--staged]" >&2
    exit 2
    ;;
esac

# 跨平台定位虚拟环境 Python 与 Ruff（兼容 POSIX .venv/bin 与 Windows .venv/Scripts）
if [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
elif [[ -x ".venv/Scripts/python.exe" ]]; then
  PYTHON=".venv/Scripts/python.exe"
elif command -v uv >/dev/null 2>&1; then
  PYTHON=""
else
  PYTHON="python"
fi

run_py() {
  if [[ -n "$PYTHON" ]]; then
    "$PYTHON" "$@"
  else
    uv run --extra dev --extra browser --locked python "$@"
  fi
}

run_ruff() {
  if [[ -x ".venv/bin/ruff" ]]; then
    .venv/bin/ruff "$@"
  elif [[ -x ".venv/Scripts/ruff.exe" ]]; then
    .venv/Scripts/ruff.exe "$@"
  elif [[ -n "$PYTHON" ]]; then
    "$PYTHON" -m ruff "$@"
  else
    uv run --extra dev --extra browser --locked ruff "$@"
  fi
}

step() { printf '\n==> %s\n' "$1"; }

TARGETS=(magnet_harvester tests run.py scripts deploy/lib_env.py)

if [[ "$MODE" == staged ]]; then
  STAGED="$(git diff --cached --name-only --diff-filter=ACM -- magnet_harvester tests run.py scripts deploy/lib_env.py)"
  TARGETS=()
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    case "$f" in
      *.py) TARGETS+=("$f") ;;
    esac
  done <<< "$STAGED"
  if [[ ${#TARGETS[@]} -eq 0 ]]; then
    echo "no staged Python files"
    exit 0
  fi
fi

PY_VERSION="$(run_py -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null | tr -d '\r' || true)"
if [[ "$PY_VERSION" != "3.11" ]]; then
  printf '检测到 Python %s，项目按 3.11 验证（.python-version）。\n' "${PY_VERSION:-unknown}" >&2
  printf '重建：uv sync --python 3.11 --extra dev --extra browser --locked\n' >&2
  exit 1
fi

step "ruff check"
run_ruff check "${TARGETS[@]}"

step "ruff format --check"
run_ruff format --check "${TARGETS[@]}"

if [[ "$MODE" != full ]]; then
  printf '\n%s gate passed\n' "$MODE"
  exit 0
fi

step "uv lock --check"
if command -v uv >/dev/null 2>&1; then
  uv lock --check
else
  echo "uv 未安装，跳过 lock 检查（CI 的 gates 会跑）" >&2
fi

step "pytest (coverage)"
run_py -m pytest tests -q --cov --cov-report=term-missing

printf '\nfull gate passed\n'
