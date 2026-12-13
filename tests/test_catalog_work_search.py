"""Cloud song relationships must not depend on an enrichment recording ID."""
from contextlib import closing
import json
from types import SimpleNamespace
from urllib.error import HTTPError
from uuid import UUID

import pytest

from tests.store_fixture_support import file_consumer_store
from yt_playlist.composition.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers.musicbrainz import PERFORMANCE_RELATION
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.repos import catalog_grooming, recording_relationships, worker_settings


def source(store, video, artist):
    entry = store.tracks.upsert_track(video, 'A song', artist, artist + ' album', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-' + video,
        album_browse_id='album-' + video)
    return store.tracks.catalog_subject(entry)


def provider_recording(artist, reference, work):
    return {'id': reference, 'title': 'A song', 'length': 200000,
            'artist-credit': [{'name': artist, 'artist': {'name': artist}}],
            'releases': [{'title': artist + ' album'}],
            'relations': [{'type-id': PERFORMANCE_RELATION, 'direction': 'forward',
                           'work': {'id': work, 'title': 'A song'}}]}


def install(monkeypatch, records):
    calls = []

    def search(title, artist, **_):
        calls.append((title, artist))
        return [row for row in records.values() if row['artist-credit'][0]['name'] == artist]

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', search)
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_details',
                        lambda reference, **_: records[reference])
    return calls


def test_sweep_completion_does_not_skip_a_concurrently_added_source(file_consumer_store, monkeypatch):
    store = file_consumer_store
    original = source(store, 'first', 'First')
    state = {'metadata_search': True, 'cursor': original['recording_id']}
    with store.conn.atomic():
        worker_settings.save(store.conn, catalog_grooming.WORK_STATE, json.dumps(state))
    prepare = catalog_grooming.prepare_work_subject
    added = []

    def changed(conn, now):
        subject, checkpoint = prepare(conn, now)
        assert subject is None and checkpoint['next_at'] > now
        added.append(source(store, 'later', 'Second'))
        return subject, checkpoint

    monkeypatch.setattr(catalog_grooming, 'prepare_work_subject', changed)
    assert store.tracks.next_catalog_work_subject(100) is None
    assert json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE)) == state
    monkeypatch.setattr(catalog_grooming, 'prepare_work_subject', prepare)
    assert store.tracks.next_catalog_work_subject(101)['recording_id'] == added[0]['recording_id']


def test_metadata_only_covers_share_song_without_merging_sources(file_consumer_store, monkeypatch):
    store = file_consumer_store
    references = [str(UUID(int=i)) for i in range(1, 4)]
    work, unrelated = [str(UUID(int=i)) for i in (10, 11)]
    originals = [source(store, video, artist) for video, artist in
                 (('original', 'First'), ('cover', 'Second'), ('homonym', 'Third'))]
    records = {reference: provider_recording(artist, reference, composition)
               for reference, artist, composition in
               zip(references, ('First', 'Second', 'Third'), (work, work, unrelated))}
    calls = install(monkeypatch, records)
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE entity_type='recording'").fetchone()
    assert catalog_work_grooming.run_one(store, 30)
    checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)
    with closing(Store(store._db_path).conn) as restarted:
        assert worker_settings.read(restarted, catalog_grooming.WORK_STATE) == checkpoint
    assert catalog_work_grooming.run_one(store, 31)
    assert catalog_work_grooming.run_one(store, 32)
    assert not catalog_work_grooming.run_one(store, 33)
    assert calls == [('A song', artist) for artist in ('First', 'Second', 'Third')]
    memberships = store.tracks.version_policy()['confirmed_memberships']
    first, cover, homonym = (row['identity_key'] for row in originals)
    assert memberships[first] == memberships[cover]
    assert not set(memberships[first]).intersection(memberships[homonym])
    assert [store.tracks.catalog_subject(row['id']) for row in originals] == originals
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE entity_type='recording'").fetchone()

    # The saved external references are provider lookup evidence. They need not
    # exist on the cloud recording and must survive ordinary local revalidation.
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')]
    store.tracks.groom_catalog_batch(34)
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')] == before
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET album='Changed' WHERE video_id='cover'")
    store.tracks.groom_catalog_batch(35 + catalog_grooming.REVISIT_SECONDS)
    assert cover not in store.tracks.version_policy()['confirmed_memberships']
    assert first in store.tracks.version_policy()['confirmed_memberships']


