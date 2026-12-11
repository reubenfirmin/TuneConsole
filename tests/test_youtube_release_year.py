"""Keep YouTube release dates without silently replacing the catalog's year."""
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.store_fixture_support import file_consumer_store  # noqa: F401
from yt_playlist.composition.store import Store
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.controllers.discovery_catalog import DiscoveryCatalog
from yt_playlist.controllers.library_synchronization import _sync_history
from yt_playlist.library.album_catalog import remember_album
from yt_playlist.composition.sync_composition import synchronization
from yt_playlist.rec import catalog_source_grooming, onboarding
from yt_playlist.util.music_catalog import song, source_fields
from tests.test_waterfall import FakeProv, _cfg, _run
from tests.core.test_enrichment_conflict_grooming import configured_worker, Provider


VIDEO = 'bxNGns5bdEw'
RELEASE = 'MPREb_GZ1yeBMPTow'
ARTIST = 'UC23VW0E4_i_F5-ei8s78D9g'


@pytest.fixture(autouse=True)
def single_source_turns(monkeypatch):
    """Step one source at a time to observe resume points between sources."""
    monkeypatch.setattr(catalog_source_grooming, 'TURN_SECONDS', 0)


def watch_row(**extra):
    # The identity and year are from the owner's named live response, #2053.
    return {'videoId': VIDEO, 'title': 'Game Over (Extended Mix)',
            'artists': [{'name': 'Club Caviar', 'id': ARTIST}],
            'album': {'name': 'Game Over', 'id': RELEASE}, 'length': '7:02',
            'videoType': 'MUSIC_VIDEO_TYPE_ATV', 'year': '2001', **extra}


def known_source(store):
    entry = store.tracks.upsert_track(VIDEO, 'Game Over (Extended Mix)', 'Club Caviar',
        'Game Over', 421, True, artist_browse_id=ARTIST, album_browse_id=RELEASE,
        video_type='MUSIC_VIDEO_TYPE_ATV', created_at=10)
    store.metadata_choices.select(entry, 'mb_year', '2000', 'musicbrainz', now=11)
    return entry


def supplied_year(store, entry, release=RELEASE):
    return store.enrichment_state.source_observation(entry, 'youtube', 'release', release, 'year')


def compare_years(store, entry, *years, **kwargs):
    track = store.tracks.catalog_subject(entry)
    providers = [FakeProv(name, {track['title']: {'year': year}})
                 for name, year in zip(('musicbrainz', 'discogs', 'deezer'), years, strict=False)]
    _run(store, [track], providers, _cfg(*[(provider.name, True) for provider in providers]),
         include_artwork=False, **kwargs)
    return store.enrichment_reports.enrichment_conflict_detail(entry, 'year')


def test_youtube_year_is_a_resolvable_conflict_and_keeps_its_original_date(store):
    entry = known_source(store)
    store.tracks.retain_youtube_year(entry, VIDEO, '2001', album_browse_id=RELEASE,
                                   source_path='get_album.year', now=100)
    conflict = compare_years(store, entry, '2000', '2000', '2001')
    assert {(item['provider'], item['value']) for item in conflict['candidates']} == {
        ('musicbrainz', '2000'), ('discogs', '2000'), ('deezer', '2001'), ('youtube', '2001')}
    youtube, = [item for item in conflict['candidates'] if item['provider'] == 'youtube']
    assert youtube['at'] == 100
    assert next(option for option in conflict['options'] if option['value'] == '2001')['providers'] == [
        'deezer', 'youtube']
    assert store.tracks.get_track_enrichment(entry)[1] == '2000'
    assert store.enrichment.resolve_enrichment_candidate(entry, 'year', '2001', now=200)
    assert store.tracks.get_track_enrichment(entry)[1] == '2001'
    # Reusing retained provider answers still includes YouTube and preserves the choice.
    conflict = compare_years(store, entry, '2000', '2000', '2001', reuse_completed=True)
    assert conflict['current'] == '2001'
    assert store.enrichment.repository.conflict_inputs(entry, 'mb_year')['conflicts'][0]['status'] == 1
    assert next(item for item in conflict['candidates'] if item['provider'] == 'youtube')['at'] == 100


