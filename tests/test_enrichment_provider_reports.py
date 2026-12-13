"""Provider rates use real retained answers and current metadata provenance."""
import pytest
import json

from tests.store_fixture_support import bounded_consumer_schema, file_consumer_store as store
from tests.enrichment_support import complete_entries
from yt_playlist.core.metadata_contract import ALTERNATIVE_SECONDS
from yt_playlist.repos import metadata_runtime


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('rock', 'Rock'), ('pop', 'Pop'))) as schema:
        yield schema


@pytest.fixture(params=['evidence', 'runtime'])
def provider_store(store, request, monkeypatch):
    if request.param == 'runtime':
        with store.conn:
            metadata_runtime.activate(store.conn)
    monkeypatch.setattr(store.enrichment_reports, 'now_fn', lambda: 1_000_000.)
    return store


def _result(store, entry, provider, fields, *, apply=False, at=999_900., retry=False):
    track = store.tracks.catalog_subject(entry)
    if apply:
        store.enrichment.apply_provider_fields(entry, provider, fields, now=at)
    store.enrichment_state.record_enrichment_attempt(track['identity_key'], provider, fields,
                                                     video_id=track['video_id'], now=at, retry=retry)


def test_rates_use_library_recordings_once_and_exclude_discovery_and_retries(provider_store):
    store = provider_store
    first = store.tracks.upsert_track('first', 'First', 'Artist')
    other_video = store.tracks.upsert_track('alternate', 'Another video', 'Artist')
    recording = store.tracks.catalog_subject(first)['recording_id']
    store.tracks.associate_youtube_item('alternate', recording, source='fixture',
                                      evidence={'verified': True}, now=1)
    assert store.tracks.catalog_subject(other_video)['recording_id'] == recording
    second = store.tracks.upsert_track('second', 'Second', 'Artist')
    store.discovery.upsert_discovered_track('discovery|artist', 'discovery', 'Discovery', 'Artist',
                                            None, None, None, None, 'radio:seed', 1.)
    discovered = store.tracks.track_ids_for_videos(['discovery'])['discovery']
    outside = store.tracks.upsert_track('outside', 'Outside', 'Artist')
    assert store.tracks.remove_song_library_membership('outside')
    old = store.tracks.upsert_track('old', 'Old', 'Artist')
    retry = store.tracks.upsert_track('retry', 'Retry', 'Artist')

    _result(store, first, 'musicbrainz', {'genre': 'Rock', 'bpm': 120}, apply=True)
    store.metadata_choices.select(first, 'genre', 'Rock', 'musicbrainz')
    _result(store, first, 'discogs', {'genre': 'Rock'})
    _result(store, second, 'musicbrainz', {})
    _result(store, discovered, 'musicbrainz', {'genre': 'Pop'})
    _result(store, outside, 'musicbrainz', {'genre': 'Pop'})
    _result(store, old, 'musicbrainz', {'genre': 'Rock'}, at=1_000_000 - ALTERNATIVE_SECONDS - 1)
    _result(store, retry, 'musicbrainz', {}, retry=True)

    rows = {row['provider']: row for row in store.enrichment_reports.provider_outcomes()['providers']}
    assert [(rows[p]['checked'], rows[p]['offered'], rows[p]['used'], rows[p]['win_pct'])
            for p in ('musicbrainz', 'discogs')] == [(3, 2, 2, 100.), (1, 1, 0, 0.)]
    assert rows['musicbrainz']['offer_pct'] == 66.7

    # An explicit choice of the same genre stops crediting the provider even
    # when another video of that recording remains present.
    store.metadata_choices.choose(first, 'genre', 'Rock')
    rows = {row['provider']: row for row in store.enrichment_reports.provider_outcomes()['providers']}
    assert rows['musicbrainz']['used'] == 1
    assert rows['musicbrainz']['win_pct'] == 100
    assert 'manual' not in rows
    assert store.enrichment_reports.provider_outcomes()['accounting']['manual'] == 1


def test_no_match_replaces_offer_but_preserves_the_saved_genre_source(provider_store):
    store = provider_store
    entry = store.tracks.upsert_track('changed', 'Changed', 'Artist')
    _result(store, entry, 'deezer', {'genre': 'Rock'})
    store.metadata_choices.select(entry, 'genre', 'Rock', 'deezer')
    assert store.enrichment_reports.provider_outcomes()['providers'][0]['used'] == 1
    _result(store, entry, 'deezer', {}, at=999_950.)
    row, = store.enrichment_reports.provider_outcomes()['providers']
    assert (row['checked'], row['offered'], row['used'], row['offer_pct'], row['win_pct']) == (1, 0, 1, 0., 100.)


def test_manual_choice_of_the_same_value_is_not_a_provider_win(provider_store):
    store = provider_store
    entry = store.tracks.upsert_track('manual', 'Manual', 'Artist')
    _result(store, entry, 'deezer', {'genre': 'Rock'})
    store.metadata_choices.select(entry, 'genre', 'Rock', 'deezer')
    assert store.enrichment_reports.provider_outcomes()['providers'][0]['used'] == 1
    store.metadata_choices.choose(entry, 'genre', 'Rock')
    rows = {row['provider']: row for row in store.enrichment_reports.provider_outcomes()['providers']}
    assert rows['deezer']['used'] == 0
    assert 'manual' not in rows
    assert store.enrichment_reports.provider_outcomes()['accounting']['manual'] == 1


