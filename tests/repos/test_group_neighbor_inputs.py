"""Replay inputs use the same admitted Library population as graph preparation."""
from tests.conftest import seed_catalog_track
from yt_playlist.repos import group_neighbor_inputs


def test_likeness_replay_catalog_keeps_scoped_facts_together(store):
    admitted = seed_catalog_track(store, 'saved-song', 'Saved title', 'Saved artist',
                                  video_id='abcdefghijk')
    with store.conn:
        store.conn.execute("INSERT INTO recordings(identity_key,title,artist) "
                           "VALUES ('unsaved-song','Unsaved title','Unsaved artist')")
    library, artists, titles = group_neighbor_inputs.likeness_replay_catalog(store.conn)
    assert library == {'saved-song': admitted}
    assert artists['saved-song'] is not None
    assert titles['saved-song'] == ('Saved title', 'Saved artist')
