"""Run the standalone frontend contract with no extension output feedback."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_one_way_frontend_contract():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for the frontend contract')
    result = subprocess.run([node, '--test', 'tests/radio_one_way_frontend.cjs'],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True,
                            text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
