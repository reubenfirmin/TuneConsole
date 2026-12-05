"""Independent named-version outcomes through ordinary playlist entry points."""
from contextlib import closing
from html.parser import HTMLParser
import json
import re
from time import monotonic

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.util.version_policy import capture
from yt_playlist.web.app import create_app


def test_groomed_named_versions_reach_home_save_and_preserve_curated_contents(monkeypatch):
    report = {'entry_points': ['/home/generate', 'Playlists.create_video_playlist']}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        sources = [dict(row) for row in store.conn.execute('''
            SELECT s.id,s.recording_id,s.video_id,s.orig_title title,s.orig_artist artist,
                   s.duration_s duration,r.identity_key key
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE s.recording_id IN (558,6783,3891,6678) AND s.source_type='youtube'
            ORDER BY s.id
        ''')]
        tracks = {row['recording_id']: row for row in sources}
        assert set(tracks) == {558, 6783, 3891, 6678}
        associations = [(row['id'], row['recording_id'], row['video_id']) for row in sources]
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        started = monotonic()
        while catalog_grooming._state(store.conn).get('next_at', 0) <= 10**12:
            assert monotonic() - started < 180, 'Review sweep incomplete; retain the acceptance gap'
            store.tracks.groom_catalog_batch(10**12)
        policy = store.tracks.version_policy()
        memberships = policy['confirmed_memberships']
        for first, second in ((558, 6783), (3891, 6678)):
            assert set(memberships[tracks[first]['key']]) & set(memberships[tracks[second]['key']])
        assert set(memberships[tracks[558]['key']]).isdisjoint(memberships[tracks[3891]['key']])
        report['groomed_memberships'] = {row['key']: memberships[row['key']] for row in sources}

        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            before = {playlist.id for playlist in store.playlists.get_playlists()}
            duplicate = client.post('/home/generate', data={
                'name': 'Duplicate versions', 'mix_card': '1', 'launch_id': 'review-duplicate-versions',
                'tracks': json.dumps([tracks[558], tracks[6783], tracks[3891]]),
                'recipe': json.dumps({'version_policy': capture(policy)}),
            }, headers={'HX-Request': 'true'})
            assert duplicate.status_code == 200 and duplicate.json() == {'rejected': True}
            assert {playlist.id for playlist in store.playlists.get_playlists()} == before

            distinct = client.post('/home/generate', data={
                'name': 'Two distinct songs', 'mix_card': '1', 'launch_id': 'review-distinct-songs',
                'tracks': json.dumps([tracks[558], tracks[3891]]),
                'recipe': json.dumps({'version_policy': capture(policy)}),
            }, headers={'HX-Request': 'true'})
            assert distinct.status_code == 200, distinct.text
            result = distinct.json()
            assert result['added'] == 2 and distinct.headers['X-Mix-Playback'] == '1'
            assert [entry['recordingId'] for entry in result['entries']] == [558, 3891]
            playlist_id = int(result['playlist_url'].rsplit('/', 1)[1])
            saved = store.playlists.device_playlist(playlist_id)
            assert [entry['recording_id'] for entry in saved['entries']] == [558, 3891]
            rendered = client.get(result['playlist_url'])
            assert rendered.status_code == 200
            assert 'Nea Skioni' in rendered.text and 'Borders' in rendered.text

        curated_id = store.playlists.create_video_playlist(
            'Keep my versions together', [tracks[558], tracks[6783], tracks[3891]], now=10**12)
        curated = store.playlists.device_playlist(curated_id)
        assert [entry['recording_id'] for entry in curated['entries']] == [558, 6783, 3891]
        assert [(row['id'], row['recording_id'], row['video_id']) for row in store.conn.execute('''
            SELECT id,recording_id,video_id FROM track_sources
            WHERE recording_id IN (558,6783,3891,6678) AND source_type='youtube' ORDER BY id
        ''')] == associations
        report.update(duplicate_response=duplicate.json(), generated_response=result,
                      generated_recordings=[entry['recording_id'] for entry in saved['entries']],
                      curated_recordings=[entry['recording_id'] for entry in curated['entries']],
                      source_associations=associations)

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert [entry['recording_id'] for entry in restarted.playlists.device_playlist(
            playlist_id)['entries']] == [558, 3891]
        assert [entry['recording_id'] for entry in restarted.playlists.device_playlist(
            curated_id)['entries']] == [558, 6783, 3891]
        report['restart_preserves_both_playlists'] = True
    report_file('groomed-playlist-entrypoints.json').write_text(json.dumps(report, indent=2))


class _SubmittedTracks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tracks = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'input' and values.get('name') == 'track':
            self.tracks.append(json.loads(values['value']))


