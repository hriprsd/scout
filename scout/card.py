"""Card generation, caching, and management.

A card is a compact summary of a source file (~50 tokens) designed
to be concatenated directly into an LLM prompt.
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable

from scout.config import cards_dir
from scout.git import run_git, split_paths
from scout.hash import content_hash, file_hash, read_source
from scout.parser import parse_file, ParseResult, detect_language
from scout.store import Card, CardStore

# Files per thread pool task, and per write transaction
_BATCH = 100
# More made reading slower again, the threads fight over the GIL
_WORKERS = 3


@dataclass
class RefreshResult:
    generated: int = 0
    cached: int = 0
    removed: int = 0
    skipped: int = 0
    saved: bool = True  # False when the store did not take all of it


def load_card(slug: str, rel_path: str) -> Card | None:
    with CardStore(slug) as store:
        return store.get(rel_path)


def save_card(slug: str, card: Card) -> None:
    with CardStore(slug) as store:
        store.write(cards=[(card, (None, None))])


def generate_card(repo_path: str, slug: str, rel_path: str, force: bool = False) -> Card | None:
    abs_path = os.path.join(repo_path, rel_path)
    stamp = _stat_stamp(abs_path)
    if stamp is None:
        return None

    # The key has to be the same for a.py, ./a.py and /path/to/repo/a.py
    rel_path = os.path.relpath(abs_path, repo_path)

    with CardStore(slug) as store:
        known = {} if force else store.stamps([rel_path])
        cards, touched = _read_batch(repo_path, [(rel_path, stamp)], known)
        if not rel_path.startswith(".."):
            store.write(cards, touched)
        if touched:
            return store.get(rel_path)
    return cards[0][0] if cards else None


def build_card(repo_path: str, rel_path: str) -> Card | None:
    """Make a card without touching the store."""
    path = Path(repo_path) / rel_path
    try:
        data = read_source(path)
    except OSError:
        return None
    return _make_card(path, rel_path, data, content_hash(data))


def refresh_cards(
    repo_path: str, slug: str, rel_paths: Iterable[str], *, force: bool = False,
) -> RefreshResult:
    """Bring the cards of some files up to date."""
    rel_paths = list(dict.fromkeys(rel_paths))
    with CardStore(slug) as store:
        return _refresh(store, repo_path, rel_paths, store.stamps(rel_paths), force)


def warm_repo(
    repo_path: str, slug: str, ignore_patterns: list[str], *, force: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> RefreshResult:
    """Bring all cards of a repo up to date and drop those of files it no longer has."""
    if not os.path.isdir(repo_path):
        return RefreshResult()  # maybe just not mounted, so keep the cards

    with CardStore(slug) as store:
        # Before listing the files: a card that a git hook adds in between must
        # not look like one whose file is gone.
        known = store.stamps()
        files = collect_files(repo_path, ignore_patterns)
        result = _refresh(store, repo_path, files, known, force, progress)

        orphans = known.keys() - set(files)
        if orphans and result.saved:
            result.saved = store.write(deleted=orphans)
            if result.saved:
                result.removed += len(orphans)

    if result.saved:
        # One JSON file per card, from before there was a store
        shutil.rmtree(cards_dir(slug), ignore_errors=True)
    return result


def _refresh(
    store: CardStore, repo_path: str, rel_paths: list[str], known: dict[str, tuple],
    force: bool, progress: Callable[[int, int], None] | None = None, retry: bool = True,
) -> RefreshResult:
    result = RefreshResult()
    gone: list[str] = []
    pending: list[tuple[str, tuple]] = []
    for rel_path in rel_paths:
        stamp = _stat_stamp(os.path.join(repo_path, rel_path))
        if stamp is None:
            if rel_path in known:
                gone.append(rel_path)
        elif not force and known.get(rel_path, ())[:2] == stamp:
            result.cached += 1
        else:
            pending.append((rel_path, stamp))

    total = len(rel_paths)
    done = total - len(pending)
    if progress:
        progress(done, total)

    if gone or pending:
        # Even with nothing to delete: a store that cannot be written shows
        # here, before we read files for nothing.
        result.saved = store.write(deleted=gone)
        if result.saved:
            result.removed = len(gone)
            batches = [pending[i:i + _BATCH] for i in range(0, len(pending), _BATCH)]
            reusable = {} if force else known

            def read(batch: list[tuple[str, tuple]]):
                return _read_batch(repo_path, batch, reusable)

            with ThreadPoolExecutor(_WORKERS) as pool:
                # No variable for the map: once the loop is left, by Ctrl-C too,
                # it has to go away and cancel what is still queued.
                for batch, (cards, touched) in zip(batches, pool.map(read, batches)):
                    result.saved = store.write(cards, touched)
                    if not result.saved:
                        break
                    result.generated += len(cards)
                    result.cached += len(touched)
                    done += len(batch)
                    if progress:
                        progress(done, total)
        if not result.saved and store.write_error is None and retry:
            # The file was corrupt and got replaced. The cards we meant to keep
            # went with it, so make them all again.
            return _refresh(store, repo_path, rel_paths, {}, force, progress, retry=False)

    result.skipped = total - result.generated - result.cached - result.removed
    return result


def _stat_stamp(path: str) -> tuple[int, int] | None:
    """(mtime_ns, size), or None when there is no regular file."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else None


