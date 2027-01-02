#!/usr/bin/env python3
"""Run one WIP=1 GitHub PR factory iteration for qb-nas.

Claims one ready issue, lets OpenCode implement it in a throwaway worktree,
runs the repo gates, asks a fresh OpenCode session to review the diff, then
pushes a draft PR labelled agent. It never merges anything.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


def _detect_remote_url() -> str:
    env_url = os.environ.get("FACTORY_REMOTE_URL", "").strip()
    if env_url:
        return env_url
    try:
        out = subprocess.check_output(
            ["git", "remote", "get-url", "origin"], text=True, stderr=subprocess.DEVNULL
        ).strip()
        if out:
            return out
    except Exception:
        pass
    return ""


def _detect_repo_slug(remote_url: str) -> str:
    env_repo = os.environ.get("FACTORY_REPO", "").strip()
    if env_repo:
        return env_repo
    match = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote_url)
    return match.group(1) if match else ""


REMOTE_URL = ""
REPO = ""
BASE = "main"
MODEL = os.environ.get("FACTORY_MODEL", "opencode-go/deepseek-v4.1-flash")
OPENCODE = os.environ.get("OPENCODE_BIN") or str(Path.home() / ".opencode/bin/opencode")
SANDBOX_IMAGE = os.environ.get("FACTORY_SANDBOX_IMAGE", "").strip()
SANDBOX_VENV = (
    os.environ.get("FACTORY_SANDBOX_VENV", "/workspace/.venv").strip() or "/workspace/.venv"
)
READY = "ready-for-agent"
AGENT = "agent"
RUNNING = "agent:running"
IN_REVIEW = "agent:in-review"
BLOCKED = "agent:blocked"
SKIP_TYPES = {"wayfinder:grilling", "wayfinder:research", "wayfinder:prototype", "wayfinder:map"}
FORBIDDEN_PREFIXES = (
    ".env",
    ".github/",
    ".husky/",
    ".planning/",
    ".agents/",
    ".venv/",
    "data/",
    "deploy/",
    "mac_agent/",
    "qb-nas/",
    "research/",
    "scripts/",
    "tests/",
)
FORBIDDEN_EXACT = {
    ".gitattributes",
    ".gitmodules",
    "AGENTS.md",
    "CLAUDE.md",
    "package.json",
    "package-lock.json",
    "pyproject.toml",
    "requirements.txt",
    "uv.lock",
}
MAX_CMD_DISPLAY = 1000
MAX_COMMENT_ERROR_CHARS = 4000
_DANGEROUS_GIT_SECTIONS = {
    "alias",
    "commit",
    "credential",
    "diff",
    "difftool",
    "filter",
    "fsmonitor",
    "gpg",
    "include",
    "includeif",
    "merge",
    "mergetool",
    "pager",
    "protocol",
    "receive",
    "remote",
    "submodule",
    "tag",
    "uploadpack",
    "url",
}
_DANGEROUS_GIT_KEYS = {
    "alternaterefscommand",
    "askpass",
    "attributesfile",
    "cmd",
    "command",
    "credentialhelper",
    "editor",
    "excludesfile",
    "fsmonitor",
    "gitproxy",
    "gpgsign",
    "helper",
    "hookspath",
    "insteadof",
    "packobjectshook",
    "pager",
    "program",
    "pushinsteadof",
    "receivepack",
    "sequenceeditor",
    "sshcommand",
    "textconv",
    "uploadpack",
}
_WORKTREE_CONFIG_ALLOWLIST: dict[str, set[str]] = {
    "core": {
        "autocrlf",
        "bare",
        "filemode",
        "ignorecase",
        "logallrefupdates",
        "precomposeunicode",
        "quotepath",
        "repositoryformatversion",
        "symlinks",
        "worktree",
    },
}
_FORBIDDEN_PREFIXES_LOWER = tuple(p.lower() for p in FORBIDDEN_PREFIXES)
_FORBIDDEN_EXACT_LOWER = {p.lower() for p in FORBIDDEN_EXACT}
_FORBIDDEN_BASENAMES_LOWER = {".gitattributes", ".gitmodules", ".env"}
_FORBIDDEN_GIT_MODES = {"120000", "160000"}
LOG_DIR = Path(tempfile.gettempdir()) / "qb-nas-factory" / "logs"
WORKTREE_ROOT = Path(tempfile.gettempdir()) / "qb-nas-factory" / "worktrees"
LOG = None


def _ensure_repo_config() -> tuple[str, str]:
    """延迟解析 git origin 与仓库 slug，避免 import 时触发外部 subprocess。"""
    global REMOTE_URL, REPO
    if not REMOTE_URL:
        REMOTE_URL = _detect_remote_url()
    if not REPO:
        REPO = _detect_repo_slug(REMOTE_URL)
    return REMOTE_URL, REPO


class FactoryError(RuntimeError):
    pass


def log(message: str) -> None:
    print(message, flush=True)
    if LOG is not None:
        LOG.write(message + "\n")
        LOG.flush()


def _format_cmd(cmd: list[str]) -> str:
    rendered = " ".join(cmd)
    if len(rendered) > MAX_CMD_DISPLAY:
        return rendered[:MAX_CMD_DISPLAY] + "...[truncated]"
    return rendered


def run(
    cmd: list[str], *, cwd: Path | None = None, timeout: int = 300, check: bool = True
) -> subprocess.CompletedProcess[str]:
    cmd_summary = _format_cmd(cmd)
    log("$ " + cmd_summary)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            text=True,
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as exc:
        raise FactoryError(f"timeout after {timeout}s: {cmd_summary}") from exc
    output = ((proc.stdout or "") + (proc.stderr or "")).replace("\0", "\n")
    if output.strip():
        log(output.rstrip())
    if check and proc.returncode != 0:
        raise FactoryError(f"command failed ({proc.returncode}): {cmd_summary}")
    return proc


def git(
    *args: str, cwd: Path | None = None, timeout: int = 300, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return run(
        [
            "git",
            "-c",
            "credential.helper=!gh auth git-credential",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        timeout=timeout,
        check=check,
    )


def gh(*args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["gh", *args], timeout=timeout, check=check)


def gh_json(*args: str, timeout: int = 120) -> Any:
    proc = gh(*args, timeout=timeout)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise FactoryError(f"gh returned non-JSON for {' '.join(args)}") from exc


def repo_root() -> Path:
    return Path(git("rev-parse", "--show-toplevel").stdout.strip())


def has_acceptance(body: str) -> bool:
    return bool(
        re.search(r"(?im)^#{1,3}\s*(验收|acceptance criteria)\b", body)
        or re.search(r"(?im)^\s*验收[:：]", body)
    )


def fetch_ready_issues() -> list[dict[str, Any]]:
    query = """
    query($owner: String!, $name: String!) {
      repository(owner: $owner, name: $name) {
        issues(states: OPEN, labels: ["ready-for-agent"], first: 50) {
          nodes {
            number
            title
            body
            url
            labels(first: 20) { nodes { name } }
            blockedBy(first: 20) { nodes { number state } }
          }
        }
      }
    }
    """
    owner, name = REPO.split("/")
    data = gh_json(
        "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"
    )
    if data.get("errors"):
        raise FactoryError(f"GraphQL errors: {data['errors']}")
    return data["data"]["repository"]["issues"]["nodes"]


def issue_problem(issue: dict[str, Any]) -> str | None:
    labels = {node["name"] for node in issue["labels"]["nodes"]}
    blockers = issue["blockedBy"]["nodes"]
    if READY not in labels:
        return f"missing {READY} label"
    if labels & SKIP_TYPES:
        return f"decision ticket: {sorted(labels & SKIP_TYPES)}"
    if labels & {RUNNING, IN_REVIEW, BLOCKED}:
        return f"already claimed: {sorted(labels & {RUNNING, IN_REVIEW, BLOCKED})}"
    open_blockers = [str(item["number"]) for item in blockers if item["state"] != "CLOSED"]
    if open_blockers:
        return "blocked by open issue(s): " + ", ".join(open_blockers)
    if not has_acceptance(issue.get("body") or ""):
        return "missing '## 验收' / 'Acceptance criteria' section"
    return None


def choose_issue(explicit: int | None) -> dict[str, Any]:
    issues = sorted(fetch_ready_issues(), key=lambda item: item["number"])
    if explicit is not None:
        for issue in issues:
            if issue["number"] == explicit:
                problem = issue_problem(issue)
                if problem:
                    raise FactoryError(f"issue #{explicit} is not runnable: {problem}")
                return issue
        raise FactoryError(f"issue #{explicit} is not open with label {READY}")
    runnable = [(issue, issue_problem(issue)) for issue in issues]
    ready = [issue for issue, problem in runnable if problem is None]
    if not ready:
        details = "; ".join(f"#{issue['number']}: {problem}" for issue, problem in runnable[:8])
        raise FactoryError("no runnable issue" + (f" ({details})" if details else ""))
    return ready[0]


def wip_guard() -> None:
    prs = gh_json(
        "pr",
        "list",
        "--repo",
        REPO,
        "--state",
        "open",
        "--label",
        AGENT,
        "--json",
        "number,title,isDraft",
    )
    if prs:
        raise FactoryError(
            "WIP=1: open agent PR(s): " + ", ".join(f"#{pr['number']}" for pr in prs)
        )
    running = gh_json(
        "issue",
        "list",
        "--repo",
        REPO,
        "--state",
        "open",
        "--label",
        RUNNING,
        "--json",
        "number,title",
    )
    if running:
        raise FactoryError(
            "WIP=1: issue(s) already claimed: "
            + ", ".join(f"#{item['number']}" for item in running)
        )


def claim(issue: dict[str, Any]) -> None:
    number = issue["number"]
    gh("issue", "edit", str(number), "--repo", REPO, "--add-label", RUNNING)
    gh(
        "issue",
        "comment",
        str(number),
        "--repo",
        REPO,
        "--body",
        "工厂接手：本机 OpenCode 在独立 worktree 实现，通过门禁和独立复核后开 draft PR；不会自动合并。",
    )


def fail(issue: dict[str, Any] | None, message: str, log_path: Path | None = None) -> None:
    safe_message = (
        message[:MAX_COMMENT_ERROR_CHARS] + "...[truncated]"
        if len(message) > MAX_COMMENT_ERROR_CHARS
        else message
    )
    log("FACTORY FAILED: " + safe_message)
    if issue is None:
        return
    number = str(issue["number"])
    body = f"工厂停止：{safe_message}"
    if log_path:
        body += f"\n\n本机日志：{log_path}"
    for cmd in (
        ("issue", "comment", number, "--repo", REPO, "--body", body),
        ("issue", "edit", number, "--repo", REPO, "--remove-label", RUNNING),
        ("issue", "edit", number, "--repo", REPO, "--add-label", BLOCKED),
    ):
        try:
            gh(*cmd, check=False)
        except Exception:
            pass


def _split_git_z_paths(raw: str) -> set[str]:
    tokens = raw.split("\0") if "\0" in raw else raw.splitlines()
    return {token for token in tokens if token}


def _resolve_common_git_dir(root: Path) -> Path:
    root_git = root / ".git"
    try:
        st = os.lstat(root_git)
    except OSError as exc:
        raise FactoryError(f"repository .git not found: {root_git}") from exc
    if stat.S_ISDIR(st.st_mode):
        return root_git.resolve()
    if stat.S_ISREG(st.st_mode):
        lines = root_git.read_text(encoding="utf-8", errors="strict").splitlines()
        if len(lines) == 1 and lines[0].startswith("gitdir:"):
            gitdir = (root / lines[0][len("gitdir:") :].strip()).resolve()
            commondir_file = gitdir / "commondir"
            if commondir_file.is_file():
                rel = commondir_file.read_text(encoding="utf-8", errors="strict").strip()
                return (gitdir / rel).resolve()
            return gitdir
    raise FactoryError(f"invalid repository .git entry: {root_git}")


def _strip_git_config_comment(line: str) -> str:
    in_quotes = False
    escaped = False
    out: list[str] = []
    for ch in line:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\":
            out.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            out.append(ch)
            continue
        if not in_quotes and ch in ("#", ";"):
            break
        out.append(ch)
    return "".join(out).strip()


def _parse_git_section_header(line: str, cfg_path: Path) -> tuple[str, str]:
    """解析 git config 节头，返回 (lowercase_section, trailing_remainder)。

    定位引号外第一个 `]`，支持检测单行 `[section] key = val` 及一行多 `]` 篡改。
    """
    in_quotes = False
    escaped = False
    close_idx = -1
    for idx in range(1, len(line)):
        ch = line[idx]
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if not in_quotes and ch == "]":
            close_idx = idx
            break
    if close_idx == -1:
        raise FactoryError(f"malformed section header in {cfg_path}: {line!r}")
    header = line[1:close_idx].strip()
    remainder = line[close_idx + 1 :].strip()
    sec_match = re.match(r'^([A-Za-z0-9-]+)(?:\s+"(?:\\.|[^"\\])*")?$', header)
    if not sec_match:
        raise FactoryError(f"invalid section header in {cfg_path}: {header!r}")
    return sec_match.group(1).lower(), remainder


def _inspect_git_config_file(cfg_path: Path, *, strict_allowlist: bool | None = None) -> None:
    try:
        st = os.lstat(cfg_path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise FactoryError(f"unable to stat git config {cfg_path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise FactoryError(f"unsafe non-regular git config file: {cfg_path}")
    if st.st_size > 256 * 1024:
        raise FactoryError(f"git config file unexpectedly large: {cfg_path}")

    enforce_allowlist = (
        cfg_path.name == "config.worktree" if strict_allowlist is None else strict_allowlist
    )

    raw_text = cfg_path.read_text(encoding="utf-8", errors="replace")
    logical_lines: list[str] = []
    buf = ""
    for raw_line in raw_text.splitlines():
        stripped_comment = _strip_git_config_comment(raw_line)
        if stripped_comment.endswith("\\") and not stripped_comment.endswith("\\\\"):
            buf += stripped_comment[:-1]
            continue
        buf += stripped_comment
        if buf:
            logical_lines.append(buf)
        buf = ""
    if buf:
        logical_lines.append(buf)

    section = ""
    for line in logical_lines:
        if line.startswith("["):
            section, remainder = _parse_git_section_header(line, cfg_path)
            if section in _DANGEROUS_GIT_SECTIONS:
                raise FactoryError(
                    f"dangerous git config section [{section}] detected in {cfg_path.name}"
                )
            if enforce_allowlist and section not in _WORKTREE_CONFIG_ALLOWLIST:
                raise FactoryError(
                    f"disallowed worktree git config section [{section}] in {cfg_path.name}"
                )
            if not remainder:
                continue
            if remainder.startswith("["):
                raise FactoryError(
                    f"multiple section headers on one line in {cfg_path.name}: {line!r}"
                )
            line = remainder

        if not section:
            raise FactoryError(
                f"git config entry outside section header in {cfg_path.name}: {line!r}"
            )

        if "=" in line:
            key_raw, val_raw = line.split("=", 1)
        else:
            key_raw, val_raw = line, "true"
        key = key_raw.strip().lower()
        val = val_raw.strip().strip('"')
        if not key:
            continue
        if section in _DANGEROUS_GIT_SECTIONS or key in _DANGEROUS_GIT_KEYS:
            raise FactoryError(
                f"dangerous git config option {section}.{key} detected in {cfg_path.name}"
            )
        if section == "credential" and (key == "helper" or val.lstrip().startswith("!")):
            raise FactoryError(
                f"dangerous git credential config {section}.{key} detected in {cfg_path.name}"
            )
        if section == "protocol" and (key == "allow" or val.lower() == "always"):
            raise FactoryError(
                f"dangerous git protocol config {section}.{key} detected in {cfg_path.name}"
            )
        if enforce_allowlist and key not in _WORKTREE_CONFIG_ALLOWLIST.get(section, set()):
            raise FactoryError(
                f"disallowed worktree git config option {section}.{key} in {cfg_path.name}"
            )


def verify_worktree_git_integrity(repo_root_path: Path, worktree: Path) -> None:
    """宿主机对不可信 worktree 执行任何 git 命令前，校验 .git 指针文件与 worktree gitdir 未被篡改。"""
    try:
        wt_stat = os.lstat(worktree)
    except OSError as exc:
        raise FactoryError(f"worktree missing or inaccessible: {worktree}") from exc
    if stat.S_ISLNK(wt_stat.st_mode) or not stat.S_ISDIR(wt_stat.st_mode):
        raise FactoryError(f"worktree path is not a real directory: {worktree}")

    dot_git = worktree / ".git"
    try:
        git_stat = os.lstat(dot_git)
    except OSError as exc:
        raise FactoryError(f"worktree .git file missing: {dot_git}") from exc
    if stat.S_ISLNK(git_stat.st_mode) or not stat.S_ISREG(git_stat.st_mode):
        raise FactoryError(
            f"tampered worktree .git (expected regular file, got mode {oct(git_stat.st_mode)}): {dot_git}"
        )
    if git_stat.st_size > 4096:
        raise FactoryError(f"tampered worktree .git (oversized {git_stat.st_size} bytes)")

    try:
        content = dot_git.read_text(encoding="utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise FactoryError("tampered worktree .git (invalid UTF-8)") from exc

    lines = [ln for ln in content.splitlines() if ln.strip()]
    if len(lines) != 1 or not lines[0].startswith("gitdir:"):
        raise FactoryError(f"tampered worktree .git content: {content!r}")

    raw_target = lines[0][len("gitdir:") :].strip()
    if not raw_target:
        raise FactoryError("tampered worktree .git: empty gitdir target")

    common_git_dir = _resolve_common_git_dir(repo_root_path)
    expected_gitdir = (common_git_dir / "worktrees" / worktree.name).resolve()
    actual_gitdir = (worktree / raw_target).resolve()
    if actual_gitdir != expected_gitdir:
        raise FactoryError(
            f"tampered worktree .git target: {actual_gitdir} != expected {expected_gitdir}"
        )

    try:
        gd_stat = os.lstat(expected_gitdir)
    except OSError as exc:
        raise FactoryError(f"expected worktree gitdir missing: {expected_gitdir}") from exc
    if stat.S_ISLNK(gd_stat.st_mode) or not stat.S_ISDIR(gd_stat.st_mode):
        raise FactoryError(f"expected worktree gitdir is not a real directory: {expected_gitdir}")

    commondir_file = expected_gitdir / "commondir"
    if os.path.lexists(commondir_file):
        cd_stat = os.lstat(commondir_file)
        if stat.S_ISLNK(cd_stat.st_mode) or not stat.S_ISREG(cd_stat.st_mode):
            raise FactoryError(f"tampered worktree commondir entry: {commondir_file}")
        rel_common = commondir_file.read_text(encoding="utf-8", errors="strict").strip()
        if (expected_gitdir / rel_common).resolve() != common_git_dir:
            raise FactoryError("tampered worktree commondir target")

    hooks_entry = expected_gitdir / "hooks"
    if os.path.lexists(hooks_entry):
        raise FactoryError(f"unexpected hooks entry in worktree gitdir: {hooks_entry}")

    _inspect_git_config_file(expected_gitdir / "config")
    _inspect_git_config_file(expected_gitdir / "config.worktree")


def check_worktree_and_branch_available(root: Path, branch: str, candidate_worktree: Path) -> None:
    if candidate_worktree.exists() or os.path.lexists(candidate_worktree):
        raise FactoryError(f"worktree already exists: {candidate_worktree}")
    ref_check = git(
        "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=root, check=False
    )
    if ref_check.returncode == 0:
        raise FactoryError(f"local branch already exists: {branch}")


def _parse_git_raw_diff_z(raw: str) -> list[tuple[str, str, str]]:
    """解析 `git diff --raw --no-renames -z` 输出为 [(old_mode, new_mode, path), ...]。"""
    if not raw:
        return []
    tokens = raw.split("\0")
    records: list[tuple[str, str, str]] = []
    idx = 0
    while idx < len(tokens):
        meta = tokens[idx]
        idx += 1
        if not meta:
            continue
        if not meta.startswith(":"):
            continue
        parts = meta[1:].split()
        if len(parts) < 5 or idx >= len(tokens):
            continue
        old_mode, new_mode = parts[0], parts[1]
        status = parts[4]
        path = tokens[idx]
        idx += 1
        if path:
            records.append((old_mode, new_mode, path))
        if status[:1] in {"R", "C"} and idx < len(tokens):
            path2 = tokens[idx]
            idx += 1
            if path2:
                records.append((old_mode, new_mode, path2))
    return records


def _is_forbidden_path(name: str) -> bool:
    norm = name.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    lower = norm.lower()
    basename = lower.rsplit("/", 1)[-1]
    if (
        lower in _FORBIDDEN_EXACT_LOWER
        or basename in _FORBIDDEN_BASENAMES_LOWER
        or basename.startswith(".env.")
    ):
        return True
    return any(
        lower == p.rstrip("/") or lower == p or lower.startswith(p)
        for p in _FORBIDDEN_PREFIXES_LOWER
    )


def check_paths(worktree: Path) -> list[str]:
    changed: set[str] = set()
    bad: set[str] = set()

    for diff_args in (
        ("diff", "--raw", "--no-renames", "-z", "factory/main"),
        ("diff", "--cached", "--raw", "--no-renames", "-z", "factory/main"),
    ):
        raw_out = git("-c", "core.quotePath=false", *diff_args, cwd=worktree).stdout
        for _old_mode, new_mode, path in _parse_git_raw_diff_z(raw_out):
            changed.add(path)
            if new_mode in _FORBIDDEN_GIT_MODES:
                log(f"forbidden git filemode {new_mode}: {path}")
                bad.add(path)

    untracked = _split_git_z_paths(
        git(
            "-c",
            "core.quotePath=false",
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            cwd=worktree,
        ).stdout
    )
    for name in untracked:
        changed.add(name)
        candidate = worktree / name.rstrip("/")
        try:
            st = os.lstat(candidate)
        except OSError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            log(f"forbidden untracked symlink: {name}")
            bad.add(name)
        elif name.endswith("/") or (st is not None and stat.S_ISDIR(st.st_mode)):
            if os.path.lexists(candidate / ".git"):
                log(f"forbidden nested git repository (gitlink): {name}")
                bad.add(name)

    for name in changed:
        if _is_forbidden_path(name):
            bad.add(name)
    return sorted(bad)


def implement_prompt(issue: dict[str, Any], worktree: Path) -> str:
    return f"""You are implementing GitHub issue #{issue["number"]} in the qb-nas repository.

