"""Measure the installed library and its upgraded copy in a private test workspace."""
from contextlib import closing
import json
import os

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.library_image.manager import LIBRARY_LIMIT_BYTES
from yt_playlist.composition.store import Store


def footprint(root):
    groups = {}
    for folder, _, names in os.walk(root):
        domain = os.path.relpath(folder, root).split(os.sep, 1)[0]
        group = groups.setdefault(domain, dict(files=0, bytes=0, allocated=0))
        group['allocated'] += os.stat(folder).st_blocks * 512
        for name in names:
            info = os.stat(os.path.join(folder, name))
            entry = groups.setdefault(name, dict(files=0, bytes=0, allocated=0)) if domain == '.' else group
            entry['files'] += 1
            entry['bytes'] += info.st_size
            entry['allocated'] += info.st_blocks * 512
    totals = {key: sum(g[key] for g in groups.values()) for key in ('files', 'bytes', 'allocated')}
    return dict(**totals, domains=groups)


def test_library_footprint_after_upgrade():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private actual-library snapshot')
    destination = report_file('/tmp/library-footprint.json')
    baseline = json.loads(path.with_name('.baseline.json').read_text())
    report = dict(installed_bytes=baseline.get('installed_bytes'))

    def measure(stage):
        usage = report[stage] = footprint(path.parent)
        destination.write_text(json.dumps(report, indent=2))
        assert max(usage['bytes'], usage['allocated']) <= LIBRARY_LIMIT_BYTES, (
            f'{stage} library exceeds 4 GB. See {destination}')

    measure('captured')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        with closing(store.retention):
            report['recordings'] = store.conn.execute('SELECT count(*) FROM recordings').fetchone()[0]
    measure('upgraded')
    if report['installed_bytes'] is not None:
        assert report['installed_bytes'] <= LIBRARY_LIMIT_BYTES, f'Installed library exceeds 4 GB. See {destination}'