def peer_upload(store, video='peer', title='A song', artist='Peer'):
    """Add a non-ATV peer in the same song family so single-target fixtures are not singletons."""
    entry = store.tracks.upsert_track(video, title, artist, artist + ' album', 200, True)
    return store.tracks.catalog_subject(entry)


def test_metadata_queue_starts_after_legacy_candidate_sweep(store, monkeypatch):
    row = source(store, 'no-id', 'First')
    peer_upload(store)
    reference, work = [str(UUID(int=i)) for i in (1, 10)]
    install(monkeypatch, {reference: provider_recording('First', reference, work)})
    with store.conn.atomic():
        worker_settings.save(store.conn, catalog_grooming.WORK_STATE,
                             json.dumps({'cursor': row['recording_id'] + 100, 'next_at': 10**12}))
    assert catalog_work_grooming.run_one(store, 30)
    assert worker_settings.read(store.conn, catalog_grooming.WORK_STATE) == json.dumps(
        {'metadata_search': True, 'cursor': row['recording_id']})


@pytest.mark.parametrize('failure', ['conflicting-work', 'missing-work', 'wrong-release', 'wrong-version'])
def test_ambiguous_or_uncorroborated_metadata_never_groups(store, monkeypatch, failure):
    row = source(store, 'ambiguous', 'First')
    peer_upload(store)
    first, second, work, other = [str(UUID(int=i)) for i in (1, 2, 10, 11)]
    records = {first: provider_recording('First', first, work),
               second: provider_recording('First', second, other)}
    if failure != 'conflicting-work':
        del records[second]
    if failure == 'missing-work':
        records[first]['relations'] = []
    elif failure == 'wrong-release':
        records[first]['releases'] = [{'title': 'Not this release'}]
    elif failure == 'wrong-version':
        records[first]['title'] = 'A song (Live)'
    install(monkeypatch, records)
    assert catalog_work_grooming.run_one(store, 30)
    assert row['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']


@pytest.mark.parametrize('reason', ['Service unavailable', 'MusicBrainz HTTP 503', 'MusicBrainz TimeoutError'])
def test_metadata_failure_keeps_a_pending_retry(store, monkeypatch, caplog, reason):
    row = source(store, 'pending', 'First')
    peer_upload(store)
    error = IntegrationUnavailable('musicbrainz', reason, 100, outage=False)

    def unavailable(title, artist, **__):
        if artist == 'First':
            raise error
        return []

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', unavailable)
    assert catalog_work_grooming.run_one(store, 30)
    diagnostic, = [record for record in caplog.records
                   if record.name == catalog_work_grooming.__name__]
    assert diagnostic.exc_info is None
    assert str(row['recording_id']) in diagnostic.getMessage()
    assert reason in diagnostic.getMessage()
    assert catalog_work_grooming.run_one(store, 31)
    assert store.tracks.next_catalog_work_subject(32) is None
    assert catalog_grooming._work_subject(store.conn, row['recording_id']) == \
        store.tracks.next_catalog_work_subject(30 + catalog_grooming.REVISIT_SECONDS)


def test_captured_metadata_does_not_override_listener_split(store, monkeypatch):
    first, cover = source(store, 'original', 'First'), source(store, 'cover', 'Second')
    refs = [str(UUID(int=i)) for i in (1, 2)]
    work = str(UUID(int=10))
    install(monkeypatch, {ref: provider_recording(artist, ref, work)
                         for ref, artist in zip(refs, ('First', 'Second'))})
    assert catalog_work_grooming.run_one(store, 30)
    assert catalog_work_grooming.run_one(store, 31)
    relationship = store.conn.execute(f'''SELECT l.id FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='version_group' AND l.status='accepted'
          AND {recording_relationships.CURRENT}''', (cover['recording_id'],)).fetchone()[0]
    with store.conn.atomic():
        recording_relationships.revise(store.conn, cover['recording_id'], relationship, 'split', now=32)
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert not catalog_work_grooming.run_one(store, 33)
    assert catalog_work_grooming.run_one(store, now)
    assert catalog_work_grooming.run_one(store, now + 1)
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert not set(memberships[first['identity_key']]).intersection(memberships.get(cover['identity_key'], ()))