Worktree: {worktree}
Base branch: factory/main

Read AGENTS.md, CLAUDE.md, CONTEXT.md and docs/agents/development-workflow.md before editing.

Issue title: {issue["title"]}
Issue body:
{issue["body"]}

Constraints:
- Implement only this issue. Do not touch unrelated tickets.
- Do not edit .github/, .husky/, .env, .gitattributes, .gitmodules, AGENTS.md, CLAUDE.md, data/, deploy/, mac_agent/, scripts/, tests/, package.json, package-lock.json, pyproject.toml, requirements.txt, uv.lock.
- Do not add dependencies.
- `tests/` is a protected path and MUST NOT be modified in this automated stage. Run the existing test suite with the venv python to verify no regressions, and describe the expected new test cases / verification steps in your final summary for human or follow-up testing.
- Do not commit, push, or open a PR. Leave changes in this worktree.
- If the issue is ambiguous or you are blocked, stop and explain instead of guessing.
- Finish with a line starting with SUMMARY: and a line starting with FILES:.
"""


def review_prompt(issue: dict[str, Any], diff: str) -> str:
    return f"""You are an independent code reviewer for qb-nas issue #{issue["number"]}.

Do not edit files, do not run git write commands, and do not approve without evidence.

Issue title: {issue["title"]}
Issue body:
{issue["body"]}

