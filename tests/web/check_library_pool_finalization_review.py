"""Ordinary clicked Library mixes retain ranked output across reopening."""
import html
import json
import re
from threading import get_ident
import traceback

from fastapi.testclient import TestClient
import numpy as np
import pytest

from tests.recommendation_support import publish_bundles, seed_library_favorites
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import require_compute_phase
from yt_playlist.library import pool_composition
from yt_playlist.rec import home_cards, library_pool_inputs, taste_analysis
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('entry', ['wheelhouse', 'explore', 'comfort', 'temporal', 'empty-comfort',
                                 'retained-comfort'])
def test_normal_library_pool_job_retains_scoped_output_and_live_feedback(
        file_backed_store, monkeypatch, record_property, caplog, entry):
    store = file_backed_store
    now = 5_000_000.
    account = store.accounts.upsert_account('Main', None, True)
    store.onboarding_progress.record(now - 1, used=['listening'], setup_complete=True)
    subjects, entries = [], []
    for index in range(28):
        genre = 'Jazz' if index < 20 else 'Rock'
        title, artist, video = f'{genre} song {index}', f'{genre} artist {index}', f'library-{index}'
        track = store.tracks.upsert_track(video, title, artist, duration_s=200, available=True)
        store.tracks.set_track_genre(track, genre)
        year = 1970 if index < 16 else (2020 if index >= 20 else None)
        if year is not None:
            store.tracks.set_track_year(track, year)
        entries.append(track)
        subjects.append({'key': store.tracks.identity_key_for_video(video), 'video_id': video,
                         'title': title, 'artist': artist, 'genre': genre, 'year': year})
    outside = store.tracks.observe_track('outside', 'Catalog only', 'Outside artist',
                                         duration_s=200, available=True)
    assert outside
    outside_key = store.tracks.identity_key_for_video('outside')
    store.rec_model.replace_rec_vectors([
        (row['key'], np.asarray([1., (index % 5) / 10], dtype=np.float32).tobytes())
        for index, row in enumerate(subjects)] + [
        (outside_key, np.asarray([1., 0.], dtype=np.float32).tobytes())])
    if entry != 'empty-comfort':
        seed_library_favorites(store, subjects, now=1.)
        playlist = store.playlists.upsert_playlist(account, 'PLreview', 'Review playlist',
            len(entries), 'review-library-pool', 1.)
        store.playlists.set_playlist_tracks(playlist, entries)
        store.history.record_play_event(account, subjects[0]['key'], subjects[0]['video_id'],
                                        1000., source_timezone='UTC')
    # Genre choices belong to the already-prepared Home inputs. Supplying
    # those lower inputs leaves this test's clicked ranking/publication real.
    bundle = {'all': {'wheelhouse': subjects}}
    if entry == 'temporal':
        bundle['_meta'] = {'year_cuts': [1990, 2010]}
    publish_bundles(store, bundle, now - 1)
    summary = taste_analysis.prepare_library_summary(store, now - 1)
    axes = store.genres.feature_axes(['Jazz', 'Rock'])
    jazz_family, rock_family = axes['Jazz'][0], axes['Rock'][0]
    record_property('initial_prepared_genre_options', summary['genre_options'])
    assert {jazz_family, rock_family} <= {row['family'] for row in summary['genre_options']}
    empty = entry in ('empty-comfort', 'retained-comfort')
    lane = 'comfort' if empty else entry
    parameters = {'lane': lane, 'epoch': home_cards._epoch(store, 'cards'),
                  'include_genres': [jazz_family], 'avoid_genres': [rock_family]}
    excluded = [subjects[2]['key']]
    previous = None
    if entry == 'retained-comfort':
        pool_composition.library(store).prepare(now, parameters)
        previous = store.recommendations.clicked_pool('home_pool:comfort')
        assert previous and len(library_pool_inputs.pick(store, now, parameters, excluded)) >= 4
        # Calculate against metadata that no longer matches Jazz. Restore it
        # after calculation so the previous list is usable again at completion.
        for track in entries[:20]:
            store.tracks.set_track_genre(track, 'Rock')
    if empty:
        store.rec_proposals.put_proposals('home_genre_request', {
            'epoch': parameters['epoch'], 'include_genres': parameters['include_genres'],
            'avoid_genres': parameters['avoid_genres']}, now)
    app = create_app(store, dict, now_fn=lambda: now, background_work=False)
    work = app.state.ctx.work
    writer, calculate, finalize = store.conn, library_pool_inputs._calculate, work.coordinator.finalize
    calculations, publications, turns = [], [], []
    run_worker = work.run_worker

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def observed_calculate(reader, *args, **kwargs):
        require_compute_phase()
        rows = calculate(reader, *args, **kwargs)
        if entry == 'retained-comfort' and not calculations:
            assert rows == []
            def restore_genres():
                for track in entries[:20]:
                    store.tracks.set_track_genre(track, 'Jazz')
            work.command(restore_genres)
        calculations.append({'phase': phase('Library calculation'),
            'independent_reader': reader._read_only and reader.conn is not writer, 'tracks': rows})
        return rows

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    def observed_worker(job, target, *args, **kwargs):
        def execute(*values, **options):
            turns.append(phase(str(job)))
            return target(*values, **options)
        return run_worker(job, execute, *args, **kwargs)

    monkeypatch.setattr(library_pool_inputs, '_calculate', observed_calculate)
    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    monkeypatch.setattr(work, 'run_worker', observed_worker)
    with TestClient(app, base_url='http://localhost') as http:
        response = http.post('/home/library-pool', data={**parameters,
            'exclude_keys': json.dumps(excluded)})
        assert response.status_code == 200, response.text
        job = app.state.ctx.jobs.latest('library_pool', parameters)
        assert job is not None
        assert work.wait(10), 'The requested Library pool did not finish'
        status = http.get(f'/home/library-pool/{job.id}')
        saved = store.recommendations.clicked_pool('home_pool:' + lane)
        errors = [(row.getMessage(), ''.join(traceback.format_exception(*row.exc_info)))
                  for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('entry_point', 'POST /home/library-pool -> registered library_pool worker -> GET status')
        record_property('controlled_lower_model_cutoffs', [1990, 2010] if entry == 'temporal' else None)
        record_property('job', {'id': job.id, 'done': job.done, 'error': job.error,
                               'outcome': job.outcome, 'parameters': job.parameters})
        record_property('status_http', status.status_code)
        record_property('calculation', calculations)
        record_property('worker_turns', turns)
        record_property('explicit_publications', publications)
        record_property('saved_clicked_pool', saved)
        record_property('worker_exceptions', errors)
        if empty:
            record_property('empty_status_fragment', status.text)
        assert status.status_code == 200, status.text
        assert job.done and job.error is None, (job.error, errors)
        assert calculations and all(row['phase'][1:3] == (1, True)
                                    and row['independent_reader'] for row in calculations)
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert all(row[1:3] == (0, True) for row in publications)
        assert not errors, errors
        if empty:
            assert calculations[0]['tracks'] == [] and saved == previous
            assert job.result == {'empty': True}
            assert 'Not enough matching songs in your library.' in status.text
            assert 'hx-trigger="every 2s"' not in status.text
            board = http.get('/home/cards')
            record_property('empty_board_fragment', board.text)
            assert board.status_code == 200
            comfort = re.search(r'<section\b[^>]*id="gen-comfort".*?</section>', board.text, re.S)
            assert comfort and 'Not enough matching songs in your library.' in comfort[0], board.text
            assert 'hx-trigger="every 2s"' not in comfort[0]
            assert 'data-tracks=' not in comfort[0]
            reopened = Store.open_current(store._db_path)
            try:
                assert reopened.recommendations.clicked_pool('home_pool:comfort') == previous
            finally:
                reopened.conn.close()
            if previous:
                assert len(library_pool_inputs.pick(store, now, parameters, excluded)) >= 4
                retry = http.post('/home/library-pool', data={**parameters,
                    'exclude_keys': json.dumps(excluded)})
                assert retry.status_code == 200 and work.wait(10)
                retry_job = app.state.ctx.jobs.latest('library_pool', parameters)
                assert retry_job is not job and retry_job.done and retry_job.error is None
                assert retry_job.result == {'empty': False}
                completed = http.get(f'/home/library-pool/{retry_job.id}')
                assert completed.status_code == 200 and 'data-tracks=' in completed.text
                assert 'Not enough matching songs in your library.' not in completed.text
                record_property('retry_job_result', retry_job.result)
                record_property('retry_status_fragment', completed.text)
            return
        match = re.search(r"data-tracks='([^']*)'", status.text)
        assert match, status.text
        offered = json.loads(html.unescape(match[1]))
        record_property('offered_recordings', offered)
        assert len(offered) >= 4
        by_key = {row['key']: row for row in subjects}
        assert all(row['key'] in by_key and by_key[row['key']]['genre'] == 'Jazz'
                   and row['key'] not in excluded for row in offered)
        assert outside_key not in {row['key'] for row in offered}
        if entry == 'temporal':
            assert all(by_key[row['key']]['year'] == 1970 for row in offered)
        assert saved and saved['parameters'] == parameters
        dismissed = offered[0]['key']
        store.rec_model.record_feedback('for_you', dismissed, 'dismiss', now=now)
        filtered = http.get(f'/home/library-pool/{job.id}')
        match = re.search(r"data-tracks='([^']*)'", filtered.text)
        assert filtered.status_code == 200 and match, filtered.text
        after = json.loads(html.unescape(match[1]))
        assert after and dismissed not in {row['key'] for row in after}
        assert store.recommendations.clicked_pool('home_pool:' + lane) == saved
        record_property('after_live_dismissal', after)
        reopened = Store.open_current(store._db_path)
        try:
            assert reopened.recommendations.clicked_pool('home_pool:' + lane) == saved
            record_property('reopened_clicked_pool_exact', True)
        finally:
            reopened.conn.close()
