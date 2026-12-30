"""Card storage: what warm keeps, drops and re-reads, and what survives damage."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

import scout
from scout import config, parser
from scout.card import (
    Card, RefreshResult, collect_files, generate_card, is_indexable, load_card,
    refresh_cards, save_card, warm_repo,
)
from scout.cli import main
from scout.config import (
    RepoMeta, cards_dir, load_meta, repo_dir, repo_slug, resolve_slug, save_meta,
)
from scout.store import CardStore

PATTERNS = RepoMeta(path="", slug="").ignore_patterns
FILES = ["README.md", "src/app.py", "src/util.py"]  # what the repo fixture holds


@pytest.fixture(autouse=True)
def scout_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(config, "SCOUT_HOME", home / ".scout")
    return home / ".scout"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def edit(path: Path, text: str) -> None:
    """Rewrite a file. The mtime moves on even where file times are coarse."""
    mtime = path.stat().st_mtime_ns + 1_000_000_000
    path.write_text(text)
    os.utime(path, ns=(mtime, mtime))


def make_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    write(path, files)
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return path


def slug_of(repo: Path) -> str:
    return repo_slug(str(repo))


def register(repo: Path) -> str:
    """What scout init does, minus the git hooks."""
    slug = slug_of(repo)
    save_meta(slug, RepoMeta(path=str(repo), slug=slug))
    return slug


@pytest.fixture
def repo(tmp_path):
    repo = make_repo(tmp_path / "repo", {
        "src/app.py": "def app():\n    pass\n",
        "src/util.py": "def helper():\n    pass\n",
        "README.md": "# Hello\n",
    })
    register(repo)
    return repo


def warm(repo: Path, **options) -> RefreshResult:
    return warm_repo(str(repo), slug_of(repo), PATTERNS, **options)


def refresh(repo: Path, *rel_paths: str) -> RefreshResult:
    return refresh_cards(str(repo), slug_of(repo), rel_paths)


def cards(repo: Path) -> dict[str, Card]:
    with CardStore(slug_of(repo)) as store:
        return {card.rel_path: card for card in store.all()}


def database(repo: Path) -> Path:
    return repo_dir(slug_of(repo)) / "cards.db"


def listed(repo: Path, capsys) -> list[str]:
    """Paths that scout ls shows for the whole repo."""
    capsys.readouterr()
    main(["ls", ".", "--path", str(repo)])
    out = capsys.readouterr().out
    return [line.removeprefix("### ") for line in out.splitlines() if line.startswith("### ")]


def count_reads(monkeypatch, repo: Path) -> list[str]:
    """Record every open() of a file inside the repo."""
    real_open = open
    opened: list[str] = []

    def counting_open(file, *args, **kwargs):
        if str(file).startswith(str(repo)):
            opened.append(os.path.relpath(file, repo))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)
    monkeypatch.setattr("io.open", counting_open)  # what pathlib uses
    return opened


# -- what a warm keeps, drops and re-reads --


def test_warm_removes_card_of_deleted_file(repo, capsys):
    main(["warm", str(repo)])
    (repo / "src/util.py").unlink()
    main(["warm", str(repo)])
    assert re.search(r"Removed: +1\b", capsys.readouterr().err)
    assert listed(repo, capsys) == ["README.md", "src/app.py"]


def test_warm_follows_a_rename(repo, capsys):
    main(["warm", str(repo)])
    git(repo, "mv", "src/util.py", "src/helpers.py")
    main(["warm", str(repo)])
    assert listed(repo, capsys) == ["README.md", "src/app.py", "src/helpers.py"]


def test_cold_warm_reads_each_file_once(repo, monkeypatch):
    opened = count_reads(monkeypatch, repo)
    main(["warm", str(repo)])
    assert sorted(opened) == FILES


def test_second_warm_reads_no_unchanged_file(repo, monkeypatch):
    main(["warm", str(repo)])
    opened = count_reads(monkeypatch, repo)
    main(["warm", str(repo)])
    assert opened == []


def test_touched_file_keeps_its_card(repo, monkeypatch):
    warm(repo)
    before = cards(repo)
    os.utime(repo / "src/app.py", ns=(10**18, 10**18))
    assert warm(repo) == RefreshResult(cached=3)
    assert cards(repo) == before

    opened = count_reads(monkeypatch, repo)
    warm(repo)
    assert opened == []  # the new stamp was saved


def test_edit_of_the_same_size_is_noticed(repo):
    warm(repo)
    edit(repo / "src/app.py", "def ppa():\n    pass\n")
    assert warm(repo) == RefreshResult(generated=1, cached=2)
    assert cards(repo)["src/app.py"].exports == ["ppa"]


def test_force_makes_every_card_again(repo):
    warm(repo)
    assert warm(repo, force=True) == RefreshResult(generated=3)


def test_file_that_becomes_ignored_loses_its_card(repo):
    write(repo, {"local.py": "X = 1\n"})
    warm(repo)
    write(repo, {".gitignore": "local.py\n"})
    assert warm(repo) == RefreshResult(cached=3, removed=1)
    assert sorted(cards(repo)) == FILES


def test_unreadable_file_keeps_its_card(repo):
    warm(repo)
    path = repo / "src/app.py"
    edit(path, "def edited():\n    pass\n")
    path.chmod(0)
    if os.access(path, os.R_OK):
        pytest.skip("this user can read everything")
    assert warm(repo) == RefreshResult(cached=2, skipped=1)
    assert cards(repo)["src/app.py"].exports == ["app"]


def test_missing_repo_folder_does_not_empty_the_store(repo):
    warm(repo)
    repo.rename(repo.with_name("elsewhere"))
    assert warm(repo) == RefreshResult()
    assert sorted(cards(repo)) == FILES


def test_warm_reports_progress(repo):
    seen = []
    for _ in range(2):
        warm(repo, progress=lambda done, total: seen.append((done, total)))
    assert seen == [(0, 3), (3, 3), (3, 3)]


def test_interrupted_warm_keeps_what_it_saved(repo, monkeypatch):
    monkeypatch.setattr("scout.card._BATCH", 1)

    def stop(done, total):
        if done == 1:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        warm(repo, progress=stop)
    assert warm(repo) == RefreshResult(generated=2, cached=1)


def test_old_card_files_go_after_the_first_saved_warm(repo, monkeypatch):
    old = cards_dir(slug_of(repo))
    (old / "src").mkdir(parents=True)
    (old / "src/app.py.card.json").write_text("{}")

    with monkeypatch.context() as patch:
        patch.setattr(CardStore, "write", lambda self, *args, **kwargs: False)
        assert not warm(repo).saved
    assert old.exists()

    warm(repo)
    assert not old.exists()
    assert sorted(cards(repo)) == FILES


# -- refreshing some files --


def test_refresh_handles_only_the_given_files(repo):
    warm(repo)
    edit(repo / "src/app.py", "def edited():\n    pass\n")
    edit(repo / "src/util.py", "def edited_too():\n    pass\n")
    (repo / "README.md").unlink()
    write(repo, {"data.xyz": "?"})
    result = refresh(repo, "src/app.py", "src/app.py", "README.md", "data.xyz", "never/was.py")
    assert result == RefreshResult(generated=1, removed=1, skipped=2)
    assert {path: card.exports for path, card in cards(repo).items()} == {
        "src/app.py": ["edited"],
        "src/util.py": ["helper"],
    }


def test_card_goes_when_the_path_is_no_longer_a_file(repo):
    warm(repo)
    (repo / "src/app.py").unlink()
    (repo / "src/app.py").mkdir()
    assert refresh(repo, "src/app.py") == RefreshResult(removed=1)
    assert "src/app.py" not in cards(repo)


def test_generate_card_has_one_card_per_file(repo):
    for name in ("src/app.py", "./src/app.py", str(repo / "src/app.py")):
        assert generate_card(str(repo), slug_of(repo), name).rel_path == "src/app.py"
    assert list(cards(repo)) == ["src/app.py"]


def test_generate_card_does_not_store_what_is_outside_the_repo(repo, tmp_path):
    write(tmp_path, {"outside.py": "def outside():\n    pass\n"})
    assert generate_card(str(repo), slug_of(repo), "../outside.py").exports == ["outside"]
    assert cards(repo) == {}


# -- listing files --


def test_gitignored_files_get_no_card(repo, capsys):
    write(repo, {
        ".gitignore": "out/\nlocal_*.py\n",
        "out/generated.py": "def generated():\n    pass\n",
        "local_settings.py": "X = 1\n",
        "src/untracked.py": "def untracked():\n    pass\n",
    })
    main(["warm", str(repo)])
    assert listed(repo, capsys) == ["README.md", "src/app.py", "src/untracked.py", "src/util.py"]


def test_odd_file_names(repo):
    names = [
        "with space.py", "new\nline.py", "caf\u00e9.py", "\u65e5\u672c/\u8a9e.py",
        "-dash.py", "it's \"quoted\".py", "100%.py", "back\\slash.py", "*.py",
    ]
    code = "def f():\n    pass\n"
    write(repo, {name: code for name in names[::2]})
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "odd names")
    write(repo, {name: code for name in names[1::2]})  # these stay untracked

    assert warm(repo) == RefreshResult(generated=3 + len(names))
    assert warm(repo) == RefreshResult(cached=3 + len(names))
    assert sorted(cards(repo)) == sorted(FILES + names)


def test_listing_has_no_duplicates_and_no_missing_files(repo):
    git(repo, "checkout", "-qb", "side")
    write(repo, {"src/app.py": "def side():\n    pass\n"})
    git(repo, "commit", "-qam", "side")
    git(repo, "checkout", "-q", "-")
    write(repo, {"src/app.py": "def ours():\n    pass\n"})
    git(repo, "commit", "-qam", "ours")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "merge", "side")  # a conflict puts src/app.py into the index three times
    (repo / "src/util.py").unlink()
    assert collect_files(str(repo), PATTERNS) == ["README.md", "src/app.py"]


def test_listing_includes_submodules(repo, tmp_path):
    library = make_repo(tmp_path / "library", {"lib.py": "def lib():\n    pass\n"})
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(library), "libs/library")
    assert "libs/library/lib.py" in collect_files(str(repo), PATTERNS)


def test_listing_is_not_misled_by_the_variables_git_sets_for_hooks(repo, tmp_path, monkeypatch):
    write(repo, {".gitignore": "generated.py\n", "generated.py": "X = 1\n"})
    git(repo, "add", "-f", "generated.py")  # tracked, so it counts
    other = make_repo(tmp_path / "other", {"elsewhere.py": "X = 1\n"})
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git/index"))
    assert collect_files(str(repo), PATTERNS) == ["README.md", "generated.py", "src/app.py", "src/util.py"]


def test_listing_walks_the_folder_without_git(repo, tmp_path, monkeypatch):
    write(repo, {"node_modules/dep/index.js": "", ".hidden/x.py": "", "notes.xyz": ""})
    monkeypatch.setenv("PATH", str(tmp_path / "no-git-here"))
    assert collect_files(str(repo), PATTERNS) == FILES


@pytest.mark.parametrize("path, expected", [
    ("src/app.py", True),
    ("rebuild/app.js", True),
    ("src/app.xyz", False),
    ("src/.hidden.py", False),
    (".github/workflows/ci.yml", False),
    ("web/build/app.js", False),
    ("web/node_modules/dep/index.js", False),
    ("web/app.min.js", False),
    ("web/bundle.map/app.js", False),
    ("package-lock.json", False),
    ("../outside.py", False),
])
def test_is_indexable(path, expected):
    assert is_indexable(path, PATTERNS) is expected


# -- the store itself --


def test_every_card_field_survives_the_round_trip(repo):
    card = Card(
        rel_path="a/b.py", language="python", lines=12, source_hash="abc123def456",
        generated_at=1234.5678, purpose="Tests for \"b\"\n\u00e9", imports=["import os"],
        exports=["b", "B"], functions=["b(x: str) -> int"], classes=["B(Base)"],
        types=["T"], constants=["C"],
    )
    assert all(vars(card).values())  # a new field has to be filled in above
    save_card(slug_of(repo), card)
    assert load_card(slug_of(repo), "a/b.py") == card
    assert load_card(slug_of(repo), "a/c.py") is None
    assert cards(repo) == {"a/b.py": card}


def test_file_name_that_is_not_utf8(repo):
    name = os.fsdecode(b"caf\xe9.py")
    save_card(slug_of(repo), Card(name, "python", 1, "hash", 1.0))
    with CardStore(slug_of(repo)) as store:
        assert store.get(name).rel_path == name
        assert list(store.stamps()) == [name]
        assert store.write(deleted=[name])
        assert store.all() == []


def test_state_survives(repo):
    with CardStore(slug_of(repo)) as store:
        assert store.get_state("head") is None
        store.set_state("head", "abc")
        store.set_state("head", "def")
    with CardStore(slug_of(repo)) as store:
        assert store.get_state("head") == "def"


def test_new_parser_version_rebuilds_everything(repo, monkeypatch):
    warm(repo)
    with CardStore(slug_of(repo)) as store:
        store.set_state("head", "abc")
    monkeypatch.setattr(parser, "PARSER_VERSION", 99, raising=False)
    with CardStore(slug_of(repo)) as store:
        assert store.all() == []
        assert store.get_state("head") is None
    assert warm(repo) == RefreshResult(generated=3)
    assert warm(repo) == RefreshResult(cached=3)


def test_closed_store_raises_and_leaves_the_file_alone(repo):
    warm(repo)
    with CardStore(slug_of(repo)) as store:
        pass
    with pytest.raises(sqlite3.ProgrammingError):
        store.all()
    with pytest.raises(sqlite3.ProgrammingError):
        store.write(deleted=FILES)
    assert sorted(cards(repo)) == FILES


# -- damage --

DAMAGE = {
    "short garbage": lambda data: b"not a database",
    "long garbage": lambda data: b"not a database" * 2000,
    "cut in half": lambda data: data[:len(data) // 2],
    "only the first page intact": lambda data: data[:4096] + b"\xff" * (len(data) - 4096),
    "empty": lambda data: b"",
}


@pytest.mark.parametrize("damage", list(DAMAGE.values()), ids=list(DAMAGE))
def test_corrupt_store_is_filled_again(repo, damage):
    warm(repo)
    database(repo).write_bytes(damage(database(repo).read_bytes()))
    assert warm(repo) == RefreshResult(generated=3)
    assert sorted(cards(repo)) == FILES


@pytest.mark.parametrize("name", ["cards", "sqlite_autoindex_cards_1"])
def test_corruption_found_partway_loses_no_card(repo, name):
    """A bad table shows when reading the stamps, a bad index only when writing."""
    warm(repo)
    conn = sqlite3.connect(database(repo))
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
    conn.close()
    data = bytearray(database(repo).read_bytes())
    data[(page - 1) * size:page * size] = b"\xff" * size
    database(repo).write_bytes(data)

    edit(repo / "src/app.py", "def edited():\n    pass\n")
    assert warm(repo) == RefreshResult(generated=3)
    assert sorted(cards(repo)) == FILES


def test_corrupt_store_is_rebuilt_by_the_next_map(repo, capsys):
    warm(repo)
    database(repo).write_bytes(b"not a database")
    main(["tree", str(repo)])
    captured = capsys.readouterr()
    assert "app, helper" in captured.out
    assert "was corrupt" in captured.err


def test_card_that_does_not_load_empties_the_store(repo):
    warm(repo)
    conn = sqlite3.connect(database(repo))
    with conn:
        conn.execute("""UPDATE cards SET body = '{"from_the_future": 1}' WHERE rel_path = 'README.md'""")
    conn.close()
    assert cards(repo) == {}
    assert warm(repo) == RefreshResult(generated=3)


@contextmanager
def read_only(*paths: Path):
    modes = [path.stat().st_mode for path in paths]
    for path, mode in zip(paths, modes):
        path.chmod(mode & ~0o222)
    try:
        if os.access(paths[0], os.W_OK):
            pytest.skip("this user can write everything")
        yield
    finally:
        for path, mode in zip(paths, modes):
            path.chmod(mode)


def test_read_only_store_still_serves_reads(repo, capsys):
    warm(repo)
    with read_only(database(repo), database(repo).parent):
        assert warm(repo) == RefreshResult(cached=3)
        assert capsys.readouterr().err == ""  # nothing to save, nothing to complain about

        edit(repo / "src/app.py", "def edited():\n    pass\n")
        assert warm(repo) == RefreshResult(cached=2, skipped=1, saved=False)
        assert refresh(repo, "src/app.py") == RefreshResult(skipped=1, saved=False)
        assert generate_card(str(repo), slug_of(repo), "src/app.py").exports == ["edited"]
        with CardStore(slug_of(repo)) as store:
            store.set_state("head", "abc")
            assert store.get_state("head") is None
        main(["warm", str(repo)])
        assert capsys.readouterr().err.count("cannot write") == 1

        assert sorted(cards(repo)) == FILES
        main(["tree", str(repo)])
        assert "src/" in capsys.readouterr().out


def test_store_that_cannot_be_created(repo, tmp_path, scout_home):
    other = make_repo(tmp_path / "other", {"a.py": "def a():\n    pass\n"})
    with read_only(scout_home / "repos"):
        assert warm(other) == RefreshResult(skipped=1, saved=False)
        assert cards(other) == {}


# -- several processes --

WRITER = """
import sys, time
from scout.store import Card, CardStore

