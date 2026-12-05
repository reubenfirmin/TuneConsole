"""Provider chart counts the same canonical Library scope as its coverage chart."""

from time import time


def test_provider_chart_matches_the_library_coverage_scope(store):
    library_key = 'saved song|saved artist'
    store.tracks.upsert_track('saved-video', 'Saved song', 'Saved artist', None, 200)
    discovery_key = store.discovery.upsert_discovered_track(
        'found song|found artist', 'found-video', 'Found song', 'Found artist',
        None, None, None, None, 'radio:seed', time())
    for key in (library_key, discovery_key):
        store.enrichment_state.record_enrichment_attempt(key, 'deezer', {}, now=time())

    deezer = next(row for row in store.enrichment_reports.provider_outcomes()['providers']
                  if row['provider'] == 'deezer')
    assert store.enrichment_reports.scope_coverage()['library']['total'] == 1
    assert deezer['checked'] == 1
