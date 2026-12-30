"""Scout CLI - codebase context for LLMs, zero waste. Zero dependencies."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from scout import __version__
from scout.config import (
    RepoMeta, repo_slug, repo_dir,
    save_meta, load_meta, resolve_slug,
)
from scout.card import RefreshResult, collect_files, is_fresh, render_card, warm_repo
from scout.context import generate_context
from scout.git import get_git_state
from scout.store import CardStore, warn_once
from scout.sync import install_hooks, record_baseline, regenerate_card, sync, sync_lock
from scout.tree import generate_tree, generate_dir_cards

BANNER = """\
\033[1m  ___  ___ ___  _   _ _____
 / __|/ __/ _ \\| | | |_   _|
 \\__ \\ (_| (_) | |_| | | |
 |___/\\___\\___/ \\___/  |_|\033[0m
"""


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="scout",
        description="Scout - codebase context for LLMs, zero waste.",
    )
    parser.add_argument("--version", action="version", version=f"scout {__version__}")
    sub = parser.add_subparsers(dest="command")

    # init
    p_init = sub.add_parser("init", help="Register a repository with scout")
    p_init.add_argument("paths", nargs="*", default=["."])
    p_init.add_argument("--scan", action="store_true", help="Scan directory for all git repos underneath")
    p_init.add_argument("--warm", action="store_true", help="Also run warm after init")

    # warm
    p_warm = sub.add_parser("warm", help="Generate cards for all files")
    p_warm.add_argument("path", nargs="?", default=".")
    p_warm.add_argument("--force", action="store_true", help="Regenerate all, ignoring cache")

    # card
    p_card = sub.add_parser("card", help="Show or regenerate a card for a file")
    p_card.add_argument("file_path")
    p_card.add_argument("--path", default=".", dest="repo_path")

    # context
    p_ctx = sub.add_parser("context", help="Emit context for LLM consumption (stdout)")
    p_ctx.add_argument("path", nargs="?", default=".")
    p_ctx.add_argument("--for", dest="task", metavar="TASK",
                       help="Start with the files that match a task, e.g. \"rate limit the login\"")
    p_ctx.add_argument("--full", action="store_true", help="Include related L2 cards")
    p_ctx.add_argument("--tree-only", action="store_true", help="Only L1 tree")
    p_ctx.add_argument("--workset-only", action="store_true", help="Only L0 workset")

    # status
    p_status = sub.add_parser("status", help="Show card coverage and staleness")
    p_status.add_argument("path", nargs="?", default=".")

    # gc
    p_gc = sub.add_parser("gc", help="Remove cards for deleted files")
    p_gc.add_argument("path", nargs="?", default=".")
    p_gc.add_argument("--dry-run", action="store_true", help="Show what would be removed")

    # ls
    p_ls = sub.add_parser("ls", help="List cards in a directory")
    p_ls.add_argument("dir_path")
    p_ls.add_argument("--path", default=".", dest="repo_path")

    # tree
    p_tree = sub.add_parser("tree", help="Show repository map (L1 directory summaries)")
    p_tree.add_argument("path", nargs="?", default=".")

    # sync
    p_sync = sub.add_parser("sync", help="Update cards for changed files (run by the git hooks)")
    p_sync.add_argument("path", nargs="?", default=".")

    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return

    commands = {
        "init": cmd_init,
        "warm": cmd_warm,
        "card": cmd_card,
        "context": cmd_context,
        "status": cmd_status,
        "gc": cmd_gc,
        "ls": cmd_ls,
        "tree": cmd_tree,
        "sync": cmd_sync,
    }
    commands[args.command](args)


def cmd_init(args: argparse.Namespace) -> None:
    repos = _resolve_init_paths(args.paths, scan=args.scan)

    if not repos:
        _err("No git repositories found.")
        raise SystemExit(1)

    banner_shown = False
    initialized = []

    for repo_path in repos:
        slug = repo_slug(repo_path)
        existing = load_meta(slug)

        if existing:
            _err(f"Already initialized: {slug}")
            continue

        meta = RepoMeta(path=repo_path, slug=slug)
        rdir = repo_dir(slug)
        rdir.mkdir(parents=True, exist_ok=True)
        save_meta(slug, meta)
        _install_hooks(repo_path)

        if not banner_shown:
            sys.stderr.write(BANNER + "\n")
            banner_shown = True

        _err(f"Initialized: {slug}")
        _err(f"  Repo: {repo_path}")
        _err(f"  Data: {rdir}")
        _err("")
        initialized.append(repo_path)

    if not initialized:
        return

    _err(f"{len(initialized)} repo(s) initialized.")

    if args.warm:
        for repo_path in initialized:
            _err("")
            cmd_warm(argparse.Namespace(path=repo_path, force=False))
    elif len(initialized) == 1:
        _err("Next: scout warm")
    else:
        _err("Next: scout warm <path> (for each repo)")


def _resolve_init_paths(paths: list[str], scan: bool) -> list[str]:
    repos = []
    for p in paths:
        resolved = str(Path(p).resolve())
        if (Path(resolved) / ".git").exists():
            repos.append(resolved)
        elif scan:
            for child in sorted(Path(resolved).iterdir()):
                if child.is_dir() and (child / ".git").exists():
                    repos.append(str(child))
        else:
            # Not a git root itself. Walk UP to find the enclosing repo so
            # `scout init <subdir>` just works instead of erroring out.
            root = next(
                (str(parent) for parent in Path(resolved).parents
                 if (parent / ".git").exists()),
                None,
            )
            if root:
                repos.append(root)
            else:
                _err(f"Not a git repository: {resolved}")
                _err(f"  Use --scan to find git repos inside this directory")
    return repos


def cmd_warm(args: argparse.Namespace) -> None:
    repo_path = str(Path(args.path).resolve())
    slug, meta = resolve_slug(repo_path)
    repo_path = meta.path

    _err(f"Warming {Path(repo_path).name}...")

    def show_progress(done: int, total: int) -> None:
        sys.stderr.write(f"\r  [{done}/{total}]")

    # Read before warming, so that whatever changes meanwhile is caught by the next sync
    git_state = get_git_state(repo_path)
    start = time.time()
    result = warm_repo(
        repo_path, slug, meta.ignore_patterns, force=args.force, progress=show_progress,
    )
    elapsed = time.time() - start
    sys.stderr.write("\n")

    if result == RefreshResult():
        _err("No supported files found.")
        return

    _err(f"Done in {elapsed:.1f}s")
    _err(f"  Generated: {result.generated}")
    _err(f"  Cached:    {result.cached}")
    _err(f"  Removed:   {result.removed}")
    _err(f"  Skipped:   {result.skipped}")

    if not result.saved:
        return  # the store has said why

    record_baseline(slug, git_state)
    meta.card_count = result.generated + result.cached
    meta.last_warm = time.strftime("%Y-%m-%dT%H:%M:%S")
    meta.branch = git_state.branch
    try:
        save_meta(slug, meta)
    except OSError as e:
        warn_once(slug, f"cannot write to {repo_dir(slug)}: {e}")


def cmd_card(args: argparse.Namespace) -> None:
    repo_path = str(Path(args.repo_path).resolve())
    slug, meta = resolve_slug(repo_path)
    repo_path = meta.path
    file_path = _find_in_repo(repo_path, args.file_path)
    if file_path is None:
        _err(f"File not in repo: {args.file_path}")
        raise SystemExit(1)

    c = regenerate_card(repo_path, slug, file_path)
    if c:
        print(render_card(c))
    else:
        _err(f"Could not generate card for: {file_path}")
        raise SystemExit(1)


def _find_in_repo(repo_path: str, file_path: str) -> str | None:
    """Resolve a path that is absolute or relative to the current directory or the repo."""
    root = Path(repo_path).resolve()
    for base in (Path.cwd(), root):
        path = (base / file_path).resolve()
        if path.is_file() and path.is_relative_to(root):
            return path.relative_to(root).as_posix()
    return None


def cmd_context(args: argparse.Namespace) -> None:
    repo_path = str(Path(args.path).resolve())
    slug, meta = resolve_slug(repo_path)
    repo_path = meta.path

    output = generate_context(
        repo_path=repo_path,
        slug=slug,
        include_workset=not args.tree_only,
        include_tree=not args.workset_only,
        include_related=args.full,
        task=args.task,
        meta=meta,
    )
    print(output)


def cmd_status(args: argparse.Namespace) -> None:
    repo_path = str(Path(args.path).resolve())
    slug, meta = resolve_slug(repo_path)
    repo_path = meta.path

    files = collect_files(repo_path, meta.ignore_patterns)
    total_files = len(files)

    with CardStore(slug) as store:
        stamps = store.stamps()
    total_cards = len(stamps)

    fresh = sum(is_fresh(repo_path, rel_path, stamps.get(rel_path)) for rel_path in files)
    stale = total_files - fresh

    git_state = get_git_state(repo_path)
    coverage = f"{fresh / total_files * 100:.0f}%" if total_files else "N/A"

    w = 18
    print(f"\n  {'scout status':^50}")
    print(f"  {'─' * 50}")
    print(f"  {'Repository':<{w}} {meta.path}")
    print(f"  {'Branch':<{w}} {git_state.branch}")
    print(f"  {'Source files':<{w}} {total_files}")
    print(f"  {'Cards (total)':<{w}} {total_cards}")
    print(f"  {'Cards (fresh)':<{w}} {fresh}")
    print(f"  {'Cards (stale)':<{w}} {stale}")
    print(f"  {'Coverage':<{w}} {coverage}")
    print(f"  {'Last warm':<{w}} {meta.last_warm or 'never'}")
    print(f"  {'Changed files':<{w}} {len(git_state.changed_files)}")
    print(f"  {'Staged files':<{w}} {len(git_state.staged_files)}")
    print(f"  {'Data dir':<{w}} {repo_dir(slug)}")
    print()


def cmd_gc(args: argparse.Namespace) -> None:
    repo_path = str(Path(args.path).resolve())
    slug, meta = resolve_slug(repo_path)
    repo_path = meta.path

    with CardStore(slug) as store:
        stale = [
            rel_path for rel_path in sorted(store.stamps())
            if not os.path.isfile(os.path.join(repo_path, rel_path))
        ]
        if args.dry_run:
            for rel_path in stale:
                _err(f"  Would remove: {rel_path}")
        elif stale and not store.write(deleted=stale):
            return  # the store has said why

    if stale:
        action = "Would remove" if args.dry_run else "Removed"
        _err(f"{action} {len(stale)} stale card(s)")
    else:
        _err("No stale cards found.")


def cmd_ls(args: argparse.Namespace) -> None:
    repo_path = str(Path(args.repo_path).resolve())
    slug, meta = resolve_slug(repo_path)
    repo_path = meta.path
    print(generate_dir_cards(slug, args.dir_path))


def cmd_tree(args: argparse.Namespace) -> None:
    repo_path = str(Path(args.path).resolve())
    slug, meta = resolve_slug(repo_path)
    repo_path = meta.path
    sync(repo_path, slug, meta)
    print(generate_tree(slug, repo_path))


def cmd_sync(args: argparse.Namespace) -> None:
    slug, meta = resolve_slug(str(Path(args.path).resolve()))
    with sync_lock(slug) as free:
        if free:  # else a rebase would pile up one sync per commit
            sync(meta.path, slug, meta)


def _install_hooks(repo_path: str) -> None:
    for line in install_hooks(repo_path):
        _err(line)


def _err(msg: str) -> None:
    sys.stderr.write(msg + "\n")


if __name__ == "__main__":
    main()
