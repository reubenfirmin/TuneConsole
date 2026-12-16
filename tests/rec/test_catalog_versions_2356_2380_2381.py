"""Regression coverage for #2356 (video_type repair), #2380 (release edition matching), and #2381 (unambiguous work corroboration)."""
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest

from yt_playlist.core.migrations import recheck_untyped_youtube_sources
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
from yt_playlist.library import observation_projection
from yt_playlist.providers import musicbrainz
from yt_playlist.providers.musicbrainz import PERFORMANCE_RELATION
from yt_playlist.rec import catalog_source_grooming, catalog_work_grooming
from yt_playlist.repos import catalog_grooming, worker_settings


def _mb_recording(reference, title, artist, album, length_ms, work_id=None, *, attributes=None, disambiguation=''):
    relations = []
    if work_id is not None:
        relations.append({
            'type-id': PERFORMANCE_RELATION,
            'direction': 'forward',
            'attributes': list(attributes or ()),
            'work': {'id': work_id, 'title': title},
        })
    return {
        'id': reference,
        'title': title,
        'length': length_ms,
        'disambiguation': disambiguation,
        'artist-credit': [{'name': artist, 'artist': {'name': artist}}],
        'releases': [{'title': album}] if album else [],
        'relations': relations,
    }


def test_album_catalog_observation_projection_preserves_video_type_and_source_fields(store):
    browse_id = 'MPREb_gu43'
    store.collection.replace_saved_albums([{
        'browse': browse_id,
        'title': 'Global Underground #43: Joris Voorn - Rotterdam (DJ Mix)',
        'artist': 'Joris Voorn',
    }])
    tracks = [{
        'videoId': 'vid-gu43-alpha7',
        'title': 'Alpha 7 (Mixed)',
        'artists': [{'name': 'Sasha', 'id': 'UC-sasha'}],
        'duration_seconds': 241,
        'isAvailable': True,
        'videoType': 'MUSIC_VIDEO_TYPE_ATV',
    }]
    observation_projection._album_catalog(
        store,
        {
            'browse': browse_id,
            'album': {
                'title': 'Global Underground #43: Joris Voorn - Rotterdam (DJ Mix)',
                'artists': [{'name': 'Joris Voorn'}],
                'year': '2020',
                'tracks': tracks,
            },
        },
    )
    row = store.conn.execute(
        '''SELECT video_type, artist_browse_id, album_browse_id, duration_s, available
           FROM track_sources WHERE video_id = ?''',
        ('vid-gu43-alpha7',),
    ).fetchone()
    assert dict(row) == {
        'video_type': 'MUSIC_VIDEO_TYPE_ATV',
        'artist_browse_id': 'UC-sasha',
        'album_browse_id': 'MPREb_gu43',
        'duration_s': 241,
        'available': 1,
    }


def test_source_grooming_repairs_missing_video_type_via_get_song_and_links_mixed_unmixed_versions(store):
    unmixed_entry = store.tracks.upsert_track(
        'vid-unmixed', 'Alpha 7', 'Sasha', 'Luzoscura', 425, True,
        video_type='MUSIC_VIDEO_TYPE_ATV',
        artist_browse_id='UC-sasha',
        album_browse_id='MPREb_luzoscura',
        credits=[{'name': 'Sasha', 'id': 'UC-sasha'}],
        year='2021',
        year_source='get_album.year',
    )
    mixed_entry = store.tracks.upsert_track(
        'vid-mixed', 'Alpha 7 (Mixed)', 'Sasha',
        'Global Underground #43: Joris Voorn - Rotterdam (DJ Mix)', 241, True,
        video_type=None,
        artist_browse_id='UC-sasha',
        album_browse_id='MPREb_gu43',
        credits=[{'name': 'Sasha', 'id': 'UC-sasha'}],
        year='2020',
        year_source='get_album.year',
    )
    unmixed = store.tracks.catalog_subject(unmixed_entry)
    mixed = store.tracks.catalog_subject(mixed_entry)

    store.tracks.groom_catalog_batch(10)
    assert mixed['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']

    song_calls = []
    watch_calls = []
    provider = SimpleNamespace(
        get_song=lambda vid: (
            song_calls.append(vid)
            or {'videoDetails': {
                'videoId': vid,
                'title': 'Alpha 7 (Mixed)',
                'lengthSeconds': '241',
                'channelId': 'UC-sasha',
                'musicVideoType': 'MUSIC_VIDEO_TYPE_ATV',
            }}
        ),
        get_watch_playlist=lambda videoId, **_: watch_calls.append(videoId) or {'tracks': []},
        get_album=lambda *_: {'tracks': []},
    )
    assert catalog_source_grooming.run_one(store, 20, {1: provider})
    assert song_calls == ['vid-mixed']
    assert watch_calls == []
    repaired_type = store.conn.execute(
        "SELECT video_type FROM track_sources WHERE video_id='vid-mixed'",
    ).fetchone()[0]
    assert repaired_type == 'MUSIC_VIDEO_TYPE_ATV'

    store.tracks.groom_catalog_batch(30 + catalog_grooming.REVISIT_SECONDS)
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert memberships[unmixed['identity_key']] == memberships[mixed['identity_key']]
    assert unmixed['recording_id'] != mixed['recording_id']


