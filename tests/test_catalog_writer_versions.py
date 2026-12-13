"""Exact-video writer proof can corroborate differing, complete performer credits."""
from contextlib import closing
import json
from types import SimpleNamespace
from uuid import UUID

import pytest

from tests.store_fixture_support import file_consumer_store as store  # noqa: F401
from tests.test_catalog_artist_grooming import collaboration
from tests.test_catalog_song_versions import grouped, sweep
from tests.test_catalog_work_search import provider_recording
from yt_playlist.composition.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.repos import catalog_grooming, recording_relationships, recording_versions, worker_settings


def credit_pair(store, monkeypatch, *, shared=True):
    first = collaboration(store, 'original', 'Song')
    entry = store.tracks.upsert_track('edit', 'Song (Radio Edit)', 'First', 'Compilation', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='first' if shared else 'other-first', album_browse_id='release-edit',
        credits=[{'name': 'First', 'id': 'first' if shared else 'other-first'}], library=True)
    second = store.tracks.catalog_subject(entry)
    facts = {row['video_id']: dict(videoId=row['video_id'], title=row['title'], lengthSeconds='200',
                                 channelId='first' if row['video_id'] == 'original' or shared else 'other-first',
                                 musicVideoType='MUSIC_VIDEO_TYPE_ATV')
             for row in (first, second)}
    credits = {
        'original': {'performed_by': {'data': ['First', 'Second']},
                     'written_by': {'data': ['A. Writer', 'B. Composer']}},
        'edit': {'performed_by': {'data': ['First']},
                 'written_by': {'data': ['A. Writer/B. Composer']}},
    }

    def unavailable(*_, **__):
        raise IntegrationUnavailable('musicbrainz', 'MusicBrainz HTTP 503', 100)

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', unavailable)
    youtube = SimpleNamespace(get_song=lambda video: {'videoDetails': facts[video]},
        get_song_credits=lambda browse: credits[browse.removeprefix('MPTC')],
        get_watch_playlist=lambda *_, **__: {'tracks': []},
        get_album=lambda *_: {'tracks': []},
        get_artist=lambda *_: {})
    return first, second, lambda: {1: youtube}, facts, credits


def investigate(store, clients, now=30):
    assert catalog_work_grooming.run_one(store, now, clients=clients)
    sweep(store, now + 2)


def metadata_for_original(monkeypatch):
    reference, work = str(UUID(int=101)), str(UUID(int=102))
    payload = provider_recording('First & Second', reference, work)
    payload.update(title='Song', releases=[{'title': 'original'}])
    payload['relations'][0]['work']['title'] = 'Song'

    def search(title, artist, **_):
        if artist == 'First & Second':
            return [payload]
        raise IntegrationUnavailable('musicbrainz', 'MusicBrainz HTTP 503', 100)

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', search)
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_details', lambda *_, **__: payload)


@pytest.mark.parametrize('original_work_found', [False, True])
def test_same_writers_and_shared_identity_link_different_complete_credits_during_outage(
        store, monkeypatch, original_work_found):
    first, second, clients, _, _ = credit_pair(store, monkeypatch)
    if original_work_found:
        metadata_for_original(monkeypatch)
    assert not grouped(store, first, second)
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM entry_artists ORDER BY entry_id,position')]
    investigate(store, clients)
    assert grouped(store, first, second)
    assert bool(store.conn.execute("SELECT 1 FROM recording_relationships WHERE kind='performance_of'").fetchone()) is original_work_found
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM entry_artists ORDER BY entry_id,position')] == before
    assert store.tracks.catalog_subject(first['id']) == first
    assert store.tracks.catalog_subject(second['id']) == second
    detail = store.tracks.recording_relationships('original')
    evidence = next(row['evidence'] for row in detail['relationships']
                    if row['status'] == 'accepted' and row['source'] == 'youtube_album_track')
    assert [len(row['performing_credit']) for row in evidence['sources']] == [2, 1]
    assert evidence['sources'][1]['songwriter_credit']['supplied_writers'] == ['A. Writer/B. Composer']
    with closing(Store(store._db_path).conn) as restarted:
        assert recording_versions.policy(restarted) == store.tracks.version_policy()
    work_state = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE, '{}'))
    assert 'retries' not in work_state


