"""What scout prints must match the working tree, with or without git hooks."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import scout.config
from scout.cli import main
from scout.git import get_git_state

CLONE = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")
HOOKS = ("post-commit", "post-checkout", "post-merge")

# What `scout init` used to install, kept verbatim.
OLD_HOOK = """#!/usr/bin/env bash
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


def py(*names: str) -> str:
    return "".join(f"def {name}(x):\n    pass\n" for name in names)


class Repo:
    """A throwaway git repo and the scout commands run against it."""

    def __init__(self, path: Path, capsys: pytest.CaptureFixture[str]):
        self.path = path
        self.capsys = capsys
        self.err = ""
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@example.com")

    @property
    def slug(self) -> str:
        return scout.config.repo_slug(str(self.path.resolve()))

    def git(self, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(self.path), *args],
                              capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def write(self, rel_path: str, text: str) -> None:
        path = self.path / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")

    def scout(self, *args: str) -> str:
        """Run a command, return stdout and keep stderr in self.err."""
        self.capsys.readouterr()
        main(list(args))
        out, self.err = self.capsys.readouterr()
        return out

    def context(self, *flags: str) -> str:
        return self.scout("context", *flags, str(self.path))

    def tree(self) -> str:
        return self.scout("tree", str(self.path))

    def stored(self, folder: str) -> str:
        """Cards on disk. `ls` never syncs, so this shows what hooks did."""
        return self.scout("ls", folder, "--path", str(self.path))

    def start(self) -> None:
        """Commit everything, register the repo and let scout see it once."""
        self.commit()
        self.scout("init", str(self.path))
        self.scout("warm", str(self.path))
        self.context()

    def hook(self, name: str) -> Path:
        return self.path / ".git" / "hooks" / name


@pytest.fixture
def repo(tmp_path, monkeypatch, capsys) -> Repo:
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    # A PATH without scout keeps installed hooks idle unless a test wants them.
    monkeypatch.setenv("PATH", os.pathsep.join([str(Path(GIT).parent), "/usr/bin", "/bin"]))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(scout.config, "SCOUT_HOME", tmp_path / "home" / ".scout")
    return Repo(tmp_path / "repo", capsys)


def headings(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("### ")]


def functions(out: str) -> list[str]:
    """Names on the `Functions:` lines. How signatures look is up to the parser."""
    lines = [line for line in out.splitlines() if line.startswith("Functions: ")]
    return re.findall(r"(\w+)\(", " ".join(lines))


def in_map(out: str, folder: str = ".") -> tuple[int, set[str]]:
    """File count and symbols of one folder in the repository map."""
    line = re.search(rf"^{re.escape(folder)}/ \((\d+) files?\b[^)]*\)(?: - (.*))?$", out, re.MULTILINE)
    return (int(line[1]), set((line[2] or "").split(", ")) - {""}) if line else (0, set())


# -- working set --

def test_edited_file_shows_new_function_without_warm(repo):
    repo.write("pkg/mod.py", py("alpha"))
    repo.start()
    repo.write("pkg/mod.py", py("alpha", "brand_new"))
    out = repo.context()
    assert "### pkg/mod.py (unstaged, +2 -0)" in out
    assert functions(out) == ["alpha", "brand_new"]
    assert in_map(out, "pkg") == (1, {"alpha", "brand_new"})
    assert repo.err == ""


def test_first_context_builds_the_map_without_a_warm(repo):
    repo.write("a.py", py("one"))
    repo.commit()
    repo.scout("init", str(repo.path))
    assert in_map(repo.context()) == (1, {"one"})
    assert "Refreshing all cards" in repo.err
    repo.context()
    assert repo.err == ""


def test_warm_remembers_which_commit_it_covered(repo):
    repo.write("a.py", py("one"))
    repo.commit()
    repo.scout("init", str(repo.path))
    repo.scout("warm", str(repo.path))
    repo.write("b.py", py("two"))
    repo.commit()
    assert in_map(repo.context()) == (2, {"one", "two"})
    assert "Refreshing all cards" not in repo.err  # only b.py had to be read


def test_staged_and_unstaged_counts_are_combined(repo):
    repo.write("a.py", py("one"))
    repo.write("b.py", py("other"))
    repo.start()
    repo.write("a.py", py("one", "two"))
    repo.write("b.py", py("renamed"))
    repo.git("add", "-A")
    repo.write("a.py", py("one", "two", "three"))
    out = repo.context()
    assert "### a.py (staged + unstaged, +4 -0)" in out
    assert "### b.py (staged, +1 -1)" in out
    assert functions(out) == ["one", "two", "three", "renamed"]