name, start = sys.argv[1], float(sys.argv[2])
for turn in range(10):
    while time.time() < start + turn * 0.1:
        pass
    with CardStore(f"shared-{turn}") as store:
        for i in range(20):
            card = Card(f"{name}/{i}.py", "python", 1, "hash", 1.0)
            assert store.write(cards=[(card, (1, 1))]), store.write_error
        store.set_state(name, "done")
"""


def start_python(*args: str) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(Path(scout.__file__).parents[1])}
    return subprocess.Popen(
        [sys.executable, *args], env=env, text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )


def finish(process: subprocess.Popen) -> None:
    _, err = process.communicate(timeout=60)
    assert process.returncode == 0, err


def test_processes_creating_and_filling_one_store_lose_nothing():
    names = ["a", "b", "c", "d"]
    start = str(time.time() + 0.5)
    for process in [start_python("-c", WRITER, name, start) for name in names]:
        finish(process)
    for turn in range(10):
        with CardStore(f"shared-{turn}") as store:
            assert len(store.all()) == len(names) * 20
            assert [store.get_state(name) for name in names] == ["done"] * len(names)


def test_reading_while_another_process_writes(capsys):
    process = start_python("-c", WRITER, "a", str(time.time()))
    while process.poll() is None:
        for turn in range(10):
            with CardStore(f"shared-{turn}") as store:
                store.all()
    finish(process)
    assert capsys.readouterr().err == ""
    for turn in range(10):
        with CardStore(f"shared-{turn}") as store:
            assert len(store.all()) == 20


def test_two_warms_at_once(repo):
    names = [f"pkg/m{i}.py" for i in range(250)]
    write(repo, {name: "def f():\n    pass\n" for name in names})
    for process in [start_python("-m", "scout.cli", "warm", str(repo)) for _ in range(2)]:
        finish(process)
    assert sorted(cards(repo)) == sorted(FILES + names)
    assert load_meta(slug_of(repo)).card_count == len(FILES + names)


# -- commands --


def test_init_warm_fills_the_store(tmp_path):
    repo = make_repo(tmp_path / "fresh", {"a.py": "def a():\n    pass\n"})
    main(["init", str(repo), "--warm"])
    assert list(cards(repo)) == ["a.py"]
    assert load_meta(slug_of(repo)).card_count == 1
    assert load_meta(slug_of(repo)).last_warm


def test_status_counts_from_the_store(repo, capsys):
    warm(repo)
    edit(repo / "src/app.py", "def edited():\n    pass\n")
    os.utime(repo / "src/util.py", ns=(10**18, 10**18))  # touched, same content
    write(repo, {"new.py": "X = 1\n"})
    main(["status", str(repo)])
    out = capsys.readouterr().out
    counts = dict(re.findall(r"^  (Source files|Cards \(\w+\)) +(\d+)$", out, re.MULTILINE))
    assert counts == {
        "Source files": "4", "Cards (total)": "3", "Cards (fresh)": "2", "Cards (stale)": "2",
    }


def test_gc_previews_and_removes(repo, capsys):
    warm(repo)
    (repo / "src/util.py").unlink()
    main(["gc", str(repo), "--dry-run"])
    assert "Would remove: src/util.py" in capsys.readouterr().err
    assert sorted(cards(repo)) == FILES
    main(["gc", str(repo)])
    assert "Removed 1 stale card(s)" in capsys.readouterr().err
    assert sorted(cards(repo)) == ["README.md", "src/app.py"]
    main(["gc", str(repo)])
    assert "No stale cards found." in capsys.readouterr().err


@pytest.mark.parametrize("folder", ["src", "src/", "./src"])
def test_ls_shows_one_folder(repo, capsys, folder):
    write(repo, {"src2/other.py": "X = 1\n"})
    warm(repo)
    main(["ls", folder, "--path", str(repo)])
    out = capsys.readouterr().out
    assert "### src/app.py" in out
    assert "### src2/other.py" not in out
    main(["ls", "nowhere", "--path", str(repo)])
    assert "No cards for nowhere/" in capsys.readouterr().out


# -- metadata --


def test_corrupt_meta_of_one_repo_does_not_break_another(repo, tmp_path, capsys):
    other = make_repo(tmp_path / "other", {"a.py": "def a():\n    pass\n"})
    (repo_dir(register(other)) / "meta.json").write_text('{"path": "/x", "slug":')
    # From a subfolder, which used to mean looking at every registered repo
    main(["warm", str(repo / "src")])
    assert listed(repo, capsys) == FILES


def test_unknown_meta_key_is_ignored(repo, capsys):
    meta_file = repo_dir(slug_of(repo)) / "meta.json"
    data = json.loads(meta_file.read_text())
    meta_file.write_text(json.dumps({**data, "from_the_future": 1}))
    main(["warm", str(repo)])
    assert listed(repo, capsys) == FILES


def test_repo_under_another_slug_is_found_among_broken_entries(repo, scout_home):
    repos = scout_home / "repos"
    (repos / slug_of(repo)).rename(repos / "renamed")
    for i, text in enumerate(['{"path": "/x", "slug":', "[]", "", '{"slug": "no path"}']):
        (repos / f"broken-{i}").mkdir()
        (repos / f"broken-{i}/meta.json").write_text(text)
    (repos / "stray-file").write_text("")
    slug, meta = resolve_slug(str(repo / "src"))
    assert slug == "renamed"
    assert meta.path == str(repo)


def test_known_repo_is_found_without_a_scan(repo, monkeypatch):
    monkeypatch.setattr(config, "find_repo_slug_by_path", None)  # calling it would fail
    assert resolve_slug(str(repo / "src"))[0] == slug_of(repo)


def test_corrupt_meta_of_the_repo_itself_can_be_repaired(repo):
    (repo_dir(slug_of(repo)) / "meta.json").write_text("{")
    with pytest.raises(SystemExit, match="scout init"):
        resolve_slug(str(repo))
    main(["init", str(repo)])
    assert resolve_slug(str(repo))[1].path == str(repo)


def test_failed_save_keeps_the_old_meta(repo, monkeypatch):
    slug = slug_of(repo)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        save_meta(slug, RepoMeta(path="/new", slug=slug))
    assert load_meta(slug).path == str(repo)
    assert [path.name for path in repo_dir(slug).iterdir()] == ["meta.json"]
