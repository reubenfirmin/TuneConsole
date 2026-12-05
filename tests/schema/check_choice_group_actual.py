"""Check group choice publication on a private current-library snapshot."""
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import choice_evidence


def test_current_library_choice_worker_republishes_saved_group_identity():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time.time()
        for turn in range(2):
            choice_evidence.compile_report(store, now + turn * 901)
            saved = store.rec_proposals.get_proposals('group_choice_bandit')
            assert saved is not None
            group_ids = [theme['option']['group_id'] for theme in saved['themes']
                         if theme['option'].get('group_id')]
            assert group_ids
            report[f'turn_{turn + 1}'] = {
                'themes': len(saved['themes']), 'saved_group_ids': len(group_ids),
                'publication_at': saved['at'], 'state_version': saved['state_version']}
        report_file('choice-group-publication.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))
