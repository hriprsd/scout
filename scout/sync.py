"""Keep cards in step with the working tree.

`scout context` and `scout tree` call sync() first, so what they print does not
depend on git hooks or on the last `scout warm`. The hooks run the same sync in
the background, which only makes the next command faster.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from scout.card import Card, build_card, is_indexable, refresh_cards, warm_repo
from scout.config import RepoMeta, repo_dir
from scout.git import GitState, get_git_state, run_git, split_paths
from scout.store import CardStore

# Keys in the store state
_BASELINE = "sync_baseline"
_HOOKS_CHECKED = "hooks_checked"

HOOK_NAMES = ("post-commit", "post-checkout", "post-merge")

# uninstall.sh deletes from the first "# scout:" line to the next line that is
# just "fi", so the end marker has to come before that line.
_HOOK_BLOCK = b"""\
# scout: begin (managed by scout, edits will be overwritten)
if command -v scout > /dev/null 2>&1; then
    (unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE; scout sync > /dev/null 2>&1 &)
    # scout: end
fi
"""
_HOOK_BLOCK_RE = re.compile(rb"^# scout: begin.*?^ *# scout: end\nfi(\n|\Z)", re.MULTILINE | re.DOTALL)

# Installed by older versions: one background process per changed file.
_OLD_SHEBANG = b"#!/usr/bin/env bash\n"
_OLD_HOOK_BLOCK = b"""\
# scout: refresh cards for changed files
if command -v scout &> /dev/null; then
    changed=$(git diff --name-only HEAD~1 HEAD 2>/dev/null)
    if [ -n "$changed" ]; then
        for f in $changed; do
            scout card "$f" --path "$(git rev-parse --show-toplevel)" > /dev/null 2>&1 &
        done
    fi
