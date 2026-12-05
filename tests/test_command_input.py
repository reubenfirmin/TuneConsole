"""Script-facing facts have one documented representation, without diagnostics."""
import copy

from yt_playlist.core import command_input
from yt_playlist.core.music_api_contract import MusicValue, TrackMetadata


def test_compact_snapshot_keeps_values_sources_and_uncertainty_without_diagnostics():
    raw = TrackMetadata(track_id=7, identity_key='song|artist', title='Song', artist='Artist',
        artist_credits=[{'position': 0, 'artist_id': 4, 'credit': 'Artist', 'source': 'musicbrainz'}],
        genres=[MusicValue(value='Dub', source='user', kind='user')],
        vibes={'relax': MusicValue(value=0, kind='measurement', source='audio_measurement',
                                   unit='fit', model_version='long internal stamp', provenance={'id': 9}),
               'energize': MusicValue(value=.6, kind='estimate', source='artist', support=.4),
               'release': MusicValue()},
        predictions={'relax': MusicValue(value=.2)},
        audio_attributes={'bpm': MusicValue(value=120, source='acousticbrainz', unit='bpm'),
                          'music_key': MusicValue()},
        musical_character={'dimensions': {'intensity': {'value': .4, 'support': .7, 'evidence': [1]},
                                            'tempo': {'value': None, 'support': 0}},
                           'vibes': {'relax': {'fits': .8}}},
        personalized_predictions=[{'purpose': 'ppr', 'rank': 1, 'score': None}],
        playback_sources=[{'source_id': 5, 'source': 'youtube', 'video_id': 'video',
                           'local_id': None, 'available': True, 'preferred': False}],
        source_metadata=[{'source_id': 5, 'source': 'youtube', 'catalog': {'raw': 'row'}, 'local': None}],
        listening={'account_listening_days': 0, 'first_day': None})
    before = raw.model_dump()
    result = command_input.metadata(raw)
    assert raw.model_dump() == before
    assert result['track_id'] == 7
    assert result['artist_credits'][0]['credit'] == 'Artist'
    assert result['genres'] == [{'value': 'Dub', 'kind': 'user', 'source': 'user'}]
    assert result['vibes'] == {
        'relax': {'value': 0, 'kind': 'measurement', 'source': 'audio_measurement', 'unit': 'fit'},
        'energize': {'value': .6, 'kind': 'estimate', 'source': 'artist', 'support': .4}}
    assert result['audio_attributes'] == {'bpm': {'value': 120,
                                                'source': 'acousticbrainz', 'unit': 'bpm'}}
    assert result['character'] == {'intensity': {'value': .4, 'support': .7}}
    assert result['listening'] == []
    assert result['sources'] == [{'source_id': 5, 'type': 'youtube', 'video_id': 'video',
                                  'available': True, 'preferred': False}]
    assert not {'contract_version', 'source_metadata', 'playback_sources', 'predictions',
                'personalized_predictions', 'musical_character'} & result.keys()


def test_identifiers_are_unique_musicbrainz_values_without_diagnostic_rows():
    snapshot = TrackMetadata(track_id=7, identity_key='song|artist', identifiers=[
        {'scheme': 'musicbrainz', 'entity_type': 'recording', 'value': 'second',
         'source': 'musicbrainz', 'status': 'candidate'},
        {'scheme': 'musicbrainz', 'entity_type': 'recording', 'value': 'first',
         'source': 'acousticbrainz', 'status': 'candidate'},
        {'scheme': 'musicbrainz', 'entity_type': 'recording', 'value': 'second',
         'source': 'acousticbrainz', 'status': 'candidate'}])
    assert command_input.metadata(snapshot)['identifiers'] == {
        'scheme': 'musicbrainz', 'values': ['first', 'second']}
    snapshot.identifiers = []
    assert 'identifiers' not in command_input.metadata(snapshot)


def test_feedback_exposes_recording_rating_once_and_preserves_other_exclusions():
    snapshot = TrackMetadata(track_id=7, identity_key='song|artist', feedback=[
        {'kind': 'like', 'surface': 'like', 'created_at': 20},
        {'kind': 'like_grad', 'surface': 'like_grad', 'created_at': 20},
        {'kind': 'rating', 'status': 'LIKE', 'account_id': 3, 'video_id': 'first'},
        {'kind': 'rating', 'status': 'LIKE', 'account_id': 4, 'video_id': 'alternate'},
        {'kind': 'dismiss', 'surface': 'home', 'scope': 'wheelhouse', 'until': 100}])
    assert command_input.metadata(snapshot)['feedback'] == [
        {'kind': 'like', 'surface': 'like', 'created_at': 20},
        {'kind': 'dismiss', 'surface': 'home', 'scope': 'wheelhouse', 'until': 100}]