def writer_payload(reference, title='A song', writers=('Writer',)):
    return dict(id=reference, title=title, relations=[
        {'type': 'composer', 'direction': 'backward',
         'artist': {'id': str(UUID(int=50 + index)), 'name': name}}
        for index, name in enumerate(writers)])


def install_credits(monkeypatch, sources, *, work=None):
    work = work or str(UUID(int=10))
    records = {row['identity_key']: row for row in sources}
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', lambda *_, **__: [])
    payload = writer_payload(work)
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'work_candidates', lambda *_, **__: [payload])
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'work_details', lambda *_, **__: payload)
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'artist_details',
                        lambda reference, **__: {'id': reference, 'aliases': []})
    facts = {row['video_id']: dict(videoId=row['video_id'], title='A song',
        lengthSeconds='200', channelId='artist-' + row['video_id'], musicVideoType='MUSIC_VIDEO_TYPE_ATV')
        for row in records.values()}
    credits = {row['video_id']: {'written_by': {'data': ['Writer']},
                                'performed_by': {'data': [row['artist']]}}
               for row in records.values()}
    youtube = SimpleNamespace(get_song=lambda video: {'videoDetails': facts[video]},
                              get_song_credits=lambda browse: credits[browse.removeprefix('MPTC')],
                              get_watch_playlist=lambda *_, **__: {'tracks': []},
                              get_album=lambda *_: {'tracks': []},
                              get_artist=lambda *_: {})
    return lambda: {1: youtube}, facts, credits, payload


def test_explicit_writers_link_different_performers_and_survive_restarts(file_consumer_store, monkeypatch):
    store = file_consumer_store
    original, cover = source(store, 'original', 'First'), source(store, 'cover', 'Second')
    clients, _, _, _ = install_credits(monkeypatch, [original, cover])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)
    with closing(Store(store._db_path).conn) as restarted:
        assert worker_settings.read(restarted, catalog_grooming.WORK_STATE) == checkpoint
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert memberships[original['identity_key']] == memberships[cover['identity_key']]
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE entity_type='recording'").fetchone()
    assert [store.tracks.catalog_subject(row['id']) for row in (original, cover)] == [original, cover]
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')]
    store.tracks.groom_catalog_batch(32)
    assert not catalog_work_grooming._run_work_one(store, 33, clients=clients)
    now = 34 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')] == before


@pytest.mark.parametrize('failure', ['video', 'channel', 'duration', 'title', 'official', 'performer',
                                     'writer', 'missing-writer', 'part', 'multiple-works', 'malformed'])
def test_writer_path_requires_exact_attribution_and_a_unique_whole_work(store, monkeypatch, failure):
    original = source(store, 'original', 'First')
    peer_upload(store)
    clients, facts, credits, payload = install_credits(monkeypatch, [original])
    if failure in ('video', 'channel', 'duration', 'title', 'official'):
        field, value = {'video': ('videoId', 'other'), 'channel': ('channelId', 'other'),
                        'duration': ('lengthSeconds', '300'), 'title': ('title', 'A song (Live)'),
                        'official': ('musicVideoType', 'MUSIC_VIDEO_TYPE_UGC')}[failure]
        facts['original'][field] = value
    elif failure == 'performer':
        credits['original']['performed_by']['data'] = ['Other']
    elif failure == 'writer':
        credits['original']['written_by']['data'] = ['Other']
    elif failure == 'missing-writer':
        credits['original']['written_by']['data'] = []
    elif failure == 'part':
        payload['title'] = 'A song (Part 2)'
    elif failure == 'malformed':
        credits['original']['written_by'] = 'Writer'
    else:
        other = writer_payload(str(UUID(int=11)))
        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'work_candidates', lambda *_, **__: [payload, other])
        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'work_details',
                            lambda reference, **__: payload if reference == payload['id'] else other)
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert original['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']


def test_credit_transport_failure_preserves_good_work_and_retry(store, monkeypatch):
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, _, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')]
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)

    def unavailable(*_, **__):
        raise IntegrationUnavailable('youtube', 'temporary', 100, outage=False)

    clients()[1].get_song_credits = unavailable
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')] == before
    assert store.tracks.next_catalog_work_subject(now + 2) is None
    assert store.tracks.next_catalog_work_subject(
        now + catalog_grooming.REVISIT_SECONDS)['recording_id'] == row['recording_id']