def test_other_providers_agreement_cannot_retire_a_disagreeing_youtube_year(store):
    entry = known_source(store)
    compare_years(store, entry, '2000', '2001')
    store.tracks.retain_youtube_year(entry, VIDEO, '2001', album_browse_id=RELEASE, now=100)
    compare_years(store, entry, '2000', '2000')
    assert store.enrichment.repository.conflict_inputs(entry, 'mb_year')['conflicts'][0]['status'] == 0
    store.tracks.retain_youtube_year(entry, VIDEO, None, album_browse_id=RELEASE, now=101)
    compare_years(store, entry, '2000', '2000')
    assert store.enrichment.repository.conflict_inputs(entry, 'mb_year')['conflicts'][0]['status'] == 0
    store.tracks.retain_youtube_year(entry, VIDEO, '2001', album_browse_id=RELEASE, now=102)
    compare_years(store, entry, '2001', '2001')
    assert store.enrichment.repository.conflict_inputs(entry, 'mb_year')['conflicts'][0]['status'] == 2
    store.tracks.retain_youtube_year(entry, VIDEO, '2002', album_browse_id=RELEASE, now=200)
    compare_years(store, entry, '2001', '2001', reuse_completed=True)
    assert store.enrichment.repository.conflict_inputs(entry, 'mb_year')['conflicts'][0]['status'] == 0


def test_youtube_conflicts_stay_on_the_exact_source_release(store):
    entry = known_source(store)
    other = store.tracks.upsert_track('other-edition', 'Game Over (Extended Mix)', 'Club Caviar',
        'Game Over', 421, album_browse_id='MPRE-other-edition')
    store.tracks.associate_youtube_item('other-edition', store.tracks.catalog_subject(entry)['recording_id'],
        source='user', evidence={'verified': True}, now=20)
    store.tracks.retain_youtube_year(entry, VIDEO, '2001', album_browse_id=RELEASE, now=100)
    assert compare_years(store, other, '2000') is None
    assert store.enrichment_state.youtube_year_candidate(other) is None
    store.tracks.retain_youtube_year(other, 'other-edition', '2020',
                                   album_browse_id='MPRE-other-edition', now=101)
    assert {item['value'] for item in compare_years(store, other, '2000')['candidates']} == {'2000', '2020'}
    assert {item['value'] for item in compare_years(store, entry, '2000')['candidates']} == {'2000', '2001'}


@pytest.mark.parametrize('year', [None, '', '2019-09-01', '0000'])
def test_missing_or_invalid_native_year_cannot_create_a_conflict(store, year):
    entry = known_source(store)
    store.tracks.retain_youtube_year(entry, VIDEO, year, album_browse_id=RELEASE, now=100)
    assert compare_years(store, entry, '2000') is None


def test_video_scoped_year_participates_without_borrowing_another_release(store):
    entry = store.tracks.upsert_track(VIDEO, 'Game Over (Extended Mix)', 'Club Caviar',
                                     year='2001', created_at=100)
    assert {item['value'] for item in compare_years(store, entry, '2000')['candidates']} == {'2000', '2001'}


@pytest.mark.parametrize('year', ['2001', None])
def test_background_worker_compares_dates_acquired_after_enrichment_for_all_release_tracks(file_consumer_store, year):
    store = file_consumer_store
    entry = known_source(store)
    second = store.tracks.upsert_track('second-song', 'Second song', 'Club Caviar', 'Game Over',
        200, album_browse_id=RELEASE)
    outside = store.tracks.upsert_track('outside', 'Not in Library', 'Club Caviar', 'Game Over',
        200, album_browse_id=RELEASE, library=False)
    providers = [Provider('musicbrainz', {'year': '2000'}), Provider('discogs', {})]
    worker = configured_worker(store, [1000.], providers)
    for current in (entry, second):
        track = store.tracks.catalog_subject(current)
        store.metadata_choices.select(current, 'mb_year', '2000', 'musicbrainz', now=100.)
        store.enrichment_queue.mark_recordings_enriched([track['recording_id']], 1000.)
        for provider in providers:
            store.enrichment_state.record_enrichment_attempt(track['identity_key'], provider.name,
                provider.answer, video_id=track['video_id'], now=101.)
    # One release response can describe several existing tracks. None has an open conflict yet.
    store.tracks.retain_youtube_year(entry, VIDEO, year, album_browse_id=RELEASE, now=200)
    assert store.enrichment_reports.outstanding_conflicts() == 0
    assert {row['entry_id'] for row in store.enrichment.repository.youtube_year_subjects()} == {entry, second}
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        worker = configured_worker(restarted, [1000.], providers)
        assert worker.drain_once() == 1
        assert worker.drain_once() == 1
        for current in (entry, second):
            conflict = restarted.enrichment_reports.enrichment_conflict_detail(current, 'year')
            if year is None:
                assert conflict is None
            else:
                assert {(item['provider'], item['value']) for item in conflict['candidates']} == {
                    ('musicbrainz', '2000'), ('youtube', '2001')}
            assert restarted.tracks.get_track_enrichment(current)[1] == '2000'
        assert restarted.enrichment_reports.enrichment_conflict_detail(outside, 'year') is None
        assert all(not provider.calls for provider in providers)


