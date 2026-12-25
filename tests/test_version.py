"""Tests for package version consistency."""

from __future__ import annotations

import tomllib
from pathlib import Path

from telegram_bridge import __version__
from telegram_bridge.domain.updater import classify_version_change


def test_package_version_matches_project_metadata() -> None:
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")

    assert __version__ == project["project"]["version"]
    assert f"## [{__version__}]" in changelog
    assert classify_version_change("1.5.0", __version__) == "major"