def test_untracked_file_is_listed_and_ignored_one_is_not(repo):
    repo.write(".gitignore", "out/\n")
    repo.write("a.py", py("a"))
    repo.start()
    repo.write("pkg/fresh.py", py("fresh_fn"))
    repo.write("out/gen.py", py("generated"))
    repo.write("notes.xyz", "not a language scout knows\n")
    out = repo.context()
    assert "### pkg/fresh.py (new)" in out
    assert functions(out) == ["fresh_fn"]
    assert "gen.py" not in out and "notes.xyz" not in out
    assert "Active Files (1 changed)" in out
    assert "Intent: Working in pkg/fresh.py" in out


@pytest.mark.parametrize("how", ["worktree", "staged", "committed"])
def test_deleted_file_leaves_the_map(repo, how):
    repo.write("keep.py", py("keep"))
    repo.write("old.py", py("old_fn"))
    repo.start()
    assert "old_fn" in repo.tree()
    (repo.path / "old.py").unlink()
    if how != "worktree":
        repo.git("add", "-A")
    if how == "committed":
        repo.git("commit", "-q", "-m", "rm")
    out = repo.context()
    assert "old_fn" not in out
    assert in_map(out) == (1, {"keep"})
    if how == "committed":
        assert "old.py" not in out
    else:
        assert "### old.py (deleted, +0 -2)" in out
    assert repo.err == ""


@pytest.mark.parametrize("committed", [False, True])
def test_renamed_file_leaves_the_map(repo, committed):
    repo.write("pkg/old.py", py("moved"))
    repo.start()
    repo.git("mv", "pkg/old.py", "pkg/new.py")
    if committed:
        repo.git("commit", "-q", "-m", "mv")
    out = repo.context()
    assert in_map(out, "pkg") == (1, {"moved"})
    if not committed:
        assert headings(out) == ["### pkg/new.py (staged, +2 -0)",
                                 "### pkg/old.py (deleted, +0 -2)"]
    assert "### pkg/new.py" in repo.stored("pkg")
    assert "old.py" not in repo.stored("pkg")


def test_case_only_rename_leaves_one_file(repo):
    repo.write("pkg/readme.md", "# hi\n")
    repo.start()
    repo.git("mv", "pkg/readme.md", "pkg/README.md")
    assert in_map(repo.tree(), "pkg") == (1, set())
    repo.git("commit", "-q", "-m", "case")
    assert in_map(repo.tree(), "pkg") == (1, set())
    assert "README.md" in repo.stored("pkg") and "readme.md" not in repo.stored("pkg")


def test_copied_file_keeps_its_source(repo):
    repo.git("config", "status.renames", "copies")
    repo.write("a.py", py("one", "two", "three", "four"))
    repo.start()
    repo.write("copy.py", py("one", "two", "three", "four"))
    repo.write("a.py", py("one", "two", "three", "four", "five"))
    repo.git("add", "-A")
    assert "2 C." in repo.git("status", "--porcelain=v2")
    assert headings(repo.context()) == ["### a.py (staged, +2 -0)", "### copy.py (staged, +8 -0)"]


def test_unstaged_from_index_but_still_on_disk(repo):
    repo.write("a.py", py("still_here"))
    repo.start()
    repo.git("rm", "-q", "--cached", "a.py")
    out = repo.context()
    assert headings(out) == ["### a.py (new)"]
    assert functions(out) == ["still_here"]


def test_conflicted_file(repo):
    repo.write("a.py", py("base"))
    repo.start()
    repo.git("checkout", "-q", "-b", "side")
    repo.write("a.py", py("theirs"))
    repo.commit()
    repo.git("checkout", "-q", "main")
    repo.write("a.py", py("ours"))
    repo.commit()
    subprocess.run(["git", "-C", str(repo.path), "merge", "side"], capture_output=True)
    out = repo.context()
    assert headings(out) == ["### a.py (unstaged, +4 -0)"]
    assert functions(out) == ["ours", "theirs"]


def test_binary_file(repo):
    repo.write("a.py", py("a"))
    repo.start()
    (repo.path / "blob.dat").write_bytes(b"\0" * 100)
    repo.git("add", "-A")
    assert headings(repo.context()) == ["### blob.dat (staged, binary)"]


