"""Runs the schedule card's JavaScript tests where node is installed."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_card_javascript():
    result = subprocess.run(
        ["node", "--test", str(Path(__file__).with_name("card.test.js"))],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