fi
"""

# Shells that understand the block. fish and csh do not.
_SHELLS = {"sh", "bash", "dash", "ash", "ksh", "zsh"}


def sync(repo_path: str, slug: str, meta: RepoMeta) -> GitState:
    """Bring the cards up to date and return the git state they were checked against.

    Never raises. Without git or a writable store, commands go on with what is cached.
    """
    state = get_git_state(repo_path)
    if not state.ok:
        _note("Could not read git state, cards may be out of date")
        return state
    try:
        _update_cards(repo_path, slug, meta, state)
    except Exception as e:
        state.cards_stale = True
        _note(f"Could not update cards, using cached ones ({type(e).__name__}: {e})")
    return state


@contextmanager
def sync_lock(slug: str) -> Iterator[bool]:
    """False if another background sync is running. The next context catches up anyway."""
    try:
        import fcntl
        with open(repo_dir(slug) / "sync.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield True
    except ImportError:  # Windows
        yield True
    except OSError:
        yield False


def record_baseline(slug: str, state: GitState) -> None:
    """Remember which git state the cards match, for the next sync to compare with.

    Read `state` before generating the cards. A file edited in between is then
    still seen as changed next time.
    """
    if state.ok:
        CardStore(slug).set_state(_BASELINE, json.dumps(_baseline(state)))


def regenerate_card(repo_path: str, slug: str, rel_path: str) -> Card | None:
    """Make a new card for one file, and store it if the file is part of the map."""
    try:
        if CardStore(slug).get(rel_path):
            if refresh_cards(repo_path, slug, [rel_path], force=True).saved:
                return CardStore(slug).get(rel_path)
    except Exception as e:
        _note(f"Could not store the card ({type(e).__name__}: {e})")
    return build_card(repo_path, rel_path)


def _update_cards(repo_path: str, slug: str, meta: RepoMeta, state: GitState) -> None:
    store = CardStore(slug)
    last = _load_baseline(store)
    changed = _changed_paths(repo_path, last, state)
    if changed and _has_left_git(repo_path, changed, state):
        changed = None
    files = None if changed is None else _files_to_refresh(repo_path, store, changed, meta.ignore_patterns)
    if files is None:
        _note("Refreshing all cards...")
        saved = warm_repo(repo_path, slug, meta.ignore_patterns).saved
    else:
        saved = not files or refresh_cards(repo_path, slug, files).saved
        store = CardStore(slug)  # a corrupt file may just have been replaced
        if saved and _load_baseline(store) is None:
            saved = warm_repo(repo_path, slug, meta.ignore_patterns).saved
            last = None
    if not saved:
        # The store has said why. Keeping the old baseline makes the next sync try again.
        state.cards_stale = True
        return

    # Not tied to the full pass: a `scout warm` that records a baseline first
    # would make this sync an incremental one.
    if store.get_state(_HOOKS_CHECKED) is None:
        upgraded = upgrade_hooks(repo_path)
        if upgraded:
            _note(f"Updated git hooks: {', '.join(upgraded)}")
        store.set_state(_HOOKS_CHECKED, "yes")

    stored = _load_baseline(store)
    if stored not in (last, _baseline(state)):
        # Another sync, say from a hook, finished while this one was running.
        # Neither baseline describes the cards now, so ask for a full pass.
        store.set_state(_BASELINE, "null")
    elif stored != _baseline(state):
        record_baseline(slug, state)


def _baseline(state: GitState) -> dict[str, str | list[str] | None]:
    return {"head": state.head, "dirty": state.dirty_files}


def _load_baseline(store: CardStore) -> dict | None:
    try:
        return json.loads(store.get_state(_BASELINE) or "null")
    except ValueError:
        return None


def _changed_paths(repo_path: str, last: dict | None, state: GitState) -> list[str] | None:
    """Paths that may have changed since the last sync, None if git cannot tell."""
    if last is None:
        return None
    # What was dirty last time may have been reverted since.
    paths = state.dirty_files + last["dirty"]
    if state.head != last["head"]:
        if not state.head or not last["head"]:
            return None
        diff = run_git(repo_path, "diff", "--name-only", "-z", "--no-renames",
                       last["head"], state.head, "--")
        if diff is None:  # the old commit is gone, history was rewritten
            return None
        paths += split_paths(diff)
    return list(dict.fromkeys(paths))


def _has_left_git(repo_path: str, paths: list[str], state: GitState) -> bool:
    """Whether a file is still there but neither dirty nor tracked, so it is ignored now."""
    settled = set(paths) - set(state.dirty_files)
    settled = {p for p in settled if os.path.lexists(os.path.join(repo_path, p))}
    if not settled:
        return False
    return not settled <= set(split_paths(run_git(repo_path, "ls-files", "-z", "--cached")))


def _files_to_refresh(repo_path: str, store: CardStore, paths: list[str],
                      ignore_patterns: list[str]) -> list[str] | None:
    """Existing indexable files plus deleted ones, None if only a full pass will do."""
    present: list[str] = []
    deleted: list[str] = []
    folders: list[str] = []
    for path in paths:
        try:
            mode = os.lstat(os.path.join(repo_path, path)).st_mode
        except OSError:
            deleted.append(path)
            continue
        if stat.S_ISDIR(mode):
            folders.append(path)
        elif is_indexable(path, ignore_patterns):
            present.append(path)

    # On a case-insensitive disk the old name of a file renamed from Readme.md
    # to README.md is still found, and only a full pass drops its card.
    if len({p.casefold() for p in present}) < len(present):
        return None

    # Git reports a submodule as one path, whatever changed inside.
    for folder in folders:
        for root, dirs, names in os.walk(os.path.join(repo_path, folder)):
            dirs[:] = [d for d in dirs if d not in ignore_patterns]
            rel_root = os.path.relpath(root, repo_path)
            inside = [os.path.join(rel_root, name) for name in names]
            present += [f for f in inside if is_indexable(f, ignore_patterns)]
    if folders or ".gitmodules" in paths:
        inside = tuple(f"{folder}/" for folder in folders)
        deleted += [p for p in store.stamps()
                    if (".gitmodules" in paths or p.startswith(inside))
                    and not os.path.lexists(os.path.join(repo_path, p))]

    # A name that is not valid UTF-8 cannot be stored or printed.
    return [f for f in present + deleted if f.encode(errors="ignore").decode() == f]


def install_hooks(repo_path: str) -> list[str]:
    """Make git run `scout sync` after commits, checkouts and merges.

    Returns lines that tell the user what was done.
    """
    hooks_dir = _hooks_dir(repo_path)
    if hooks_dir is None:
        return ["Git hooks not installed: git did not say where they belong"]
    used = run_git(repo_path, "rev-parse", "--git-path", "hooks")
    if used and (Path(repo_path) / used.rstrip("\n")).resolve() != hooks_dir.resolve():
        # husky and the like: that folder is often committed or shared by all repos
        return [f"Git hooks not installed: core.hooksPath is set to {used.strip()}. "
                "Scout works without them."]

    installed: list[str] = []
    remarks: list[str] = []
    for name in HOOK_NAMES:
        hook = hooks_dir / name
        try:
            content = hook.read_bytes() if hook.exists() else b""
            is_new = not content.strip()
            if is_new:
                content = b"#!/bin/sh\n"
            elif not _is_shell_script(content):
                remarks.append(f"  {name} left alone: not a shell script")
                continue
            hooks_dir.mkdir(parents=True, exist_ok=True)
            _write_hook(hook, _add_hook_block(content))
            if is_new:
                hook.chmod(0o755)
            elif not os.access(hook, os.X_OK):
                remarks.append(f"  {name} is not executable, git will not run it")
            installed.append(name)
        except OSError as e:
            remarks.append(f"  {name} not installed: {e.strerror}")
    return [f"Git hooks installed: {', '.join(installed) or 'none'} (in {hooks_dir})", *remarks]


def upgrade_hooks(repo_path: str) -> list[str]:
    """Replace the block older versions installed. Returns the hooks that changed."""
    hooks_dir = _hooks_dir(repo_path)
    if hooks_dir is None:
        return []
    upgraded: list[str] = []
    for name in HOOK_NAMES:
        hook = hooks_dir / name
        try:
            content = hook.read_bytes()
            new = _replace_old_block(content)
            if new != content:
                _write_hook(hook, new)
                upgraded.append(name)
        except OSError:
            continue
    return upgraded


def _hooks_dir(repo_path: str) -> Path | None:
    """The repo's own hooks folder, whatever core.hooksPath says."""
    path = run_git(repo_path, "rev-parse", "--git-common-dir")
    return Path(repo_path) / path.rstrip("\n") / "hooks" if path else None