def test_active_list_is_capped(repo):
    repo.write("a.py", py("a"))
    repo.start()
    for i in range(60):
        repo.write(f"pile/f{i:02}.py", py(f"fn_{i:02}"))
    repo.write("a.py", py("a", "tracked_edit"))
    out = repo.context()
    assert "Active Files (61 changed)" in out
    assert len(headings(out)) == 40
    assert functions(out)[:2] == ["a", "tracked_edit"]
    assert "*... and 21 more*" in out
    assert in_map(out, "pile")[0] == 60


def test_related_files_use_the_same_state(repo):
    repo.write("core/engine.py", py("ignite"))
    repo.write("a.py", "x = 1\n")
    repo.start()
    repo.write("a.py", "from core.engine import ignite\n")
    out = repo.context("--full")
    assert "# Related Files (1 cards)" in out
    assert "# core/engine.py" in out


ODD_NAMES = ["sp ace.py", " lead.py", "new\nline.py", "tab\tbed.py", 'quo"te.py', "it's.py",
             "back\\slash.py", "caf\u00e9.py", "\u65e5\u672c.py", "-dash.py", "$(false).py", "a*b?.py",
             "test\nplan.py"]  # the purpose of this one repeats its name


def test_any_file_name_works(repo):
    for name in ODD_NAMES:
        repo.write(name, py("before"))
        repo.write(f"gone/{name}", py("before"))
    repo.start()
    for i, name in enumerate(ODD_NAMES):
        repo.write(name, py("before", f"edited_{i}"))
        repo.write(f"fresh/{name}", py(f"created_{i}"))
        (repo.path / "gone" / name).unlink()
    out = repo.context()
    assert len(headings(out)) == 3 * len(ODD_NAMES)
    assert sorted(functions(out)) == sorted(
        ["before"] * len(ODD_NAMES)
        + [f"{kind}_{i}" for kind in ("edited", "created") for i in range(len(ODD_NAMES))])
    assert "### caf\u00e9.py (unstaged, +2 -0)" in out
    assert "### new\\nline.py (unstaged, +2 -0)" in out
    assert "\nline" not in out and "\nplan" not in out
    assert in_map(out)[0] == len(ODD_NAMES) and in_map(out, "gone")[0] == 0
    repo.commit()
    assert set(ODD_NAMES) <= set(get_git_state(str(repo.path)).recent_files)
    assert repo.context().count("\n- ") == 10
    assert repo.err == ""


def test_name_that_is_not_utf8(repo):
    repo.write("a.py", py("a"))
    repo.start()
    blob = repo.git("hash-object", "-w", "a.py")
    subprocess.run(["git", "-C", str(repo.path), "update-index", "-z", "--index-info"], check=True,
                   input=f"100644 {blob} 0\tcaf".encode() + b"\xe9.py\0")
    repo.write("a.py", py("a", "edited"))
    out = repo.context()
    out.encode()
    assert functions(out) == ["a", "edited"]
    assert repo.err == ""


# -- history --

def test_branch_switch_updates_the_map_both_ways(repo):
    repo.write("pkg/x.py", py("on_main"))
    repo.write("pkg/y.py", py("shared"))
    repo.start()
    repo.git("checkout", "-q", "-b", "feat/new-thing")
    repo.write("pkg/x.py", py("on_feature"))
    repo.write("pkg/z.py", py("feature_only"))
    repo.commit()
    repo.write("pkg/y.py", py("shared", "last_commit"))
    repo.commit()
    out = repo.context()
    assert "Branch: feat/new-thing" in out
    assert "on_feature" in out and "feature_only" in out and "last_commit" in out
    assert "on_main" not in out
    repo.git("checkout", "-q", "main")
    out = repo.context()
    assert "on_main" in out
    assert "on_feature" not in out and "feature_only" not in out and "last_commit" not in out
    assert repo.err == ""


def test_reverted_edit_is_noticed(repo):
    repo.write("a.py", py("stable"))
    repo.start()
    repo.write("a.py", py("temporary"))
    assert in_map(repo.tree()) == (1, {"temporary"})
    repo.git("checkout", "--", "a.py")
    assert in_map(repo.tree()) == (1, {"stable"})
    assert repo.err == ""