@pytest.mark.parametrize('normalized', [False, True])
def test_playlist_admission_retains_the_supplied_year(store, normalized):
    row = watch_row(duration='7:02')
    playlist = store.playlists.create_video_playlist('Release evidence', [song(row) if normalized else row], now=100)
    saved, = store.playlists.device_playlist(playlist)['entries']
    assert supplied_year(store, saved['track_source_id']) == '2001'


@pytest.mark.parametrize('choice', ['2005', '', None, 'unchosen'])
def test_retaining_release_year_preserves_provider_selection_and_user_choice(store, choice):
    entry = known_source(store)
    if choice != 'unchosen':
        store.metadata_choices.choose(entry, 'mb_year', choice, now=12)
    store.tracks.upsert_track(VIDEO, 'Game Over (Extended Mix)', 'Club Caviar',
        **source_fields(watch_row()), created_at=100)
    assert supplied_year(store, entry) == '2001'
    row = store.conn.execute('SELECT mb_year,effective_mb_year FROM track_sources WHERE id=?', (entry,)).fetchone()
    assert row['mb_year'] == '2000'
    assert row['effective_mb_year'] == ('2000' if choice == 'unchosen' else choice)
    assert store.tracks.repository.catalog_metadata_inputs(entry, ['mb_year'])['sources']['mb_year'] == 'musicbrainz'


def test_full_album_admission_retains_album_year_on_the_exact_release(store):
    row = watch_row()
    row.pop('year')
    remember_album(store, RELEASE, {'title': 'Game Over', 'artists': row['artists'],
        'year': '2001', 'trackCount': 1, 'tracks': [row]})
    entry = store.tracks.track_ids_for_videos([VIDEO])[VIDEO]
    assert supplied_year(store, entry) == '2001'
    evidence = store.enrichment_state.metadata_observations(store.tracks.catalog_subject(entry)['identity_key'])
    year, = [item for item in evidence if item['field'] == 'year']
    assert year['provenance']['scope'] == 'release'
    assert year['provenance']['entity_id'] == RELEASE
    assert year['provenance']['source_path'] == 'get_album.year'


def test_album_adapter_and_radio_adapter_preserve_year():
    row = watch_row()
    client = YouTubeMusicAccess(SimpleNamespace(
        get_album=lambda _: {'year': '2001', 'artists': row['artists'], 'tracks': [{**row, 'year': None}]},
        get_watch_playlist=lambda **_: {'tracks': [row]}))
    _, album_tracks = client.album_tracks(RELEASE)
    assert next(album_tracks)['year'] == '2001'
    assert next(client.radio_tracks(VIDEO))['year'] == '2001'


def test_discovery_album_admission_preserves_youtube_year(store):
    row = watch_row(year=None)
    client = YouTubeMusicAccess(SimpleNamespace(get_album=lambda _: {
        'year': '2001', 'artists': row['artists'], 'tracks': [row]}))
    _, rows = client.album_tracks(RELEASE)
    DiscoveryCatalog._put(SimpleNamespace(discovery=store.discovery), next(rows), RELEASE, 100,
        album={'title': 'Game Over', 'browse_id': RELEASE})
    entry = store.tracks.track_ids_for_videos([VIDEO])[VIDEO]
    assert supplied_year(store, entry) == '2001'
    assert not store.rec_query.library_keys()


def test_home_starter_preserves_the_supplied_year_through_playlist_admission(store):
    client = SimpleNamespace(get_home=lambda: [{'contents': [watch_row(duration_seconds=421)]}])
    rows = onboarding.radio_sample(store, client, 100, n=1)
    playlist = store.playlists.create_video_playlist('Starter', rows, now=100)
    saved, = store.playlists.device_playlist(playlist)['entries']
    assert supplied_year(store, saved['track_source_id']) == '2001'


def test_history_sync_retains_the_supplied_release_year(store):
    account = store.accounts.upsert_account('Main', None, True)
    client = SimpleNamespace(get_history=lambda: [watch_row(played='Today')])
    result, auth_bad = _sync_history(synchronization(store), account, client, 100, None, 'Main', None)
    assert result['status'] == 'complete' and not auth_bad
    entry = store.tracks.track_ids_for_videos([VIDEO])[VIDEO]
    assert supplied_year(store, entry) == '2001'