def test_completed_work_persists_while_its_unreadable_video_credit_retries(store, monkeypatch):
    first, second, clients, _, credits = credit_pair(store, monkeypatch)
    metadata_for_original(monkeypatch)
    credits['original']['written_by']['data'] = None
    investigate(store, clients)
    assert not grouped(store, first, second)
    detail = store.tracks.recording_relationships('original')
    assert any(row['kind'] == 'performance_of' and row['status'] == 'accepted' for row in detail['relationships'])
    credit_state = json.loads(worker_settings.read(store.conn, catalog_grooming.CREDIT_STATE))
    assert set(credit_state['retries']) == {str(first['recording_id'])}
    credits['original']['written_by']['data'] = ['A. Writer', 'B. Composer']
    investigate(store, clients, 30 + catalog_grooming.REVISIT_SECONDS)
    assert grouped(store, first, second)


@pytest.mark.parametrize('case', ['different-writer', 'missing-writer', 'unattributed-performer',
                                 'wrong-video', 'wrong-channel', 'wrong-duration', 'different-part',
                                 'unidentified-credit', 'distinct-performer', 'corrected-title', 'conflicting-work', 'component'])
def test_writer_proof_does_not_bypass_attribution_or_identity_boundaries(store, monkeypatch, case):
    first, second, clients, facts, credits = credit_pair(store, monkeypatch, shared=case != 'distinct-performer')
    if case == 'different-writer':
        credits['edit']['written_by']['data'] = ['Other Writer']
    elif case == 'missing-writer':
        del credits['edit']['written_by']
    elif case == 'unattributed-performer':
        credits['edit']['performed_by']['data'] = ['Other']
    elif case.startswith('wrong-'):
        field = {'wrong-video': 'videoId', 'wrong-channel': 'channelId', 'wrong-duration': 'lengthSeconds'}[case]
        facts['edit'][field] = '999' if field == 'lengthSeconds' else 'other'
    elif case == 'different-part':
        with store.conn.atomic():
            store.conn.execute("UPDATE track_sources SET orig_title='Song (Part II)' WHERE id=?", (second['id'],))
        facts['edit']['title'] = 'Song (Part II)'
    elif case == 'unidentified-credit':
        store.artists.observe(second['id'], 'First & Unknown',
            [{'name': 'First', 'id': 'first'}, {'name': 'Unknown'}], source='youtube', now=20)
        credits['edit']['performed_by']['data'] = ['First', 'Unknown']
    elif case == 'corrected-title':
        store.metadata_choices.choose(second['id'], 'title', 'A different song')
    elif case in ('conflicting-work', 'component'):
        with store.conn.atomic():
            for row in (first, second):
                work = store.conn.execute('INSERT INTO musical_works(title) VALUES (?)', (row['video_id'],)).lastrowid
                recording_relationships._add(store.conn, row['recording_id'],
                    'component_of' if case == 'component' and row == second else 'performance_of',
                    'work_id', work, 'accepted', {}, row['video_id'], 20)
    # A corrected source may not be in the provider queue at all.
    try:
        catalog_work_grooming.run_one(store, 30, clients=clients)
    except IntegrationUnavailable:
        pass
    sweep(store, 32)
    assert not grouped(store, first, second)


@pytest.mark.parametrize('later_response', ['unreadable', 'missing', 'changed-writer'])
def test_retry_preserves_proof_but_confirmed_change_withdraws_it(store, monkeypatch, later_response):
    first, second, clients, _, credits = credit_pair(store, monkeypatch)
    investigate(store, clients)
    assert grouped(store, first, second)
    if later_response == 'unreadable':
        credits['edit']['written_by'] = {'data': None}
    elif later_response == 'missing':
        del credits['edit']['written_by']
    else:
        credits['edit']['written_by']['data'] = ['Other Writer']
    investigate(store, clients, 30 + catalog_grooming.WORK_REVISIT_SECONDS)
    assert grouped(store, first, second) is (later_response == 'unreadable')


def test_manual_split_survives_repeated_writer_evidence(store, monkeypatch):
    first, second, clients, _, _ = credit_pair(store, monkeypatch)
    investigate(store, clients)
    relationship = next(row['id'] for row in store.tracks.recording_relationships('original')['relationships']
                        if row['status'] == 'accepted' and row['kind'] == 'version_group')
    store.tracks.edit_recording_relationships('original', 'split', relationship=relationship, now=40)
    investigate(store, clients, 30 + catalog_grooming.WORK_REVISIT_SECONDS)
    assert not grouped(store, first, second)