def test_two_recordings_with_the_same_genre_each_count_once(provider_store):
    store = provider_store
    first = store.tracks.upsert_track('year-a', 'Year A', 'Artist')
    second = store.tracks.upsert_track('year-b', 'Year B', 'Artist')
    for entry in (first, second):
        _result(store, entry, 'deezer', {'genre': 'Rock'})
        store.metadata_choices.select(entry, 'genre', 'Rock', 'deezer')
    assert store.enrichment_reports.provider_outcomes()['providers'][0]['used'] == 2
    assert store.enrichment_reports.provider_outcomes()['providers'][0]['used'] == 2


def test_genre_ledger_is_not_limited_to_answer_retention(provider_store, monkeypatch):
    store = provider_store
    entry = store.tracks.upsert_track('expiry', 'Expiry', 'Artist')
    _result(store, entry, 'deezer', {'genre': 'Rock'})
    store.metadata_choices.select(entry, 'genre', 'Rock', 'deezer')
    assert store.enrichment_reports.provider_outcomes()['providers'][0]['used'] == 1
    monkeypatch.setattr(store.enrichment_reports, 'now_fn', lambda: 1_000_000. + ALTERNATIVE_SECONDS)
    assert store.enrichment_reports.provider_outcomes()['providers'][0]['used'] == 1


def test_retained_genres_remain_coverage_but_are_not_current_run_wins(provider_store):
    store = provider_store
    entries = [store.tracks.upsert_track(f'ledger-{n}', f'Ledger {n}', 'Artist') for n in range(5)]
    for entry in entries[:3]:
        _result(store, entry, 'deezer', {'genre': 'Rock'}, apply=True,
                at=1_000_000 - ALTERNATIVE_SECONDS - 1)
    store.metadata_choices.choose(entries[1], 'genre', 'Rock')
    # An unchanged genre from a previous run must still appear in this run's
    # coverage and source ledger. A first pass in this run is not a refresh.
    complete_entries(store, entries[:4], now=10.)
    store.enrichment_queue.finish_run()
    complete_entries(store, [*entries[:2], entries[3], entries[4]], now=20.)
    report = store.enrichment_reports.provider_outcomes()
    rows = {row['provider']: row for row in report['providers']}
    assert report['run_id']
    assert report['total'] == store.enrichment_reports.scope_coverage()['library']['genre'] == 3
    assert report['run_total'] == store.enrichment_reports.current_run_coverage(report['run_id'])['genre'] == 2
    assert (rows['deezer']['used'], rows['deezer']['run_used'], rows['deezer']['win_pct']) == (2, 0, 100)
    assert report['run_wins'] == 0
    assert report['run_accounting'] == {'provider': 0, 'manual': 1, 'retained': 1}
    assert 'manual' not in rows
    store.enrichment_queue.finish_run()
    report = store.enrichment_reports.provider_outcomes()
    assert report['run_id'] is None and report['wins'] == 2 and report['total'] == 3


def test_run_results_survive_expiry_retry_and_report_recreation(provider_store, monkeypatch):
    store = provider_store
    entry = store.tracks.upsert_track('run-result', 'Song', 'Artist')
    complete_entries(store, [entry], now=10.)
    store.enrichment_queue.finish_run()
    _result(store, entry, 'deezer', {'genre': 'Rock'}, apply=True, at=20.)
    complete_entries(store, [entry], now=21.)
    report = store.enrichment_reports.provider_outcomes()
    assert report['run_wins'] == 1 and report['has_prior']
    row, = report['providers']
    assert (row['run_checked'], row['run_offered'], row['run_used'], row['run_win_pct']) == (1, 1, 1, 100.)
    _result(store, entry, 'deezer', {}, at=22., retry=True)
    store.enrichment_state.expire_provider_alternatives(22. + ALTERNATIVE_SECONDS)
    from yt_playlist.controllers.enrichment_reports import EnrichmentReports
    report = EnrichmentReports(store.enrichment_reports.repository,
        lambda *a, **kw: pytest.fail('Persisted outcome must not read expired answer files')).provider_outcomes()
    assert report['run_wins'] == 1
    assert report['providers'][0]['offered'] == 1


