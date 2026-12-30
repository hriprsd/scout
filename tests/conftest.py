"""Shared fixtures."""

import pytest

import scout.config


@pytest.fixture
def scout_home(tmp_path_factory, monkeypatch):
    """Point scout at an empty home so tests never touch ~/.scout.

    Kept outside tmp_path, so a test can use that as its repo.
    """
    home = tmp_path_factory.mktemp("scout_home")
    monkeypatch.setattr(scout.config, "SCOUT_HOME", home)
    return home
