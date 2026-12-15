"""Disposable rankings can finish while the retained listening evidence advances."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3
import time

import numpy as np
import pytest

from tests import model_support
from tests.derived_rating_support import seed_dislike
from tests.genre_catalog_support import bound_catalog
from tests.recommendation_support import publish_bundles, seed_publication_subjects
from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer
from yt_playlist.repos import listening_writes as listening
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.composition.store import Store
from yt_playlist.rec import discover, home_prepared, measurement, recording_ranking


@pytest.fixture
def ranker_library(tmp_path, playback_schema, record_property, monkeypatch):
    """Completed small model inputs; ranking and concurrent publication stay real."""
    started = time.monotonic()
    bound_catalog(monkeypatch, entries=(('rock', 'Rock'), ('jazz', 'Jazz'), ('techno', 'Techno')))
    monkeypatch.setattr(measurement, 'maintain_storage', lambda *args: True)
    store = Store(tmp_path / 'rankers.db')
    with closing(store.conn):
        # This check owns visibility and concurrency, not power-loss recovery.
        store.conn.execute('PRAGMA synchronous=OFF')
        # WAL checkpoint maintenance has independent owners; committed WAL
        # visibility to the pinned reader and concurrent writer remains real.
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        initialize_consumer(store, playback_schema)
        record_property('ranker_schema_setup_seconds', time.monotonic() - started)
        _seed_ranker_inputs(store)
        record_property('ranker_input_setup_seconds', time.monotonic() - started)
        yield store


def _seed_ranker_inputs(store):
    tracks = [{'key': f'song {index:03}|artist {index}', 'title': f'Song {index:03}',
               'artist': f'Artist {index}', 'video_id': f'v{index}',
               'album': f'Album {index}', 'year': str(1990 + index), 'duration_s': 200,
               'genre': ('Techno', 'Jazz', 'Rock')[index % 3]} for index in range(9)]
    fresh = {'key': 'new song|new artist', 'title': 'New song', 'artist': 'New artist',
             'video_id': 'new', 'genre': 'Jazz', 'year': '2001', 'duration_s': 200}
    seed_publication_subjects(store, [*tracks, fresh], discoveries=[fresh['key']], now=1800)
    with atomic_write(store):
        account = store.accounts.upsert_account('Listener', None, True)
        entries = store.tracks.track_ids_for_videos([track['video_id'] for track in tracks])
        for index, members in enumerate((tracks[:6], tracks[3:])):
            playlist = store.playlists.upsert_playlist(account, f'p{index}', f'Playlist {index}', 6, '', 1)
            store.playlists.set_playlist_tracks(playlist, [entries[track['video_id']] for track in members])
        store.settings.set_setting('rec_dim', '4')
    store.history.import_play_events(account, [(tracks[0]['key'], 'v0', 1000)])
    # Numerical fitting at the 79/80 admission boundary has its own owners in
    # test_taste_modes_discover. This case starts from an admitted mode and owns
    # actual scoring, bucketing, disk publication and simultaneous listening.
    assert model_support.build_track_model(store) == 9
    assert model_support.build_content_model(store) == 9


def playback_library(store):
    # These cases coordinate captured rankings with listening writes. Three
    # owned recordings and one discovery retain every mutation below. The
    # independent concurrent-ranker case uses real scoring and file publication.
    account = store.accounts.upsert_account('Listener', None, True)
    tracks = [{'key': f'song {index:03}|artist {index}', 'title': f'Song {index:03}',
               'artist': f'Artist {index}', 'video_id': f'v{index}', 'genre': genre}
              for index, genre in ((0, 'Techno'), (10, 'Jazz'), (11, 'Rock'))]
    fresh = {'key': 'new song 0|new artist 0', 'video_id': 'new0', 'title': 'New song 0',
             'artist': 'New artist 0', 'genre': 'Techno', 'year': '1990', 'duration_s': 200}
    seed_publication_subjects(store, [*tracks, fresh], discoveries=[fresh['key']], now=1800)
    store.history.import_play_events(account, [('song 000|artist 0', 'v0', 1000)], source='takeout')
    other = store.accounts.upsert_account('Other listener', None, False)
    store.history.import_play_events(other, [('song 011|artist 11', 'v11', 500)], source='takeout')
    store.rec_model.replace_rec_content_vectors([
        ('song 000|artist 0', np.array([1., 0.], dtype=np.float32).tobytes())])
    bundle, fresh = completed_rankings(store)
    publish_bundles(store, bundle, now=2000, fresh=fresh)
    assert store.recommendations.page('home', 'all', 'temporal')
    assert store.recommendations.page('home', 'all', 'wheelhouse')
    assert store.recommendations.page('fresh', 'all', 'fresh')


def completed_rankings(reader, now=None):
    """Small lower-layer result; real catalog and publication owners."""
    keys = ['song 000|artist 0', 'song 010|artist 10']
    tracks = reader.rec_query.tracks_by_keys(keys)
    fresh = [{'key': 'new song 0|new artist 0', 'video_id': 'new0',
              'title': 'New song 0', 'artist': 'New artist 0', 'genre': 'Techno',
              'reason': 'Ranked for Discovery'}]
    lanes = {'wheelhouse': [{'key': keys[0], **tracks[keys[0]]}],
             'temporal': [{'key': keys[1], **tracks[keys[1]], 'year': '1990'}],
             'fresh': fresh}
    return {'all': lanes, '_meta': {'full_pools': True}}, lanes['fresh']


@pytest.fixture(scope='module')
def playback_schema():
    # These cases own consumer coordination, not schema admission. Install the
    # shipped definition once with its FK checks and genuine generated revision
    # guards. Every consumer gets a private SQL/file namespace and real guards.
    with bounded_consumer_schema((('rock', 'Rock'), ('jazz', 'Jazz'), ('techno', 'Techno'))) as schema:
        yield schema


@pytest.fixture
def library(tmp_path, playback_schema, monkeypatch):
    # Policy retirement has its own real maintenance owners in
    # test_policy_storage; it is below this coordination check.
    monkeypatch.setattr(measurement, 'maintain_storage', lambda *args, **kwargs: True)
    # Four native subjects are cheaper to seed than capturing and relocating
    # every unrelated file owner in a prepared-template copy.
    store = Store(tmp_path / 'playback.db')
    with closing(store.conn):
        # These visibility/fencing cases do not exercise power-loss recovery
        # or background WAL checkpoint policy.
        store.conn.execute('PRAGMA synchronous=OFF')
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        initialize_consumer(store, playback_schema)
        playback_library(store)
        yield store


def evidence(store):
    return tuple(tuple(row) for row in store.conn.execute(
        'SELECT account_id,identity_key,day FROM listening_days '
        'ORDER BY account_id,identity_key,day'))


def playback_change(store, change):
    account = store.accounts.get_accounts()[0].id
    event = store.conn.execute('SELECT id FROM play_events ORDER BY id LIMIT 1').fetchone()[0]
    key = store.tracks.identity_key_for_video('v10')
    if change == 'live':
        store.history.record_play_event(account, key, 'v10', 150000)
    elif change == 'overlapping-source':
        existing = store.tracks.identity_key_for_video('v0')
        assert store.history.import_play_events(account, [(existing, 'v0', 1000)], source='json') == 0
    elif change == 'remove-source':
        store.history.remove_listening_source('takeout', account)
    elif change == 'confirm-calendar':
        with store.conn:
            listening.calendar(store.conn, account, 'America/New_York')
    elif change == 'reconcile-day':
        store.history.record_play_event(account, key, 'v10', 150000)
        row = store.conn.execute(
            "SELECT day FROM listening_observations WHERE source='foreign-date'").fetchone()
        assert row[0] == '1970-01-02'
    else:
        with store.conn:
            if change == 'calendar-update':
                store.conn.execute("UPDATE play_events SET day='1970-01-02' WHERE id=?", (event,))
            elif change == 'calendar-delete':
                store.conn.execute('UPDATE play_events SET day=NULL WHERE id=?', (event,))
            elif change == 'source-update':
                store.conn.execute('DELETE FROM play_event_sources WHERE event_id=?', (event,))
                store.conn.execute("INSERT INTO play_event_sources VALUES (?,'renamed')", (event,))
            else:
                raise AssertionError(change)


CHANGES = ['live', 'overlapping-source', 'remove-source', 'confirm-calendar',
           'reconcile-day', 'calendar-update', 'calendar-delete', 'source-update']


def prepare_change(store, change):
    if change == 'reconcile-day':
        account = store.accounts.get_accounts()[0].id
        with store.conn:
            listening.calendar(store.conn, account, 'UTC')
            listening.observe_day(store.conn, account, store.tracks.identity_key_for_video('v10'),
                '1970-01-02', 'foreign-date', 'America/New_York', 900)
        assert store.conn.execute(
            "SELECT day FROM listening_observations WHERE source='foreign-date'").fetchone()[0] is None


@pytest.mark.parametrize('change', CHANGES)
def test_rankings_finish_from_a_pinned_reader_during_playback(
        library, monkeypatch, change, record_property):
    prepare_change(library, change)
    # The unchanged account is an input, not a transition under test. Its real
    # retained listening evidence is present before the captured transition.
    other = next(account.id for account in library.accounts.get_accounts()
                 if account.label == 'Other listener')
    other_evidence = tuple(row for row in evidence(library) if row[0] == other)
    calculate = recording_ranking._placements

    def calculate_while_playing(reader, *args):
        before = evidence(reader)
        result = calculate(reader, *args)
        playback_change(library, change)
        # Calculation retains the same pinned evidence, including after writes.
        assert evidence(reader) == before
        return result

    monkeypatch.setattr(recording_ranking, '_placements', calculate_while_playing)
    # Detailed ranker/SQL profiling belongs to the independent real-ranker
    # control, rather than wrapping every cursor in these publication cases.
    started, cpu = time.monotonic(), time.thread_time()
    recording_ranking.run_batch(library, 2001)
    record_property('wall_seconds', time.monotonic() - started)
    record_property('thread_cpu_seconds', time.thread_time() - cpu)
    assert library.recommendations.page('home', 'all', 'explore')
    assert library.recommendations.page('fresh', 'all', 'fresh')
    assert library.conn.execute("SELECT count(*) FROM recommendation_candidates WHERE evaluated_at=2001").fetchone()[0]
    assert not library.conn.in_transaction
    assert not library.conn.execute('PRAGMA foreign_key_check').fetchall()
    assert tuple(row for row in evidence(library) if row[0] == other) == other_evidence


@pytest.mark.parametrize('change', ['live', 'overlapping-source', 'remove-source', 'confirm-calendar'])
def test_discovery_publishes_usable_tiles_during_listening_updates(library, monkeypatch, change):
    library.discovery.upsert_discovered_album('new-album', 'New artist', 'New album',
                                             '2026', None, 1000, genre='Jazz')
    library.discovery.upsert_discovered_artist('New artist', .9, 'similar', 'Jazz', None,
                                              1000, genre='Jazz')
    pick = discover.pick_discovered_albums

    def pick_while_playing(reader, *args, **kwargs):
        result = pick(reader, *args, **kwargs)
        # Read the real learning projection, rather than an invented dependency.
        before = evidence(reader)
        playback_change(library, change)
        assert evidence(reader) == before
        return result

    monkeypatch.setattr(discover, 'pick_discovered_albums', pick_while_playing)
    result = home_prepared.prepare_discovery(library, 2000)
    assert result is not None
    assert result['discovery_albums'][0]['browse_id'] == 'new-album'
    assert result['discovery_artists'][0]['artist'] == 'New artist'
    assert result['discovery_tracks'][0]['key'] == 'new song 0|new artist 0'
    assert home_prepared.load_discovery(library) == result


@pytest.mark.parametrize('change', ['selected-display', 'track-explanations'])
def test_discovery_preserves_current_tiles_when_a_consumed_receipt_changes(library, monkeypatch, change):
    surface = home_prepared.DISCOVERY_SURFACE
    previous = home_prepared.prepare_discovery(library, 2000)
    track = previous['discovery_tracks'][0]
    assert track['reason'] == 'Ranked for Discovery'
    newer = {**previous, 'discovery_tracks': []}
    library.discovery.upsert_discovered_album('new-album', 'New artist', 'New album',
                                             '2026', None, 2000, genre='Jazz')
    pick = discover.pick_discovered_albums
    calculated = []

    def pick_then_change_receipt(reader, *args, **kwargs):
        rows = pick(reader, *args, **kwargs)
        calculated.extend(row['browse_id'] for row in rows)
        if change == 'selected-display':
            library.rec_proposals.put_proposals(surface, newer, 2101)
        else:
            context = track['serving_context']
            with atomic_write(library):
                assert library.conn.execute('''UPDATE recommendation_candidates SET reason='Revised'
                    WHERE pool_id=? AND recording_id=(SELECT id FROM recordings WHERE identity_key=?)''',
                    (context['recommendation_pool_id'], track['key'])).rowcount == 1
        return rows

    monkeypatch.setattr(discover, 'pick_discovered_albums', pick_then_change_receipt)
    result = home_prepared.prepare_discovery(library, 2100)
    assert calculated == ['new-album']
    if change == 'selected-display':
        assert result is None
        assert home_prepared.load_discovery(library) == newer
    else:
        assert result is not None
        assert result['discovery_albums'][0]['browse_id'] == 'new-album'
        assert home_prepared.load_discovery(library) == result


@pytest.mark.parametrize('change', ['feedback', 'preferences', 'model', 'external-writer'])
def test_completed_ranking_survives_changes_to_evidence(library, monkeypatch, change):
    calculate = recording_ranking._placements

    def superseded(reader, subjects, cached, now, cuts):
        result = calculate(reader, subjects, cached, now, cuts)
        playback_change(library, 'live')
        if change == 'feedback':
            seed_dislike(library, 'song 000|artist 0', until=None, now=now)
        elif change == 'preferences':
            library.rec_model.set_weight('genre:techno', .5, now=now)
        elif change == 'model':
            assert library.conn.execute(
                "SELECT count(*) FROM recording_embedding_files WHERE space='content_library'").fetchone()[0]
            with library.conn:
                library.conn.execute("DELETE FROM recording_embedding_files WHERE space='content_library'")
        else:
            with closing(sqlite3.connect(library._db_path)) as other, other:
                other.execute("UPDATE play_events SET day='1970-01-03'")
        return result

    monkeypatch.setattr(recording_ranking, '_placements', superseded)
    recording_ranking.run_batch(library, 2001)
    assert library.conn.execute("SELECT count(*) FROM recommendation_candidates WHERE evaluated_at=2001").fetchone()[0]
    assert not library.conn.in_transaction


@pytest.mark.parametrize('table', ['play_event_calendar', 'play_event_sources'])
def test_strict_snapshot_publication_rejects_listening_projection_changes(library, table):
    with library.read_snapshot() as snapshot:
        snapshot.store.conn.execute('SELECT * FROM ' + table).fetchall()
        playback_change(library, 'calendar-update' if table.endswith('calendar') else 'source-update')
        assert not snapshot.publish(lambda: pytest.fail('Published changed authoritative listening data'),
                                    validate_inputs=True)
        assert snapshot.publish(lambda: None)


def test_published_rankings_retain_rows_after_later_explicit_suppression(ranker_library, monkeypatch):
    from yt_playlist.rec.eligibility import home_exclusions

    library = ranker_library
    account = library.accounts.get_accounts()[0].id
    played = library.tracks.identity_key_for_video('v1')
    calculate = recording_ranking._placements

    def captured_rankings(reader, *args):
        listening_before = evidence(reader)
        result = calculate(reader, *args)
        for at in (150000, 236400):
            library.history.record_play_event(account, played, 'v1', at)
        assert evidence(reader) == listening_before
        return result

    monkeypatch.setattr(recording_ranking, '_placements', captured_rankings)
    recording_ranking.run_batch(library, 2000)
    assert [row['played_at'] for row in library.history.play_events_since(150000)] == [150000, 236400]
    # A later explicit verdict is enforced at serving while the published
    # pool remains intact. Current group-card suppression is tested separately.
    excluded = library.recommendations.page('home', 'all', 'wheelhouse')[0]['key']
    seed_dislike(library, excluded, until=None, now=2001)
    with library.read_view() as reader:
        assert excluded in home_exclusions(reader, {excluded}, 2001)
    assert excluded in {item['key'] for item in library.recommendations.page('home', 'all', 'wheelhouse')}
    assert not library.conn.in_transaction
    assert not library.conn.execute('PRAGMA foreign_key_check').fetchall()