@pytest.mark.parametrize("how", ["amend", "reset", "rebase"])
def test_rewritten_history(repo, how):
    repo.write("a.py", py("first"))
    repo.commit()
    repo.git("branch", "side")
    repo.write("b.py", py("second"))
    repo.start()
    before = repo.git("rev-parse", "HEAD")
    if how == "amend":
        repo.write("b.py", py("amended"))
        repo.git("commit", "-q", "-a", "--amend", "--no-edit")
    elif how == "reset":
        repo.git("reset", "-q", "--hard", "HEAD~1")
    else:
        repo.git("checkout", "-q", "side")
        repo.write("c.py", py("upstream"))
        repo.commit()
        repo.git("rebase", "-q", "side", "main")
    repo.git("reflog", "expire", "--expire=now", "--all")
    repo.git("gc", "-q", "--prune=now")
    gone = subprocess.run(["git", "-C", str(repo.path), "cat-file", "-e", before], capture_output=True)
    assert gone.returncode != 0

    expected = {"amend": (2, {"first", "amended"}),
                "reset": (1, {"first"}),
                "rebase": (3, {"first", "second", "upstream"})}
    assert in_map(repo.context()) == expected[how]
    assert repo.err.count("\n") == 1
    assert in_map(repo.context()) == expected[how]
    assert repo.err == ""


def test_no_commits_yet(repo):
    repo.write("a.py", py("draft"))
    repo.scout("init", str(repo.path))
    out = repo.context()
    assert "Branch: main" in out
    assert headings(out) == ["### a.py (new)"] and in_map(out) == (1, {"draft"})
    repo.git("add", "-A")
    repo.write("b.py", py("second"))
    out = repo.context()
    assert headings(out) == ["### a.py (staged, +2 -0)", "### b.py (new)"]
    assert repo.err == ""
    repo.write("c.py", py("third"))
    repo.commit()
    assert in_map(repo.context()) == (3, {"draft", "second", "third"})
    repo.git("checkout", "-q", "--orphan", "blank")
    repo.git("rm", "-r", "-q", "-f", ".")
    repo.write("d.py", py("alone"))
    assert in_map(repo.tree()) == (1, {"alone"})


def test_detached_head(repo):
    repo.write("a.py", py("older"))
    repo.commit()
    repo.write("a.py", py("newer"))
    repo.start()
    repo.git("checkout", "-q", "--detach", "HEAD~1")
    out = repo.context()
    assert "Branch: detached" in out
    assert in_map(out) == (1, {"older"})
    assert repo.err == ""


# -- directories git reports as one path --

def test_submodule(repo, tmp_path, capsys):
    lib = Repo(tmp_path / "lib", capsys)
    lib.write("one.py", py("lib_one"))
    lib.write("two.py", py("lib_two"))
    lib.commit()
    repo.write("a.py", py("a"))
    repo.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(lib.path), "sub")
    repo.start()
    assert in_map(repo.tree(), "sub") == (2, {"lib_one", "lib_two"})

    repo.write("sub/one.py", py("lib_edited"))
    (repo.path / "sub" / "two.py").unlink()
    out = repo.context()
    assert in_map(out, "sub") == (1, {"lib_edited"})
    assert "### sub (unstaged, " in out
    repo.git("-C", "sub", "checkout", "-q", "--", ".")
    assert in_map(repo.tree(), "sub") == (2, {"lib_one", "lib_two"})
    assert repo.err == ""

    repo.git("rm", "-q", "sub")
    assert in_map(repo.tree(), "sub")[0] == 0


def test_link_to_a_directory_is_not_followed(repo, tmp_path):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.py").write_text(py("elsewhere"))
    repo.write("a.py", py("a"))
    repo.start()
    (repo.path / "link").symlink_to(tmp_path / "outside")
    out = repo.context()
    assert "elsewhere" not in out and "link" not in out
    assert in_map(out) == (1, {"a"})


# -- cost --

def count_git(repo: Repo, tmp_path: Path, monkeypatch, *flags: str) -> int:
    bin_dir = tmp_path / "counting"
    log = tmp_path / "git.log"
    if not bin_dir.exists():
        bin_dir.mkdir()
        (bin_dir / "git").write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexec "{GIT}" "$@"\n')
        (bin_dir / "git").chmod(0o755)
    log.write_text("")
    with monkeypatch.context() as patch:
        patch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        repo.context(*flags)
    return len(log.read_text().splitlines())


def test_git_process_count_does_not_grow(repo, tmp_path, monkeypatch):
    for i in range(200):
        repo.write(f"src/f{i}.py", py("before"))
    repo.start()
    counts = []
    for changed in (2, 200):
        repo.git("reset", "-q", "--hard")
        repo.git("clean", "-q", "-f", "-d")
        for i in range(changed):
            repo.write(f"src/f{i}.py", py("before", "staged"))
        repo.git("add", "-A")
        for i in range(changed):
            repo.write(f"src/f{i}.py", py("before", "staged", "unstaged"))
            repo.write(f"new/f{i}.py", py("untracked"))
        counts.append(count_git(repo, tmp_path, monkeypatch, "--full"))
    assert counts[0] == counts[1] <= 6