def test_saved_album_sync_retains_the_supplied_release_year(store):
    row = watch_row(year=None)
    client = SimpleNamespace(get_album=lambda _: {'title': 'Game Over', 'year': '2001',
        'artists': row['artists'], 'tracks': [row], 'trackCount': 1})
    result = synchronization(store).album_tracks({1: client}, {
        RELEASE: {'title': 'Game Over', 'artist': 'Club Caviar', 'thumbnail': None}}, None)
    assert result['status'] == 'complete'
    entry = store.tracks.track_ids_for_videos([VIDEO])[VIDEO]
    assert supplied_year(store, entry) == '2001'


def test_album_without_top_level_year_keeps_a_tracks_supplied_year(store):
    remember_album(store, RELEASE, {'title': 'Game Over', 'artists': watch_row()['artists'],
        'trackCount': 1, 'tracks': [watch_row()]})
    entry = store.tracks.track_ids_for_videos([VIDEO])[VIDEO]
    assert supplied_year(store, entry) == '2001'


def test_different_releases_keep_their_own_year_evidence(store):
    entry = known_source(store)
    for release, year, now in [(RELEASE, '2001', 100), ('MPRE-other-edition', '2020', 101)]:
        store.tracks.upsert_track(VIDEO, 'Game Over (Extended Mix)', 'Club Caviar',
            **source_fields(watch_row(album={'id': release, 'name': 'Game Over'}, year=year)), created_at=now)
    assert supplied_year(store, entry) == '2001'
    assert supplied_year(store, entry, 'MPRE-other-edition') == '2020'
    store.enrichment_state.record_metadata_observations(entry, 'unrelated-provider', [], run_id='refresh', now=102)
    assert supplied_year(store, entry) == '2001'
    assert store.tracks.get_track_enrichment(entry)[1] == '2000'


def test_retained_year_survives_a_store_restart(file_consumer_store):
    store = file_consumer_store
    entry = known_source(store)
    store.tracks.upsert_track(VIDEO, 'Game Over (Extended Mix)', 'Club Caviar',
        **source_fields(watch_row()), created_at=100)
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert supplied_year(restarted, entry) == '2001'
        assert restarted.tracks.catalog_source_subject(entry)['year_captured']
        assert restarted.tracks.get_track_enrichment(entry)[1] == '2000'


def test_background_grooming_captures_year_on_an_otherwise_complete_source(store):
    entry = known_source(store)
    get_album = Mock(side_effect=AssertionError('Watch supplied the exact release date'))
    client = SimpleNamespace(get_watch_playlist=lambda **_: {'tracks': [watch_row()]}, get_album=get_album)
    assert catalog_source_grooming.run_one(store, 100, {1: client})
    assert supplied_year(store, entry) == '2001'
    assert store.tracks.get_track_enrichment(entry)[1] == '2000'
    assert not catalog_source_grooming.run_one(store, 101, {1: client})


def test_disconnected_year_backfill_can_progress_after_reconnection(store):
    entry = known_source(store)
    assert not catalog_source_grooming.run_one(store, 100, {})
    assert not store.tracks.catalog_source_subject(entry)['year_captured']
    client = SimpleNamespace(get_watch_playlist=lambda **_: {'tracks': [watch_row()]})
    assert catalog_source_grooming.run_one(store, 101, {1: client})
    assert supplied_year(store, entry) == '2001'


def test_year_backfill_does_not_delay_missing_source_repairs(store):
    older = known_source(store)
    later = store.tracks.upsert_track('later-video', 'Other song', 'Club Caviar', 'Other album',
        180, True, artist_browse_id=ARTIST, album_browse_id='MPRE-later')
    watch = Mock(return_value={'tracks': [watch_row(videoId='later-video',
        album={'id': 'MPRE-later', 'name': 'Other album'})]})
    assert catalog_source_grooming.run_one(store, 100, {1: SimpleNamespace(get_watch_playlist=watch)})
    assert watch.call_args.kwargs['videoId'] == 'later-video'
    assert store.tracks.catalog_source_subject(later)['video_type'] == 'MUSIC_VIDEO_TYPE_ATV'
    assert not store.tracks.catalog_source_subject(older)['year_captured']


def test_confirmed_watch_year_survives_later_album_timeout_and_retry(store):
    entry = store.tracks.upsert_track(VIDEO, 'Game Over (Extended Mix)', 'Club Caviar',
        None, 421, True, artist_browse_id=ARTIST, album_browse_id=RELEASE,
        created_at=10)
    store.metadata_choices.select(entry, 'mb_year', '2000', 'musicbrainz', now=11)
    watch = Mock(return_value={'tracks': [watch_row(album={'id': RELEASE, 'name': None})]})
    album = Mock(side_effect=TimeoutError('Temporary album failure'))
    client = SimpleNamespace(get_watch_playlist=watch, get_album=album)
    with pytest.raises(TimeoutError):
        catalog_source_grooming.run_one(store, 100, {1: client})
    assert supplied_year(store, entry) == '2001'
    album.side_effect = None
    album.return_value = {'title': 'Game Over', 'year': '2001', 'tracks': [watch_row()]}
    assert catalog_source_grooming.run_one(store, 101, {1: client})
    assert store.tracks.catalog_source_subject(entry)['album'] == 'Game Over'
    assert watch.call_count == 1


