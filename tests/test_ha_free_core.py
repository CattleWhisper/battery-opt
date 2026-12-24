"""
Guard for ADR-0001: `core/` (and the backtest) never need homeassistant.

Checked in a subprocess because this test session itself has HA
loaded: the child imports every module that must stay HA-free and
asserts homeassistant never entered sys.modules — which also keeps
the package __init__ light (its HA imports are deliberately lazy).
`core/` and `backtest/` are discovered, so a new module is covered
from its first commit.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
PACKAGE = "custom_components.battery_opt"

# Outside core/ on purpose, and still runnable without HA.
HA_FREE_SHELL = (
    "charge_loop",
    "const",
    "driver",
    "executor",
    "fleet",
    "house_load",
    "power_limit",
    "tariff_config",
)


def _modules(folder: str) -> list[str]:
    return sorted(
        path.stem
        for path in (REPO_ROOT / folder).glob("*.py")
        if path.stem != "__init__"
    )


def test_core_and_driver_import_without_homeassistant() -> None:
    """Importing core, the backtest and the control logic pulls in no HA."""
    core = _modules("custom_components/battery_opt/core")
    backtest = _modules("backtest")
    assert "reporting" in core  # the discovery itself works
    assert "run" in backtest
    names = [
        *(f"{PACKAGE}.core.{name}" for name in core),
        *(f"{PACKAGE}.{name}" for name in HA_FREE_SHELL),
        *(f"backtest.{name}" for name in backtest),
    ]
    check = (
        "import importlib, sys\n"
        f"for name in {names!r}:\n"
        "    importlib.import_module(name)\n"
        "    polluted = [n for n in sys.modules if n.startswith('homeassistant')]\n"
        "    assert not polluted, f'{name} imported homeassistant'\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv, our own interpreter
        [sys.executable, "-c", check],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
