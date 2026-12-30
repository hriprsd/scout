"""Git operations for intent inference and working set detection."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

# Git exports these to hooks and aliases, where they would override -C and
# point our commands at the repo that is running the hook.
_REPO_VARS = {"GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"}

# Number of space separated fields before the path in `status --porcelain=v2`.
_STATUS_FIELDS = {"1": 8, "2": 9, "u": 10}


@dataclass
class GitState:
    branch: str
    changed_files: list[str]
    staged_files: list[str]
    recent_files: list[str]
    stashed: int
    head: str | None = None  # None until the first commit
    untracked_files: list[str] = field(default_factory=list)
    deleted_files: list[str] = field(default_factory=list)  # includes old names of renames
    ok: bool = True  # False if git could not be run
    cards_stale: bool = False  # set by sync when it could not update the cards

    @property
    def dirty_files(self) -> list[str]:
        """Every path that differs from HEAD."""
        return list(dict.fromkeys(
            self.staged_files + self.changed_files + self.untracked_files + self.deleted_files
        ))


def run_git(repo_path: str, *args: str) -> str | None:
    """Return stdout as is, or None if git is missing, fails or hangs."""
    env = {k: v for k, v in os.environ.items() if k not in _REPO_VARS}
    # Never take index.lock: scout runs from hooks in the background, and a
    # commit or rebase going on at the same time would fail.
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        result = subprocess.run(
            ["git", "-C", repo_path, "-c", "diff.autoRefreshIndex=false", *args],
            capture_output=True, timeout=30, env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return os.fsdecode(result.stdout) if result.returncode == 0 else None


def split_paths(output: str | None) -> list[str]:
    """Split the output of a git command that was run with -z."""
    return [p for p in (output or "").split("\0") if p]


def get_git_state(repo_path: str) -> GitState:
    state = GitState(branch="unknown", changed_files=[], staged_files=[],
                     recent_files=[], stashed=0)
    status = run_git(repo_path, "status", "--porcelain=v2", "--branch", "-z",
                     "--untracked-files=all")
    if status is None:
        state.ok = False
        return state
    _parse_status(status, state)

    if state.head:
        log_recent = run_git(
            repo_path, "log", "--since=8 hours ago", "--name-only", "-z",
            "--pretty=format:", "--diff-filter=ACMR",
        )
        state.recent_files = list(dict.fromkeys(split_paths(log_recent)))[:30]
    state.stashed = len(split_paths(run_git(repo_path, "stash", "list", "-z")))

    return state


def _parse_status(status: str, state: GitState) -> None:
    records = iter(split_paths(status))
    for record in records:
        kind = record[0]
        if kind == "#":
            key, _, value = record[2:].partition(" ")
            if key == "branch.oid" and value != "(initial)":
                state.head = value
            elif key == "branch.head":
                state.branch = "detached" if value == "(detached)" else value
        elif kind == "?":
            if not record.endswith("/"):  # a nested repo or worktree is not part of this one
                state.untracked_files.append(record[2:])
        elif kind in _STATUS_FIELDS:
            fields = record.split(" ", _STATUS_FIELDS[kind])
            xy, path = fields[1], fields[-1]
            if kind == "u":
                state.changed_files.append(path)
                deleted = fields[6] == "000000"  # mode of the file on disk
            else:
                if xy[0] != ".":
                    state.staged_files.append(path)
                if xy[1] != ".":
                    state.changed_files.append(path)
                deleted = "D" in xy
            if kind == "2":
                old_path = next(records)
                if "R" in xy:  # a copy (C) keeps its source
                    state.deleted_files.append(old_path)
            if deleted:
                state.deleted_files.append(path)


def get_diff_stats(repo_path: str, git_state: GitState) -> dict[str, str]:
    """Line counts per changed file, staged and unstaged changes added up."""
    totals: dict[str, tuple[int, int] | None] = {}  # None for binary files
    for files, flags in ((git_state.staged_files, ["--cached"]), (git_state.changed_files, [])):
        if not files:
            continue
        numstat = run_git(repo_path, "diff", "--numstat", "-z", "--no-renames", *flags)
        for entry in split_paths(numstat):
            added, removed, path = entry.split("\t", 2)
            total = totals.get(path, (0, 0))
            if total is None or added == "-":
                totals[path] = None
            else:
                totals[path] = (total[0] + int(added), total[1] + int(removed))
    return {path: f"+{total[0]} -{total[1]}" if total else "binary"
            for path, total in totals.items()}


def is_tracked(repo_path: str, file_path: str) -> bool:
    result = run_git(repo_path, "ls-files", "--error-unmatch", file_path)
    return bool(result)


def infer_intent(repo_path: str, git_state: GitState) -> str:
    all_files = list(dict.fromkeys(
        git_state.staged_files + git_state.changed_files
        + git_state.untracked_files + git_state.recent_files
    ))
    if not all_files:
        return "No recent activity detected"

    dirs: dict[str, int] = {}
    for f in all_files:
        parts = Path(f).parts
        if len(parts) > 1:
            key = "/".join(parts[:2])
        else:
            key = parts[0] if parts else "root"
        dirs[key] = dirs.get(key, 0) + 1

    top_dir = max(dirs, key=dirs.get) if dirs else "unknown"

    branch = git_state.branch
    if "/" in branch:
        branch_type, branch_desc = branch.split("/", 1)
        desc = branch_desc.replace("-", " ").replace("_", " ")
        return f"{branch_type}: {desc} (focused on {top_dir})"

    return f"Working in {top_dir} ({len(all_files)} files touched recently)"