Diff:
--- begin diff ---
{diff}
--- end diff ---

Check correctness, edge cases, security, test coverage, and whether the change stays in scope.
Findings must cite file:line. End with exactly one verdict line:
VERDICT: PASS
or
VERDICT: FAIL
"""


def _run_in_sandbox(
    cmd: list[str], *, worktree: Path, timeout: int, read_only: bool = False, network: str = "none"
) -> subprocess.CompletedProcess[str]:
    """在隔离 Docker 容器中执行不可信工作树命令（门禁/复核），阻断宿主机代码执行逃逸。"""
    mount_mode = "ro" if read_only else "rw"
    docker_cmd = [
        "docker",
        "run",
        "--rm",
        f"--network={network}",
        "--security-opt=no-new-privileges:true",
        "-e",
        f"VIRTUAL_ENV={SANDBOX_VENV}",
        "-v",
        f"{worktree}:/workspace:{mount_mode}",
    ]
    if not read_only and SANDBOX_VENV == "/workspace/.venv":
        # 匿名卷保留镜像内预置的 Linux /workspace/.venv，避免被宿主机工作树覆盖或回写宿主机
        docker_cmd.extend(["-v", "/workspace/.venv"])
    docker_cmd.extend(
        [
            "-w",
            "/workspace",
            SANDBOX_IMAGE,
            *cmd,
        ]
    )
    return run(docker_cmd, cwd=worktree, timeout=timeout)


def _run_opencode(
    prompt: str, *, worktree: Path, timeout: int, read_only: bool
) -> subprocess.CompletedProcess[str]:
    """在可选 Docker 隔离容器内运行 OpenCode，阻断 Issue Prompt Injection 对宿主机的访问。"""
    if SANDBOX_IMAGE:
        return _run_in_sandbox(
            ["opencode", "run", "--model", MODEL, "--auto", prompt],
            worktree=worktree,
            timeout=timeout,
            read_only=read_only,
            network="bridge",
        )
    if os.environ.get("FACTORY_ALLOW_UNSANDBOXED") != "1":
        raise FactoryError(
            "安全门禁：请通过 FACTORY_SANDBOX_IMAGE 指定隔离容器镜像运行代理"
            "（或仅在受信任环境中显式设置 FACTORY_ALLOW_UNSANDBOXED=1）"
        )
    return run([OPENCODE, "run", "--model", MODEL, "--auto", prompt], cwd=worktree, timeout=timeout)


def _run_gates(worktree: Path, *, timeout: int) -> subprocess.CompletedProcess[str]:
    """执行仓库门禁：启用容器沙箱时在 --network=none 容器内执行，绝不在宿主机运行代理产出代码。"""
    if SANDBOX_IMAGE:
        return _run_in_sandbox(
            ["npm", "run", "check"],
            worktree=worktree,
            timeout=timeout,
            read_only=False,
            network="none",
        )
    if os.environ.get("FACTORY_ALLOW_UNSANDBOXED") != "1":
        raise FactoryError(
            "安全门禁：请通过 FACTORY_SANDBOX_IMAGE 指定隔离容器镜像运行门禁"
            "（或仅在受信任环境中显式设置 FACTORY_ALLOW_UNSANDBOXED=1）"
        )
    return run(["npm", "run", "check"], cwd=worktree, timeout=timeout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue", type=int, help="explicit issue number")
    parser.add_argument(
        "--dry-run", action="store_true", help="select and print the issue without claiming"
    )
    parser.add_argument("--implement-timeout", type=int, default=1800)
    parser.add_argument("--review-timeout", type=int, default=900)
    parser.add_argument("--check-timeout", type=int, default=1800)
    args = parser.parse_args()

    global LOG
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    WORKTREE_ROOT.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_path = LOG_DIR / f"{stamp}.log"
    LOG = log_path.open("a", encoding="utf-8")

    issue: dict[str, Any] | None = None
    worktree: Path | None = None
    try:
        remote_url, repo_slug = _ensure_repo_config()
        if not remote_url or not repo_slug:
            raise FactoryError(
                "无法解析 GitHub 仓库地址，请检查 git remote origin 或设置 FACTORY_REMOTE_URL/FACTORY_REPO"
            )
        if not shutil.which("gh"):
            raise FactoryError("gh is not installed")
        if not SANDBOX_IMAGE and not Path(OPENCODE).exists():
            raise FactoryError(f"opencode not found: {OPENCODE}")
        root = repo_root()
        wip_guard()
        selected = choose_issue(args.issue)
        log(f"selected #{selected['number']}: {selected['title']}")
        if args.dry_run:
            blockers = [item["number"] for item in selected["blockedBy"]["nodes"]]
            print(
                json.dumps(
                    {
                        "number": selected["number"],
                        "title": selected["title"],
                        "url": selected["url"],
                        "blockers": blockers,
                        "log": str(log_path),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        number = selected["number"]
        branch = f"factory/{number}"
        candidate_worktree = WORKTREE_ROOT / str(number)
        check_worktree_and_branch_available(root, branch, candidate_worktree)
        git("fetch", REMOTE_URL, f"{BASE}:refs/remotes/factory/main", cwd=root, timeout=300)
        check_worktree_and_branch_available(root, branch, candidate_worktree)

        claim(selected)
        issue = selected
        worktree = candidate_worktree
        git("worktree", "add", "-b", branch, str(worktree), "factory/main", cwd=root, timeout=300)
        if not SANDBOX_IMAGE and not (worktree / ".venv").exists():
            run(
                [
                    "uv",
                    "sync",
                    "--python",
                    "3.11",
                    "--extra",
                    "dev",
                    "--extra",
                    "browser",
                    "--locked",
                ],
                cwd=worktree,
                timeout=600,
            )

        log("=== implementation ===")
        _run_opencode(
            implement_prompt(issue, worktree),
            worktree=worktree,
            timeout=args.implement_timeout,
            read_only=False,
        )
        verify_worktree_git_integrity(root, worktree)

        if (
            git("rev-parse", "HEAD", cwd=worktree).stdout.strip()
            != git("rev-parse", "factory/main", cwd=worktree).stdout.strip()
        ):
            git("reset", "--soft", "factory/main", cwd=worktree)
        if not git("status", "--porcelain", cwd=worktree).stdout.strip():
            raise FactoryError("agent left no changes")
        bad = check_paths(worktree)
        if bad:
            raise FactoryError("agent touched forbidden paths: " + ", ".join(bad))

        log("=== gates ===")
        _run_gates(worktree, timeout=args.check_timeout)
        verify_worktree_git_integrity(root, worktree)
        bad_after_gates = check_paths(worktree)
        if bad_after_gates:
            raise FactoryError("gates touched forbidden paths: " + ", ".join(bad_after_gates))
        git("diff", "--check", cwd=worktree)
        git("add", "-A", cwd=worktree)
        verify_worktree_git_integrity(root, worktree)
        bad_staged = check_paths(worktree)
        if bad_staged:
            raise FactoryError("staged forbidden paths after gates: " + ", ".join(bad_staged))
        git("diff", "--cached", "--check", cwd=worktree)
        status_before_review = git("status", "--porcelain", cwd=worktree).stdout

        log("=== independent review ===")
        diff = git("diff", "--cached", "factory/main", cwd=worktree).stdout
        if len(diff) > 140_000:
            raise FactoryError(f"diff too large for review ({len(diff)} bytes)")
        review = _run_opencode(
            review_prompt(issue, diff),
            worktree=worktree,
            timeout=args.review_timeout,
            read_only=True,
        )
        verify_worktree_git_integrity(root, worktree)
        review_text = (review.stdout or "") + (review.stderr or "")
        if re.search(r"(?m)^VERDICT:\s*FAIL\s*$", review_text, re.I):
            raise FactoryError("independent review returned FAIL: " + review_text[-1200:])
        if not re.search(r"(?m)^VERDICT:\s*PASS\s*$", review_text, re.I):
            raise FactoryError(
                "independent review returned no PASS verdict: " + review_text[-1200:]
            )
        if git("status", "--porcelain", cwd=worktree).stdout != status_before_review:
            raise FactoryError("reviewer modified the worktree")

        log("=== commit and draft PR ===")
        git("add", "-A", cwd=worktree)
        verify_worktree_git_integrity(root, worktree)
        bad_before_commit = check_paths(worktree)
        if bad_before_commit:
            raise FactoryError("forbidden paths before commit: " + ", ".join(bad_before_commit))
        commit_message = f"fix: {issue['title']} (#{number})"
        # 门禁已在沙箱完成，宿主机提交带 --no-verify 避免在宿主机侧执行 .husky 钩子
        git(
            "commit",
            "--no-verify",
            "-m",
            commit_message,
            "-m",
            "Generated by the local agent factory; verified with npm run check and an independent review.",
            cwd=worktree,
            timeout=120,
        )
        git("push", REMOTE_URL, f"HEAD:refs/heads/{branch}", cwd=worktree, timeout=300)

        stat = git("diff", "--stat", "factory/main", "HEAD", cwd=worktree).stdout.strip()
        pr_body = f"""Closes #{number}