def is_fresh(repo_path: str, rel_path: str, known: tuple | None) -> bool:
    """Whether a file still has the content its card was made from."""
    if known is None:
        return False
    path = os.path.join(repo_path, rel_path)
    return known[:2] == _stat_stamp(path) or known[2] == file_hash(path)


def _read_batch(
    repo_path: str, batch: list[tuple[str, tuple]], known: dict[str, tuple],
) -> tuple[list[tuple[Card, tuple]], list[tuple[str, tuple]]]:
    """New cards, and paths of files that still have the content of their card."""
    cards = []
    touched = []
    for rel_path, stamp in batch:
        path = Path(repo_path) / rel_path
        if detect_language(path) is None:
            continue
        try:
            data = read_source(path)
        except OSError:
            continue
        source_hash = content_hash(data)
        if rel_path in known and known[rel_path][2] == source_hash:
            touched.append((rel_path, stamp))
            continue
        card = _make_card(path, rel_path, data, source_hash)
        if card:
            cards.append((card, stamp))
    return cards, touched


def _make_card(path: Path, rel_path: str, data: bytes, source_hash: str) -> Card | None:
    # What Path.read_text does, for bytes we already have
    content = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace").read()
    parsed = parse_file(path, content)
    if parsed is None:
        return None

    return Card(
        rel_path=rel_path,
        language=parsed.language,
        lines=content.count("\n") + 1,
        source_hash=source_hash,
        generated_at=time.time(),
        purpose=_infer_purpose(rel_path, parsed),
        imports=parsed.imports,
        exports=parsed.exports,
        functions=parsed.functions,
        classes=parsed.classes,
        types=parsed.types,
        constants=parsed.constants,
    )


def render_card(card: Card, diff_stat: str = "") -> str:
    parts = [f"# {card.rel_path}"]
    meta = f"{card.lines} lines | {card.language}"
    if diff_stat:
        meta += f" | {diff_stat}"
    parts.append(meta)

    if card.purpose:
        parts.append(f"\n## Purpose\n{card.purpose}")

    if card.exports:
        parts.append(f"\n## Public API\n" + "\n".join(f"- {e}" for e in card.exports))

    if card.functions:
        parts.append(f"\n## Functions\n" + "\n".join(f"- {f}" for f in card.functions))

    if card.classes:
        parts.append(f"\n## Classes/Structs\n" + "\n".join(f"- {c}" for c in card.classes))

    if card.types:
        parts.append(f"\n## Types\n" + "\n".join(f"- {t}" for t in card.types))

    if card.imports:
        trimmed = card.imports[:10]
        parts.append(f"\n## Imports\n" + "\n".join(f"- {i}" for i in trimmed))
        if len(card.imports) > 10:
            parts.append(f"  ... and {len(card.imports) - 10} more")

    return "\n".join(parts)