def test_listening_exposes_all_exact_events_with_recorded_or_unknown_duration():
    events = [{'timestamp': at, 'duration_seconds': None if at % 2 else 42.5, 'internal_id': at}
              for at in range(200)]
    events.append({'timestamp': 199, 'duration_seconds': 12})
    snapshot = TrackMetadata(track_id=7, identity_key='song|artist', listening={
        'account_listening_days': 3, 'first_day': '2026-11-01', 'last_exact_at': 199, 'events': events})
    before = snapshot.model_dump()
    listening = command_input.metadata(snapshot)['listening']
    assert listening == [{'timestamp': item['timestamp'], 'duration_seconds': item['duration_seconds']}
                         for item in events]
    assert len(listening) == 201
    assert snapshot.model_dump() == before


def test_script_vibes_exclude_internal_intensity_channels():
    snapshot = TrackMetadata(track_id=7, identity_key='song|artist',
        vibes={
            'relax': MusicValue(value=0, kind='measurement', source='audio_measurement'),
            'concentrate': MusicValue(value=.4, kind='estimate', source='artist'),
            'cruise': MusicValue(value=.5, kind='estimate', source='genre'),
            'uplift': MusicValue(value=.8, kind='estimate', source='artist_genre'),
            'release': MusicValue(value=.36, kind='measurement', source='audio_measurement'),
            'specialist_force': MusicValue(value=.36, kind='measurement', source='audio_measurement'),
            'energize': MusicValue(value=.62, kind='measurement', source='audio_measurement'),
            'specialist_activation': MusicValue(value=.62, kind='measurement', source='audio_measurement'),
        })

    vibes = command_input.metadata(snapshot)['vibes']
    assert set(vibes) == {'relax', 'concentrate', 'cruise', 'uplift', 'release', 'energize'}
    assert vibes['relax']['value'] == 0
    assert vibes['release'] == {'value': .36, 'kind': 'measurement', 'source': 'audio_measurement'}
    assert vibes['concentrate'] == {'value': .4, 'kind': 'estimate', 'source': 'artist'}


def test_one_typed_source_list_for_matched_and_unidentified_local_tracks():
    snapshot = TrackMetadata(track_id=7, identity_key='song|artist',
        playback_sources=[{'source_id': 1, 'source': 'youtube', 'video_id': 'video', 'available': True},
                          {'source_id': 2, 'source': 'local', 'local_id': 'local-file', 'available': False}],
        source_metadata=[{'source_id': 2, 'local': {'root': '/music', 'file': 'album/song.flac',
                         'original_tags': {'container': {'TITLE': 'Song'}}, 'audio_layout': {'channels': 2}}}])
    sources = command_input.metadata(snapshot)['sources']
    assert sources[1] == {'source_id': 2, 'type': 'local', 'local_id': 'local-file', 'available': False,
                          'path': '/music/album/song.flac', 'original_tags': {'container': {'TITLE': 'Song'}},
                          'audio_layout': {'channels': 2}}
    snapshot.playback_sources = snapshot.playback_sources[1:]
    snapshot.identity_key = '@local-recording:unidentified'
    local = command_input.metadata(snapshot)
    assert local['track_id'] == 7 and local['sources'] == sources[1:]
    assert 'vibes' not in local and 'audio_attributes' not in local and 'character' not in local


def test_event_preserves_action_nulls_and_playlist_order_without_absent_source_ids():
    context = {'id': 'event', 'kind': 'command_exit', 'timestamp': 1, 'recording_id': None,
        'video_id': None, 'local_id': None, 'upstream': {'command_id': 'first', 'run_id': 'run', 'exit_code': 0},
        'original_event': {'id': 'original', 'kind': 'enriched', 'timestamp': 0, 'recording_id': 7,
                           'video_id': None, 'local_id': None, 'fields': {'genre': None}},
        'playlist': {'entries': [{'recording_id': 8}, {'recording_id': 7}]},
        'changes': {'added': [], 'removed': [], 'reordered': False}}
    before = copy.deepcopy(context)
    result = command_input.event(context)
    assert context == before
    assert result['original_event']['fields'] == {'genre': None}
    assert not {'recording_id', 'local_id', 'video_id'} & result.keys()
    assert 'local_id' not in result['original_event']
    assert result['playlist'] == context['playlist'] and result['changes'] == context['changes']
    assert result['upstream'] == context['upstream']


def test_playback_source_is_kept_once_with_its_actual_identity():
    result = command_input.event({'video_id': 'played', 'local_id': None, 'recording_id': 7,
                                  'playback_source': {'source': 'youtube', 'video_id': 'played', 'local_id': None}})
    assert result == {'recording_id': 7, 'playback_source': {'source': 'youtube', 'video_id': 'played'}}
