"""Track Info traces used values independently of later or other-release offers."""
import pytest

from tests.test_track_web import (songs, store, detail_routes, _pristine_current_schema,
                                  native_sql_calls, without_query_timing, without_metadata_providers)  # noqa: F401
from tests.metadata_provenance_support import provider_result
from yt_playlist.repos.metadata_observations import MetadataObservation


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing', 'without_metadata_providers')
MBID = '27b481a7-0d7d-45ee-a8ff-d03a778e40ea'
RELEASE = '3d0661a5-b8a4-4045-9aa9-566812b8bc78'


def rows(songs):
    response = songs['http'].get('/track/owned-song')
    assert response.status_code == 200
    assert response.text.index('Metadata sources') < response.text.index('id="track-variants"')
    return {row['field']: row for row in response.context['metadata_sources']}, response


def test_selected_year_and_all_providers_values_are_visible_without_provider_requests(songs, monkeypatch):
    store = songs['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    provider_result(store, entry, 'musicbrainz', {'year': '2001', 'mb_recording_id': MBID,
                    'mb_release_ids': [RELEASE], 'genre': 'Electronic'}, now=10)
    provider_result(store, entry, 'deezer', {'year': '1997', 'bpm': 126.8, 'label': 'Daft Life'}, now=11)
    provider_result(store, entry, 'itunes', {'year': '1997', 'genre': 'Dance'}, now=12)
    store.metadata_choices.select_fields(entry, {'mb_year': '2001', 'genre': 'Electronic'}, 'musicbrainz', now=10)
    monkeypatch.setattr(songs['main'], 'get_song', lambda *_: pytest.fail('Page must use saved metadata'))
    changes = store.conn.total_changes
    result, response = rows(songs)
    year = result['mb_year']
    assert year['text'] == '2001' and year['selected']['provider'] == 'MusicBrainz'
    assert {(offer['text'], offer['provider']) for offer in year['alternatives']} == {
        ('2001', 'MusicBrainz'), ('1997', 'Deezer'), ('1997', 'iTunes')}
    mb = next(offer for offer in year['alternatives'] if offer['provider'] == 'MusicBrainz')
    assert {link['url'] for link in mb['links']} == {
        f'https://musicbrainz.org/recording/{MBID}', f'https://musicbrainz.org/release/{RELEASE}'}
    assert result['label']['alternatives'][0]['text'] == 'Daft Life'
    assert 'Dance' in response.text and store.conn.total_changes == changes


