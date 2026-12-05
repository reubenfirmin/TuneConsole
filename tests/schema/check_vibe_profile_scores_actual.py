"""Audit retained profile scores and interrupted updates on a private library."""
from contextlib import closing
from copy import deepcopy
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import profile_files, vibe_provenance
from yt_playlist.core.audio_vibe_contract import INTENSITY_CHANNELS
from yt_playlist.core.store import Store
from yt_playlist.rec import musical_profiles


def private_store():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    store.init_schema()
    return store


def test_actual_maintenance_marker_adoption_preserves_scores_and_pending_work():
    from yt_playlist.rec import vibe_preparation

    store = private_store()
    with closing(store.conn):
        measurements = list(map(tuple, store.conn.execute('SELECT * FROM measurements ORDER BY id')))
        served = list(map(tuple, store.conn.execute('SELECT * FROM served_vibe_fits ORDER BY recording_id,vibe')))
        assert measurements and served
        pending = list(map(tuple, store.conn.execute('SELECT * FROM rec_vibe_pending WHERE position<>0 ORDER BY position')))
        with store.conn:
            store.conn.execute("UPDATE rec_vibe_pending SET cursor='old/code/labels' WHERE position=0")
        inputs = vibe_preparation.measurement_inputs()
        assert store.vibe_predictions.sync_measurement_identity(inputs)
        assert not store.vibe_predictions.measurement_refresh_needed(inputs)
        assert not store.vibe_predictions.sync_measurement_identity(inputs)
        assert list(map(tuple, store.conn.execute('SELECT * FROM measurements ORDER BY id'))) == measurements
        assert list(map(tuple, store.conn.execute('SELECT * FROM served_vibe_fits ORDER BY recording_id,vibe'))) == served
        assert list(map(tuple, store.conn.execute('SELECT * FROM rec_vibe_pending WHERE position<>0 ORDER BY position'))) == pending
        print(f'MARKER_ADOPTION: measurements={len(measurements)}, served={len(served)}, pending={len(pending)}', flush=True)


def score_map(profile):
    vibes = profile.get('vibes') or {}
    fits = dict(vibes.get('fits') or {})
    fits.update({channel: vibes.get('intensity_fits', {})[vibe]
                 for channel, vibe in INTENSITY_CHANNELS.items()
                 if vibe in vibes.get('intensity_fits', {})})
    return {vibe: (fit['score'], fit['support'], fit['source']) for vibe, fit in fits.items()}


def selected_body(store, key):
    return json.loads(profile_files.read(store.conn, 'recording', key))


def test_actual_profile_files_have_one_served_score_source():
    store = private_store()
    with closing(store.conn):
        keys = [key for key, in store.conn.execute(
            'SELECT identity_key FROM recordings WHERE musical_profile_version IS NOT NULL')]
        assert keys
        expected = {}
        for key, vibe, score, support, source in store.conn.execute('''
                SELECT r.identity_key,v.vibe,v.score,v.support,v.source
                FROM recordings r JOIN served_vibe_fits v ON v.recording_id=r.id
                WHERE r.musical_profile_version IS NOT NULL AND v.support>0'''):
            expected.setdefault(key, {})[vibe] = (score, support, source)
        counts = dict(profiles=0, files_with_vibes=0, saved_scores=0, saved_scores_differing_from_sql=0,
                      served_scores=0)
        with closing(store.musical_profiles.base_profile_pages(keys)) as pages:
            for page in pages:
                before = deepcopy(page)
                counts['profiles'] += len(page)
                for key, profile in page.items():
                    saved = score_map(profile)
                    counts['files_with_vibes'] += bool(profile.get('vibes'))
                    counts['saved_scores'] += len(saved)
                    counts['saved_scores_differing_from_sql'] += sum(
                        values != expected.get(key, {}).get(vibe) for vibe, values in saved.items())
                current = store.vibe_predictions.overlay(page)
                for key, profile in current.items():
                    assert score_map(profile) == expected.get(key, {})
                    assert {name: value for name, value in profile.items() if name != 'vibes'} == {
                        name: value for name, value in before[key].items() if name != 'vibes'}
                    counts['served_scores'] += len(score_map(profile))
        assert counts['profiles'] == len(keys)
        # Exercise the normal profile facade as well as the all-file audit.
        chosen = next(key for key in keys if expected.get(key))
        assert score_map(store.musical_profiles.by_keys([chosen])[chosen]) == expected[chosen]
        report_file('vibe-profile-score-audit.json').write_text(json.dumps(counts, indent=2) + '\n')
        print('PROFILE_SCORE_AUDIT=' + json.dumps(counts), flush=True)


def retain_old_profile(store, key, recording, profile):
    """Reproduce a supported older writer's file, before score stripping existed."""
    raw = musical_profiles.canonical(profile)
    version, digest = profile['version'], musical_profiles.digest(profile)
    service = store.musical_profiles
    with service.files.retained():
        references = service._write('recording', [(key, recording, raw, version, digest)])
        service.repository.publish_recordings([(key, raw, version, digest)], time.time(), references=references)