def _write_hook(hook: Path, content: bytes) -> None:
    """Swap the file in whole, so a full disk cannot leave a user's hook empty."""
    target = hook.resolve()  # a symlinked hook stays a symlink
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(content)
        if target.exists():
            tmp.chmod(stat.S_IMODE(target.stat().st_mode))
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _is_shell_script(content: bytes) -> bool:
    first_line = content.split(b"\n", 1)[0].decode(errors="replace")
    if not first_line.startswith("#!"):
        return False
    words = [os.path.basename(w) for w in first_line[2:].split() if w[0] != "-" and "=" not in w]
    if words[:1] == ["env"]:
        words = words[1:]
    return bool(words) and words[0] in _SHELLS


def _add_hook_block(content: bytes) -> bytes:
    content = _replace_old_block(content)
    if _HOOK_BLOCK_RE.search(content):
        return _HOOK_BLOCK_RE.sub(lambda _: _HOOK_BLOCK, content)
    if not content.endswith(b"\n"):
        content += b"\n"
    return content + _HOOK_BLOCK


def _replace_old_block(content: bytes) -> bytes:
    # The old installer pasted its shebang along with the block when it
    # appended to a hook, even to a Python one, which broke it.
    pasted = b"\n" + _OLD_SHEBANG + _OLD_HOOK_BLOCK
    if not _is_shell_script(content):
        return content.replace(pasted, b"")
    return content.replace(pasted, b"\n" + _HOOK_BLOCK).replace(_OLD_HOOK_BLOCK, _HOOK_BLOCK)


def _note(msg: str) -> None:
    sys.stderr.write(msg + "\n")