def test_credit_parse_failure_preserves_good_work_and_retry(store, monkeypatch, caplog):
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, _, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    before = [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')]
    assert before
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)

    def unparseable(*_, **__):
        raise KeyError('contents')

    clients()[1].get_song_credits = unparseable
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    diagnostic, = [record for record in caplog.records
                   if record.name == catalog_work_grooming.__name__]
    assert diagnostic.exc_info is None
    assert '_IncompleteYouTubeLookup: Cannot parse response for original' in diagnostic.getMessage()
    assert 'YouTubeMusicResponseError: YouTube Music response could not be read' in diagnostic.getMessage()
    assert [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')] == before
    assert store.tracks.next_catalog_work_subject(now + 2) is None
    assert store.tracks.next_catalog_work_subject(
        now + catalog_grooming.REVISIT_SECONDS)['recording_id'] == row['recording_id']


def test_unreadable_credit_does_not_block_later_catalog_subjects(store, monkeypatch):
    first = source(store, 'first', 'First')
    second = source(store, 'second', 'Second')
    clients, _, _, _ = install_credits(monkeypatch, [first, second])
    youtube = clients()[1]
    original = youtube.get_song_credits

    def credits(video):
        if video.removeprefix('MPTC') == 'first':
            raise KeyError("Unable to find 'sections'")
        return original(video)

    youtube.get_song_credits = credits
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    assert second['identity_key'] in store.tracks.version_policy()['confirmed_memberships']


@pytest.mark.parametrize('method, unreadable', [
    ('get_song', {}),
    ('get_song', {'videoDetails': None}),
    ('get_song', {'videoDetails': []}),
    ('get_song', {'videoDetails': {}}),
    ('get_song_credits', {'written_by': 'not a credit section'}),
    ('get_song_credits', {'written_by': None}),
    ('get_song_credits', {'written_by': {}}),
    ('get_song_credits', {'written_by': {'data': None}}),
    ('get_song_credits', {'written_by': {'data': 'Writer'}}),
    ('get_song_credits', {'written_by': {'data': ['Writer', None]}}),
    ('get_song_credits', {'written_by': {'data': ['']}}),
    ('get_song_credits', {'written_by': {'data': ['Writer']}, 'performed_by': []}),
    ('get_song_credits', {'written_by': {'data': ['Writer']}, 'performed_by': {'data': [42]}}),
    ('get_song_credits', {'written_by': {'data': ['Writer']},
                          'performed_by': {'data': ['First']}, 'music_metadata_provided_by': None}),
])
def test_malformed_nested_youtube_response_preserves_proven_work_and_retries(
        store, monkeypatch, method, unreadable):
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, _, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    before = [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')]
    assert before
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)

    setattr(clients()[1], method, lambda *_: unreadable)
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    assert [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')] == before
    assert store.tracks.next_catalog_work_subject(now + 2) is None
    assert store.tracks.next_catalog_work_subject(
        now + catalog_grooming.REVISIT_SECONDS)['recording_id'] == row['recording_id']


@pytest.mark.parametrize('field, value', [
    ('videoId', None), ('channelId', []), ('musicVideoType', None), ('title', ''),
    ('lengthSeconds', None), ('lengthSeconds', 'unknown'), ('lengthSeconds', []),
    ('lengthSeconds', True), ('lengthSeconds', 200.5), ('lengthSeconds', '0'),
])
def test_unreadable_video_fields_preserve_proven_work(store, monkeypatch, field, value):
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, facts, _, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    before = [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')]
    assert before
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)
    facts['original'][field] = value
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=clients)
    assert [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')] == before
    state = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))
    assert state['retries'][str(row['recording_id'])] == now + catalog_grooming.REVISIT_SECONDS