def update_inputs(store, key, old, source, iteration):
    track = {'artist': old['artist_key'], 'genre': old['subgenre_key'], 'evidence': None,
             'version': 'profile-score-audit-' + str(iteration)}
    score = 1 - old['score'] if old['score'] != .5 else .25
    fit = {'score': score, 'support': old['support'], 'source': old['source']}
    if source == 'measurement':
        track['evidence'] = {'source': 'audio_measurement', 'input_digest': track['version'],
                             'sample_ids': [], 'fits': {old['vibe']: fit}}
    else:
        receipt = vibe_provenance.read(store.conn, old['prediction_id'])
        assert receipt and receipt['inputs']
        slots = ','.join('?' for _ in receipt['inputs'])
        inputs = dict(store.conn.execute(f'SELECT recording_id,id FROM measurements WHERE id IN ({slots})',
                                        receipt['inputs']))
        fit.update(inputs=inputs, variance=old['variance'], recordings=old['recordings'])
    # This interruption case publishes one Vibe on its private song. The normal
    # recording preparer resolves all of the song's Vibes in one publication.
    return track, {old['vibe']: fit}, score


@pytest.mark.parametrize('source', ['measurement', 'prediction'])
def test_actual_score_updates_survive_profile_publication_interruption(source, monkeypatch):
    from yt_playlist.repos import vibe_predictions as score_repository

    store = private_store()
    path = store._db_path
    evidence = ("v.source='audio_measurement' AND v.vibe IN ('energize','release')" if source == 'measurement'
                else "v.source IN ('artist','artist_genre') AND v.variance IS NOT NULL")
    row = store.conn.execute(f'''
        SELECT v.*,r.identity_key FROM vibe_recording_fits v
        JOIN recordings r ON r.id=v.recording_id
        JOIN served_vibe_fits served ON served.recording_id=v.recording_id AND served.vibe=v.vibe
            AND served.prediction_id IS v.prediction_id AND served.measurement_id IS v.measurement_id
        WHERE r.musical_profile_version IS NOT NULL AND v.support>0 AND {evidence}
        ORDER BY r.id,v.vibe LIMIT 1''').fetchone()
    assert row is not None, 'The actual library must supply the requested score source'
    key, recording, vibe = row['identity_key'], row['recording_id'], row['vibe']
    report = dict(source=source, recording=recording, key=key, vibe=vibe, boundaries=[])
    try:
        original = selected_body(store, key)
        retained = deepcopy(original)
        retained['version'] = 'older-retained-profile'
        retained['vibes'] = {'fits': {vibe: {'score': .01, 'support': 1, 'source': 'artist'}},
                             'intensity_fits': {'energize': {'score': .01, 'support': 1, 'source': 'artist'}}}
        retain_old_profile(store, key, recording, retained)
        assert 'vibes' in selected_body(store, key)
        assert score_map(store.musical_profiles.by_keys([key])[key])[vibe][0] == row['score']

        for iteration, boundary in enumerate(('after_profile', 'during_scores', 'after_scores')):
            old = dict(store.conn.execute(
                'SELECT * FROM vibe_recording_fits WHERE recording_id=? AND vibe=?', (recording, vibe)).fetchone())
            track, fits, new_score = update_inputs(store, key, old, source, iteration)
            profile = deepcopy(retained)
            profile['sources_truncated'] = bool(iteration % 2)
            profile['vibes']['fits'][vibe]['score'] = new_score
            raw = musical_profiles.canonical(profile)
            musical = [(key, raw, profile['version'], musical_profiles.digest(profile))]

            with store.read_snapshot() as snapshot:
                with closing(snapshot.store.vibe_predictions.prepare_publication(
                        {key: track}, {key: fits}, [], time.time())) as plan:
                    assert plan.publications

                    def interrupt():
                        store.musical_profiles.publish_recordings(musical, time.time())
                        if boundary == 'after_profile':
                            raise OSError('controlled publication interruption')
                        store.vibe_predictions.publish_prepared(plan)
                        raise OSError('controlled publication interruption')

                    with monkeypatch.context() as patch:
                        if boundary == 'during_scores':
                            def fail_after_rows(*args):
                                raise OSError('controlled publication interruption')
                            patch.setattr(score_repository.acousticbrainz_vibes, 'publish', fail_after_rows)
                        with pytest.raises(OSError, match='controlled publication interruption'):
                            snapshot.publish_ordered(interrupt)

            store.conn.close()
            store = Store(path)
            store.init_schema()
            body = selected_body(store, key)
            assert 'vibes' not in body
            assert body['dimensions'] == original['dimensions']
            visible = store.musical_profiles.by_keys([key])[key]
            expected = new_score if boundary == 'after_scores' else old['score']
            assert score_map(visible)[vibe][0] == expected
            assert visible['version'] == 'older-retained-profile'

            with store.read_snapshot() as snapshot:
                with closing(snapshot.store.vibe_predictions.prepare_publication(
                        {key: track}, {key: fits}, [], time.time())) as retry:
                    assert snapshot.publish_ordered(lambda: store.vibe_predictions.publish_prepared(retry))
            assert score_map(store.musical_profiles.by_keys([key])[key])[vibe][0] == new_score
            report['boundaries'].append(dict(boundary=boundary, before=old['score'],
                                              after_restart=expected, after_retry=new_score))

        # A supported retained file cannot resurrect a retracted score, even on restart.
        retain_old_profile(store, key, recording, retained)
        with store.conn:
            store.conn.execute('DELETE FROM recording_vibes WHERE recording_id=? AND vibe=?', (recording, vibe))
        store.conn.close()
        store = Store(path)
        store.init_schema()
        assert 'vibes' in selected_body(store, key)
        assert vibe not in score_map(store.musical_profiles.by_keys([key])[key])
        report['retracted_score_remains_absent'] = True
        report_file(f'vibe-profile-score-{source}.json').write_text(json.dumps(report, indent=2) + '\n')
        print('PROFILE_SCORE_UPDATE=' + json.dumps(report), flush=True)
    finally:
        store.conn.close()
