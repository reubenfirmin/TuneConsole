"""Track Info traces used values independently of later or other-release offers."""
from datetime import datetime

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
    alternative, = year['alternatives']
    assert alternative['text'] == '1997'
    assert {source['provider'] for source in alternative['sources']} == {'Deezer', 'iTunes'}
    assert {link['url'] for link in year['selected']['links']} == {
        f'https://musicbrainz.org/recording/{MBID}', f'https://musicbrainz.org/release/{RELEASE}'}
    assert result['label']['alternatives'][0]['text'] == 'Daft Life'
    assert 'Dance' in response.text and store.conn.total_changes == changes


def test_agreeing_reports_keep_dates_and_precise_values_without_repeating_selections(songs):
    store = songs['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    fields = {'bpm': 104.887, 'music_key': 'D#', 'music_scale': 'minor', 'danceability': .9024}
    store.metadata_choices.select_fields(entry, fields, 'acousticbrainz', now=100)
    provider_result(store, entry, 'acousticbrainz', {**fields, 'mb_recording_id': MBID}, now=200)
    provider_result(store, entry, 'deezer', {'bpm': 104.9}, now=300)
    provider_result(store, entry, 'itunes', {'bpm': 104.887}, now=400)
    result, response = rows(songs)
    tempo = result['bpm']
    assert (tempo['text'], tempo['precise']) == ('105 BPM', '104.887 BPM')
    assert tempo['selected']['at'] == datetime.fromtimestamp(100).strftime('%d %b %Y, %H:%M')
    assert tempo['selected']['reported'] == [datetime.fromtimestamp(200).strftime('%d %b %Y, %H:%M')]
    assert [source['provider'] for source in tempo['agreeing']] == ['iTunes']
    other, = tempo['alternatives']
    assert other['precise'] == '104.9 BPM' and other['sources'][0]['provider'] == 'Deezer'
    assert result['danceability']['text'] == '90%' and result['danceability']['precise'] == '90.24%'
    assert result['music_key']['scale']['text'] == 'minor'
    assert 'D# minor' in response.text
    assert 'Selection ' not in response.text.split('id="track-metadata-sources"')[1].split('</table>')[0]


def test_year_without_matching_report_keeps_recording_link_separate(songs):
    store = songs['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    store.metadata_choices.select(entry, 'mb_year', '1994', 'musicbrainz', now=100)
    store.metadata_choices.select(entry, 'mb_recording_id', MBID, 'musicbrainz', now=200)
    provider_result(store, entry, 'musicbrainz', {'mb_recording_id': MBID, 'mb_release_ids': [RELEASE]}, now=300)
    result, _ = rows(songs)
    assert result['mb_year']['selected']['links'] == []
    recording = result['mb_recording_id']
    assert recording['url'] == f'https://musicbrainz.org/recording/{MBID}'
    assert recording['alternatives'] == []
    assert any(link['url'].endswith(RELEASE) for link in recording['selected']['links'])


def test_new_report_does_not_relabel_selected_old_value_and_overrides_are_explicit(songs):
    store = songs['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    provider_result(store, entry, 'musicbrainz', {'year': '2001'}, now=10)
    store.metadata_choices.select(entry, 'mb_year', '2001', 'musicbrainz', now=10)
    provider_result(store, entry, 'musicbrainz', {'year': '2003'}, now=20, run_id='second')
    result, _ = rows(songs)
    assert result['mb_year']['text'] == '2001'
    assert result['mb_year']['selected']['at'] == datetime.fromtimestamp(10).strftime('%d %b %Y, %H:%M')
    assert {offer['text'] for offer in result['mb_year']['alternatives']} == {'2003'}
    store.metadata_choices.choose(entry, 'mb_year', '1995', now=30)
    result, response = rows(songs)
    assert result['mb_year']['text'] == '1995'
    assert result['mb_year']['selected']['provider'] == 'Your edit'
    assert {offer['text'] for offer in result['mb_year']['alternatives']} == {'2001', '2003'}
    assert 'Earlier report' in response.text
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
    assert result['mb_year']['alternatives'] == []
    assert {offer['text'] for offer in result['bpm']['alternatives']} == {'120 BPM', '121 BPM'}
    # A missing year falls back to the second source; provenance must follow it.
    store.metadata_choices.select(first, 'mb_year', None, 'youtube', now=30)
    store.metadata_choices.select(second, 'mb_year', '2001', 'musicbrainz', now=20)
    result, _ = rows(songs)
    assert result['mb_year']['text'] == '2001'
    assert {offer['text'] for offer in result['mb_year']['alternatives']} == {'2002'}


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
    assert result['title']['selected']['at'] == datetime.fromtimestamp(20).strftime('%d %b %Y, %H:%M')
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
    bpm = result['bpm']['alternatives'][0]['sources'][0]
    dance = result['danceability']['alternatives'][0]['sources'][0]
    assert bpm['links'][0]['url'].endswith(MBID)
    assert bpm['at'] == datetime.fromtimestamp(1700000000).strftime('%d %b %Y, %H:%M')
    assert dance['at'] == datetime.fromtimestamp(1700086400).strftime('%d %b %Y, %H:%M')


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
    assert result['mb_year']['selected']['at'] == datetime.fromtimestamp(10).strftime('%d %b %Y, %H:%M')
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
    assert result['mb_year']['selected']['filename'] == 'tagged.mp3'
    assert 'tagged.mp3' in response.text
    assert result['album']['text'] == response.context['track']['album']
    assert {row['source_type'] for row in response.context['variant_tracks']} == {'youtube', 'local'}
