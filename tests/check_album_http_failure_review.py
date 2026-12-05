"""Keep the original album assertion while recording its actual served state."""
import json
import re

from fastapi.testclient import TestClient

from tests import test_album_web as journey
from tests.test_album_web import (
    _pristine_current_schema, album_routes, home_page_bytecode,
    store, without_metadata_providers,
)


def test_original_unsaved_album_play_count_with_observed_response(store, monkeypatch, record_property):
    get = TestClient.get
    observed = []

    def observe(client, path, *args, **kwargs):
        response = get(client, path, *args, **kwargs)
        if path == '/album?browse=MPREb_x':
            observed.append({'entry': path, 'status': response.status_code,
                'first_row': re.findall(r'<tr[^>]*data-vid="v1"[^>]*>', response.text),
                'pending': store.playback_feedback.pending(),
                'table_tracks': response.context.get('table_tracks'),
                'poll': get(client, '/album/track-plays?videos=v1,v2,unknown').json()})
        return response

    monkeypatch.setattr(TestClient, 'get', observe)
    try:
        journey.test_unsaved_album_reads_plays_without_album_membership_and_refreshes_locally(store)
    finally:
        record_property('observed', json.dumps(observed))
