"""Independent checks of the existing alternative keeper choices through Apply."""
import re

import pytest
from fastapi.testclient import TestClient

from tests.test_merge_apply_order import merge
from tests.web_support import complete_merge_update
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('choice', ['second', 'all'])
def test_apply_keeps_the_selected_destinations_and_displayed_order(merge, store, choice):
    account, first, second, provider = merge(['c', 'a'], ['b', 'c'])
    ids = f'{first},{second}'
    app = create_app(store, lambda: {account: provider}, now_fn=lambda: 2,
                     background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as web:
        assert web.get(f'/merge?ids={ids}').status_code == 200
        for field, value in [('sort', 'alpha'), ('mode', 'interleaved'),
                             ('keep', str(second) if choice == 'second' else 'all')]:
            preview = complete_merge_update(web, f'/merge/update?ids={ids}',
                                            data={'field': field, 'value': value})
            assert preview.status_code == 200
        displayed = re.findall(r'class="tk-t" href="/track/([^?"/]+)', preview.text)
        assert displayed == ['a', 'b', 'c']
        response = web.post(f'/merge/apply?ids={ids}')
        assert response.status_code == 200 and response.headers['HX-Redirect']
    kept = [(second, 'SOURCE')]
    if choice == 'all':
        kept.append((first, 'KEEP'))
    for playlist_id, remote_id in kept:
        assert [row['videoId'] for row in provider._tracks[remote_id]] == displayed
        assert [row[1] for row in store.playlists.get_playlist_tracks_with_meta(playlist_id)] == displayed
    assert provider.deleted == ([] if choice == 'all' else ['KEEP'])
    assert (store.playlists.get_playlist(first) is not None) == (choice == 'all')
    assert store.actions.get_draft(ids) is None