def test_conflicting_watch_release_cannot_supply_this_releases_year(store):
    entry = known_source(store)
    wrong = watch_row(year='2020', album={'id': 'MPRE-wrong', 'name': 'Other edition'})
    client = SimpleNamespace(get_watch_playlist=lambda **_: {'tracks': [wrong]},
        get_album=lambda _: {'year': '2001', 'tracks': [watch_row()]})
    assert catalog_source_grooming.run_one(store, 100, {1: client})
    assert supplied_year(store, entry) == '2001'
    assert supplied_year(store, entry, 'MPRE-wrong') is None


def test_album_lookup_requires_exact_video_membership_before_retaining_year(store):
    entry = known_source(store)
    client = SimpleNamespace(get_watch_playlist=lambda **_: {'tracks': []},
        get_album=lambda _: {'year': '2020', 'tracks': [watch_row(videoId='unrelated')]})
    assert catalog_source_grooming.run_one(store, 100, {1: client})
    assert supplied_year(store, entry) is None
    assert not store.tracks.catalog_source_subject(entry)['year_captured']


def test_complete_responses_without_year_do_not_repeat_the_lookup(store):
    entry = known_source(store)
    row = watch_row(year=None)
    client = SimpleNamespace(get_watch_playlist=Mock(return_value={'tracks': [row]}),
        get_album=Mock(return_value={'tracks': [row]}))
    assert catalog_source_grooming.run_one(store, 100, {1: client})
    assert store.tracks.catalog_source_subject(entry)['year_captured']
    assert supplied_year(store, entry) is None
    assert not catalog_source_grooming.run_one(store, 101, {1: client})
    assert not catalog_source_grooming.run_one(store, 7200, {1: client})
    assert client.get_watch_playlist.call_count == client.get_album.call_count == 1


@pytest.mark.parametrize('year', ['2001', None])
def test_restart_reuses_completed_year_facts_and_visits_later_sources(file_consumer_store, year):
    store = file_consumer_store
    entry = known_source(store)
    later = store.tracks.upsert_track('later-video', 'Other song', 'Club Caviar', 'Other album',
        180, True, artist_browse_id=ARTIST, album_browse_id='MPRE-later',
        video_type='MUSIC_VIDEO_TYPE_ATV')
    calls = []

    def watch(videoId, **_):
        calls.append(videoId)
        if videoId == VIDEO:
            return {'tracks': [watch_row(year=year)]}
        return {'tracks': [watch_row(videoId=videoId, year='2002',
            album={'id': 'MPRE-later', 'name': 'Other album'})]}

    client = SimpleNamespace(get_watch_playlist=watch,
        get_album=lambda _: {'tracks': [watch_row(year=year)]})
    assert catalog_source_grooming.run_one(store, 100, {1: client})
    assert store.tracks.catalog_source_subject(entry)['year_captured']
    assert supplied_year(store, entry) == year
    assert not store.tracks.catalog_source_subject(later)['year_captured']
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_source_grooming.run_one(restarted, 101, {1: client})
        assert supplied_year(restarted, later, 'MPRE-later') == '2002'
        assert supplied_year(restarted, entry) == year
        assert restarted.tracks.get_track_enrichment(entry)[1] == '2000'
        assert not catalog_source_grooming.run_one(restarted, 102, {1: client})
    assert calls == [VIDEO, 'later-video']
    assert not store.conn.execute("SELECT 1 FROM settings WHERE key='catalog_source_metadata_sweep'").fetchone()


@pytest.mark.parametrize('value', [None, '', 'Unknown', 'Eminem', '2001-01-01', True, {}, '0000'])
def test_unknown_year_does_not_become_an_upload_date_or_a_catalog_year(store, value):
    entry = known_source(store)
    row = watch_row(year=value, publishDate='2019-01-25', uploadDate='2019-01-25')
    store.tracks.upsert_track(VIDEO, row['title'], 'Club Caviar', **source_fields(row), created_at=100)
    assert supplied_year(store, entry) is None
    assert not store.tracks.catalog_source_subject(entry)['year_captured']
    assert store.tracks.get_track_enrichment(entry)[1] == '2000'