def test_source_grooming_falls_back_to_get_song_when_watch_playlist_omits_video_type(store):
    store.tracks.upsert_track(
        'vid-watch-no-type', 'Zeppelin (Edit)', 'Sasha', None, 215, True,
        video_type=None,
        artist_browse_id=None,
        album_browse_id='MPREb_zeppelin',
    )
    song_calls = []
    watch_calls = []
    provider = SimpleNamespace(
        get_watch_playlist=lambda videoId, **_: (
            watch_calls.append(videoId)
            or {'tracks': [{
                'videoId': videoId,
                'title': 'Zeppelin (Edit)',
                'artists': [{'name': 'Sasha', 'id': 'UC-sasha'}],
                'album': {'name': 'Zeppelin - Single', 'id': 'MPREb_zeppelin'},
                'length': '3:35',
                'year': '2023',
            }]}
        ),
        get_song=lambda vid: (
            song_calls.append(vid)
            or {'videoDetails': {
                'videoId': vid,
                'title': 'Zeppelin (Edit)',
                'lengthSeconds': '215',
                'channelId': 'UC-sasha',
                'musicVideoType': 'MUSIC_VIDEO_TYPE_ATV',
            }}
        ),
        get_album=lambda *_: {'tracks': []},
    )
    assert catalog_source_grooming.run_one(store, 50, {1: provider})
    assert watch_calls == ['vid-watch-no-type']
    assert song_calls == ['vid-watch-no-type']
    row = store.conn.execute(
        '''SELECT album, artist_browse_id, video_type, metadata_checked_at
           FROM track_sources WHERE video_id='vid-watch-no-type' ''',
    ).fetchone()
    assert dict(row) == {
        'album': 'Zeppelin - Single',
        'artist_browse_id': 'UC-sasha',
        'video_type': 'MUSIC_VIDEO_TYPE_ATV',
        'metadata_checked_at': 50.0,
    }


def test_recheck_untyped_youtube_sources_migration_clears_only_available_untyped_youtube_rows(store):
    store.tracks.upsert_track('vid-untyped', 'Track A', 'Artist', 'Album', 200, True, video_type=None)
    store.tracks.upsert_track('vid-typed', 'Track B', 'Artist', 'Album', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    store.tracks.upsert_track('vid-unavail', 'Track C', 'Artist', 'Album', 200, False, video_type=None)
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET metadata_checked_at = 500.0")
        worker_settings.save(
            store.conn,
            catalog_grooming.WORK_STATE,
            json.dumps({'metadata_search': True, 'cursor': 42, 'next_at': 999999, 'retries': {'7': 120}}),
        )
        recheck_untyped_youtube_sources.install(store.conn, None)
        recheck_untyped_youtube_sources.validate(store.conn)

    checked = dict(store.conn.execute(
        "SELECT video_id, metadata_checked_at FROM track_sources ORDER BY video_id"
    ).fetchall())
    assert checked == {
        'vid-typed': 500.0,
        'vid-unavail': 500.0,
        'vid-untyped': None,
    }
    assert json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE)) == {
        'metadata_search': True,
        'retries': {'7': 120},
    }