def test_new_report_does_not_relabel_selected_old_value_and_overrides_are_explicit(songs):
    store = songs['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    provider_result(store, entry, 'musicbrainz', {'year': '2001'}, now=10)
    store.metadata_choices.select(entry, 'mb_year', '2001', 'musicbrainz', now=10)
    provider_result(store, entry, 'musicbrainz', {'year': '2003'}, now=20, run_id='second')
    result, _ = rows(songs)
    assert result['mb_year']['text'] == '2001'
    assert '1970' in result['mb_year']['selected']['at']
    assert {offer['text'] for offer in result['mb_year']['alternatives']} == {'2001', '2003'}
    store.metadata_choices.choose(entry, 'mb_year', '1995', now=30)
    result, _ = rows(songs)
    assert result['mb_year']['text'] == '1995'
    assert result['mb_year']['selected']['provider'] == 'Your edit'
    assert {offer['text'] for offer in result['mb_year']['alternatives']} == {'2001', '2003'}
    store.metadata_choices.choose(entry, 'mb_year', withdraw=True, now=40)
    assert rows(songs)[0]['mb_year']['selected']['provider'] == 'MusicBrainz'


def test_mismatched_recording_receipt_cannot_supply_tags_or_historical_values(songs, monkeypatch):
    store = songs['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    provider_result(store, entry, 'musicbrainz', {'year': '2001', 'genre': 'Electronic'}, now=10)
    store.metadata_choices.select(entry, 'mb_year', '2001', 'musicbrainz', now=10)
    from yt_playlist.controllers.enrichment_reports import EnrichmentReports
    original = EnrichmentReports.track_metadata_provenance

    def mismatched_report(self, track):
        read_document = self.read_document

        def read(kind, *args, **kwargs):
            data = read_document(kind, *args, **kwargs)
            if kind == 'alternatives' and data:
                return {**data, 'recording_id': track['recording_id'] + 1000,
                        'genre_tags': ['Another recording'],
                        'history': [['bpm', 199, None, 5]]}
            return data

        self.read_document = read
        return original(self, track)

    monkeypatch.setattr(EnrichmentReports, 'track_metadata_provenance', mismatched_report)
    result, response = rows(songs)
    assert result['mb_year']['text'] == '2001'
    assert result['mb_year']['selected']['provider'] == 'MusicBrainz'
    assert result['mb_year']['alternatives'] == []
    assert 'bpm' not in result
    assert 'Another recording' not in response.text


def test_release_values_and_native_year_follow_the_source_that_supplied_each_field(songs):
    store = songs['store']
    recording = store.tracks.recording_for_source('owned-song')
    first = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    second = store.tracks.upsert_track('other-video', 'Owned Song', 'Artist & Friends', 'Reissue', 200)
    store.tracks.associate_youtube_item('other-video', recording, source='test', evidence={'verified': True},
                                      now=1, same_recording=True)
    provider_result(store, first, 'musicbrainz', {'year': '1997', 'bpm': 120}, now=10)
    provider_result(store, second, 'musicbrainz', {'year': '2001', 'bpm': 121}, now=20, run_id='second')
    store.metadata_choices.select(first, 'mb_year', '1997', 'musicbrainz', now=10)
    store.enrichment_state.record_metadata_observations(second, 'youtube', [MetadataObservation(
        'year', '2002', 'release', 'other-release', 'reported')], run_id='native-year', now=25)
    result, _ = rows(songs)
    assert result['mb_year']['text'] == '1997'
    assert {offer['text'] for offer in result['mb_year']['alternatives']} == {'1997'}
    assert {offer['text'] for offer in result['bpm']['alternatives']} == {'120 BPM', '121 BPM'}
    # A missing year falls back to the second source; provenance must follow it.
    store.metadata_choices.select(first, 'mb_year', None, 'youtube', now=30)
    store.metadata_choices.select(second, 'mb_year', '2001', 'musicbrainz', now=20)
    result, _ = rows(songs)
    assert result['mb_year']['text'] == '2001'
    assert {offer['text'] for offer in result['mb_year']['alternatives']} == {'2001', '2002'}


def test_recording_override_from_another_source_and_unknown_attribution(songs):
    store = songs['store']
    recording = store.tracks.recording_for_source('owned-song')
    second = store.tracks.upsert_track('other-video', 'Owned Song', 'Artist & Friends')
    store.tracks.associate_youtube_item('other-video', recording, source='test', evidence={'verified': True},
                                      now=1, same_recording=True)
    store.metadata_choices.choose(second, 'title', 'My title', now=20)
    result, _ = rows(songs)
    assert result['title']['text'] == 'My title'
    assert result['title']['selected']['provider'] == 'Your edit'
    assert result['title']['selected']['identity'].startswith('Choice ')
    store.metadata_choices.choose(second, 'title', withdraw=True, now=30)
    result, _ = rows(songs)
    assert result['title']['text'] == 'Owned Song'
    assert result['title']['selected']['provider'] != 'Your edit'


def test_native_partial_evidence_keeps_field_timestamp_and_missing_provider_answer(songs):
    store = songs['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    def capture(observations, run, at):
        store.enrichment_state.record_metadata_observations(entry, 'acousticbrainz', observations,
                                                          run_id=run, now=at)
    capture([MetadataObservation('bpm', 120, 'recording', MBID, 'measurement', unit='beats_per_minute')], 'one', 1700000000)
    capture([MetadataObservation('danceability', .5, 'recording', MBID, 'prediction', unit='classifier_probability')], 'two', 1700086400)
    result, _ = rows(songs)
    assert result['bpm']['text'] == '—'
    assert result['bpm']['selected']['provider'] == 'Unknown'
    assert result['bpm']['alternatives'][0]['text'] == '120 BPM'
    assert result['danceability']['alternatives'][0]['text'] == '50%'
    assert result['bpm']['alternatives'][0]['links'][0]['url'].endswith(MBID)
    assert result['bpm']['alternatives'][0]['at'].startswith('14 Nov 2023')
    assert result['danceability']['alternatives'][0]['at'].startswith('15 Nov 2023')


def test_missing_report_keeps_selected_lineage_and_never_guesses_provider_links(songs, monkeypatch):
    store = songs['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    store.metadata_choices.select(entry, 'mb_year', '2001', 'musicbrainz', now=10)
    provider_result(store, entry, 'musicbrainz', {'year': '2001', 'mb_recording_id': MBID}, now=10)
    from yt_playlist.controllers.enrichment_reports import EnrichmentReports
    original = EnrichmentReports.track_metadata_provenance
    def missing_reports(self, track):
        self.read_document = lambda *_, **__: None
        return original(self, track)
    monkeypatch.setattr(EnrichmentReports, 'track_metadata_provenance', missing_reports)
    result, _ = rows(songs)
    assert result['mb_year']['text'] == '2001'
    assert result['mb_year']['selected']['provider'] == 'MusicBrainz'
    assert result['mb_year']['selected']['identity'].startswith('Selection ')
    assert result['mb_year']['alternatives'] == []
    assert result['mb_year']['selected']['links'] == []


def test_local_tags_and_youtube_source_share_one_page_without_borrowing_release_values(songs, tmp_path):
    store = songs['store']
    row = {'root': str(tmp_path), 'file': 'tagged.mp3', 'revision': [1, 1],
           'title': 'Owned Song', 'artist': 'Artist & Friends', 'album': 'Tagged edition',
           'original_tags': {'container': {'date': '1985'}}, 'duration': 180, 'tagged': True}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                     'files': {'local-song': row}}, 10)
    local = store.conn.execute("SELECT id,recording_id FROM track_sources WHERE local_id='local-song'").fetchone()
    store.tracks.associate_youtube_item('owned-song', local['recording_id'], source='test',
                                      evidence={'verified': True}, now=20, same_recording=True)
    result, response = rows(songs)
    assert result['mb_year']['text'] == '1985'
    assert result['mb_year']['selected']['provider'] == 'File tags'
    assert result['mb_year']['selected']['identity'] == 'tagged.mp3'
    assert result['album']['text'] == response.context['track']['album']
    assert {row['source_type'] for row in response.context['variant_tracks']} == {'youtube', 'local'}