# -- when something is broken --

def set_writable(root: Path, writable: bool) -> None:
    for path in [root, *root.rglob("*")]:
        if path.is_dir():
            path.chmod(0o755 if writable else 0o555)
        else:
            path.chmod(0o644 if writable else 0o444)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_read_only_store(repo):
    repo.write("a.py", py("cached_a"))
    repo.write("b.py", py("cached_b"))
    repo.start()
    repo.write("a.py", py("cached_a", "live_edit"))
    repo.write("fresh.py", py("live_new"))
    (repo.path / "b.py").unlink()
    data = scout.config.repo_dir(repo.slug)
    set_writable(data, False)
    try:
        out = repo.context()
        assert functions(out) == ["cached_a", "live_edit", "live_new"]
        assert "### b.py (deleted, +0 -2)" in out
        assert "# Repository Map" in out
        assert repo.err.count("\n") == 1 and "cannot write" in repo.err
        assert "# Repository Map" in repo.tree()
        assert repo.err == ""  # said once per process
        assert "- live_edit(" in repo.scout("card", "a.py", "--path", str(repo.path))
    finally:
        set_writable(data, True)
    assert in_map(repo.context()) == (2, {"cached_a", "live_edit", "live_new"})
    assert repo.err == ""


def test_locked_store(repo, monkeypatch):
    repo.write("a.py", py("cached"))
    repo.start()
    repo.write("a.py", py("live"))

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr("scout.sync.refresh_cards", locked)
        out = repo.context()
    assert functions(out) == ["live"] and in_map(out) == (1, {"cached"})
    assert "database is locked" in repo.err and repo.err.count("\n") == 1
    assert in_map(repo.context()) == (1, {"live"})


def test_missing_git(repo, tmp_path, monkeypatch):
    repo.write("a.py", py("cached"))
    repo.start()
    monkeypatch.setenv("PATH", str(tmp_path))
    out = repo.context()
    assert "Branch: unknown" in out and in_map(out) == (1, {"cached"})
    assert repo.err.count("\n") == 1


def test_git_variables_from_another_repo_are_ignored(repo, tmp_path, capsys, monkeypatch):
    repo.write("a.py", py("mine"))
    repo.start()
    other = Repo(tmp_path / "other", capsys)
    other.write("b.py", py("theirs"))
    other.commit()
    monkeypatch.setenv("GIT_DIR", str(other.path / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other.path / ".git" / "index"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other.path))
    repo.write("a.py", py("mine", "edited"))
    assert headings(repo.context()) == ["### a.py (unstaged, +2 -0)"]


def test_scout_never_locks_the_index(repo):
    repo.write("a.py", py("a"))
    repo.write("b.py", py("b"))
    repo.start()
    repo.write("b.py", py("b", "edited"))
    os.utime(repo.path / "a.py", (1, 1))
    before = (repo.path / ".git" / "index").stat()
    repo.context()
    after = (repo.path / ".git" / "index").stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)


# -- baseline --

def test_warm_can_record_the_baseline(repo):
    from scout.sync import record_baseline
    repo.write("a.py", py("stable"))
    repo.commit()
    repo.scout("init", str(repo.path))
    repo.write("a.py", py("temporary"))
    state = get_git_state(str(repo.path))
    repo.scout("warm", str(repo.path))
    record_baseline(repo.slug, state)
    repo.git("checkout", "--", "a.py")
    assert in_map(repo.context()) == (1, {"stable"})
    assert repo.err == ""


def test_overlapping_syncs_do_not_hide_a_revert(repo, monkeypatch):
    import scout.sync
    repo.write("a.py", py("stable"))
    repo.write("b.py", py("other"))
    repo.start()
    repo.write("b.py", py("edited"))
    slow_refresh = scout.sync.refresh_cards

    def overtaken(*args, **kwargs):
        monkeypatch.setattr(scout.sync, "refresh_cards", slow_refresh)
        repo.write("a.py", py("temporary"))
        main(["sync", str(repo.path)])
        return slow_refresh(*args, **kwargs)

    monkeypatch.setattr(scout.sync, "refresh_cards", overtaken)
    repo.tree()
    repo.git("checkout", "--", "a.py")
    assert in_map(repo.tree()) == (2, {"stable", "edited"})


