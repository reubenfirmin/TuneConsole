"""Exercise the managed plugin with pytest's real collection filters."""
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest


@pytest.fixture
def selection_project(tmp_path):
    (tmp_path / 'pytest.ini').write_text('[pytest]\nmarkers = chosen\n')
    (tmp_path / 'test_probe.py').write_text('''from pathlib import Path
import pytest

def record(name):
    with Path('executed').open('a') as stream:
        stream.write(name + '\\n')

@pytest.mark.chosen
def test_selected():
    record('selected')

def test_other():
    record('other')

def test_failure():
    record('failure')
    pytest.fail('selected failure')
''')

    def run(*arguments):
        return subprocess.run(
            [sys.executable, '-m', 'pytest', '-p', 'tests.library_image.pytest_plugin', '-q', *arguments],
            cwd=tmp_path, capture_output=True, text=True, timeout=20,
            env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1]),
                 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTEST_ADDOPTS': ''})

    return run


@pytest.mark.parametrize(('target', 'selectors', 'selected', 'exit_code'), [
    ('test_probe.py', ('-k', 'selected'), 'selected', 0),
    ('test_probe.py', ('-m', 'chosen'), 'selected', 0),
    ('test_probe.py', ('--deselect=test_probe.py::test_other',
                       '--deselect=test_probe.py::test_failure'), 'selected', 0),
    ('test_probe.py::test_selected', (), 'selected', 0),
    ('test_probe.py', ('-k', 'failure'), 'failure', 1),
    ('test_probe.py', ('-k', 'no_such_case'), None, 5),
], ids=['keyword', 'marker', 'deselect', 'exact-node', 'failure', 'empty'])
def test_final_report_and_execution_follow_pytest_selection(
        selection_project, tmp_path, target, selectors, selected, exit_code):
    report = tmp_path / 'nodes.json'
    result = selection_project(target, *selectors, '--collect-only',
                               '--library-collection-report=' + str(report))
    assert result.returncode == (0 if selected else 5), result.stdout + result.stderr
    nodes = json.loads(report.read_text())
    assert nodes == ([f'test_probe.py::test_{selected}'] if selected else [])
    for node in nodes:
        junit = tmp_path / 'pytest.xml'
        result = selection_project(target, *selectors, '--library-node-id=' + node,
                                   '--junitxml=' + str(junit))
        assert result.returncode == exit_code, result.stdout + result.stderr
        case, = ET.parse(junit).getroot().iter('testcase')
        assert case.attrib['name'] == f'test_{selected}'
        assert (case.find('failure') is not None) == (exit_code == 1)
    executed = tmp_path / 'executed'
    assert (executed.read_text().splitlines() if executed.exists() else []) == (
        [selected] if selected else [])


@pytest.mark.parametrize(('node', 'selectors'), [
    ('test_probe.py::test_missing', ()),
    ('test_probe.py::test_selected', ('-k', 'other')),
])
def test_workspace_rejects_missing_or_filtered_node(selection_project, tmp_path, node, selectors):
    result = selection_project('test_probe.py', *selectors, '--library-node-id=' + node)
    assert result.returncode == 4, result.stdout + result.stderr
    assert 'must select exactly one collected test' in result.stderr
    assert not (tmp_path / 'executed').exists()