@pytest.mark.parametrize('method, unreadable', [
    ('get_song', {'videoDetails': None}),
    ('get_song_credits', {'written_by': 'not a credit section'}),
])
def test_nested_failure_allows_later_work_and_recovers_after_restart(
        file_consumer_store, monkeypatch, method, unreadable):
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    store = file_consumer_store
    first = source(store, 'first', 'First')
    peer_upload(store)
    clients, _, _, _ = install_credits(monkeypatch, [first])
    assert catalog_work_grooming.run_one(store, 30, clients=clients)
    assert catalog_work_grooming.run_one(store, 31, clients=clients)
    assert not catalog_work_grooming.run_one(store, 32, clients=clients)
    before = [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')]
    assert before
    second = source(store, 'second', 'Second')
    clients, _, _, _ = install_credits(monkeypatch, [first, second])
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_: False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_: False)
    youtube = clients()[1]
    original = getattr(youtube, method)
    setattr(youtube, method, lambda *_: unreadable)
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming.run_one(store, now, clients=clients)
    assert [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')] == before
    checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE) == checkpoint
        setattr(youtube, method, original)
        assert catalog_work_grooming.run_one(restarted, now + 1, clients=clients)
        assert catalog_work_grooming.run_one(restarted, now + 2, clients=clients)
        memberships = restarted.tracks.version_policy()['confirmed_memberships']
        assert memberships[first['identity_key']] == memberships[second['identity_key']]
        assert not catalog_work_grooming.run_one(restarted, now + 3, clients=clients)
        retry_at = now + catalog_grooming.REVISIT_SECONDS
        assert restarted.tracks.next_catalog_work_subject(retry_at)['recording_id'] == first['recording_id']
        after_second = [tuple(link) for link in restarted.conn.execute('SELECT * FROM recording_relationships')]
        assert catalog_work_grooming.run_one(restarted, retry_at, clients=clients)
        assert [tuple(link) for link in restarted.conn.execute('SELECT * FROM recording_relationships')] == after_second
        assert 'retries' not in json.loads(worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE))


@pytest.mark.parametrize('absence', ['song-404', 'credits-404', 'no-credits', 'no-writer', 'empty-writers'])
def test_completed_absence_withdraws_old_proof_without_scheduling_retry(store, monkeypatch, absence):
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, credits, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    assert row['identity_key'] in store.tracks.version_policy()['confirmed_memberships']
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)

    def missing(*_):
        raise HTTPError('https://music.youtube.com/', 404, 'Not found', None, None)

    if absence == 'song-404':
        clients()[1].get_song = missing
    elif absence == 'credits-404':
        clients()[1].get_song_credits = missing
    elif absence == 'no-credits':
        credits['original'] = {'other_sections': []}
    elif absence == 'no-writer':
        del credits['original']['written_by']
    else:
        credits['original']['written_by']['data'] = []
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    assert row['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']
    assert 'retries' not in json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))
    assert not catalog_work_grooming._run_work_one(store, now + 2, clients=clients)


@pytest.mark.parametrize('transport', ['urllib', 'sdk'])
def test_sdk_missing_credits_allows_later_work_after_restart(file_consumer_store, monkeypatch, transport):
    from ytmusicapi import YTMusic
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    store = file_consumer_store
    rows = [source(store, video, artist) for video, artist in
            (('missing', 'First'), ('later', 'Second'), ('cover', 'Third'))]
    clients, _, _, _ = install_credits(monkeypatch, rows)
    youtube = clients()[1]
    complete_credits, calls, stages = youtube.get_song_credits, [], []
    response = SimpleNamespace(status_code=404, reason='Error',
        text=json.dumps({'error': {'message': 'Requested entity was not found.'}}))
    sdk = SimpleNamespace(context={}, params='', headers={}, proxies=None, cookies=None,
        _session=SimpleNamespace(post=lambda *_, **__: response))

    def credits(video):
        video = video.removeprefix('MPTC')
        calls.append(video)
        if video == 'missing':
            if transport == 'urllib':
                raise HTTPError('https://music.youtube.com/', 404, 'Not found', None, None)
            return YTMusic._send_request(sdk, 'browse', {'browseId': 'MPTC' + video})
        return complete_credits('MPTC' + video)

    youtube.get_song_credits = credits
    monkeypatch.setattr(catalog_source_grooming, 'run_one',
                        lambda *_: stages.append('source') or False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one',
                        lambda *_: stages.append('artist') or False)
    assert catalog_work_grooming.run_one(store, 100, clients=clients)
    checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)
    assert stages == ['source', 'artist']

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE) == checkpoint
        assert catalog_work_grooming.run_one(restarted, 101, clients=clients)
        assert catalog_work_grooming.run_one(restarted, 102, clients=clients)
        assert calls == ['missing', 'later', 'cover']
        memberships = restarted.tracks.version_policy()['confirmed_memberships']
        assert memberships[rows[1]['identity_key']] == memberships[rows[2]['identity_key']]
        assert rows[0]['identity_key'] not in memberships
        assert [restarted.tracks.catalog_subject(row['id']) for row in rows] == rows
        assert stages == ['source', 'artist'] * 3


