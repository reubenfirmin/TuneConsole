"""Resolve the reported compositions without accepting candidate recording identities."""
from contextlib import closing
import json
import logging
from pathlib import Path
from time import time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import track_detail
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.providers import discogs
from yt_playlist.providers import musicbrainz
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.util.version_policy import VersionSelection


def test_salva_mea_retained_leads_reach_saved_work_and_versions(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    capture = json.loads((Path(__file__).parents[1] / 'fixtures/salva_mea_work_evidence.json').read_text())
    records = {row['id']: row for row in capture['recordings']}
    artists = {row['id']: row for row in capture['artists']}
    videos = {row['video_id']: row for row in capture['sources']}
    now, calls = time(), []

    def unavailable(*_, **__):
        raise IntegrationUnavailable('musicbrainz', 'Captured recording-search HTTP 503', now + 3600)

    def recording_details(reference, **_):
        calls.append(('recording', reference))
        if reference not in records:
            return unavailable()
        return records[reference]

    def work_details(reference, **_):
        calls.append(('work', reference))
        assert reference == capture['work']['id']
        return capture['work']

    def artist_details(reference, **_):
        calls.append(('artist', reference))
        if reference not in artists:
            return unavailable()
        return artists[reference]

    monkeypatch.setattr(musicbrainz, 'recording_candidates', unavailable)
    monkeypatch.setattr(musicbrainz, 'recording_details', recording_details)
    monkeypatch.setattr(musicbrainz, 'work_details', work_details)
    monkeypatch.setattr(musicbrainz, 'artist_details', artist_details)
    monkeypatch.setattr(musicbrainz, 'work_candidates', lambda *_, **__: [])
    monkeypatch.setattr(discogs, 'artist_details', unavailable)
    youtube = SimpleNamespace(get_song=lambda video: {'videoDetails': videos[video]['details']},
        get_song_credits=lambda browse: videos[browse.removeprefix('MPTC')]['credits'],
        get_watch_playlist=lambda *_, **__: {'tracks': []}, get_album=lambda *_: {'tracks': []},
        get_artist=lambda *_: {})
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        recordings = (2880, 6617, 6632)
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings WHERE id IN (2880,6617,6632)'))
        sources = [tuple(row) for row in store.conn.execute(
            'SELECT * FROM track_sources WHERE recording_id IN (2880,6617,6632) ORDER BY id')]
        identities = [tuple(row) for row in store.conn.execute(
            "SELECT * FROM recording_identifiers WHERE recording_id IN (2880,6617,6632) "
            "AND entity_type='recording' ORDER BY id")]
        subjects = {recording: catalog_grooming._work_subject(store.conn, recording) for recording in recordings}
        assert all(subject['sources'] for subject in subjects.values())
        assert subjects[2880]['sources'][0]['video_type'] is None
        # Only the named queue position is controlled; evidence and source rows
        # come unchanged from the baseline and captured public replies.
        worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: now,
            client_provider=lambda: {1: youtube}, logger=logging.getLogger(__name__)))
        try:
            for recording in recordings:
                with store.conn.atomic():
                    worker_settings.save(store.conn, catalog_grooming.WORK_STATE,
                        json.dumps({'metadata_search': True, 'cursor': recording - 1}))
                assert worker._catalog_work_turn().after == 2
                assert keys[recording] in store.tracks.version_policy()['confirmed_memberships']
        finally:
            worker.preparation.close()
        policy = store.tracks.version_policy()
        common = set.intersection(*(set(policy['confirmed_memberships'][keys[r]]) for r in recordings))
        assert common
        variants = {}
        for recording, subject in subjects.items():
            video = subject['sources'][0]['video_id']
            detail = store.tracks.recording_relationships(video)
            variants[recording] = [row['recording_id'] for row in track_detail.variants(
                store, store.tracks.recording_detail(recording), detail)]
            assert set(variants[recording]) >= set(recordings)
        selection = VersionSelection(policy)
        assert len([key for key in keys.values() if selection.take(key)]) == 1
        works = [dict(row) for row in store.conn.execute(
            "SELECT recording_id,work_id,value,status FROM recording_identifiers "
            "WHERE recording_id IN (2880,6617,6632) AND entity_type='work' AND status='accepted'")]
        assert {row['recording_id'] for row in works} == set(recordings)
        assert {row['value'] for row in works} == {capture['work']['id']}
        assert len({row['work_id'] for row in works}) == 1
        assert [tuple(row) for row in store.conn.execute(
            'SELECT * FROM track_sources WHERE recording_id IN (2880,6617,6632) ORDER BY id')] == sources
        assert [tuple(row) for row in store.conn.execute(
            "SELECT * FROM recording_identifiers WHERE recording_id IN (2880,6617,6632) "
            "AND entity_type='recording' ORDER BY id")] == identities
        with closing(Store(path).conn) as reopened:
            from yt_playlist.repos.recording_relationships import policy as read_policy
            assert read_policy(reopened)['confirmed_memberships'] == policy['confirmed_memberships']
        report.update(capture=capture, subjects=subjects, provider_calls=calls, accepted_works=works,
            shared_groups=sorted(common), versions=variants,
            entry_point='RecWorker._catalog_work_turn, persisted policy and ordinary Versions readers',
            limits='Private actual-library snapshot; controlled queue positions and captured metadata. '
                   'No installed writes, audio, or claim that the installed worker has loaded this code.')
        report_file('salva-mea-resolution.json').write_text(json.dumps(report, indent=2) + '\n')
