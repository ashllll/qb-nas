#!/usr/bin/env bash
# 新建隔离 worktree：从 origin/main 起分支，跨平台复用/同步依赖与 husky shim。
# 用法：bash scripts/worktree.sh <name> [branch]
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
  echo "usage: $0 <name> [branch]" >&2
  echo "  name: worktree 目录名，例如 64-api-timeout" >&2
  echo "  branch: 默认 feat/<name>" >&2
  exit 2
fi

case "${1:-}" in
  -h | --help)
    echo "usage: $0 <name> [branch]"
    echo "  name: worktree 目录名，例如 64-api-timeout"
    echo "  branch: 默认 feat/<name>"
    exit 0
    ;;
esac

NAME="$1"
BRANCH="${2:-feat/$NAME}"
COMMON_DIR="$(git rev-parse --path-format=absolute --git-common-dir)"
MAIN_ROOT="$(dirname "$COMMON_DIR")"
WORKTREE_ROOT="${QB_NAS_WORKTREE_ROOT:-$(dirname "$MAIN_ROOT")/qb-nas-factory-worktrees}"
WORKTREE="$WORKTREE_ROOT/$NAME"
REMOTE_URL="${QB_NAS_REMOTE_URL:-$(git -C "$MAIN_ROOT" remote get-url origin 2>/dev/null || true)}"

if [[ -z "$REMOTE_URL" ]]; then
  echo "无法获取 git origin 远端地址，请通过 QB_NAS_REMOTE_URL 指定。" >&2
  exit 1
fi

if [[ -e "$WORKTREE" ]]; then
  echo "worktree 已存在: $WORKTREE" >&2
  exit 1
fi

git fetch -q "$REMOTE_URL" main:refs/remotes/origin/main
if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
  git worktree add "$WORKTREE" "$BRANCH"
else
  git worktree add -b "$BRANCH" "$WORKTREE" origin/main
fi

IS_WINDOWS=0
case "$(uname -s 2>/dev/null || true)" in
  MINGW*|MSYS*|CYGWIN*) IS_WINDOWS=1 ;;
esac

if [[ "$IS_WINDOWS" == "1" ]]; then
  # 防止 Windows 上 100644/100755 权限漂移污染 diff
  git -C "$WORKTREE" config core.filemode false || true
  if command -v uv >/dev/null 2>&1; then
    (cd "$WORKTREE" && uv sync --python 3.11 --extra dev --extra browser --locked)
  fi
  if [[ -d "$MAIN_ROOT/node_modules" && ! -e "$WORKTREE/node_modules" ]]; then
    if command -v cygpath >/dev/null 2>&1; then
      win_src="$(cygpath -w "$MAIN_ROOT/node_modules")"
      win_dst="$(cygpath -w "$WORKTREE/node_modules")"
      cmd //c mklink //J "$win_dst" "$win_src" >/dev/null 2>&1 \
        || echo "提示：未能建立 node_modules 目录联接，请在新 worktree 运行 npm ci。" >&2
    else
      echo "提示：请在新 worktree 运行 npm ci 安装前端/钩子依赖。" >&2
    fi
  fi
else
  link_if_present() {
    local src="$1" dst="$2"
    if [[ ! -e "$src" ]]; then
      echo "跳过（主仓不存在）: $src" >&2
      return 0
    fi
    if [[ -e "$dst" || -L "$dst" ]]; then
      return 0
    fi
    ln -s "$src" "$dst"
  }
  link_if_present "$MAIN_ROOT/.venv" "$WORKTREE/.venv"
  link_if_present "$MAIN_ROOT/node_modules" "$WORKTREE/node_modules"
fi

if [[ -d "$MAIN_ROOT/.husky/_" ]]; then
  mkdir -p "$WORKTREE/.husky"
  cp -R "$MAIN_ROOT/.husky/_" "$WORKTREE/.husky/_"
else
  echo "警告：主仓没有 .husky/_，pre-commit 不会运行；先在主仓执行 npm run prepare。" >&2
fi

PY=""
if [[ -x "$WORKTREE/.venv/bin/python" ]]; then
  PY="$WORKTREE/.venv/bin/python"
elif [[ -x "$WORKTREE/.venv/Scripts/python.exe" ]]; then
  PY="$WORKTREE/.venv/Scripts/python.exe"
fi
if [[ -n "$PY" ]]; then
  VERSION="$("$PY" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
  if [[ "$VERSION" != "3.11" ]]; then
    echo "警告：worktree .venv 是 Python ${VERSION}，项目按 3.11 验证。" >&2
    echo "执行：uv sync --python 3.11 --extra dev --extra browser --locked" >&2
  fi
fi

printf 'worktree: %s\nbranch: %s\n' "$WORKTREE" "$BRANCH"
