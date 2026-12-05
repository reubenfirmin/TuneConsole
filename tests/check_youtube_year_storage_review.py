"""Independent check of release-year retention and the owner's storage rules."""
import json
from pathlib import Path
from types import SimpleNamespace

from yt_playlist.rec import catalog_source_grooming


def test_year_backfill_keeps_runtime_state_out_of_user_settings(store, request):
    video = 'bxNGns5bdEw'
    release = 'MPREb_GZ1yeBMPTow'
    entry = store.tracks.upsert_track(
        video, 'Game Over (Extended Mix)', 'Club Caviar', 'Game Over', 421, True,
        artist_browse_id='UC23VW0E4_i_F5-ei8s78D9g', album_browse_id=release,
        video_type='MUSIC_VIDEO_TYPE_ATV', created_at=10)
    store.metadata_choices.select(entry, 'mb_year', '2000', 'musicbrainz', now=11)
    before = dict(store.conn.execute('SELECT key,value FROM settings'))
    client = SimpleNamespace(get_watch_playlist=lambda **_: {'tracks': [{
        'videoId': video, 'title': 'Game Over (Extended Mix)',
        'artists': [{'name': 'Club Caviar', 'id': 'UC23VW0E4_i_F5-ei8s78D9g'}],
        'album': {'name': 'Game Over', 'id': release}, 'year': '2001',
    }]})

    assert catalog_source_grooming.run_one(store, 100, {1: client})
    observed = store.enrichment_state.source_observation(
        entry, 'youtube', 'release', release, 'year')
    after = dict(store.conn.execute('SELECT key,value FROM settings'))
    added_or_changed = {key: value for key, value in after.items() if before.get(key) != value}
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    (output / 'year-backfill-storage.json').write_text(json.dumps({
        'controlled_source': video, 'release': release, 'retained_year': observed,
        'settings_before': before, 'settings_added_or_changed': added_or_changed,
    }, indent=2) + '\n')

    assert observed == '2001'
    assert store.tracks.get_track_enrichment(entry)[1] == '2000'
    # Neither a sweep deadline nor the new year cursor is a listener setting.
    assert 'catalog_source_metadata_sweep' not in added_or_changed, added_or_changed
