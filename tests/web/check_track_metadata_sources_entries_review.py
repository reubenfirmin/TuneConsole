"""Source aliases must reach the same recording's actual used metadata."""
import pytest

from tests.test_track_web import (songs, store, detail_routes, _pristine_current_schema,
                                  native_sql_calls, without_query_timing,
                                  without_metadata_providers)  # noqa: F401


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing',
                                    'without_metadata_providers')


def test_local_and_youtube_entry_links_keep_used_file_year_after_refresh(songs, tmp_path):
    store = songs['store']
    local = {'root': str(tmp_path), 'file': 'original-edition.mp3', 'revision': [1, 1],
             'title': 'Owned Song', 'artist': 'Artist & Friends', 'album': 'Original edition',
             'original_tags': {'container': {'date': '1985'}}, 'duration': 180, 'tagged': True}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                     'files': {'local-review-source': local}}, 10)
    recording = store.conn.execute('SELECT recording_id FROM track_sources WHERE local_id=?',
                                   ('local-review-source',)).fetchone()[0]
    store.tracks.associate_youtube_item('owned-song', recording, source='test',
        evidence={'verified': True}, now=20, same_recording=True)
    changes = store.conn.total_changes
    observed = []
    for path in ('/track/local-review-source', '/track/owned-song',
                 f'/track/recording/{recording}', f'/track/recording/{recording}'):
        response = songs['http'].get(path)
        assert response.status_code == 200
        assert response.url.path == f'/track/recording/{recording}'
        assert response.context['track']['recording_id'] == recording
        year = next(row for row in response.context['metadata_sources'] if row['field'] == 'mb_year')
        assert year['text'] == '1985'
        assert year['selected']['provider'] == 'File tags'
        assert year['selected']['identity'] == 'original-edition.mp3'
        observed.append((year['text'], year['selected']))
    assert observed == [observed[0]] * 4
    assert store.conn.total_changes == changes