def test_sync_command_is_silent_and_works_from_a_subdirectory(repo, monkeypatch):
    repo.write("pkg/a.py", py("before"))
    repo.start()
    repo.write("pkg/a.py", py("after"))
    monkeypatch.chdir(repo.path / "pkg")
    assert repo.scout("sync") == "" and repo.err == ""
    assert "after" in repo.stored("pkg")


# -- scout card --

def test_card_path_forms(repo, tmp_path, monkeypatch):
    repo.write("mod.py", py("at_root"))
    repo.write("pkg/mod.py", py("in_pkg"))
    repo.write("pkg/only.py", py("only_pkg"))
    repo.start()
    (tmp_path / "outside.py").write_text(py("secret"))
    (repo.path / "link.py").symlink_to(tmp_path / "outside.py")

    monkeypatch.chdir(repo.path / "pkg")
    assert "in_pkg" in repo.scout("card", "mod.py")
    assert "at_root" in repo.scout("card", "../mod.py")
    assert "# pkg/only.py" in repo.scout("card", "pkg/only.py")
    assert "at_root" in repo.scout("card", str(repo.path / "mod.py"))
    monkeypatch.chdir(tmp_path)
    assert "at_root" in repo.scout("card", "mod.py", "--path", str(repo.path))

    for bad in ("../outside.py", str(tmp_path / "outside.py"), "outside.py", "link.py", "nope.py"):
        with pytest.raises(SystemExit) as stop:
            repo.scout("card", bad, "--path", str(repo.path))
        assert stop.value.code == 1
        assert repo.capsys.readouterr().out == ""
    (repo.path / "link.py").unlink()
    assert in_map(repo.tree()) == (1, {"at_root"})


def test_card_of_an_ignored_file_stays_out_of_the_map(repo):
    repo.write(".gitignore", "out/\n")
    repo.write("a.py", py("a"))
    repo.start()
    repo.write("out/gen.py", py("generated"))
    assert "- generated(" in repo.scout("card", "out/gen.py", "--path", str(repo.path))
    assert in_map(repo.tree(), "out")[0] == 0


# -- hooks --

def test_hooks_go_into_empty_and_shell_hooks_only(repo):
    shell = "#!/bin/sh\nset -eu\necho mine\n"
    python = "#!/usr/bin/env python3\nprint('mine')\n"
    repo.hook("post-commit").write_text("")
    repo.hook("post-checkout").write_text(shell)
    repo.hook("post-checkout").chmod(0o755)
    repo.hook("post-merge").write_text(python)
    repo.write("a.py", py("a"))
    repo.commit()
    repo.scout("init", str(repo.path))

    assert "post-commit" in repo.err and "post-checkout" in repo.err
    assert "post-merge" in repo.err and "not a shell script" in repo.err
    assert os.access(repo.hook("post-commit"), os.X_OK)
    assert repo.hook("post-commit").read_text().startswith("#!/")
    assert repo.hook("post-checkout").read_text().startswith(shell)
    for name in ("post-commit", "post-checkout"):
        assert repo.hook(name).read_text().count("scout sync") == 1
        assert subprocess.run(["sh", "-n", str(repo.hook(name))]).returncode == 0
    assert repo.hook("post-merge").read_text() == python


@pytest.mark.parametrize("shebang, shell", [
    ("#!/bin/bash -e", True), ("#! /usr/bin/env zsh", True), ("#!/usr/bin/env -S bash -eu", True),
    ("#!/usr/bin/env node", False), ("#!/usr/bin/fish", False), ("\x7fELF", False),
])
def test_only_posix_shells_are_appended_to(repo, shebang, shell):
    text = f"{shebang}\nmine\n"
    repo.hook("post-commit").write_text(text)
    repo.scout("init", str(repo.path))
    after = repo.hook("post-commit").read_text()
    if shell:
        assert after.startswith(text) and "scout sync" in after
    else:
        assert after == text


def test_reinstalling_replaces_the_block(repo):
    from scout.sync import install_hooks
    repo.hook("post-commit").write_text("#!/bin/sh\necho before\n")
    install_hooks(str(repo.path))
    first = repo.hook("post-commit").read_text() + "echo after\n"
    repo.hook("post-commit").write_text(first.replace("scout sync", "scout something-older"))
    install_hooks(str(repo.path))
    assert repo.hook("post-commit").read_text() == first


