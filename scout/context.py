"""Context assembly - the main output of scout.

Produces a hierarchical context blob optimized for LLM consumption:
  L0 - Working set (cards for active files, full source only with --full)
  L1 - Repository tree (directory summaries)
  L2 - Cards for related files
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from scout.card import Card, build_card, is_indexable, render_card
from scout.config import RepoMeta, load_meta
from scout.hash import read_source
from scout.git import GitState, get_diff_stats, infer_intent
from scout.store import CardStore
from scout.match import find_files, task_terms, words
from scout.sync import sync
from scout.tree import generate_tree

MAX_ACTIVE_FILES = 40
MAX_SOURCE_CHARS = 60_000  # per file with --full, for files with very long lines


def generate_context(
    repo_path: str,
    slug: str,
    include_workset: bool = True,
    include_tree: bool = True,
    include_related: bool = False,
    max_file_lines: int = 300,
    meta: RepoMeta | None = None,
    task: str | None = None,
) -> str:
    sections: list[str] = []

    meta = meta or load_meta(slug) or RepoMeta(path=repo_path, slug=slug)
    git_state = sync(repo_path, slug, meta)
    git_state = replace(git_state, untracked_files=[
        f for f in git_state.untracked_files
        if is_indexable(f, meta.ignore_patterns) and not f.endswith("/")
    ])
    active = _active_files(git_state)
    listed = dict(list(active.items())[:MAX_ACTIVE_FILES])
    active_cards = _load_cards(repo_path, slug, meta, git_state,
                               [f for f, status in listed.items() if status != "deleted"])

    if task is not None:
        sections.append(_build_matches(repo_path, slug, meta, git_state, task, full=include_related))

    if include_workset:
        # Only inline full source when --full is requested
        workset = _build_workset(repo_path, slug, meta, git_state, active, active_cards,
                                 max_file_lines, inline_source=include_related)
        if workset:
            sections.append(workset)

    if include_tree:
        tree = generate_tree(slug, repo_path)
        sections.append(tree)

    if include_related:
        related = _build_related(slug, active, active_cards)
        if related:
            sections.append(related)

    return "\n---\n\n".join(sections)


def _active_files(git_state: GitState) -> dict[str, str]:
    """Map each changed file to its status. Deleted files go last, they have no card."""
    staged, unstaged = set(git_state.staged_files), set(git_state.changed_files)
    untracked, deleted = set(git_state.untracked_files), set(git_state.deleted_files)
    active: dict[str, str] = {}
    # Unstaged first: conflicts are among them, and must not fall off the end of the list
    for f in git_state.changed_files + git_state.staged_files + git_state.untracked_files:
        if f in untracked:
            active[f] = "new"
        elif f in deleted:
            continue
        elif f in staged and f in unstaged:
            active[f] = "staged + unstaged"
        else:
            active[f] = "staged" if f in staged else "unstaged"
    for f in git_state.deleted_files:
        active.setdefault(f, "deleted")
    return active


def _load_cards(repo_path: str, slug: str, meta: RepoMeta, git_state: GitState,
                rel_paths: list[str]) -> dict[str, Card]:
    """Fresh cards for the given files, whether or not sync could store them."""
    if git_state.cards_stale:
        cards = {f: build_card(repo_path, f) for f in rel_paths
                 if is_indexable(f, meta.ignore_patterns)}
    else:
        store = CardStore(slug)
        cards = {f: store.get(f) for f in rel_paths}
    return {f: card for f, card in cards.items() if card}


def _build_matches(repo_path: str, slug: str, meta: RepoMeta, git_state: GitState,
                   task: str, full: bool = False) -> str:
    lines = [f"# Likely Files For: {_one_line(task)}", ""]
    terms = task_terms(task)
    if not terms:
        return "\n".join(lines + ["*No words to search for. Name what the code is about.*\n"])
    with CardStore(slug) as store:
        matches = find_files(store, task)
    # Read again: the store can be behind when its folder is read-only
    cards = _load_cards(repo_path, slug, meta, git_state, [card.rel_path for card, _ in matches])
    matches = [(cards[card.rel_path], why) for card, why in matches if card.rel_path in cards]
    if not matches:
        return "\n".join(lines + ["*No file, function or class name matches. Try other words.*\n"])

    for card, why in matches:
        lines.append(f"### {_one_line(card.rel_path)} ({card.lines} lines)")
        lines.append(f"Matches: {_one_line(', '.join(why))}")
        if full:
            lines += ["", render_card(card)]
        else:
            for label, names, limit in (("Functions", card.functions, 8), ("Classes", card.classes, 5)):
                # The ones that match first, they are what was asked for
                names = sorted(names, key=lambda n: not set(terms) & set(words(n.split("(")[0])))
                if names:
                    lines.append(f"{label}: {', '.join(names[:limit])}")
        lines.append("")
    return "\n".join(lines)


def _build_workset(repo_path: str, slug: str, meta: RepoMeta, git_state: GitState,
                   active: dict[str, str], active_cards: dict[str, Card], max_lines: int,
                   inline_source: bool = False) -> str:
    intent = infer_intent(repo_path, git_state)

    lines = ["# Current Work"]
    lines.append(f"Branch: {git_state.branch}")
    lines.append(f"Intent: {_one_line(intent)}")

    if active:
        diff_stats = get_diff_stats(repo_path, git_state)
        lines.append(f"\n## Active Files ({len(active)} changed)\n")
        for rel_path, status in list(active.items())[:MAX_ACTIVE_FILES]:
            abs_path = Path(repo_path) / rel_path
            diff = diff_stats.get(rel_path)
            label = f"{status}, {diff}" if diff and status != "new" else status
            lines.append(f"### {_one_line(rel_path)} ({label})")

            card = active_cards.get(rel_path)
            if card:
                lines.append(f"*{_one_line(card.purpose)}*")

            if inline_source and status != "deleted" and abs_path.is_file():
                # --full mode: inline the actual source
                try:
                    data = read_source(abs_path)
                    if b"\0" in data[:8192]:
                        lines.append("*binary*\n")
                        continue
                    content = data.decode(errors="replace")
                    file_lines = content.splitlines()
                    lines.append("")
                    if len(file_lines) <= max_lines and len(content) <= MAX_SOURCE_CHARS:
                        lines.append(f"```{_ext_lang(abs_path)}")
                        lines.append(content)
                        lines.append("```\n")
                    else:
                        lines.append(f"```{_ext_lang(abs_path)}")
                        lines.append("\n".join(file_lines[:max_lines])[:MAX_SOURCE_CHARS])
                        lines.append("```")
                        lines.append(f"*... truncated ({len(file_lines)} lines total)*\n")
                except (OSError, PermissionError):
                    lines.append("*unreadable*\n")
            elif card:
                # Default mode: show the card instead of full source
                lines.append("")
                if card.functions:
                    lines.append("Functions: " + ", ".join(card.functions[:8]))
                if card.classes:
                    lines.append("Classes: " + ", ".join(card.classes[:5]))
                if card.imports:
                    lines.append("Imports: " + ", ".join(card.imports[:6]))
                lines.append("")
        if len(active) > MAX_ACTIVE_FILES:
            lines.append(f"*... and {len(active) - MAX_ACTIVE_FILES} more*")

    recent_only = [
        f for f in git_state.recent_files
        if f not in active and os.path.lexists(os.path.join(repo_path, f))
    ][:10]
    if recent_only:
        lines.append(f"\n## Recently Committed\n")
        cards = _load_cards(repo_path, slug, meta, git_state, recent_only)
        for rel_path in recent_only:
            card = cards.get(rel_path)
            if card:
                lines.append(f"- {_one_line(rel_path)} - {_one_line(card.purpose)}")
            else:
                lines.append(f"- {_one_line(rel_path)}")

    if git_state.stashed:
        lines.append(f"\n*{git_state.stashed} stash(es) available*")

    return "\n".join(lines)


def _build_related(slug: str, active: dict[str, str], active_cards: dict[str, Card]) -> str:
    active_imports: set[str] = set()
    for card in active_cards.values():
        for imp in card.imports:
            parts = imp.split()
            for p in parts:
                cleaned = p.strip("\"';,{}")
                if "/" in cleaned or "." in cleaned:
                    active_imports.add(cleaned)

    if not active_imports:
        return ""

    related_cards: list[str] = []
    for card in CardStore(slug).all():
        if card.rel_path in active:
            continue

        is_related = False
        for imp in active_imports:
            if card.rel_path in imp or Path(card.rel_path).stem in imp:
                is_related = True
                break

        for exp in card.exports:
            if any(exp in (c_imp) for c_imp in active_imports):
                is_related = True
                break

        if is_related:
            related_cards.append(render_card(card))

    if not related_cards:
        return ""

    header = f"# Related Files ({len(related_cards)} cards)\n"
    return header + "\n\n".join(related_cards[:15])


def _one_line(text: str) -> str:
    """Escape what would break the line. File names can hold newlines and more."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def _ext_lang(path: Path) -> str:
    mapping = {
        ".py": "python", ".js": "javascript", ".ts": "typescript",
        ".tsx": "tsx", ".jsx": "jsx", ".go": "go", ".rs": "rust",
        ".java": "java", ".rb": "ruby", ".php": "php", ".sh": "bash",
        ".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml",
        ".sql": "sql", ".css": "css", ".html": "html", ".md": "markdown",
        ".swift": "swift", ".kt": "kotlin", ".scala": "scala",
        ".c": "c", ".cpp": "cpp", ".h": "c", ".hpp": "cpp",
    }
    return mapping.get(path.suffix.lower(), "")