def test_release_title_key_normalizes_editions_and_formatting_without_collapsing_volumes():
    key = musicbrainz.release_title_key
    assert key('Random Access Memories (10th Anniversary Edition)') == key('Random Access Memories')
    assert key('Album Name (Deluxe Edition) [2021 Remaster]') == key('Album Name')
    assert key('Album Name - 2015 Remastered Version') == key('Album Name')
    assert key('Album Name (Bonus Track Version)') == key('Album Name')
    assert key('Song Title - Single') == key('Song Title')
    assert key('Song Title - EP') == key('Song Title')
    assert key('Simon & Garfunkel’s Greatest Hits (Explicit)') == key("Simon and Garfunkel's Greatest Hits")
    assert key('Greatest Hits, Vol. 1 (Remastered)') != key('Greatest Hits, Vol. 2')
    assert key(' Anthology (Part 1)') != key('Anthology (Part 2)')
    assert key('Deluxe') == 'deluxe'
    assert key('First album') != key('Not this release')


def test_edition_suffixed_youtube_album_broadens_search_and_corroborates_work(store, monkeypatch):
    first = store.tracks.catalog_subject(store.tracks.upsert_track(
        'vid-orig', 'Get Lucky', 'First Artist',
        'Random Access Memories (10th Anniversary Edition)', 248, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-1', album_browse_id='MPREb_1',
    ))
    cover = store.tracks.catalog_subject(store.tracks.upsert_track(
        'vid-cover', 'Get Lucky', 'Second Artist',
        'Covers - EP', 248, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-2', album_browse_id='MPREb_2',
    ))
    ref1, ref2, work = str(UUID(int=201)), str(UUID(int=202)), str(UUID(int=901))
    rec1 = _mb_recording(ref1, 'Get Lucky', 'First Artist', 'Random Access Memories', 248000, work)
    rec2 = _mb_recording(ref2, 'Get Lucky', 'Second Artist', 'Covers', 248000, work)
    by_id = {ref1: rec1, ref2: rec2}

    queries = []

    def fake_open(request, **_):
        import io
        parsed = urlsplit(request.full_url)
        if '/recording/' in parsed.path:
            rid = parsed.path.rsplit('/', 1)[-1]
            return io.StringIO(json.dumps(by_id[rid]))
        q = parse_qs(parsed.query)['query'][0]
        queries.append(q)
        if 'release:' in q:
            return io.StringIO(json.dumps({'recordings': []}))
        if 'First Artist' in q:
            return io.StringIO(json.dumps({'recordings': [rec1]}))
        return io.StringIO(json.dumps({'recordings': [rec2]}))

    iao = MusicBrainzIAO(pacer=SimpleNamespace(wait=lambda: None))
    iao.open = fake_open
    monkeypatch.setattr(musicbrainz, '_iao', iao)

    assert catalog_work_grooming._run_work_one(store, 100)
    assert catalog_work_grooming._run_work_one(store, 101)
    assert any('release:' in q for q in queries)
    assert any('release:' not in q and 'dur:' in q for q in queries)
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert memberships[first['identity_key']] == memberships[cover['identity_key']]
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE entity_type='recording'").fetchone()


def test_dj_mix_compilation_and_radio_edit_corroborate_unambiguous_single_work(store, monkeypatch):
    studio_entry = store.tracks.upsert_track(
        'vid-studio', 'Alpha 7', 'Sasha', 'Luzoscura', 425, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-sasha', album_browse_id='MPREb_luz',
    )
    dj_mix_entry = store.tracks.upsert_track(
        'vid-djmix', 'Alpha 7 (Mixed)', 'Sasha',
        'Global Underground #43: Joris Voorn - Rotterdam (DJ Mix)', 241, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-sasha', album_browse_id='MPREb_gu43',
    )
    radio_edit_entry = store.tracks.upsert_track(
        'vid-edit', 'Alpha 7 (Radio Edit)', 'Sasha',
        'Best of Electronic 2024', 210, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-sasha', album_browse_id='MPREb_comp',
    )
    studio, dj_mix, radio_edit = [
        store.tracks.catalog_subject(e) for e in (studio_entry, dj_mix_entry, radio_edit_entry)
    ]

    ref_studio, ref_stub, work = str(UUID(int=301)), str(UUID(int=302)), str(UUID(int=902))
    rec_studio = _mb_recording(ref_studio, 'Alpha 7', 'Sasha', 'Luzoscura', 425000, work)
    rec_stub = _mb_recording(ref_stub, 'Alpha 7 (Radio Edit)', 'Sasha', 'Alpha 7', 210000, None)
    details = {ref_studio: rec_studio, ref_stub: rec_stub}

    monkeypatch.setattr(
        catalog_work_grooming.musicbrainz,
        'recording_candidates',
        lambda *_, **__: [rec_stub, rec_studio],
    )
    monkeypatch.setattr(
        catalog_work_grooming.musicbrainz,
        'recording_details',
        lambda reference, **_: details[reference],
    )

    assert catalog_work_grooming._run_work_one(store, 100)
    assert catalog_work_grooming._run_work_one(store, 101)
    assert catalog_work_grooming._run_work_one(store, 102)
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert memberships[studio['identity_key']] == memberships[dj_mix['identity_key']]
    assert memberships[studio['identity_key']] == memberships[radio_edit['identity_key']]
    assert len({studio['recording_id'], dj_mix['recording_id'], radio_edit['recording_id']}) == 3
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE entity_type='recording'").fetchone()


