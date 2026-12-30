"""Configuration and path management for scout."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field, fields, asdict
from pathlib import Path
from typing import Optional

SCOUT_HOME = Path.home() / ".scout"
CONFIG_FILE = SCOUT_HOME / "config.toml"


@dataclass
class RepoMeta:
    path: str
    slug: str
    last_warm: Optional[str] = None
    branch: Optional[str] = None
    card_count: int = 0
    ignore_patterns: list[str] = field(default_factory=lambda: [
        "node_modules", ".git", "__pycache__", ".venv", "venv",
        "dist", "build", ".next", ".nuxt", "target", "vendor",
        ".scout", ".cards", "*.min.js", "*.min.css", "*.map",
        "*.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
        "*.png", "*.jpg", "*.jpeg", "*.gif", "*.ico", "*.svg",
        "*.woff", "*.woff2", "*.ttf", "*.eot", "*.mp3", "*.mp4",
        "*.zip", "*.tar", "*.gz", "*.pdf", "*.bin", "*.exe",
        "*.pyc", "*.pyo", "*.so", "*.dylib", "*.dll",
    ])


def repo_slug(repo_path: str) -> str:
    name = Path(repo_path).name
    short_hash = hashlib.sha256(repo_path.encode()).hexdigest()[:8]
    return f"{name}-{short_hash}"


def repo_dir(slug: str) -> Path:
    return SCOUT_HOME / "repos" / slug


def cards_dir(slug: str) -> Path:
    return repo_dir(slug) / "cards"


def load_meta(slug: str) -> Optional[RepoMeta]:
    """Metadata of a repo, None when it is missing or unusable."""
    try:
        data = json.loads((repo_dir(slug) / "meta.json").read_text())
        known = {f.name for f in fields(RepoMeta)}
        return RepoMeta(**{k: v for k, v in data.items() if k in known})
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def save_meta(slug: str, meta: RepoMeta) -> None:
    meta_file = repo_dir(slug) / "meta.json"
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    # Swapped in whole, so nobody ever reads half a file
    tmp = meta_file.with_name(f"meta.json.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(asdict(meta), indent=2) + "\n")
        os.replace(tmp, meta_file)
    finally:
        tmp.unlink(missing_ok=True)


def find_repo_slug_by_path(*repo_paths: str) -> Optional[str]:
    """Slug of the first of these paths that is registered."""
    repos_root = SCOUT_HOME / "repos"
    if not repos_root.exists():
        return None
    registered = {}
    for d in repos_root.iterdir():
        meta = load_meta(d.name)
        if meta is not None:
            registered[meta.path] = d.name
    return next((registered[p] for p in repo_paths if p in registered), None)


def resolve_slug(repo_path: Optional[str] = None) -> tuple[str, RepoMeta]:
    if repo_path is None:
        repo_path = _find_git_root()
    start = Path(repo_path).resolve()
    # Walk up from the given path so scout works from ANY subdirectory of a
    # registered repo, not just its root.
    candidates = [str(p) for p in [start, *start.parents]]
    for candidate in candidates:
        slug = repo_slug(candidate)
        meta = load_meta(slug)
        if meta is not None and meta.path == candidate:
            return slug, meta
        if meta is None and (repo_dir(slug) / "meta.json").exists():
            raise SystemExit(f"Corrupted repo metadata for {slug}. Run: scout init {candidate}")
        if _is_other_worktree(Path(candidate)):
            raise SystemExit(f"Repo not initialized. Run: scout init {candidate}")
    # Not under the slug it would get today
    slug = find_repo_slug_by_path(*candidates)
    meta = load_meta(slug) if slug is not None else None
    if meta is not None:
        return slug, meta
    # Not registered anywhere up the tree. Point the user at the git root they
    # should init, not the subdirectory they happen to be standing in.
    try:
        suggest = _find_git_root(start)
    except SystemExit:
        suggest = str(start)
    raise SystemExit(f"Repo not initialized. Run: scout init {suggest}")


def _is_other_worktree(path: Path) -> bool:
    """A linked worktree has its own branch, so an enclosing repo's cards are wrong for it."""
    try:
        return "/worktrees/" in (path / ".git").read_text().replace("\\", "/")
    except (OSError, ValueError):  # no .git, or a folder
        return False


def _find_git_root(start: Optional[Path] = None) -> str:
    base = start or Path.cwd()
    for parent in [base, *base.parents]:
        if (parent / ".git").exists():
            return str(parent)
    raise SystemExit("Not inside a git repository. Run from a repo or pass a path.")