def _infer_purpose(rel_path: str, parsed: ParseResult) -> str:
    path = Path(rel_path)
    name = path.stem.lower()
    parent = path.parent.name.lower() if path.parent.name else ""

    keywords = {
        "test": "Tests",
        "spec": "Tests",
        "mock": "Test mocks",
        "fixture": "Test fixtures",
        "config": "Configuration",
        "setting": "Settings",
        "model": "Data models",
        "schema": "Schema definitions",
        "migration": "Database migration",
        "route": "Route definitions",
        "handler": "Request handlers",
        "controller": "Controller",
        "middleware": "Middleware",
        "service": "Service layer",
        "util": "Utilities",
        "helper": "Helper functions",
        "constant": "Constants",
        "type": "Type definitions",
        "interface": "Interface definitions",
        "api": "API layer",
        "auth": "Authentication",
        "index": "Module entry point",
        "main": "Application entry point",
        "setup": "Setup/initialization",
        "init": "Initialization",
        "cli": "CLI interface",
        "command": "CLI commands",
    }

    for keyword, label in keywords.items():
        if keyword in name or keyword in parent:
            context = parent if parent and parent != keyword else name
            return f"{label} for {context}"

    top_exports = parsed.exports[:3]
    if top_exports:
        return f"Provides {', '.join(top_exports)}"

    top_classes = parsed.classes[:2]
    if top_classes:
        return f"Defines {', '.join(top_classes)}"

    top_funcs = parsed.functions[:3]
    if top_funcs:
        names = [f.split("(")[0] for f in top_funcs]
        return f"Contains {', '.join(names)}"

    return f"{parsed.language} module"


def is_indexable(rel_path: str, ignore_patterns: list[str]) -> bool:
    """Whether a path gets a card: a supported language, no hidden or ignored part."""
    rules = _ignore_rules(tuple(ignore_patterns))
    return (
        not any(_is_ignored(part, *rules) for part in rel_path.split("/"))
        and detect_language(Path(rel_path)) is not None
    )


def collect_files(repo_path: str, ignore_patterns: list[str]) -> list[str]:
    found = _git_files(repo_path)
    if found is None:
        found = _walk_files(repo_path, ignore_patterns)
    return sorted(
        rel_path for rel_path in set(found)
        if is_indexable(rel_path, ignore_patterns)
        and os.path.isfile(os.path.join(repo_path, rel_path))
    )


def _git_files(repo_path: str) -> list[str] | None:
    """Tracked files and untracked ones that are not ignored, None if git cannot say."""
    found = []
    # Two calls because --recurse-submodules only works for tracked files
    for args in (["--cached", "--recurse-submodules"], ["--others", "--exclude-standard"]):
        output = run_git(repo_path, "ls-files", "-z", *args)
        if output is None:
            return None
        found += split_paths(output)
    return found


def _walk_files(repo_path: str, ignore_patterns: list[str]) -> list[str]:
    rules = _ignore_rules(tuple(ignore_patterns))
    found = []
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if not _is_ignored(d, *rules)]
        found += [os.path.relpath(os.path.join(root, f), repo_path) for f in files]
    return found


@lru_cache
def _ignore_rules(patterns: tuple[str, ...]) -> tuple[frozenset[str], tuple[str, ...]]:
    """Patterns split into plain names and the endings from "*.ext"."""
    names = frozenset(p for p in patterns if not p.startswith("*."))
    endings = tuple(p[1:] for p in patterns if p.startswith("*."))
    return names, endings


def _is_ignored(name: str, names: frozenset[str], endings: tuple[str, ...]) -> bool:
    return name.startswith(".") or name in names or name.endswith(endings)