## 变更
{stat}

## 验证
- npm run check 通过（lock + ruff + coverage，fail_under 79）
- 独立 OpenCode 复核：PASS

> 本 PR 由 agent 工厂生成，保持 draft，等待人工审阅，不会自动合并。
"""
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tf:
            tf.write(pr_body)
            pr_body_file = Path(tf.name)
        try:
            pr = gh(
                "pr",
                "create",
                "--repo",
                REPO,
                "--draft",
                "--base",
                BASE,
                "--head",
                branch,
                "--title",
                commit_message,
                "--body-file",
                str(pr_body_file),
                "--label",
                AGENT,
                "--label",
                IN_REVIEW,
                timeout=120,
            )
        finally:
            pr_body_file.unlink(missing_ok=True)
        pr_url = pr.stdout.strip().splitlines()[-1]
        gh(
            "issue",
            "edit",
            str(number),
            "--repo",
            REPO,
            "--remove-label",
            RUNNING,
            "--add-label",
            IN_REVIEW,
        )
        gh(
            "issue",
            "comment",
            str(number),
            "--repo",
            REPO,
            "--body",
            f"工厂产出 draft PR：{pr_url}\n\n门禁：npm run check 全绿；独立复核 PASS。等你审阅合并。",
        )
        log("PR: " + pr_url)
        print(pr_url)
        return 0
    except Exception as exc:  # noqa: BLE001 - factory boundary
        fail(issue, str(exc), log_path)
        if worktree is not None:
            log("worktree kept for diagnosis: " + str(worktree))
        return 1
    finally:
        if LOG is not None:
            log("log: " + str(log_path))
            LOG.close()
            LOG = None


if __name__ == "__main__":
    sys.exit(main())