@pytest.mark.parametrize('independent_progress', [False, True])
def test_sdk_outage_preserves_work_and_runs_independent_stages_then_recovers(
        file_consumer_store, monkeypatch, independent_progress):
    from ytmusicapi import YTMusic
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    store = file_consumer_store
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, _, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming.run_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)
    before = [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')]
    youtube = clients()[1]
    original, stages = youtube.get_song_credits, []
    response = SimpleNamespace(status_code=503, reason='Unavailable',
        text=json.dumps({'error': {'message': 'Temporary provider failure'}}))
    sdk = SimpleNamespace(context={}, params='', headers={}, proxies=None, cookies=None,
        _session=SimpleNamespace(post=lambda *_, **__: response))
    youtube.get_song_credits = lambda *_: YTMusic._send_request(sdk, 'browse', {})
    monkeypatch.setattr(catalog_source_grooming, 'run_one',
                        lambda *_: stages.append('source') or independent_progress)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one',
                        lambda *_: stages.append('artist') or False)
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert store.tracks.next_catalog_work_subject(now)['recording_id'] == row['recording_id']
    assert catalog_work_grooming.run_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    assert stages == ['source', 'artist']
    checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)
    assert json.loads(checkpoint)['retries'] == {
        str(row['recording_id']): now + catalog_grooming.REVISIT_SECONDS}
    assert [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')] == before

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE) == checkpoint
        assert restarted.tracks.next_catalog_work_subject(now + 2) is None
        retry_at = now + catalog_grooming.REVISIT_SECONDS
        assert restarted.tracks.next_catalog_work_subject(retry_at)['recording_id'] == row['recording_id']
        youtube.get_song_credits = original
        assert catalog_work_grooming.run_one(restarted, retry_at, clients=clients)
        assert [tuple(link) for link in restarted.conn.execute('SELECT * FROM recording_relationships')] == before
        assert not catalog_work_grooming._run_work_one(restarted, retry_at + 1, clients=clients)


