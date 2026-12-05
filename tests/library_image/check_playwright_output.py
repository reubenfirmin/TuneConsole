"""Explicit managed check: browser artifacts must not reach the read-only tree."""
import json
from pathlib import Path

import pytest

from tests.library_image.fixtures import managed_database, report_file


@pytest.mark.browser
@pytest.mark.parametrize('case', ['browser', 'following'])
def test_browser_output_is_disposable(request, case):
    if managed_database() is None:
        pytest.skip('Run through scripts/test-library.py')
    output = Path(request.config.getoption('output'))
    assert output.is_absolute() and output.is_relative_to('/tmp')
    artifact = output / 'previous-browser.png'
    assert not artifact.exists(), 'Output leaked from a previous managed test'
    if case == 'browser':
        page = request.getfixturevalue('page')
        page.set_content('<title>Managed browser output</title><p>Ready</p>')
        output.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(artifact))
        assert artifact.stat().st_size > 0
    report_file('playwright-output.json').write_text(json.dumps({
        'case': case, 'output': str(output), 'browser_artifact_created': artifact.exists(),
    }, indent=2))
