"""Track details retain exact-video collection facts and honest listening precision."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from tests.enrichment_support import seed_audio
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import native_sql_calls, without_query_timing
from tests.test_song_actions import SONG, _pristine_current_schema, seed_song_actions, store  # noqa: F401 - shared fixtures
from yt_playlist.util.navigation import track_url


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing',
                                    'without_metadata_providers')


@pytest.fixture(autouse=True)
def detail_routes(request, monkeypatch):
    if request.node.originalname in {
        'test_saved_album_and_song_titles_link_to_details',
        'test_suggestion_objects_link_to_track_details',
    }:
        # These two cases own links from the other real feature pages.
        return
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, track

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (app_update, audio_vibes, track)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())


@pytest.fixture
def songs(store, monkeypatch):
    from yt_playlist.web import app as webapp

    monkeypatch.setattr(webapp, 'preload_home_templates', lambda _env: None)
    data = seed_song_actions(store)
    with TestClient(data['app'], base_url='http://127.0.0.1') as client:
        yield {**data, 'http': client}


def test_track_variants_have_no_relationship_editor(songs):
    store = songs['store']
    store.tracks.upsert_track('cover', 'A live cover', 'Another Artist', 'Tour', 240)
    store.tracks.edit_recording_relationships('cover', 'link', now=20, kind='cover_of',
                                               other_video='owned-song', reason='Verified liner notes')
    detail = songs['http'].get('/track/owned-song')
    assert 'Versions' in detail.text and 'A live cover' in detail.text
    assert 'Version details and corrections' not in detail.text
    assert '/relationships' not in detail.text
    assert songs['http'].post('/track/cover/relationships', data={'action': 'unlink'}).status_code == 404


def test_variants_keep_each_source_and_only_confirmed_versions(songs):
    store = songs['store']
    recording = store.tracks.recording_for_source('owned-song')
    store.tracks.upsert_track('other-video', 'Owned Song', 'Artist & Friends', 'Another release', 180,
                             album_browse_id='MPRE_another')
    store.tracks.associate_youtube_item('other-video', recording, source='test',
                                      evidence={'verified': True}, now=1, same_recording=True)
    store.tracks.upsert_track('live-version', 'Owned Song Live', 'Another artist', '', 200)
    store.tracks.edit_recording_relationships('owned-song', 'link', now=2,
                                               kind='live_of', other_video='live-version')
    store.tracks.upsert_track('same-title', 'Owned Song', 'Wrong artist', '', 180)
    body = songs['http'].get('/track/owned-song').text
    table = body.split('aria-label="Versions"')[1].split('</table>')[0]
    assert table.count('<tr class="srow track-variant-row') == 3
    assert all(f'data-vid="{video}"' in table for video in ('owned-song', 'other-video', 'live-version'))
    assert table.count('<strong>YouTube</strong>') == 2
    assert '<strong>Live / YouTube</strong>' in table
    assert 'Live' in table and 'Wrong artist' not in table
    album = body.split('class="artist-album-table"')[1].split('</table>')[0]
    assert 'Another release' in album and 'value="MPRE_another"' in album


def test_solo_catalog_track_has_a_version_and_hides_empty_playlists(songs):
    songs['store'].tracks.upsert_track('solo', 'Solo', 'Artist', '', 180)
    body = songs['http'].get('/track/solo').text
    table = body.split('aria-label="Versions"')[1].split('</table>')[0]
    assert table.count('<tr class="srow track-variant-row') == 1 and 'data-vid="solo"' in table
    assert '<strong>YouTube</strong>' in table
    assert 'track-playlists-title' not in body
    assert 'Playlists containing this song' not in body
    assert '<p class="muted">none</p>' in body.split('id="track-albums-title"')[1].split('</section>')[0]


def test_track_albums_have_complete_metadata_without_multiplying_videos_or_plays(songs):
    from tests.track_album_support import seed_track_album

    seed_track_album(songs)
    response = songs['http'].get('/track/owned-song')
    album, = response.context['albums']
    assert {key: album[key] for key in ('album', 'year', 'thumb', 'songs', 'n_pls', 'plays', 'saved', 'browse')} == {
        'album': 'Album', 'year': '2023', 'thumb': '/static/nag/identities.webp', 'songs': 2,
        'n_pls': 2, 'plays': 3, 'saved': True, 'browse': 'MPRE_track'}
    artist_album, = songs['store'].collection.artist_albums('Artist & Friends')
    assert {key: album[key] for key in ('thumb', 'songs', 'n_pls', 'plays', 'saved')} == {
        key: artist_album[key] for key in ('thumb', 'songs', 'n_pls', 'plays', 'saved')}
    section = response.text.split('id="track-albums-title"')[1].split('</section>')[0]
    assert '>Unsave</span>' in section and 'value="MPRE_track"' in section
    assert 'albumLibrary("MPRE_track",' in section
    assert f'"account_id": {songs["main_id"]}' in section
    assert 'sortBy(\'year\')' not in section


def test_album_artwork_does_not_leak_from_another_release_of_the_same_recording(songs):
    store = songs['store']
    recording = store.tracks.recording_for_source('owned-song')
    plain = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    illustrated = store.tracks.upsert_track(
        'illustrated-video', 'Owned Song', 'Artist & Friends', 'Illustrated release', 180,
        thumbnail='/static/nag/identities.webp')
    store.tracks.associate_youtube_item(
        'illustrated-video', recording, source='test',
        evidence={'verified': True}, now=1, same_recording=True)
    store.collection.cache_album_tracklist(
        'MPRE_plain', 'Plain release', 'Artist & Friends', None, [],
        entries=[{'entry_id': plain}])
    store.collection.cache_album_tracklist(
        'MPRE_illustrated', 'Illustrated release', 'Artist & Friends', None, [],
        entries=[{'entry_id': illustrated}])

    albums = {row['album']: row for row in store.tracks.recording_albums([recording])}
    assert albums['Illustrated release']['thumb'] == '/static/nag/identities.webp'
    assert albums['Plain release']['thumb'] is None


def test_track_albums_cover_displayed_versions_with_distinct_release_metadata(songs):
    from tests.track_album_support import seed_version_albums

    seed_version_albums(songs)
    response = songs['http'].get('/track/owned-song')
    versions = response.context['variant_tracks']
    assert {row['video_id'] for row in versions} == {
        'owned-song', 'album-alternate', 'live-version', 'remastered-version'}
    albums = response.context['albums']
    assert len(albums) == 4 and len({row['id'] for row in albums}) == 4
    by_browse = {row['browse']: row for row in albums}
    assert set(by_browse) == {'MPRE_track', 'MPRE_live', 'MPRE_remastered', 'MPRE_shared'}
    expected = {
        'MPRE_track': ('2023', '/static/nag/identities.webp', 2, 2, 3, True),
        'MPRE_live': ('1998', '/static/nag/intro.webp', 1, 0, 0, False),
        'MPRE_remastered': ('2025', '/static/nag/update.webp', 1, 0, 0, False),
        'MPRE_shared': ('2000', None, 2, 0, 0, False),
    }
    for browse, values in expected.items():
        assert tuple(by_browse[browse][field] for field in ('year', 'thumb', 'songs', 'n_pls', 'plays', 'saved')) == values
    assert songs['store'].tracks.recording_albums([]) == []


@pytest.mark.parametrize('composition_first', [False, True])
def test_cover_and_remix_exclusion_is_independent_of_link_order(songs, composition_first):
    from yt_playlist.library.generated_acquisition import create_generated_playlist
    from yt_playlist.util.version_policy import VersionSelection

    store, http = songs['store'], songs['http']
    tracks = []
    for video in ('remix', 'cover', 'unrelated'):
        store.tracks.upsert_track(video, video, 'Artist ' + video, '', 180)
        tracks.append({'video_id': video, 'title': video, 'artist': 'Artist ' + video, 'duration': 180})

    def link(video, **fields):
        store.tracks.edit_recording_relationships(video, 'link', now=20, **fields)

    if not composition_first:
        link('remix', kind='remix_of', other_video='owned-song')
    link('owned-song', kind='performance_of', title='Shared composition')
    work = store.tracks.recording_relationships('owned-song')['works'][0]['id']
    link('cover', kind='performance_of', work_id=work)
    if composition_first:
        link('remix', kind='remix_of', other_video='owned-song')
    cover = store.tracks.track_detail('cover')
    assert track_url({'recording_id': cover['recording_id']}) in http.get('/track/remix').text

    keys = store.tracks.identity_keys_for_videos(['remix', 'cover'])
    versions = VersionSelection(store.tracks.version_policy())
    assert versions.draw_key(keys['remix']) == versions.draw_key(keys['cover'])
    saved = create_generated_playlist(store, 'Versions check', tracks, songs['main'], now=100)
    assert [track['video_id'] for track in saved['tracks']] == ['remix', 'unrelated']


@pytest.mark.parametrize('composition_first', [False, True])
def test_correcting_a_composition_updates_its_remixes_and_edits(songs, composition_first):
    from yt_playlist.library.generated_acquisition import create_generated_playlist
    from yt_playlist.util.version_policy import VersionSelection

    store, http = songs['store'], songs['http']
    tracks = {}
    videos = ('remix', 'edit', 'unrelated', 'cover', 'explicit')
    for video in videos:
        store.tracks.upsert_track(video, video, 'Artist ' + video, '', 180)
        tracks[video] = {'video_id': video, 'title': video, 'artist': 'Artist ' + video, 'duration': 180}

    def edit(video, action='link', **fields):
        store.tracks.edit_recording_relationships(video, action, now=20, **fields)

    def work_id(video, title):
        return next(work['id'] for work in store.tracks.recording_relationships(video)['works']
                    if work['title'] == title)

    if not composition_first:
        edit('remix', kind='remix_of', other_video='owned-song')
    edit('unrelated', kind='performance_of', title='Different song')
    wrong = work_id('unrelated', 'Different song')
    edit('owned-song', kind='performance_of', work_id=wrong)
    if composition_first:
        edit('remix', kind='remix_of', other_video='owned-song')
    edit('edit', kind='edit_of', other_video='remix')
    edit('explicit', kind='remix_of', other_video='owned-song', group=f'work:{wrong}')

    relationship = next(row for row in store.tracks.recording_relationships('owned-song')['relationships']
                        if row['kind'] == 'performance_of')
    edit('owned-song', 'unlink', relationship=relationship['id'])
    keys = store.tracks.identity_keys_for_videos([*videos, 'owned-song'])
    selection = VersionSelection(store.tracks.version_policy(), existing=[keys['remix']])
    assert not selection.permits(keys['owned-song'])
    assert not selection.permits(keys['edit'])
    assert selection.permits(keys['unrelated'])
    edit('cover', kind='performance_of', title='Shared composition')
    edit('owned-song', kind='performance_of', work_id=work_id('cover', 'Shared composition'))

    policy = store.tracks.version_policy()
    assert VersionSelection(policy, existing=[keys['remix']]).permits(keys['explicit'])
    assert not VersionSelection(policy, existing=[keys['unrelated']]).permits(keys['explicit'])
    assert VersionSelection(policy).draw_key(keys['edit']) == VersionSelection(policy).draw_key(keys['cover'])
    unrelated = store.tracks.track_detail('unrelated')
    cover = store.tracks.track_detail('cover')
    page = http.get('/track/remix').text
    assert track_url({'recording_id': unrelated['recording_id']}) not in page
    assert track_url({'recording_id': cover['recording_id']}) in page
    ranked = [tracks[video] for video in ('remix', 'unrelated', 'cover')]
    saved = create_generated_playlist(store, 'Corrected versions', ranked, songs['main'], now=100)
    assert [track['video_id'] for track in saved['tracks']] == ['remix', 'unrelated']


@pytest.mark.parametrize('stale_binding', [False, True])
def test_undo_allows_correcting_the_composition_reference(songs, stale_binding):
    store, http = songs['store'], songs['http']
    store.tracks.upsert_track('cover', 'Cover', 'Other Artist', '', 180)
    reference = {'scheme': 'test-catalog', 'work_reference': 'shared-key'}

    def link(video, **fields):
        store.tracks.edit_recording_relationships(video, 'link', now=20,
                                                   kind='performance_of', **fields)

    link('owned-song', title='Incorrect composition', **reference)
    recording = store.tracks.track_detail('owned-song')['recording_id']
    edit = store.tracks.recording_relationships('owned-song')['undo_batches'][0]
    store.tracks.edit_recording_relationships('owned-song', 'undo', now=21, batch=edit)
    assert store.tracks.repository.work_identifiers(recording) == []
    if stale_binding:
        with store.conn:
            store.conn.execute("""
                INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,status,work_id)
                SELECT recording_id,'test-catalog','work','shared-key','user','accepted',work_id
                FROM recording_relationships WHERE change_id=? AND kind='performance_of'
            """, (edit,))
    link('cover', title='Correct composition')
    options = store.tracks.recording_relationships('cover')['works']
    correct = next(work['id'] for work in options if work['title'] == 'Correct composition')
    link('owned-song', work_id=correct, **reference)
    assert store.tracks.repository.work_identifiers(recording) == [
        ('test-catalog', 'shared-key', correct, 'accepted')]

    link('owned-song', work_id=correct, scheme='other-catalog', work_reference='also-shared')
    detail = store.tracks.recording_relationships('owned-song')
    performance = next(row for row in detail['relationships'] if row['kind'] == 'performance_of'
                       and row['status'] == 'accepted')
    store.tracks.edit_recording_relationships('owned-song', 'unlink', now=22,
                                               relationship=performance['id'])
    assert store.tracks.repository.work_identifiers(recording) == []
    keys = store.tracks.identity_keys_for_videos(['owned-song', 'cover'])
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert keys['owned-song'] not in memberships
    assert memberships[keys['cover']] == [f'work:{correct}']


def test_musical_evidence_uses_saved_profiles_without_foreground_preparation(songs, monkeypatch):
    from tests.musical_support import prepare_profiles
    from yt_playlist.providers.base import MetadataObservation
    from yt_playlist.rec import musical_profiles
    store = songs['store']
    tid = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    store.enrichment_state.record_metadata_observations(tid, 'acousticbrainz', [MetadataObservation(
        'mood_aggressive', .9, 'recording', 'recording-one', 'prediction', unit='probability',
        model_version={'name': 'mood-aggressive', 'version': '1'}, provider_version='native-v1',
        match_evidence={'method': 'supplied_recording_mbid'})], run_id='one', now=10)
    prepare_profiles(store)
    key = store.tracks.identity_key_for_video('owned-song')
    def unexpected(*args, **kwargs):
        pytest.fail('The track page must only read prepared musical evidence')
    monkeypatch.setattr(musical_profiles, 'source_profile', unexpected)
    monkeypatch.setattr(musical_profiles, 'resolve', unexpected)
    monkeypatch.setattr(songs['main'], 'get_song', unexpected)
    before = store.conn.total_changes
    body = songs['http'].get('/track/owned-song').text
    evidence = body.split('class="track-musical-evidence"')[1].split('</section>')[0]
    assert 'Sources and musical character' in evidence and 'Musical estimates' in evidence
    assert 'Used by On Air and Mix Tapes' not in evidence
    assert 'Model prediction' in evidence and 'AcousticBrainz (recording)' in evidence
    assert 'mood aggressive: 0.9 (probability)' in evidence
    assert 'native-v1' in evidence and 'mood-aggressive' in evidence
    assert 'Recording ID lookup' in evidence and 'not been manually verified' not in evidence
    assert 'Unknown' in evidence and 'confidence that the recording matches' not in evidence
    assert store.conn.total_changes == before
    profile = store.musical_profiles.by_keys([key])[key]
    # A source cache can advance before the recording resolver gets its next turn.
    # Its new observations must not be attributed to the older recording result.
    with store.conn:
        store.conn.execute("UPDATE rec_musical_sources SET musical_profile_digest='newer-source' "
                           "WHERE musical_profile_version IS NOT NULL")
    response = songs['http'].get('/track/owned-song')
    body = response.text
    assert response.context['musical']['truncated']
    assert 'Some source details are unavailable or awaiting refresh.' not in body
    assert 'mood aggressive: 0.9 (probability)' not in body
    assert store.musical_profiles.by_keys([key])[key] == profile


def test_track_page_explains_older_saved_musical_profile(songs):
    import json
    from tests.audio_model_support import save_measured_vibe
    from yt_playlist.rec import musical_profiles

    store = songs['store']
    key = store.tracks.identity_key_for_video('owned-song')
    recording = store.tracks.catalog_subject(
        store.tracks.track_ids_for_videos(['owned-song'])['owned-song'])['recording_id']
    profile = musical_profiles.resolve([])
    profile['version'] = 'previous-musical-profile'
    profile['dimensions'].setdefault('relaxed', {}).update(value=.8, support=1)
    raw = json.dumps(profile)
    store.musical_profiles.publish_recordings(
        [(key, raw, profile['version'], hashlib.sha256(raw.encode()).hexdigest())], 1000)
    with store.conn:
        save_measured_vibe(store.conn, recording, 'relax', .7)

    body = songs['http'].get('/track/owned-song').text
    relaxed = body.split('data-musical-signal="relaxed"')[1].split('</dd>')[0]
    relax = body.split('data-vibe-evidence="relax"')[1].split('</dd>')[0]
    assert 'High' in relaxed
    assert '70/100' in relax and 'Audio model estimate' in relax
    assert 'Estimate versions' not in body


def test_musical_evidence_distinguishes_genre_hints_corrections_and_unknowns(songs):
    from tests.musical_support import prepare_profiles
    from tests import catalog_write_support as catalog
    store = songs['store']
    tid = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    store.tracks.set_track_genre(tid, 'Ambient')
    seed_audio(store, tid, danceability=.8)
    with store.conn:
        catalog.choose_field(store.conn, tid, 'mood_relaxed', .1)
        catalog.choose_field(store.conn, tid, 'mood_happy', None)
    prepare_profiles(store)
    body = songs['http'].get('/track/owned-song').text
    intensity = body.split('data-musical-signal="intensity"')[1].split('</dd>')[0]
    groove = body.split('data-musical-signal="groove"')[1].split('</dd>')[0]
    relaxed = body.split('data-musical-signal="relaxed"')[1].split('</dd>')[0]
    happiness = body.split('data-musical-signal="happiness"')[1].split('</dd>')[0]
    assert 'Your correction' in intensity and 'Genre hint' not in intensity
    assert 'Unknown' in groove
    assert 'Your correction' in relaxed
    assert 'Unavailable after corrections' in happiness and 'Your correction' in happiness


def test_vibe_estimates_explain_audio_inheritance_and_unknowns_without_inference(songs, monkeypatch):
    import json
    from tests.musical_support import prepare_profiles
    from yt_playlist.rec import musical_profiles
    store = songs['store']
    prepare_profiles(store)
    key = store.tracks.identity_key_for_video('owned-song')
    profile = musical_profiles.resolve([])
    contributors = []
    for i in range(3):
        entry = store.tracks.upsert_track(f'contributor-{i}', f'Contributor {i}', 'Artist & Friends', '', 180)
        contributors.append(store.tracks.identity_key_for_video(f'contributor-{i}'))
    credits = store.tracks.artists.track_credits(entry)
    artist = [credit['artist_id'] for credit in credits]
    # Controlled scores travel through the real normalized serving repository,
    # including three distinct original contributors for the inherited estimate.
    def measured(vibe, score, source):
        return {'artist': artist, 'genre': None,
                'evidence': {'input_digest': 'fixture-input', 'source': source,
                             'fits': {vibe: {'score': score, 'support': 1}}}}
    tracks = {k: measured('relax', .63, 'provider_measurement') for k in contributors}
    tracks[key] = measured('cruise', .72, 'audio_measurement')
    resolved = {k: {'relax': {'score': .63, 'support': 1, 'source': 'provider_measurement'}} for k in contributors}
    resolved[key] = {'cruise': {'score': .72, 'support': 1, 'source': 'audio_measurement'},
                     'relax': {'score': .63, 'support': .2, 'source': 'artist', 'recordings': 3,
                               'variance': 0, 'inputs': {k: None for k in contributors}},
                     'release': {'score': .5, 'support': 0, 'source': 'heuristic'}}
    raw = json.dumps(profile)
    store.musical_profiles.publish_recordings(
        [(key, raw, musical_profiles.VERSION, hashlib.sha256(raw.encode()).hexdigest())], 1000)
    with store.read_snapshot() as snapshot:
        with closing(snapshot.store.vibe_predictions.prepare_publication(tracks, resolved, [], 1000)) as plan:
            assert snapshot.publish_ordered(lambda: store.vibe_predictions.publish_prepared(plan))
    monkeypatch.setattr(musical_profiles, 'resolve', lambda *a, **kw: pytest.fail('Serving must not infer'))
    before = store.conn.total_changes
    body = songs['http'].get('/track/owned-song').text
    cruise = body.split('data-vibe-evidence="cruise"')[1].split('</dd>')[0]
    inherited = body.split('data-vibe-evidence="relax"')[1].split('</dd>')[0]
    unknown = body.split('data-vibe-evidence="release"')[1].split('</dd>')[0]
    assert '72/100' in cruise and 'Audio model estimate' in cruise
    assert '63/100' in inherited and 'Artist estimate' in inherited and '3 other recordings' in inherited
    assert 'Unknown' in unknown and '50/100' not in unknown
    assert 'Estimate versions' not in body and 'Prediction policy:' not in body
    assert 'not your ratings' not in body and store.conn.total_changes == before


@pytest.mark.parametrize('dimension,support', [('tempo', 1), ('intensity', 0), ('intensity', 1)])
def test_vibe_evidence_does_not_use_heuristic_fits(dimension, support):
    from yt_playlist.rec import musical_profiles
    from yt_playlist.web.musical_evidence import describe

    profile = musical_profiles.resolve([])
    profile['dimensions'].setdefault(dimension, {}).update(value=.5, support=support)
    profile['vibes'] = {'fits': {'energize': {'score': .5, 'support': 0, 'source': 'heuristic'}}}
    rows = describe(profile)['vibes']
    assert next(row for row in rows if row['name'] == 'energize')['description'] == 'Unknown'


def test_musical_source_details_are_bounded(songs):
    from tests.musical_support import prepare_profiles
    from yt_playlist.providers.base import MetadataObservation
    store = songs['store']
    tid = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    for i in range(3):
        store.enrichment_state.record_metadata_observations(tid, f'provider-{i}', [MetadataObservation(
            'mood_relaxed', .9, 'recording', 'same-recording', 'prediction')], run_id=str(i), now=10)
    prepare_profiles(store)
    key = store.tracks.identity_key_for_video('owned-song')
    digests = store.musical_profiles.by_keys([key])[key]['source_versions']
    sources, truncated = store.musical_profiles.provenance_sources(key, digests, limit=1)
    assert len(sources) == 1 and truncated
    sources, truncated = store.musical_profiles.provenance_sources(key, digests, max_bytes=1)
    assert sources == [] and truncated
    assert store.musical_profiles.provenance_sources(key, []) == ([], False)


def test_track_metadata_and_playlist_membership_use_exact_video(songs):
    store = songs['store']
    owned = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    store.playlists.set_playlist_tracks(songs['offline'], [owned])
    other = store.tracks.upsert_track('other-video', 'Owned Song', 'Artist & Friends', 'Album', 180)
    store.playlists.set_playlist_tracks(songs['destination'], [other])
    store.tracks.update_metadata('owned-song', {'title': 'Corrected title', 'genre': 'Dream Pop', 'year': '2023'},
                                observation={})
    body = songs['http'].get('/track/owned-song?title=Stale&artist=Wrong').text
    assert '<h1>Corrected title</h1>' in body
    assert 'Dream Pop' in body and '<dd>2023</dd>' in body and '<dd>3:00</dd>' in body
    memberships = body.split('id="track-playlists-title"')[1].split('</section>')[0]
    assert 'Source mix' in memberships and 'Offline mix' in memberships
    assert 'Evening mix' not in memberships
    assert 'Artist &amp; Friends' in body
    assert 'Listening history' in body and 'No listening history' in body


def test_discovery_preview_retains_metadata_without_saving(songs, monkeypatch):
    store = songs['store']
    before = store.tracks.repository.source_count()
    def unexpected(*args):
        pytest.fail('A preview with metadata must not fetch the song again')
    monkeypatch.setattr(songs['main'], 'get_song', unexpected)
    url = track_url(SONG)
    assert parse_qs(urlsplit(url).query)['title'] == [SONG['title']]
    response = songs['http'].get(url)
    assert response.status_code == 200
    body = response.text
    assert '<h1>A song&#39;s &lt;title&gt;</h1>' in body
    assert 'MPRE_new' in body and 'Save album to collection' in body
    assert '3:45' in body and 'Create playlist with song' not in body
    assert 'track-playlists-title' not in body
    assert store.tracks.track_detail(SONG['video_id']) is None
    assert store.tracks.repository.source_count() == before
    assert not songs['main'].rated and not songs['main'].created


def test_bare_link_resolves_live_and_survives_unavailable_metadata(songs, monkeypatch):
    monkeypatch.setattr(songs['main'], 'get_song', lambda _: {'videoDetails': {
        'title': 'Live preview', 'author': 'An artist', 'lengthSeconds': '61'}})
    assert '<h1>Live preview</h1>' in songs['http'].get('/track/bare-id').text
    def unavailable(*args):
        raise ValueError('Offline')
    monkeypatch.setattr(songs['main'], 'get_song', unavailable)
    response = songs['http'].get('/track/bare-id')
    assert response.status_code == 200 and '<h1>Unknown track</h1>' in response.text
    assert songs['store'].tracks.track_detail('bare-id') is None


@pytest.mark.parametrize('thumbnail,cover', [
    ('https://lh3.googleusercontent.com/album=w120-h120-l90-rj',
     'https://lh3.googleusercontent.com/album=w800-h800-l90-rj'),
    ('https://i.ytimg.com/vi/preview/hqdefault.jpg', 'https://i.ytimg.com/vi/preview/hqdefault.jpg'),
    ('/static/cover.png', '/static/cover.png'),
])
def test_detail_art_requests_display_size_and_retains_original_fallback(songs, thumbnail, cover):
    body = songs['http'].get(track_url({**SONG, 'thumbnail': thumbnail})).text
    assert f'class="track-detail-art" src="{cover}" data-fallback="{thumbnail}"' in body


def test_ledger_shares_confirmed_recording_without_inventing_exact_plays(songs):
    store = songs['store']
    track = store.tracks.track_detail('owned-song')
    store.tracks.upsert_track('same-recording', 'Another title', 'Other spelling', '', 180)
    store.tracks.associate_youtube_item('same-recording', track['recording_id'], source='test',
                                      evidence={'verified': True}, now=1, same_recording=True)
    key = store.tracks.identity_key_for_video('same-recording')
    main = songs['main_id']
    other = store.playlists.get_playlist(songs['destination']).account_id
    calendar = 'America/Costa_Rica'
    at = datetime(2026, 10, 24, 1, tzinfo=timezone.utc).timestamp()  # October 23 in the account calendar
    items = [(key, 'Today')]
    store.history.record_history_plays(main, at + 60, items, source_timezone=calendar)
    preview = songs['http'].get('/track/owned-song')
    assert [row['kind'] for row in preview.context['ledger']] == ['observation']
    assert preview.context['listening_times'] == [at + 60]

    for played_at in (at, at + 3600):
        store.history.record_play_event(main, key, 'same-recording', played_at, source_timezone=calendar)
    store.history.record_history_plays(main, at + 120, items, source_timezone=calendar)
    store.history.record_history_plays(other, at + 120, items, source_timezone=calendar)
    store.history.record_history_plays(main, at + 86400, items, source_timezone=calendar)
    other_key = store.tracks.observe_track('unrelated', 'Owned Song (live)', 'Artist & Friends')
    store.history.record_play_event(main, other_key, 'unrelated', at + 5000, source_timezone=calendar)
    rows, more = store.tracks.track_play_ledger(track['recording_id'])
    assert not more
    assert [row['played_at'] for row in rows if row['kind'] == 'play'] == [at + 3600, at]
    assert [(row['identity'], row['day'], row['precision']) for row in rows if row['kind'] == 'observation'] == [
        ('Main', '2026-10-24', 'calendar_day'), ('Other account', '2026-10-23', 'calendar_day')]
    assert store.history.repository.observation_count(track['recording_id'], main, '2026-10-23', 'ytm_history') == 1
    response = songs['http'].get('/track/owned-song')
    body = response.text
    assert 'Another YouTube video of this recording' not in body
    assert len(response.context['listening_times']) == 4
    assert '<strong>Played</strong>' not in body and 'History observation' not in body
    refresh = songs['http'].get('/track/owned-song/history')
    assert refresh.status_code == 200 and refresh.text.strip() in body


def test_history_chart_reads_all_listens_and_observed_timestamps(songs):
    store = songs['store']
    track = store.tracks.track_detail('owned-song')
    for n in range(51):
        store.history.record_play_event(songs['main_id'], track['identity_key'], 'owned-song',
                                        1700000000 + n * 10000, source_timezone='UTC')
    first = songs['http'].get('/track/owned-song')
    assert first.context['listening_times'] == [1700000000 + n * 10000 for n in reversed(range(51))]
    assert 'Older entries' not in first.text and 'Newer entries' not in first.text
    with store.conn:
        store.conn.execute('INSERT INTO listening_observations(account_id,raw_identity_key,recording_id,'
            'source_day,day,source,precision,first_observed_at,last_observed_at,capture_id,capture_item_id) '
            "VALUES (?,?,?,'2023-11-14','2023-11-14','ytm_history','legacy_unknown',?,?,?,?)",
            (songs['main_id'], track['identity_key'], track['recording_id'], 1800000000, 1800000000, 1, 1))
    response = songs['http'].get('/track/owned-song')
    body = response.text
    assert len(response.context['listening_times']) == 52
    assert response.context['listening_times'][0] == 1800000000
    history = body.split('id="track-history"')[1].split('</section>')[0]
    assert 'Play time unknown' not in history and 'History observation' not in history
    assert 'Exact plays' not in history and 'Last observed' not in history
    assert 'ytm_history' not in history and 'live' not in history


def test_history_chart_refresh_is_read_only_local_and_keeps_all_listens(songs, monkeypatch):
    store = songs['store']
    def unexpected(*args):
        pytest.fail('History refresh must never fetch metadata or persist a play')
    monkeypatch.setattr(songs['main'], 'get_song', unexpected)
    before = store.conn.total_changes
    assert 'No listening history' in songs['http'].get('/track/unknown/history').text
    assert store.conn.total_changes == before
    track = store.tracks.track_detail('owned-song')
    for n in range(51):
        store.history.record_play_event(songs['main_id'], track['identity_key'], 'owned-song',
                                        1700000000 + n * 10000, source_timezone='UTC')
    before = store.conn.total_changes
    response = songs['http'].get('/track/owned-song/history')
    assert response.status_code == 200
    assert len(response.context['listening_times']) == 51
    recording = store.tracks.track_detail('owned-song')['recording_id']
    assert f'hx-get="/track/recording/{recording}/history"' in response.text
    assert '<html' not in response.text and store.conn.total_changes == before


def test_saved_album_and_song_titles_link_to_details(songs):
    store = songs['store']
    # The provider album contains new-song. Give the link a known recording;
    # opening a read-only album page does not synchronously publish new tracks.
    store.tracks.upsert_track('new-song', SONG['title'], 'Artist & Friends', 'New Album', 225,
                             album_browse_id='MPRE_new')
    body = songs['http'].get('/album?browse=MPRE_new').text
    album_recording = store.tracks.track_detail('new-song')['recording_id']
    assert f'href="/track/recording/{album_recording}"' in body
    playlist = songs['http'].get(f"/playlist/{songs['source']}").text
    recording = store.tracks.track_detail('owned-song')['recording_id']
    assert f'class="ptitle" href="/track/recording/{recording}"' in playlist
    assert f'data-play-playlist="{songs["source"]}"' in playlist and 'data-play-index="0"' in playlist
    search = songs['http'].get('/search/omni?q=Owned').text
    assert f'href="/track/recording/{recording}"' in search


def test_suggestion_objects_link_to_track_details(songs):
    store = songs['store']
    owned = store.playlists.get_playlist_track_ids(songs['source'])[0]
    bonus = store.tracks.upsert_track('bonus', 'Bonus Song', 'Artist & Friends', '', 200)
    for tid in (owned, bonus):
        store.tracks.set_track_genre(tid, 'Techno')
    store.playlists.set_playlist_tracks(songs['destination'], [owned, bonus])
    response = songs['http'].get(f"/playlist/{songs['source']}/suggestions")
    assert response.status_code == 200
    bonus_recording = store.tracks.track_detail('bonus')['recording_id']
    assert f'class="tile-cap-title" href="/track/recording/{bonus_recording}"' in response.text