@pytest.mark.parametrize('method', ['get_song', 'get_song_credits'])
@pytest.mark.parametrize('failure', ['parse-error', 'non-mapping'])
def test_unreadable_lookup_retries_after_restart_without_losing_proof(
        file_consumer_store, monkeypatch, method, failure):
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    store = file_consumer_store
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, _, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    before = [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')]
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)
    youtube = clients()[1]
    original = getattr(youtube, method)

    def unreadable(*_, **__):
        if failure == 'parse-error':
            raise KeyError("Unable to find 'sections'")
        return None

    setattr(youtube, method, unreadable)
    independent = []
    monkeypatch.setattr(catalog_source_grooming, 'run_one',
                        lambda *_: independent.append('source') or False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one',
                        lambda *_: independent.append('artist') or False)
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming.run_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    assert independent == ['source', 'artist']
    assert [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')] == before

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.tracks.next_catalog_work_subject(now + 2) is None
        retry_at = now + catalog_grooming.REVISIT_SECONDS
        assert restarted.tracks.next_catalog_work_subject(retry_at)['recording_id'] == row['recording_id']
        setattr(youtube, method, original)
        assert catalog_work_grooming._run_work_one(restarted, retry_at, clients=clients)
        assert [tuple(link) for link in restarted.conn.execute('SELECT * FROM recording_relationships')] == before
        assert not catalog_work_grooming._run_work_one(restarted, retry_at + 1, clients=clients)


def test_worker_preserves_multiple_retries_and_forward_progress_across_restarts(file_consumer_store, monkeypatch):
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    store = file_consumer_store
    rows = [source(store, video, artist) for video, artist in
            (('first', 'First'), ('second', 'Second'), ('third', 'Third'))]
    clients, _, _, _ = install_credits(monkeypatch, rows)
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_: False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_: False)
    for now in (10, 11, 12):
        assert catalog_work_grooming.run_one(store, now, clients=clients)
    assert not catalog_work_grooming.run_one(store, 13, clients=clients)
    before = [tuple(link) for link in store.conn.execute('SELECT * FROM recording_relationships')]
    youtube = clients()[1]
    original, calls, broken = youtube.get_song_credits, [], {'first', 'second'}

    def credits(video):
        video = video.removeprefix('MPTC')
        calls.append(video)
        if video in broken:
            raise KeyError("Unable to find 'sections'")
        return original('MPTC' + video)

    youtube.get_song_credits = credits
    now = 30 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming.run_one(store, now, clients=clients)
    checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE) == checkpoint
        assert catalog_work_grooming.run_one(restarted, now + 1, clients=clients)
        assert catalog_work_grooming.run_one(restarted, now + 2, clients=clients)
        assert not catalog_work_grooming.run_one(restarted, now + 3, clients=clients)
        assert calls == ['first', 'second', 'third']
        assert [tuple(link) for link in restarted.conn.execute('SELECT * FROM recording_relationships')] == before

    # The forward pass is finished, but both failed investigations remain due
    # independently of its weekly deadline. One recurring failure cannot hide
    # the other retry, and restarting does not repeat the successful third row.
    broken.remove('second')
    retry_at = now + catalog_grooming.REVISIT_SECONDS
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_work_grooming.run_one(restarted, retry_at, clients=clients)
        assert catalog_work_grooming.run_one(restarted, retry_at + 1, clients=clients)
        assert not catalog_work_grooming.run_one(restarted, retry_at + 2, clients=clients)
        assert calls == ['first', 'second', 'third', 'first', 'second']
        assert [tuple(link) for link in restarted.conn.execute('SELECT * FROM recording_relationships')] == before
        broken.clear()
        assert catalog_work_grooming.run_one(
            restarted, retry_at + catalog_grooming.REVISIT_SECONDS, clients=clients)
        assert not catalog_work_grooming.run_one(
            restarted, retry_at + catalog_grooming.REVISIT_SECONDS + 1, clients=clients)
        state = json.loads(worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE))
        assert 'retries' not in state
        assert [tuple(link) for link in restarted.conn.execute('SELECT * FROM recording_relationships')] == before


@pytest.mark.parametrize('failure', ['parse-error', 'malformed-credits'])
def test_completed_retry_can_withdraw_changed_credits_and_leave_the_queue(store, monkeypatch, failure):
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, credits, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 10, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 11, clients=clients)
    assert not catalog_work_grooming._run_work_one(store, 12, clients=clients)
    youtube = clients()[1]
    original = youtube.get_song_credits

    def unreadable(*_):
        if failure == 'malformed-credits':
            return {'written_by': 'not a credit section'}
        raise KeyError('sections')

    youtube.get_song_credits = unreadable
    now = 30 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    assert row['identity_key'] in store.tracks.version_policy()['confirmed_memberships']
    youtube.get_song_credits = original
    credits['original']['written_by']['data'] = ['Different writer']
    retry_at = now + catalog_grooming.REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, retry_at, clients=clients)
    assert row['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']
    assert 'retries' not in json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))
    assert not catalog_work_grooming._run_work_one(store, retry_at + 1, clients=clients)


def test_disconnected_credit_lookup_stays_due_without_erasing_previous_proof(store, monkeypatch):
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, _, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')]
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=lambda: {})
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=lambda: {})
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')] == before
    assert store.tracks.next_catalog_work_subject(now + 2) is None
    retry_at = now + catalog_grooming.REVISIT_SECONDS
    assert store.tracks.next_catalog_work_subject(retry_at)['recording_id'] == row['recording_id']
    assert catalog_work_grooming._run_work_one(store, retry_at, clients=clients)
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')] == before