def test_hooks_path_and_worktree(repo, tmp_path, capsys):
    repo.write("a.py", py("a"))
    repo.commit()
    repo.git("worktree", "add", "-q", str(tmp_path / "wt"))
    repo.scout("init", str(tmp_path / "wt"))
    assert "scout sync" in repo.hook("post-commit").read_text()

    other = Repo(tmp_path / "other", capsys)
    other.git("config", "core.hooksPath", "my hooks")
    other.scout("init", str(other.path))
    assert "my hooks" in other.err
    for name in HOOKS:
        assert not (other.path / "my hooks" / name).exists()
        assert not other.hook(name).exists()


def test_first_sync_upgrades_the_old_hook_block(repo):
    mine = "#!/bin/sh\r\necho caf\u00e9\n"
    old_block = OLD_HOOK.split("\n", 1)[1]
    python = "#!/usr/bin/env python3\nprint('mine')\n"
    repo.write("a.py", py("a"))
    repo.start()
    untouched = "#!/bin/sh\n# scout: my own idea\nscout warm\n"
    repo.hook("pre-push").write_text(untouched)
    for text, before, after in [
        (OLD_HOOK, "#!/usr/bin/env bash\n", ""),
        (f"{mine}\n{OLD_HOOK}echo end\n", f"{mine}\n", "echo end\n"),
        (f"{mine}{old_block}", mine, ""),
    ]:
        repo.hook("post-commit").write_bytes(text.encode())
        repo.hook("post-checkout").write_text(untouched)
        repo.hook("post-merge").write_text(f"{python}\n{OLD_HOOK}")
        shutil.rmtree(scout.config.repo_dir(repo.slug))
        scout.config.save_meta(repo.slug, scout.config.RepoMeta(path=str(repo.path.resolve()), slug=repo.slug))
        assert in_map(repo.context()) == (1, {"a"})

        new = repo.hook("post-commit").read_bytes().decode()
        assert new.startswith(before) and new.endswith(after)
        block = new[len(before):len(new) - len(after)]
        assert block.count("scout sync") == 1 and "scout card" not in block and "#!" not in block
        assert repo.hook("post-checkout").read_text() == untouched
        assert repo.hook("post-merge").read_text() == python
        assert "post-commit" in repo.err


def test_old_hook_is_upgraded_even_if_warm_ran_first(repo):
    from scout.sync import record_baseline
    repo.write("a.py", py("a"))
    repo.commit()
    repo.scout("init", str(repo.path))
    repo.hook("post-commit").write_text(OLD_HOOK)
    state = get_git_state(str(repo.path))
    repo.scout("warm", str(repo.path))
    record_baseline(repo.slug, state)
    repo.context()
    assert "Refreshing" not in repo.err
    assert "scout card" not in repo.hook("post-commit").read_text()
    assert "scout sync" in repo.hook("post-commit").read_text()


def test_uninstaller_still_removes_the_block(repo):
    mine = "#!/bin/sh\nif true; then\n    echo mine\nfi\n"
    repo.hook("post-commit").write_text(mine)
    repo.scout("init", str(repo.path))
    expression = next(line.split("'")[1] for line in (CLONE / "uninstall.sh").read_text().splitlines()
                      if "sed '" in line)
    left = subprocess.run(["sed", expression, str(repo.hook("post-commit"))], capture_output=True, text=True)
    assert "scout sync" in repo.hook("post-commit").read_text()
    assert left.stdout.rstrip("\n") == mine.rstrip("\n")


