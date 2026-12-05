"""Compare the owner's named source using real saved external provider years.

The YouTube year is the captured #2053 response, replayed without a network call.
All writes belong to a managed private actual-library snapshot.
"""
from contextlib import closing
import json
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.test_waterfall import FakeProv, _cfg, _run
from yt_playlist.core.store import Store


def test_named_source_year_participates_in_actual_conflict():
    report = {'youtube_response': 'Captured #2053 exact release year; controlled replay'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        track = store.tracks.catalog_subject(292)
        assert track['video_id'] == 'bxNGns5bdEw'
        before = store.tracks.get_track_enrichment(track['id'])
        assert before[1] == '2000'
        saved = store.enrichment_state.enrichment_provider_state(
            track['recording_id'], include_previous=True, entry_id=track['id'])
        years = {provider: saved[provider]['fields']['year']
                 for provider in ('musicbrainz', 'discogs', 'deezer')}
        assert years == {'musicbrainz': '2000', 'discogs': '2000', 'deezer': '2001'}
        store.tracks.retain_youtube_year(track['id'], track['video_id'], '2001',
            album_browse_id='MPREb_GZ1yeBMPTow', source_path='get_album.year', now=1800000000.)
        providers = [FakeProv(name, {track['title']: {'year': value}}) for name, value in years.items()]
        _run(store, [track], providers, _cfg(*[(name, True) for name in years]), include_artwork=False)
        detail = store.enrichment_reports.enrichment_conflict_detail(track['id'], 'year')
        assert {(item['provider'], item['value']) for item in detail['candidates']} >= {
            *years.items(), ('youtube', '2001')}
        assert store.tracks.get_track_enrichment(track['id']) == before
        started = perf_counter()
        subjects = store.enrichment.repository.youtube_year_subjects()
        report['source_query_seconds'] = perf_counter() - started
        assert {'entry_id': track['id'], 'recording_id': track['recording_id']} in subjects
        report.update(track=track, before=before, saved_years=years, conflict=detail,
                      youtube_subject_count=len(subjects))
        assert store.enrichment.resolve_enrichment_candidate(track['id'], 'year', '2001')
        report['selected_after_resolution'] = store.tracks.get_track_enrichment(track['id'])
        assert report['selected_after_resolution'][1] == '2001'
        report_file('/tmp/tuneconsole-root-2053-year-conflicts-actual.json').write_text(
            json.dumps(report, indent=2, default=str))