def test_credit_change_withdraws_an_old_conclusion_and_does_not_repeat_history(store, monkeypatch):
    row = source(store, 'original', 'First')
    peer_upload(store)
    clients, _, credits, _ = install_credits(monkeypatch, [row])
    assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    assert row['identity_key'] in store.tracks.version_policy()['confirmed_memberships']
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)
    credits['original']['written_by']['data'] = ['Different writer']
    now = 33 + catalog_grooming.WORK_REVISIT_SECONDS
    assert catalog_work_grooming._run_work_one(store, now, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 1, clients=clients)
    assert row['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')]
    assert not catalog_work_grooming._run_work_one(store, now + 2, clients=clients)
    assert catalog_work_grooming._run_work_one(store, now + 3 + catalog_grooming.WORK_REVISIT_SECONDS, clients=clients)
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM recording_relationships')] == before


def test_singletons_are_skipped_and_pruned_from_stale_retries(store, monkeypatch):
    singleton = store.tracks.catalog_subject(store.tracks.upsert_track(
        'solo', 'Unique Song Title', 'Solo Artist', 'Solo Album', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-solo', album_browse_id='album-solo'))
    first = source(store, 'pair-a', 'First')
    second = source(store, 'pair-b', 'Second')
    # Simulate an installed-library stale retry backlog containing both singletons and real pairs.
    with store.conn.atomic():
        worker_settings.save(store.conn, catalog_grooming.WORK_STATE, json.dumps({
            'metadata_search': True,
            'next_at': 1000,
            'retries': {
                str(singleton['recording_id']): 10,
                str(second['recording_id']): 20,
            },
        }))
    calls = []

    def search(title, artist, **_):
        calls.append((title, artist))
        return []

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', search)
    # Due retries drain before the expired weekly forward sweep, and stale singletons are pruned.
    subject = store.tracks.next_catalog_work_subject(1500)
    assert subject['recording_id'] == second['recording_id']
    state = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))
    assert list(state['retries']) == [str(second['recording_id'])]
    assert catalog_work_grooming._run_work_one(store, 1500)
    # After retries drain, the weekly forward sweep runs only multi-recording families, never the singleton.
    assert catalog_work_grooming._run_work_one(store, 1501)
    assert catalog_work_grooming._run_work_one(store, 1502)
    assert not catalog_work_grooming._run_work_one(store, 1503)
    assert ('Unique Song Title', 'Solo Artist') not in calls
    assert calls == [('A song', 'Second'), ('A song', 'First'), ('A song', 'Second')]


@pytest.mark.parametrize('deferred', [False, True])
@pytest.mark.parametrize('failed_search', ['recording_candidates', 'work_candidates'])
def test_musicbrainz_host_outage_pauses_work_without_bloating_retries_or_starving_youtube_credits(
        store, monkeypatch, deferred, failed_search):
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    first = source(store, 'first', 'First')
    second = source(store, 'second', 'Second')
    clients, _, _, _ = install_credits(monkeypatch, [first, second])
    youtube = clients()[1]
    credit_calls = []
    original_credits = youtube.get_song_credits

    def track_credits(browse):
        credit_calls.append(browse.removeprefix('MPTC'))
        return original_credits(browse)

    youtube.get_song_credits = track_credits
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_: False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_: False)

    def mb_outage(*_, **__):
        raise IntegrationUnavailable('musicbrainz', 'MusicBrainz HTTP 503', 500, outage=True, deferred=deferred)

    search = getattr(catalog_work_grooming.musicbrainz, failed_search)
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, failed_search, mb_outage)
    # Independent YouTube songwriter-credit capture completes for both tracks despite MB outage.
    assert catalog_work_grooming.run_one(store, 30, clients=clients)
    assert credit_calls == ['first', 'second']
    # Work cursor was paused in place without bloating retries.
    work_state = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE, '{}'))
    assert 'retries' not in work_state
    assert work_state.get('cursor', 0) == 0
    # Once YouTube credits are caught up and MB is still down, run_one raises so the worker backs off.
    with pytest.raises(IntegrationUnavailable):
        catalog_work_grooming.run_one(store, 31, clients=clients)
    # When MB recovers, work sweep reuses the fresh retained YouTube credits without re-calling YouTube.
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, failed_search, search)
    assert catalog_work_grooming.run_one(store, 32, clients=clients)
    assert catalog_work_grooming.run_one(store, 33, clients=clients)
    assert credit_calls == ['first', 'second']
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert memberships[first['identity_key']] == memberships[second['identity_key']]