def test_current_run_requires_the_selected_provider_and_its_returned_genre(provider_store):
    store = provider_store
    entries = [store.tracks.upsert_track(f'run-{n}', f'Song {n}', 'Artist') for n in range(4)]
    for entry in entries:
        _result(store, entry, 'deezer', {'genre': 'Rock'}, apply=True, at=5.)
    complete_entries(store, entries, now=10.)
    store.enrichment_queue.finish_run()
    for entry, fields in zip(entries, ({}, {'genre': 'Pop'}, {'genre': 'Rock'}, {'genre': 'Rock'})):
        _result(store, entry, 'deezer', fields, at=20.)
    # Retaining an older provider selection must not credit its different new answer.
    store.metadata_choices.select(entries[1], 'genre', 'Rock', 'deezer', now=20.5)
    store.metadata_choices.choose(entries[3], 'genre', 'Rock')
    complete_entries(store, entries, now=21.)
    report = store.enrichment_reports.provider_outcomes()
    row, = report['providers']
    assert (row['run_checked'], row['run_offered'], row['run_used']) == (4, 3, 1)
    assert report['run_accounting'] == {'provider': 1, 'manual': 1, 'retained': 2}
    assert report['run_total'] == 4 and report['run_wins'] == 1


def test_older_result_summaries_resume_and_survive_answer_cleanup(provider_store, monkeypatch):
    store = provider_store
    entry = store.tracks.upsert_track('pre-summary', 'Song', 'Artist')
    complete_entries(store, [entry], now=10.)
    store.enrichment_queue.finish_run()
    _result(store, entry, 'deezer', {'genre': 'Rock'}, apply=True, at=20.)
    complete_entries(store, [entry], now=21.)
    with store.conn.atomic():
        store.conn.execute('DELETE FROM enrichment_provider_outcomes')
    report = store.enrichment_reports.provider_outcomes()
    assert report['run_wins'] == 1
    saved = [
        (row[0], bool(row[1]), row[2])
        for row in store.conn.execute(
            'SELECT completed_at,found,offered_genre FROM enrichment_provider_outcomes ORDER BY position'
        )
    ]
    assert saved == [(20., True, 'Rock')]
    store.enrichment_state.expire_provider_alternatives(22. + ALTERNATIVE_SECONDS)
    monkeypatch.setattr(store.enrichment_reports, 'read_document',
                        lambda *a, **kw: pytest.fail('Prepared summary should not reread answer files'))
    assert store.enrichment_reports.provider_outcomes()['run_wins'] == 1


@pytest.mark.parametrize(('provider', 'fields'), [
    ('deezer', {'art': 'https://example.test/cover.jpg'}),
    ('musicbrainz', {'artist_credits': [{'name': 'Singer', 'id': 'singer'}]}),
    ('discogs', {'year': '2000'}),
    ('acousticbrainz', {'bpm': 120}),
])
def test_genre_chart_excludes_other_fields_in_both_periods(provider_store, provider, fields):
    store = provider_store
    entry = store.tracks.upsert_track('metadata-only', 'Song', 'Singer')
    complete_entries(store, [entry], now=10.)
    store.enrichment_queue.finish_run()
    _result(store, entry, provider, fields, apply=True, at=20.)
    complete_entries(store, [entry], now=21.)
    row, = store.enrichment_reports.provider_outcomes()['providers']
    assert (row['checked'], row['offered'], row['used'], row['offer_pct']) == (1, 0, 0, 0.)
    assert (row['run_checked'], row['run_offered'], row['run_used'], row['run_offer_pct']) == (1, 0, 0, 0.)
    # Reporting must not change the general success used by provider scheduling.
    saved = store.conn.execute('SELECT status FROM enrichment_provider_state WHERE provider=?',
                               (provider,)).fetchone()
    assert saved['status'] == 'found'
    outcomes = [
        (row[0], bool(row[1]), row[2])
        for row in store.conn.execute(
            'SELECT completed_at,found,offered_genre FROM enrichment_provider_outcomes '
            'WHERE provider=? ORDER BY position',
            (provider,),
        )
    ]
    assert outcomes == [(20., True, None)]

    # A later answer with a genre changes All, not the completed run's result.
    _result(store, entry, provider, {**fields, 'genre': 'Rock'}, at=30.)
    store.enrichment_state.expire_provider_alternatives(31. + ALTERNATIVE_SECONDS)
    from yt_playlist.controllers.enrichment_reports import EnrichmentReports
    row, = EnrichmentReports(store.enrichment_reports.repository,
        lambda *a, **kw: pytest.fail('Saved genre counts must not reread expired files')).provider_outcomes()['providers']
    assert (row['checked'], row['offered'], row['offer_pct']) == (1, 1, 100.)
    assert (row['run_checked'], row['run_offered'], row['run_offer_pct']) == (1, 0, 0.)


def test_report_facts_keep_the_wikidata_id_prerequisite(provider_store):
    store = provider_store
    identified = store.tracks.upsert_track('identified', 'Identified', 'Artist')
    store.tracks.upsert_track('unidentified', 'Unidentified', 'Artist')
    store.metadata_choices.select(identified, 'mb_recording_id',
                                  'e0218f3e-993a-4f4e-ae3e-626330dea13d', 'musicbrainz')
    facts = store.enrichment_reports.repository.provider_outcome_facts()
    by_recording = {track['recording_id']: track['mb_recording_id']
                    for track in facts['tracks'].values()}
    assert len(by_recording) == 2
    assert sorted(bool(value) for value in by_recording.values()) == [False, True]