def test_groomed_named_versions_reach_cluster_selection_and_playlist_completion(monkeypatch):
    from yt_playlist.rec import cluster_ranking

    report = {'entry_points': ['/clusters/expand', '/clusters/save',
        '/playlist/{pid}/suggestions', '/playlist/{pid}/add-tracks'],
        'controlled_inputs': ['Cluster candidate order and scores only; actual catalog rows and policy']}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    try:
        with closing(store.conn):
            store.init_schema()
            sources = [dict(row) for row in store.conn.execute('''
                SELECT s.id,s.recording_id,s.video_id,s.orig_title title,s.orig_artist artist,
                       s.duration_s duration,r.identity_key key
                FROM track_sources s JOIN recordings r ON r.id=s.recording_id
                WHERE s.recording_id IN (558,6783,3891,6678) AND s.source_type='youtube'
                ORDER BY s.id
            ''')]
            tracks = {row['recording_id']: row for row in sources}
            assert set(tracks) == {558, 6783, 3891, 6678}
            identities = [(row['id'], row['recording_id'], row['video_id']) for row in sources]
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
            began = monotonic()
            while catalog_grooming._state(store.conn).get('next_at', 0) <= 10**12:
                assert monotonic() - began < 180, 'Review sweep incomplete; retain the acceptance gap'
                store.tracks.groom_catalog_batch(10**12)
            memberships = store.tracks.version_policy()['confirmed_memberships']
            first_group = set(memberships[tracks[558]['key']])
            second_group = set(memberships[tracks[3891]['key']])
            assert first_group & set(memberships[tracks[6783]['key']])
            assert second_group & set(memberships[tracks[6678]['key']])
            assert first_group.isdisjoint(second_group)
            report['groomed_memberships'] = {row['key']: memberships[row['key']] for row in sources}
            ranked = [(tracks[6783]['key'], 1.), (tracks[3891]['key'], .8)]
            monkeypatch.setattr(cluster_ranking, 'rank_candidates', lambda *_args, **_kw: ranked)
            app = create_app(store, dict, background_work=False)
            with TestClient(app, base_url='http://localhost') as client:
                report['clusters'] = []
                saved_clusters = []
                for center, expected in ((558, 3891), (3891, 6783)):
                    center_key = tracks[center]['key']
                    expanded = client.post('/clusters/expand', json={
                        'pos_keys': [center_key], 'exclude': [center_key], 'count_keys': [center_key],
                        'central_seeds': [{'kind': 'song', 'keys': [center_key]}], 'k': 1,
                    })
                    assert expanded.status_code == 200, expanded.text
                    offered = expanded.json()
                    report['clusters'].append({'center': center, 'offered': offered})
                    assert [row['key'] for row in offered['ring']] == [tracks[expected]['key']]
                    saved = client.post('/clusters/save', data={
                        'name': f'Groomed cluster {center}', 'journey': 'shuffle',
                        'keep_keys': json.dumps([row['key'] for row in offered['ring']]),
                        'central_keys': json.dumps([center_key]),
                        'membership_revision': offered['version_policy']['membership_revision'],
                    })
                    assert saved.status_code == 200 and saved.headers.get('HX-Trigger') == 'cluster-saved', saved.text
                    match = re.search(r'data-generated-playlist="(\d+)"', saved.text)
                    assert match, saved.text
                    playlist_id = int(match[1])
                    entries = store.playlists.device_playlist(playlist_id)['entries']
                    assert {entry['recording_id'] for entry in entries} == {center, expected}
                    assert len(entries) == 2
                    saved_clusters.append((playlist_id, [entry['recording_id'] for entry in entries]))
                    report['clusters'][-1].update(playlist_id=playlist_id,
                        saved_recordings=[entry['recording_id'] for entry in entries])

                destination = store.playlists.create_video_playlist(
                    'Groomed completion destination', [tracks[3891], tracks[6783]], now=10**12)
                seed_artists = store.artists.track_keys(keys=[tracks[3891]['key']])[tracks[3891]['key']]
                candidates = store.rec_query.tracks_by_artists(seed_artists)
                report['completion_candidates'] = [{field: row.get(field) for field in (
                    'key', 'recording_id', 'video_id', 'title', 'artist', 'genre')} for row in candidates]
                assert tracks[6678]['key'] in {row['key'] for row in candidates}, \
                    'The excluded named version must actually be in the ordinary same-artist candidate pool'
                seed_genre = store.rec_query.track_genres([tracks[3891]['key']])[tracks[3891]['key']]
                alternate = next(row for row in candidates if row['key'] == tracks[6678]['key'])
                axes = store.genres.feature_axes([seed_genre, alternate['genre']])
                assert seed_genre and alternate['genre'] and axes[seed_genre][0] == axes[alternate['genre']][0]
                assert tracks[6678]['key'] not in store.rec_model.suppressed_keys(
                    'suggest', 10**12, scope=str(destination))
                report['completion_eligibility'] = {'seed_genre': seed_genre,
                    'alternate_genre': alternate['genre'], 'same_family': axes[seed_genre][0]}
                suggestions = client.get(f'/playlist/{destination}/suggestions')
                assert suggestions.status_code == 200, suggestions.text
                report_file('groomed-completion-fragment.html').write_text(suggestions.text)
                submitted = _SubmittedTracks()
                submitted.feed(suggestions.text)
                assert submitted.tracks, 'A distinct eligible song must actually be offered'
                offered_recordings = [store.tracks.recording_for_source(row['videoId']) for row in submitted.tracks]
                assert all(identity is not None for identity in offered_recordings)
                assert not {558, 6783, 3891, 6678}.intersection(offered_recordings)
                occupied = set(memberships[tracks[3891]['key']]) | set(memberships[tracks[6783]['key']])
                for identity in offered_recordings:
                    key = store.tracks.recording_detail(identity)['identity_key']
                    groups = set(memberships.get(key, ()))
                    assert occupied.isdisjoint(groups)
                    occupied.update(groups)
                report['completion_offered'] = list(zip(offered_recordings, submitted.tracks, strict=True))
                library = store.rec_query.library_songs()
                offered_keys = [store.tracks.recording_detail(identity)['identity_key']
                                for identity in offered_recordings]
                stale_pairs = [(index, row) for index, key in enumerate(offered_keys)
                    for row in library if row.get('video_id') and row['key'] != key and
                    set(memberships.get(row['key'], ())).intersection(memberships.get(key, ()))]
                assert stale_pairs, 'A returned suggestion needs a real eligible alternative for the stale-destination check'
                stale_index, counterpart = stale_pairs[0]
                chosen_index = next(index for index in range(len(submitted.tracks)) if index != stale_index)
                chosen = submitted.tracks[chosen_index]
                added = client.post(f'/playlist/{destination}/add-tracks', data={
                    'suggestion': '1', 'track': json.dumps(chosen),
                })
                assert added.status_code == 200 and not added.headers.get('X-Playlist-Version-Conflict'), added.text
                completion_recordings = [entry['recording_id'] for entry in
                    store.playlists.device_playlist(destination)['entries']]
                assert completion_recordings == [3891, 6783, offered_recordings[chosen_index]]
                report['completion_saved'] = {'playlist_id': destination, 'recordings': completion_recordings}
                # Another ordinary manual Add changes the destination after its
                # suggestions were displayed. Submit the unchanged suggestion.
                concurrent = client.post(f'/playlist/{destination}/add-tracks', data={
                    'track': json.dumps({'videoId': counterpart['video_id'],
                        'title': counterpart['title'], 'artist': counterpart['artist'],
                        'duration': counterpart.get('duration')}),
                })
                assert concurrent.status_code == 200, concurrent.text
                before_stale = store.playlists.device_playlist(destination)
                counterpart_id = store.tracks.recording_for_source(counterpart['video_id'])
                expected = [*completion_recordings, counterpart_id]
                assert [entry['recording_id'] for entry in before_stale['entries']] == expected
                refused = client.post(f'/playlist/{destination}/add-tracks', data={
                    'suggestion': '1', 'track': json.dumps(submitted.tracks[stale_index]),
                })
                after_stale = store.playlists.device_playlist(destination)
                report['stale_completion'] = {'suggestion_recording': offered_recordings[stale_index],
                    'suggestion': submitted.tracks[stale_index], 'counterpart': counterpart,
                    'before_recordings': expected,
                    'after_recordings': [entry['recording_id'] for entry in after_stale['entries']],
                    'response_status': refused.status_code, 'response_headers': dict(refused.headers),
                    'response_body': refused.text}
                assert after_stale == before_stale, 'A displayed suggestion must recheck versions added to its destination'
                report['completion_duplicate_write_refused'] = True
                completion_recordings = expected
            assert [(row['id'], row['recording_id'], row['video_id']) for row in store.conn.execute('''
                SELECT id,recording_id,video_id FROM track_sources
                WHERE recording_id IN (558,6783,3891,6678) AND source_type='youtube' ORDER BY id
            ''')] == identities
            report['source_identities_preserved'] = identities
        reopened = Store(path)
        with closing(reopened.conn):
            reopened.init_schema()
            for playlist_id, expected in [*saved_clusters, (destination, completion_recordings)]:
                assert [entry['recording_id'] for entry in
                    reopened.playlists.device_playlist(playlist_id)['entries']] == expected
            report['restart_preserves_saved_results'] = True
    finally:
        report_file('groomed-cluster-completion.json').write_text(json.dumps(report, indent=2))
