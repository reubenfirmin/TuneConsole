import json
import sqlite3
from pathlib import Path

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.local_source_policy import display_metadata


def test_actual_lay_back_title_is_clean():
    database = managed_database()
    if database is None:
        pytest.skip('Requires a managed library snapshot')
    with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as connection:
        connection.row_factory = sqlite3.Row
        source = connection.execute("""SELECT local_path,local_details
            FROM track_sources WHERE source_type='local' AND local_path LIKE '%Lay Back%'
            ORDER BY id LIMIT 1""").fetchone()
    assert source is not None
    details = json.loads(source['local_details'])
    details['file'] = Path(source['local_path']).name
    title = display_metadata(details)['title']
    print({'file': details['file'], 'stored_title': details.get('title'),
           'tagged': details.get('tagged'), 'display_title': title})
    assert title == 'Lay Back'
