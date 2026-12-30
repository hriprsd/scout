"""`scout context --for` has to put the files a task is about first."""

from __future__ import annotations

import pytest
from test_sync import headings, py, repo  # noqa: F401

from scout.match import task_terms, words


def matched(out: str) -> list[str]:
    section = out.split("\n---\n")[0]
    assert section.startswith("# Likely Files For: ")
    return [h.split()[1] for h in headings(section)]


@pytest.mark.parametrize("a, b", [
    ("rateLimit", "rate_limits"), ("RateLimiting", "rate limit"), ("queries", "query"),
    ("caching", "cache"), ("running", "run"), ("HTTPServer", "http server"), ("classes", "classe"),
])
def test_spellings_that_mean_the_same_word(a, b):
    assert words(a) == words(b)


def test_filler_words_are_dropped():
    assert task_terms("add a new rate limit to the login") == ["rat", "limit", "login"]
    assert task_terms("please? the") == ["pleas"]


@pytest.fixture
def app(repo):  # noqa: F811
    repo.write("web/login.py", py("login_user", "logout"))
    repo.write("web/limits.py", py("rateLimit"))
    repo.write("web/authentication.py", py("verify"))
    repo.write("tests/test_login.py", py("test_login_user"))
    repo.write("billing/invoice.py", py("total", "send"))
    repo.start()
    return repo


def test_best_files_first_with_reasons(app):
    out = app.context("--for", "add rate limiting to login")
    assert matched(out)[:2] == ["web/limits.py", "web/login.py"]
    assert "billing/invoice.py" not in matched(out)
    assert "function `rateLimit`" in out
    assert "# Current Work" in out and "web/ (3 files" in out


def test_code_goes_before_its_tests_unless_asked(app):
    assert matched(app.context("--for", "login"))[0] == "web/login.py"
    assert matched(app.context("--for", "login test"))[0] == "tests/test_login.py"


def test_short_form_finds_the_long_one(app):
    assert matched(app.context("--for", "auth")) == ["web/authentication.py"]


def test_sees_new_and_deleted_files_without_warm(app):
    app.write("web/webhook.py", py("receive"))
    (app.path / "web/limits.py").unlink()
    assert matched(app.context("--for", "webhook")) == ["web/webhook.py"]
    assert matched(app.context("--for", "rate limit")) == []


@pytest.mark.parametrize("task, note", [
    ("kubernetes", "No file, function"), ("", "No words"), ("add the", "No words"),
    ("100% _ ' \" \\", "No file, function"),
])
def test_nothing_found_still_prints_the_map(app, task, note):
    out = app.context("--for", task)
    assert matched(out) == [] and note in out and "web/ (3 files" in out


def test_works_with_the_other_flags(app):
    out = app.context("--for", "login", "--tree-only")
    assert matched(out)[0] == "web/login.py" and "# Current Work" not in out
    assert "## Functions" in app.context("--for", "login", "--full")


def test_without_the_flag_nothing_changes(app):
    assert "Likely Files" not in app.context()


def test_at_most_ten(repo):  # noqa: F811
    for i in range(15):
        repo.write(f"m{i}/login.py", py("login"))
    repo.start()
    assert len(matched(repo.context("--for", "login"))) == 10
