"""Shared fixtures for the HA-facing tests (Task 8 onward)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    enable_custom_integrations: None,  # noqa: ARG001 - fixture dependency
) -> None:
    """Let pytest-homeassistant-custom-component find battery_opt."""
    return


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """
    Give each test its own config folder.

    The plugin's default is one folder inside the installed package,
    shared by every test and kept between runs: archives written by one
    test were read, or deleted, by another.
    """
    return str(tmp_path)