def wait_for(check, timeout: float = 20) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def test_installed_hook_end_to_end(repo, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "scout.log"
    (bin_dir / "scout").write_text(
        f'#!/bin/sh\necho "$@" >> "{log}"\n'
        f'PYTHONPATH="{CLONE}" exec "{sys.executable}" -m scout.cli "$@"\n')
    (bin_dir / "scout").chmod(0o755)

    repo.write("pkg/x.py", py("on_main"))
    repo.start()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    repo.write("pkg/sp ace.py", py("spaced"))
    repo.commit()
    assert wait_for(lambda: "spaced" in repo.stored("pkg")), "commit"

    repo.git("checkout", "-q", "-b", "feature")
    repo.write("pkg/x.py", py("on_feature"))
    for i in range(100):
        repo.write(f"many/f {i}.py", py(f"fn_{i}"))
    repo.commit()
    assert wait_for(lambda: "on_feature" in repo.stored("pkg")), "commit on branch"

    repo.git("checkout", "-q", "main")
    assert wait_for(lambda: "on_main" in repo.stored("pkg") and "fn_" not in repo.stored("many")), "checkout"

    repo.git("merge", "-q", "feature")
    assert wait_for(lambda: "on_feature" in repo.stored("pkg") and "fn_99" in repo.stored("many")), "merge"
    assert log.read_text().splitlines() == ["sync"] * 5


# -- found in review --

def test_nested_worktree_stays_out_of_the_map(repo):
    repo.write("a.py", py("mine"))
    repo.start()
    repo.git("worktree", "add", "-q", "-b", "side", str(repo.path / "wt"))
    (repo.path / "wt" / "only_there.py").write_text(py("theirs"))
    for _ in range(2):
        out = repo.context()
        assert in_map(out, "wt") == (0, set()) and "theirs" not in out
    with pytest.raises(SystemExit, match="not initialized"):
        repo.scout("context", str(repo.path / "wt"))


@pytest.mark.parametrize("tracked", [False, True])
def test_file_that_becomes_ignored_leaves_the_map(repo, tracked):
    repo.write("a.py", py("kept"))
    if tracked:
        repo.write("out/gen.py", py("generated"))
    repo.start()
    if tracked:
        repo.git("rm", "-q", "--cached", "out/gen.py")
    else:
        repo.write("out/gen.py", py("generated"))
        assert "generated" in repo.context()
    repo.write(".gitignore", "out/\n")
    repo.git("add", ".gitignore")
    repo.git("commit", "-q", "-m", "ignore")
    assert "generated" not in repo.context()


def test_shared_hooks_folder_is_left_alone(repo):
    repo.write("a.py", py("a"))
    repo.write(".husky/post-commit", "#!/bin/sh\necho hi\n")
    repo.commit()
    repo.git("config", "core.hooksPath", ".husky")
    repo.scout("init", str(repo.path))
    assert "not installed" in repo.err
    assert repo.git("status", "--porcelain") == ""


def test_corruption_during_an_incremental_sync(repo):
    for name in "abc":
        repo.write(f"{name}.py", py(name))
    repo.start()
    repo.write("a.py", py("a", "edited"))
    db = scout.config.repo_dir(repo.slug) / "cards.db"
    conn = sqlite3.connect(db)
    page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'sqlite_autoindex_cards_1'").fetchone()[0]
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    data = bytearray(db.read_bytes())
    data[(page - 1) * size:page * size] = b"\xff" * size
    db.write_bytes(data)
    repo.context()
    assert in_map(repo.context()) == (3, {"a", "edited", "b", "c"})


def test_unstaged_files_come_before_the_cut(repo):
    repo.write("zz.py", py("z"))
    repo.start()
    for i in range(50):
        repo.write(f"s{i:02d}.py", py(f"s{i}"))
    repo.git("add", "-A")
    repo.write("zz.py", py("z", "conflict"))
    assert headings(repo.context())[0].startswith("### zz.py")


def test_full_does_not_inline_binary_or_endless_lines(repo):
    repo.write("a.py", py("a"))
    repo.start()
    (repo.path / "blob.json").write_bytes(b"\0" * 300_000)
    repo.write("min.js", "x" * 900_000)
    out = repo.context("--full")
    assert "*binary*" in out and len(out) < 80_000


def test_random_git_work_always_equals_a_fresh_warm(repo):
    import random
    rng = random.Random(7)
    repo.write("f0.py", py("f0"))
    repo.start()
    repo.git("branch", "other")
    for step in range(40):
        name = f"d{rng.randrange(3)}/f{rng.randrange(6)}.py"
        action = rng.choice(["write", "write", "delete", "commit", "switch", "stash", "reset", "ignore"])
        if action == "write":
            repo.write(name, py(f"v{step}"))
        elif action == "delete":
            (repo.path / name).unlink(missing_ok=True)
        elif action == "commit":
            repo.git("add", "-A")
            repo.git("commit", "-q", "--allow-empty", "-m", str(step))
        elif action == "switch":
            repo.git("add", "-A")
            repo.git("commit", "-q", "--allow-empty", "-m", str(step))
            repo.git("checkout", "-q", rng.choice(["main", "other"]))
        elif action == "stash":
            repo.git("stash", "-u", "-q")
        elif action == "reset":
            repo.git("reset", "-q", "--hard")
        else:
            repo.write(".gitignore", f"d{rng.randrange(3)}/\n")
        incremental = repo.tree()
        repo.scout("warm", "--force", str(repo.path))
        assert incremental == repo.tree(), f"step {step}: {action}"