def test_slightly_duration_shifted_same_release_track_corroborates_unambiguous_work(store, monkeypatch):
    shifted = store.tracks.catalog_subject(store.tracks.upsert_track(
        'vid-shifted', 'Fade Song', 'First', 'First Album (Deluxe Edition)', 209, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-1', album_browse_id='MPREb_1',
    ))
    cover = store.tracks.catalog_subject(store.tracks.upsert_track(
        'vid-cover', 'Fade Song', 'Second', 'Second Album', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-2', album_browse_id='MPREb_2',
    ))
    ref1, ref2, work = str(UUID(int=401)), str(UUID(int=402)), str(UUID(int=903))
    records = {
        ref1: _mb_recording(ref1, 'Fade Song', 'First', 'First Album', 200000, work),
        ref2: _mb_recording(ref2, 'Fade Song', 'Second', 'Second Album', 200000, work),
    }
    monkeypatch.setattr(
        catalog_work_grooming.musicbrainz,
        'recording_candidates',
        lambda _t, artist, **_: [r for r in records.values() if r['artist-credit'][0]['name'] == artist],
    )
    monkeypatch.setattr(
        catalog_work_grooming.musicbrainz,
        'recording_details',
        lambda reference, **_: records[reference],
    )
    assert catalog_work_grooming._run_work_one(store, 100)
    assert catalog_work_grooming._run_work_one(store, 101)
    memberships = store.tracks.version_policy()['confirmed_memberships']
    assert memberships[shifted['identity_key']] == memberships[cover['identity_key']]


@pytest.mark.parametrize('veto', [
    'two-works',
    'partial-relation',
    'medley-title',
    'different-part',
    'unqualified-wrong-release',
    'unqualified-large-duration-shift',
])
def test_unambiguous_work_fallback_vetoes_ambiguous_or_conflicting_evidence(store, monkeypatch, veto):
    title = 'Club Medley (Mixed)' if veto == 'medley-title' else (
        'Alpha 7 (Part 2) [Mixed]' if veto == 'different-part' else (
            'Alpha 7' if veto.startswith('unqualified-') else 'Alpha 7 (Mixed)'
        )
    )
    album = 'Unrelated Studio Album' if veto == 'unqualified-wrong-release' else (
        'Luzoscura' if veto == 'unqualified-large-duration-shift' else 'Global Underground #43 (DJ Mix)'
    )
    duration_s = 260 if veto == 'unqualified-large-duration-shift' else 200
    target = store.tracks.catalog_subject(store.tracks.upsert_track(
        'vid-target', title, 'Sasha', album, duration_s, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-sasha', album_browse_id='MPREb_t',
    ))
    store.tracks.upsert_track('vid-peer', title, 'Peer', 'Peer Album', 200, True)

    ref1, ref2 = str(UUID(int=501)), str(UUID(int=502))
    work1, work2 = str(UUID(int=910)), str(UUID(int=911))
    mb_title = 'Alpha 7 (Part 1)' if veto == 'different-part' else 'Alpha 7'
    attrs = ['partial'] if veto == 'partial-relation' else []
    records = {
        ref1: _mb_recording(ref1, mb_title, 'Sasha', 'Luzoscura', 200000, work1, attributes=attrs),
    }
    if veto == 'two-works':
        records[ref2] = _mb_recording(ref2, 'Alpha 7', 'Sasha', 'Other Album', 215000, work2)

    monkeypatch.setattr(
        catalog_work_grooming.musicbrainz,
        'recording_candidates',
        lambda *_, **__: list(records.values()),
    )
    monkeypatch.setattr(
        catalog_work_grooming.musicbrainz,
        'recording_details',
        lambda reference, **_: records[reference],
    )
    assert catalog_work_grooming._run_work_one(store, 100)
    assert target['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']
