"""Actual-library regression for official album tracks in generated mixes."""

from contextlib import closing
import json
from time import perf_counter
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.repos import catalog_grooming, recording_relationships, worker_settings
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.rec import catalog_work_grooming


def test_named_cloud_cover_inputs():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    with closing(Store(path).conn) as conn:
        sources = [dict(row) for row in conn.execute('''
            SELECT s.id,s.recording_id,s.source_type,s.video_id,s.orig_title,s.orig_artist,
                   s.album,s.duration_s,s.video_type,s.artist_browse_id,s.album_browse_id,
                   s.metadata_corrected_fields,r.identity_key,r.title,r.artist,
                   r.metadata_corrections
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE r.id IN (263,1953,804,2990) ORDER BY r.id,s.id
        ''')]
        identifiers = [dict(row) for row in conn.execute('''
            SELECT recording_id,scheme,entity_type,value,source,status,input_video_id
            FROM recording_identifiers WHERE recording_id IN (263,1953,804,2990)
            ORDER BY recording_id,id
        ''')]
        report_file('named-cloud-cover-inputs.json').write_text(json.dumps({
            'sources': sources, 'identifiers': identifiers,
        }, indent=2))
        assert {row['recording_id'] for row in sources} == {263,1953,804,2990}


def test_named_cloud_covers_from_retained_live_metadata(monkeypatch):
    """Replay actual provider reads against actual cloud sources, without IDs/audio."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    facts = json.loads(report_file('provider-inputs.json').read_text())
    youtube = {row['video_id']: row for row in facts['youtube']}
    recordings = {(row['title'], row['artist']): row for row in facts['recordings']}
    details = {row['id']: row for item in facts['recordings'] for row in item['details']}
    works = {row['title'].casefold(): row for row in facts['works']}
    work_details = {row['id']: row for item in facts['works'] for row in item['details']}
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates',
        lambda title, artist, **_: recordings[title, artist]['search'])
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_details',
                        lambda reference, **_: details[reference])
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'work_candidates',
                        lambda title, writers, **_: works[title.casefold()]['search'])
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'work_details',
                        lambda reference, **_: work_details[reference])
    client = SimpleNamespace(get_song=lambda video: {'videoDetails': youtube[video]['video_details']},
        get_song_credits=lambda browse: youtube[browse.removeprefix('MPTC')]['credits'])
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        selected = (263,804,1953,2990)
        before = [tuple(row) for row in store.conn.execute('''SELECT s.*,r.identity_key,r.artist
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE r.id IN (263,804,1953,2990) ORDER BY s.id''')]
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings WHERE id IN (263,804,1953,2990)'))
        with store.conn.atomic():
            store.conn.execute('''DELETE FROM recording_identifiers WHERE entity_type='recording'
                AND scheme='musicbrainz' AND recording_id IN (263,804,1953,2990)''')
        for index, recording in enumerate(selected):
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.WORK_STATE,
                    json.dumps({'metadata_search': True, 'cursor': recording - 1}))
            assert store.tracks.next_catalog_work_subject(10**12)['recording_id'] == recording
            assert catalog_work_grooming._run_work_one(store, 10**12 + index, clients=lambda: {1: client})
            with closing(Store(path).conn) as restarted:
                assert json.loads(worker_settings.read(restarted, catalog_grooming.WORK_STATE))['cursor'] == recording
        policy = store.tracks.version_policy()
        memberships = policy['confirmed_memberships']
        for first, second in ((263,1953), (804,2990)):
            assert set(memberships[keys[first]]) & set(memberships[keys[second]])
            assert not VersionSelection(policy, existing=[keys[first]]).permits(keys[second])
        assert not set(memberships[keys[263]]) & set(memberships[keys[804]])
        assert [tuple(row) for row in store.conn.execute('''SELECT s.*,r.identity_key,r.artist
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE r.id IN (263,804,1953,2990) ORDER BY s.id''')] == before
        assert not store.conn.execute('''SELECT 1 FROM recording_identifiers WHERE entity_type='recording'
            AND scheme='musicbrainz' AND recording_id IN (263,804,1953,2990)''').fetchone()
        links = [dict(row) for row in store.conn.execute(f'''SELECT l.* FROM recording_relationships l
            WHERE l.recording_id IN (263,804,1953,2990) AND l.source='musicbrainz'
              AND l.status='accepted' AND {recording_relationships.CURRENT} ORDER BY l.recording_id,l.id''')]
        # No network is needed to retain the newly captured proof on local sweeps.
        unsupported = catalog_grooming._unsupported_album_works(store.conn, selected)
        with store.conn.atomic():
            for recording in unsupported:
                recording_relationships.sync_supported_work(store.conn, recording, None, 10**12 + 5)
        assert all(store.conn.execute('SELECT 1 FROM recording_relationships WHERE previous_id=?',
                                     (row['id'],)).fetchone() is None for row in links)
        report_file('named-cloud-cover-results.json').write_text(json.dumps({
            'source': 'Retained live YouTube/MusicBrainz responses, replayed without network',
            'recordings': keys, 'links': links, 'source_rows_unchanged': True,
            'cloud_recording_ids_removed': True, 'restarted_after_each': True,
        }, indent=2))


@pytest.mark.parametrize('failure', [
    'parse-error', 'malformed-details', 'malformed-credits', 'disconnected', 'temporary-outage',
])
def test_unreadable_work_lookup_keeps_actual_proof_and_allows_later_subjects(monkeypatch, failure):
    """Keep actual proof and queue progress across incomplete provider lookups."""
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        supported = store.conn.execute(f'''SELECT DISTINCT l.recording_id
            FROM recording_relationships l
            WHERE l.kind='performance_of' AND l.source='musicbrainz'
              AND l.status='accepted' AND {recording_relationships.CURRENT}
            ORDER BY l.recording_id''').fetchall()
        subjects = (catalog_grooming._work_subject(store.conn, recording) for (recording,) in supported)
        subject = next((row for row in subjects if 0 < len(row['sources']) <= 4), None)
        assert subject is not None, 'This baseline must contain supported official YouTube work evidence'
        recording = subject['recording_id']
        before = [tuple(row) for row in store.conn.execute(
            'SELECT * FROM recording_relationships WHERE recording_id=? ORDER BY id', (recording,))]
        facts = {row['video_id']: row for row in subject['sources']}
        calls = []

        def song(video):
            row = facts[video]
            if failure == 'malformed-details':
                calls.append(video)
                return {'videoDetails': None}
            return {'videoDetails': {'videoId': video, 'title': row['orig_title'],
                'lengthSeconds': str(row['duration_s']), 'channelId': row['artist_browse_id'],
                'musicVideoType': 'MUSIC_VIDEO_TYPE_ATV'}}

        def credits(browse):
            calls.append(browse.removeprefix('MPTC'))
            if failure == 'temporary-outage':
                from yt_playlist.integrations.base import IntegrationUnavailable
                raise IntegrationUnavailable('youtube_music', 'Controlled credits outage', 10**12 + 60)
            if failure == 'malformed-credits':
                return {'written_by': 'not a credit section'}
            raise KeyError("Unable to find 'sections'")

        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', lambda *_, **__: [])
        monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_: False)
        monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_: False)
        client = SimpleNamespace(get_song=song, get_song_credits=credits)
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.WORK_STATE,
                                 json.dumps({'metadata_search': True, 'cursor': recording - 1}))
        now = 10**12
        clients = lambda: {} if failure == 'disconnected' else {1: client}
        assert catalog_work_grooming.run_one(store, now, clients=clients)
        if failure == 'disconnected':
            assert calls == []
        else:
            assert calls and calls[0] in facts
        checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)
        restarted = Store(path)
        with closing(restarted.conn):
            restarted.init_schema()
            assert worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE) == checkpoint
            later = restarted.tracks.next_catalog_work_subject(now + 1)
            assert later is not None and later['recording_id'] > recording
            # Other provider reads are completed 404 results in this controlled
            # queue check. This is progress/proof evidence, not live matching coverage.
            def missing(video):
                from urllib.error import HTTPError
                raise HTTPError('https://music.youtube.com/', 404, 'Not found', None, None)

            client.get_song = missing
            assert catalog_work_grooming.run_one(restarted, now + 1, clients=lambda: {1: client})
            state = json.loads(worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE))
            assert state['cursor'] == later['recording_id']
            assert state['retries'][str(recording)] == now + catalog_grooming.REVISIT_SECONDS
            assert [tuple(row) for row in restarted.conn.execute(
                'SELECT * FROM recording_relationships WHERE recording_id=? ORDER BY id', (recording,))] == before
            report_file('unreadable-work-progress.json').write_text(json.dumps({
                'failed_recording': recording, 'later_recording': later['recording_id'],
                'failure': failure,
                'provider': 'Controlled empty MusicBrainz search and incomplete YouTube lookup',
                'state_after_restart_and_later_subject': state,
                'prior_relationship_rows_preserved': len(before),
            }, indent=2))


def test_youtube_only_mixed_versions_keep_separate_recordings():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        # Borders and Nea Skioni have attributable credits in this baseline.
        # Rust's compilation video currently lacks its performing identity;
        # a name-only inference must not stand in for repairing that evidence.
        recordings = (3891, 6678, 6783, 558)
        sources = [dict(row) for row in store.conn.execute('''
            SELECT s.id,s.recording_id,s.video_id,s.orig_title,s.orig_artist,s.album,
                   s.duration_s,s.artist_browse_id,s.album_browse_id,s.video_type,
                   s.metadata_corrected_fields,r.identity_key
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE s.recording_id IN (3891,6678,6783,558) ORDER BY s.id
        ''')]
        report_file('youtube-only-versions.json').write_text(json.dumps({'sources': sources}, indent=2))
        assert {source['recording_id'] for source in sources} == set(recordings)
        before = [(row['id'], row['recording_id'], row['video_id']) for row in sources]
        with store.conn.atomic():
            store.conn.execute("DELETE FROM recording_identifiers WHERE scheme='musicbrainz'")
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        now = 10**12
        started = perf_counter()
        batches = []
        for batch in range(150):
            cursor = catalog_grooming._state(store.conn).get('version_cursor', 0)
            expected = {row[0] for row in store.conn.execute('''
                SELECT id FROM recordings WHERE id>? ORDER BY id LIMIT ?
            ''', (cursor, catalog_grooming.BATCH_SIZE))}
            previous = store.conn.execute('SELECT COALESCE(MAX(id),0) FROM recording_relationships').fetchone()[0]
            batch_started = perf_counter()
            if batch == 1:
                # A fresh worker connection must continue the saved matching
                # cursor rather than repeat the first batch or full catalog.
                with closing(Store(path).conn) as restarted:
                    assert catalog_grooming._state(restarted)['version_cursor'] == cursor
                    with restarted.atomic():
                        batch = catalog_grooming.prepare_batch(restarted, now)
                        catalog_grooming.groom_batch(restarted, now, batch)
            else:
                store.tracks.groom_catalog_batch(now)
            elapsed = perf_counter() - batch_started
            changed = {row[0] for row in store.conn.execute('''
                SELECT DISTINCT recording_id FROM recording_relationships WHERE id>?
            ''', (previous,))}
            assert changed <= expected, 'Batch changed memberships beyond its recording cursor'
            state = catalog_grooming._state(store.conn)
            batches.append({'cursor': cursor, 'next_cursor': state.get('version_cursor'),
                            'recordings_changed': len(changed), 'seconds': elapsed})
            if catalog_grooming._state(store.conn).get('next_at', 0) > now:
                break
        else:
            pytest.fail('Catalog grooming did not finish the bounded sweep')
        memberships = store.tracks.version_policy()['confirmed_memberships']
        keys = {row['recording_id']: row['identity_key'] for row in sources}
        for first, second in ((3891, 6678), (6783, 558)):
            assert set(memberships.get(keys[first], ())) & set(memberships.get(keys[second], ()))
            assert not VersionSelection(store.tracks.version_policy(), existing=[keys[first]]).permits(keys[second])
        assert [(row['id'], row['recording_id'], row['video_id']) for row in store.conn.execute('''
            SELECT id,recording_id,video_id FROM track_sources
            WHERE recording_id IN (3891,6678,6783,558) ORDER BY id
        ''')] == before
        assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE scheme='musicbrainz'").fetchone()
        groups = {}
        for row in store.conn.execute('''
            SELECT l.version_group_id,l.recording_id,r.title,r.artist
            FROM recording_relationships l JOIN recordings r ON r.id=l.recording_id
            LEFT JOIN recording_relationships next ON next.previous_id=l.id
            WHERE l.source='youtube_album_track' AND l.kind='version_group'
              AND l.status='accepted' AND next.id IS NULL
              AND l.version_group_id LIKE 'youtube-song-version:%'
            ORDER BY l.version_group_id,l.recording_id
        '''):
            groups.setdefault(row['version_group_id'], []).append(dict(row))
        report_file('youtube-only-versions.json').write_text(json.dumps({
            'sources': sources, 'groups': groups, 'seconds': perf_counter() - started,
            'recordings_grouped': sum(len(members) for members in groups.values()),
            'batches': batches, 'max_batch_seconds': max(batch['seconds'] for batch in batches)}, indent=2))


def test_chasing_cars_grooming_excludes_song_without_merging_recordings():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        videos = ('GF8eRDjXEjg', 'sgj04v5sDm4')
        sources = [dict(row) for row in store.conn.execute('''
            SELECT s.video_id,s.recording_id,r.identity_key FROM track_sources s
            JOIN recordings r ON r.id=s.recording_id
            WHERE s.video_id IN (?,?) ORDER BY s.video_id
        ''', videos)]
        identifiers = [tuple(row) for row in store.conn.execute('''
            SELECT i.recording_id,i.value,i.source,i.status,i.input_video_id
            FROM recording_identifiers i JOIN track_sources s ON s.recording_id=i.recording_id
            WHERE s.video_id IN (?,?) AND i.scheme='musicbrainz' AND i.entity_type='recording'
            ORDER BY i.recording_id,i.id
        ''', videos)]
        assert len(sources) == 2
        assert sources[0]['recording_id'] != sources[1]['recording_id']
        assert len({row[1] for row in identifiers}) > 1, 'Exact recording candidates conflict'

        # The installed worker resumes its own cursor; force a full sweep only
        # in this private snapshot to test new product behavior from old data.
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        now = 10**12
        for _ in range(150):
            store.tracks.groom_catalog_batch(now)
            if catalog_grooming._state(store.conn).get('next_at', 0) > now:
                break
        else:
            pytest.fail('Catalog grooming did not finish the bounded sweep')

        memberships = store.tracks.version_policy()['confirmed_memberships']
        first, second = (source['identity_key'] for source in sources)
        assert set(memberships[first]) & set(memberships[second])
        assert not VersionSelection(store.tracks.version_policy(), existing=[first]).permits(second)
        assert [dict(row) for row in store.conn.execute('''
            SELECT s.video_id,s.recording_id,r.identity_key FROM track_sources s
            JOIN recordings r ON r.id=s.recording_id
            WHERE s.video_id IN (?,?) ORDER BY s.video_id
        ''', videos)] == sources
        assert [tuple(row) for row in store.conn.execute('''
            SELECT i.recording_id,i.value,i.source,i.status,i.input_video_id
            FROM recording_identifiers i JOIN track_sources s ON s.recording_id=i.recording_id
            WHERE s.video_id IN (?,?) AND i.scheme='musicbrainz' AND i.entity_type='recording'
            ORDER BY i.recording_id,i.id
        ''', videos)] == identifiers


def test_retained_musicbrainz_work_support_survives_sweeps_and_restart():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()

        def current_links(conn):
            return [dict(row) for row in conn.execute(f'''
                SELECT l.id,l.recording_id,l.work_id,l.evidence FROM recording_relationships l
                WHERE l.kind='performance_of' AND l.status='accepted'
                  AND l.source='musicbrainz' AND l.matcher_version='official-album-work-v1'
                  AND {recording_relationships.CURRENT} ORDER BY l.recording_id,l.id
            ''')]

        before = current_links(store.conn)
        report_file('retained-work-support-inputs.json').write_text(json.dumps(before, indent=2))
        assert before, 'The actual-library baseline must contain retained automatic work links'
        for link in before:
            evidence = json.loads(link['evidence'])
            support = evidence['support']
            source = store.conn.execute('''
                SELECT orig_title,orig_artist,album,duration_s,artist_browse_id,album_browse_id
                FROM track_sources WHERE recording_id=? AND video_id=?
            ''', (link['recording_id'], support['video_id'])).fetchone()
            assert source is not None
            assert (source['orig_title'], source['orig_artist']) == (support['title'], support['artist'])
            assert all(source[field] == support[field] for field in
                       ('album', 'duration_s', 'artist_browse_id', 'album_browse_id'))
            references = [item['reference'] for item in
                          catalog_grooming._work_subject(store.conn, link['recording_id'])['references']]
            assert references == evidence['candidate_recording_references']

        def sweep(now):
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
            store.tracks.groom_catalog_batch(now)
            checkpoint = catalog_grooming._state(store.conn)
            with closing(Store(path).conn) as restarted:
                assert catalog_grooming._state(restarted) == checkpoint
                for _ in range(150):
                    if not catalog_grooming.due(restarted, now):
                        break
                    with restarted.atomic():
                        batch = catalog_grooming.prepare_batch(restarted, now)
                        catalog_grooming.groom_batch(restarted, now, batch)
                else:
                    pytest.fail('Catalog grooming did not finish the resumed sweep')

        now = 10**12
        sweep(now)
        assert current_links(store.conn) == before
        sweep(now + catalog_grooming.REVISIT_SECONDS)
        assert current_links(store.conn) == before

        # Change a real supporting source in this private snapshot. The same
        # recurring local sweep must now retire only its unsupported conclusion.
        changed = before[0]
        support = json.loads(changed['evidence'])['support']
        with store.conn.atomic():
            store.conn.execute('''UPDATE track_sources SET orig_title=?
                WHERE recording_id=? AND video_id=?''',
                ('A different song for support-withdrawal verification',
                 changed['recording_id'], support['video_id']))
        sweep(now + 2 * catalog_grooming.REVISIT_SECONDS)
        remaining = current_links(store.conn)
        assert remaining == [link for link in before if link['recording_id'] != changed['recording_id']]
        withdrawn = [dict(row) for row in store.conn.execute('''
            SELECT id,recording_id,kind,status,previous_id FROM recording_relationships
            WHERE recording_id=? AND source='musicbrainz' AND previous_id=?
        ''', (changed['recording_id'], changed['id']))]
        assert len(withdrawn) == 1 and withdrawn[0]['status'] == 'withdrawn'
        report_file('retained-work-support-results.json').write_text(json.dumps({
            'baseline_links': len(before), 'unchanged_after_two_restarted_sweeps': True,
            'changed_recording': changed['recording_id'], 'withdrawals': withdrawn,
            'remaining_links': len(remaining),
        }, indent=2))


def test_unchanged_youtube_version_sweep_writes_no_history_after_restart():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()

        def sweep(now):
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
            changed_batches = 0
            with closing(Store(path).conn) as restarted:
                for _ in range(150):
                    if not catalog_grooming.due(restarted, now):
                        return changed_batches
                    with restarted.atomic():
                        batch = catalog_grooming.prepare_batch(restarted, now)
                        changed_batches += bool(catalog_grooming.groom_batch(restarted, now, batch))
            pytest.fail('Catalog grooming did not finish the restarted sweep')

        def history_size():
            return tuple(store.conn.execute('''SELECT COUNT(*),COALESCE(MAX(id),0)
                FROM recording_relationships WHERE source='youtube_album_track' ''').fetchone())

        now = 10**12
        sweep(now)
        before = history_size()
        revision = worker_settings.read(store.conn, recording_relationships.REVISION)
        unchanged_batches = sweep(now + catalog_grooming.REVISIT_SECONDS)
        assert unchanged_batches == 0
        assert history_size() == before
        assert worker_settings.read(store.conn, recording_relationships.REVISION) == revision

        source = store.conn.execute('''SELECT id,duration_s FROM track_sources
            WHERE recording_id=558 AND source_type='youtube'
              AND video_type='MUSIC_VIDEO_TYPE_ATV' ORDER BY id''').fetchone()
        assert source is not None and source['duration_s'] > 0
        with store.conn.atomic():
            store.conn.execute('UPDATE track_sources SET duration_s=? WHERE id=?',
                               (source['duration_s'] + 1, source['id']))
        changed_batches = sweep(now + 2 * catalog_grooming.REVISIT_SECONDS)
        assert changed_batches > 0
        refreshes = [dict(row) for row in store.conn.execute('''
            SELECT id,recording_id,status,previous_id,evidence FROM recording_relationships
            WHERE source='youtube_album_track' AND id>? ORDER BY id
        ''', (before[1],))]
        assert any(row['recording_id'] == 558 and row['status'] == 'accepted' for row in refreshes)
        assert all(row['previous_id'] is not None for row in refreshes)
        for row in refreshes:
            if row['recording_id'] == 558 and row['status'] == 'accepted':
                evidence = json.loads(row['evidence'])
                changed_source = next(item for item in evidence['sources'] if item['recording_id'] == 558)
                assert changed_source['duration_s'] == source['duration_s'] + 1
        report_file('unchanged-version-sweep-results.json').write_text(json.dumps({
            'history_before_repeat': before, 'unchanged_batches': unchanged_batches,
            'revision_unchanged': True, 'changed_batches_after_duration_update': changed_batches,
            'real_evidence_refreshes': refreshes,
        }, indent=2))
