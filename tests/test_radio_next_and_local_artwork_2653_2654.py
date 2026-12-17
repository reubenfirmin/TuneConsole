"""Focused regressions for #2653 (YouTube-first selection + local artwork) and #2654 (On Air Next local handoff)."""
import io
import json
import shutil
import subprocess
from types import SimpleNamespace
import urllib.parse

import pytest

from yt_playlist.controllers.music_api import MusicAPI
from yt_playlist.core.music_api_contract import TrackSelection
from yt_playlist.core.recommendation_pools import RankingChange
from yt_playlist.integrations import deezer as deezer_mod, itunes as itunes_mod
from yt_playlist.library.local_audio_files import file_revision
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.providers import artwork as artwork_provider, coverart, deezer, itunes
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.waterfall import artwork_plan, run_waterfall
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.util.matching import artist_matches
from yt_playlist.web.radio_queue import RadioQueue
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.radio_transitions import prepared_recording_transition, recording_transition


def _local_fixture(store, tmp_path, filename, *, title, artist, duration, mbid, credits=None, version=None):
    path = tmp_path / filename
    path.write_bytes(b'local audio fixture')
    identification = {
        'verified': True,
        'recording_id': mbid,
        'title': title if not version else f'{title} ({version})',
        'artist': artist,
        'duration': duration,
        'musicbrainz_duration': duration,
        'artist_credit': credits or [{'name': artist, 'id': f'mb-{artist.lower().replace(" ", "-")}'}],
    }
    row = {
        'root': str(tmp_path),
        'file': filename,
        'revision': file_revision(path.stat()),
        'title': PathStem(filename),
        'artist': '',
        'duration': duration,
        'tagged': False,
        'identification': identification,
    }
    snapshot = {'folders': {str(tmp_path): {'available': True}}, 'files': {'local-song': row}}
    store.tracks.publish_local_music(snapshot, 20)
    return store.tracks.load_local_music(20)


def PathStem(filename):
    return filename.rsplit('.', 1)[0]


def _make_music_api(store):
    return MusicAPI(
        MusicAPIRepo(store),
        profiles=store.musical_profiles,
        tracks=store.tracks,
        playlists=store.playlists.repository,
        predictions=store.vibe_predictions,
        music=SimpleNamespace(catalog={'tracks': {}, 'copies': {}, 'albums': {}}),
    )


def test_split_cross_provider_artists_link_local_to_youtube_and_keep_homonyms_separate(store, tmp_path, monkeypatch):
    monkeypatch.setattr(LocalMusic, '_schedule_retry', lambda self: None)
    with monkeypatch.context() as patch:
        patch.setattr(store.tracks, 'associate_local_metadata', lambda *a, **k: None)
        yt_entry = store.tracks.upsert_track(
            '9tKBpLKLaIc', 'No Disco (Red Axes Remix)', 'Out of Orbit', 'No Disco', 345, 1,
            artist_browse_id='UC-ooo-yt', thumbnail='https://example.org/nodisco.jpg',
        )
        shpongle = {'name': 'Shpongle', 'id': 'UC-shp-yt'}
        # Split artist rows: YouTube/Deezer `Out of Orbit` vs MusicBrainz/Discogs `Out Of Orbit`.
        store.artists.observe(
            yt_entry, 'Out of Orbit',
            credits=[{'name': 'Out of Orbit', 'id': 'UC-ooo-yt'}, shpongle],
            source='youtube', now=10,
        )
        _local_fixture(
            store, tmp_path,
            'Out of Orbit - No Disco (Red Axes Remix).mp3',
            title='No Disco (Red Axes Remix)',
            artist='Out Of Orbit & Shpongle',
            duration=345,
            mbid='e004f633-9ad6-4d49-b57f-ae3e326e723c',
            credits=[
                {'name': 'Out Of Orbit', 'id': '808bb689-be87-42e4-afc4-14a60811c951'},
                {'name': 'Shpongle', 'id': 'UC-shp-yt'},
            ],
        )
    # Give MusicBrainz Out Of Orbit a MusicBrainz-only row while Shpongle is shared by ID,
    # mirroring real cross-provider artist splitting without merging artist IDs.
    with store.artists.repository.transaction():
        mb_ooo = store.artists.repository.provider_id('musicbrainz', '808bb689-be87-42e4-afc4-14a60811c951')
        yt_ooo = store.artists.repository.provider_id('youtube', 'UC-ooo-yt')
        assert mb_ooo is not None and yt_ooo is not None and mb_ooo != yt_ooo

    assert store.tracks.recording_for_source('9tKBpLKLaIc') != store.tracks.recording_for_source('local-song')
    store.tracks.associate_local_metadata(30)
    assert store.tracks.recording_for_source('9tKBpLKLaIc') == store.tracks.recording_for_source('local-song')

    # Same-provider homonyms (two distinct YouTube channels named Out of Orbit) must NEVER match.
    from yt_playlist.core.recording_matching import performer_ids_equivalent
    assert not performer_ids_equivalent(
        (10,), (20,),
        [{'artist_id': 10, 'key': 'out of orbit', 'providers': frozenset({'youtube'})}],
        [{'artist_id': 20, 'key': 'out of orbit', 'providers': frozenset({'youtube'})}],
    )


def test_verified_local_file_with_filename_typo_links_to_youtube_while_distinct_mix_stays_separate(
    store, tmp_path, monkeypatch
):
    monkeypatch.setattr(LocalMusic, '_schedule_retry', lambda self: None)
    store.tracks.upsert_track(
        'S07r5CrjbEY', 'Stage One (Separation Mix)', 'Space Manoeuvres', None, 483, 1,
        thumbnail='https://example.org/stage-one.jpg',
    )
    _local_fixture(
        store, tmp_path,
        'Space Manoeuvres - Stage One (Seperation Mix).mp3',
        title='Stage One',
        version='Separation Mix',
        artist='Space Manoeuvres',
        duration=484,
        mbid='4999c674-4948-4949-9bac-a490d5759efe',
    )
    assert store.tracks.recording_for_source('local-song') == store.tracks.recording_for_source('S07r5CrjbEY')

    # Contrasting mix names (Mixed vs Unmixed) remain separate even when otherwise close.
    store.tracks.upsert_track('unmixed-yt', 'Atacama (Unmixed)', 'Audiofly', None, 378, 1)
    path = tmp_path / 'Audiofly - Atacama (Mixed).mp3'
    path.write_bytes(b'audio')
    row = {
        'root': str(tmp_path), 'file': path.name, 'revision': file_revision(path.stat()),
        'title': path.stem, 'artist': '', 'duration': 378, 'tagged': False,
        'identification': {
            'verified': True, 'recording_id': '67dcdc42-d267-4ee6-9a09-11aa02454688',
            'title': 'Atacama (Unmixed)', 'artist': 'Audiofly', 'duration': 378, 'musicbrainz_duration': 378,
            'artist_credit': [{'name': 'Audiofly', 'id': 'mb-audiofly'}],
        },
    }
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}}, 'files': {'mixed-local': row}}, 30)
    assert store.tracks.recording_for_source('mixed-local') != store.tracks.recording_for_source('unmixed-yt')


def test_radio_catalog_prefers_youtube_over_local_and_falls_back_to_sibling_artwork(store, tmp_path, monkeypatch):
    monkeypatch.setattr(LocalMusic, '_schedule_retry', lambda self: None)
    # Shared recording with observed YouTube copy (library_origin IS NULL) AND saved local copy (no thumb).
    store.tracks.upsert_track(
        'ytObs123456', 'Prologo', 'Artist One', 'Album One', 240, 1,
        library=False, thumbnail='https://example.org/prologo.jpg',
    )
    _local_fixture(
        store, tmp_path,
        'Artist One - Prologo.mp3',
        title='Prologo',
        artist='Artist One',
        duration=240,
        mbid='aaaaaaaa-1111-4111-8111-111111111111',
    )
    rec_shared = store.tracks.recording_for_source('ytObs123456')
    assert rec_shared == store.tracks.recording_for_source('local-song')

    # Recording whose only playable source is local (thumbnail=None), plus unavailable YouTube sibling with art.
    yt_unavail = store.tracks.upsert_track(
        'ytOld123456', 'Local Only Sibling', 'Artist Two', 'Album Two', 240, 0,
        library=True, thumbnail='https://example.org/sibling.jpg',
    )
    with store.conn:
        store.conn.execute('UPDATE track_sources SET available=0, effective_available=0 WHERE id=?', (yt_unavail,))
    path2 = tmp_path / 'Artist Two - Local Only Sibling.mp3'
    path2.write_bytes(b'audio-2')
    row2 = {
        'root': str(tmp_path), 'file': path2.name, 'revision': file_revision(path2.stat()),
        'title': path2.stem, 'artist': '', 'duration': 240, 'tagged': False,
        'identification': {
            'verified': True, 'recording_id': 'bbbbbbbb-2222-4222-8222-222222222222',
            'title': 'Local Only Sibling', 'artist': 'Artist Two', 'duration': 240, 'musicbrainz_duration': 240,
            'artist_credit': [{'name': 'Artist Two', 'id': 'mb-artist-two'}],
        },
    }
    snap = store.tracks.load_local_music(25)
    snap['files']['local-sib'] = row2
    store.tracks.publish_local_music(snap, 25)
    rec_sibling = store.tracks.recording_for_source('ytOld123456')
    assert rec_sibling == store.tracks.recording_for_source('local-sib')

    store.recommendations.revise_rankings(
        'radio', 'all', 'wheelhouse',
        [RankingChange(rec_shared, 0, 0.9), RankingChange(rec_sibling, 1, 0.8)],
        evaluated_at=100,
    )
    statements = []
    with store.read_view() as reader:
        reader.conn.set_trace_callback(statements.append)
        try:
            rows = reader.radio_catalog.tuning_ranks('radio', 'wheelhouse')
            assert not any('cover_track_default' in sql for sql in statements)
            shortlist = [row for row in rows if row['recording_id'] == rec_sibling]
            selected = reader.recommendations.hydrate_radio_ranks(shortlist)
        finally:
            reader.conn.set_trace_callback(None)
    artwork_queries = [sql for sql in statements if 'cover_track_default' in sql]
    assert len(artwork_queries) == 1
    assert f"WHERE t.id IN ({shortlist[0]['source_id']})" in artwork_queries[0]
    assert selected[0]['thumbnail'] == 'https://example.org/sibling.jpg'
    assert all({'title', 'album', 'year', 'thumbnail'}.isdisjoint(row) for row in rows)
    ranks = {row['recording_id']: row for row in store.recommendations.hydrate_radio_ranks(rows)}
    assert ranks[rec_shared]['video_id'] == 'ytObs123456'
    assert ranks[rec_shared]['title'] == 'Prologo'
    assert ranks[rec_shared]['album'] == 'Album One'
    assert ranks[rec_shared]['local_id'] is None
    assert ranks[rec_shared]['thumbnail'] == 'https://example.org/prologo.jpg'
    assert ranks[rec_sibling]['local_id'] == 'local-sib'
    assert ranks[rec_sibling]['thumbnail'] == 'https://example.org/sibling.jpg'

    api = MusicAPI(
        MusicAPIRepo(store),
        profiles=store.musical_profiles,
        tracks=store.tracks,
        playlists=store.playlists.repository,
        predictions=store.vibe_predictions,
        music=SimpleNamespace(catalog={'tracks': {
            'local-sib': {
                'available': True,
                'recordingReference': None,
                'entry': {'source': 'local', 'mediaUrl': '/local-audio/local-sib', 'thumbnail': None},
            },
        }}),
    )
    assert api.metadata(rec_sibling).artwork == 'https://example.org/sibling.jpg'
    selected = api.select(TrackSelection(track_id=rec_sibling, source='local'))[2]
    assert selected['thumbnail'] == 'https://example.org/sibling.jpg'


def test_artist_matches_and_deezer_lookup_handle_ampersand_collaborations():
    assert artist_matches('Out Of Orbit & Shpongle', ('Out of Orbit', 'Shpongle', 'Red Axes'))
    assert not artist_matches('Above & Beyond', ('Above',))
    assert artist_matches('Above & Beyond', ('Above & Beyond',))

    queries = []

    def open_request(request, *, timeout):
        parsed = urllib.parse.urlsplit(request.full_url)
        if parsed.path == '/search/track':
            q = urllib.parse.parse_qs(parsed.query)['q'][0]
            queries.append(q)
            if q.startswith('artist:"Out Of Orbit"'):
                return io.BytesIO(json.dumps({
                    'data': [{'id': 77, 'title': 'No Disco', 'title_version': '(Red Axes Remix)'}]
                }).encode())
            return io.BytesIO(json.dumps({'data': []}).encode())
        if parsed.path == '/track/77':
            return io.BytesIO(json.dumps({
                'id': 77,
                'title': 'No Disco',
                'title_version': '(Red Axes Remix)',
                'duration': 345,
                'artist': {'name': 'Out of Orbit'},
                'contributors': [{'name': 'Out of Orbit'}, {'name': 'Shpongle'}, {'name': 'Red Axes'}],
                'album': {'id': 900, 'cover_xl': 'https://cdn-images.dzcdn.net/images/cover/abc/500x500.jpg'},
            }).encode())
        if parsed.path == '/album/900':
            return io.BytesIO(json.dumps({'id': 900, 'label': 'Shamanic Tales', 'genres': {'data': []}}).encode())
        raise AssertionError(request.full_url)

    iao = deezer_mod.DeezerIAO(open_fn=open_request, pacer=SimpleNamespace(wait=lambda: None))
    facts = iao.lookup('No Disco (Red Axes Remix)', 'Out Of Orbit & Shpongle', duration=345)
    assert facts['art'] == 'https://cdn-images.dzcdn.net/images/cover/abc/500x500.jpg'
    assert any(q.startswith('artist:"Out Of Orbit"') for q in queries)


def test_itunes_art_fallback_and_incomplete_art_provider_guard(store, monkeypatch):
    clock = [1000.0]

    def open_request(req, *, timeout):
        return io.BytesIO(json.dumps({
            'resultCount': 1,
            'results': [{
                'kind': 'song',
                'trackId': 999,
                'trackName': 'No Disco (Red Axes Remix)',
                'artistName': 'Out Of Orbit & Shpongle',
                'trackTimeMillis': 345_000,
                'primaryGenreName': 'Electronic',
                'artworkUrl100': 'https://is1-ssl.mzstatic.com/image/thumb/Music/source/100x100bb.jpg',
            }],
        }).encode())

    monkeypatch.setattr(itunes, '_iao', itunes_mod.ITunesIAO(
        open_fn=open_request, pacer=SimpleNamespace(wait=lambda: None),
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
    ))
    store.genres.set_genres(['Electronic'])
    res = itunes.probe({'title': 'No Disco (Red Axes Remix)', 'artist': 'Out Of Orbit & Shpongle', 'duration_s': 345})
    assert res.fields == {'art': 'https://is1-ssl.mzstatic.com/image/thumb/Music/source/500x500bb.jpg'}

    plan_art, _, plan_source = artwork_plan(
        {'thumbnail': None},
        [EnrichmentResult('deezer', {}), res],
    )
    assert plan_art == 'https://is1-ssl.mzstatic.com/image/thumb/Music/source/500x500bb.jpg'
    assert plan_source == 'itunes'

    entry = store.tracks.upsert_track('it-art-1', 'No Disco (Red Axes Remix)', 'Out Of Orbit & Shpongle', None, 345)
    run_waterfall(
        store,
        [store.tracks.track_for_waterfall(entry)],
        [{'name': 'deezer', 'enabled': True}, {'name': 'itunes', 'enabled': True}],
        lambda _e: None,
        registry={
            'deezer': SimpleNamespace(
                name='deezer', available=lambda _s: True, tripped=lambda: False,
                probe=lambda _t, _s=None: EnrichmentResult('deezer', {}),
            ),
            'itunes': itunes,
        },
        now_fn=lambda: clock[0],
    )
    assert store.tracks.catalog_subject(entry)['thumbnail'] == 'https://is1-ssl.mzstatic.com/image/thumb/Music/source/500x500bb.jpg'
    assert store.tracks.artwork_source(entry) == 'itunes'

    # Incomplete art providers (e.g. MusicBrainz failed / skipped) must NOT stamp permanent 'absent'.
    incomplete = store.tracks.upsert_track('incomplete-1', 'Pending Song', 'Some Artist', None, 210)
    run_waterfall(
        store,
        [store.tracks.track_for_waterfall(incomplete)],
        [{'name': 'musicbrainz', 'enabled': True}, {'name': 'deezer', 'enabled': True}],
        lambda _e: None,
        registry={
            'musicbrainz': SimpleNamespace(
                name='musicbrainz', available=lambda _s: True, tripped=lambda: False,
                probe=lambda _t, _s=None: (_ for _ in ()).throw(RuntimeError('mb offline')),
            ),
            'deezer': SimpleNamespace(
                name='deezer', available=lambda _s: True, tripped=lambda: False,
                probe=lambda _t, _s=None: EnrichmentResult('deezer', {}),
            ),
        },
        now_fn=lambda: clock[0],
    )
    assert store.enrichment_state.repository.artwork_state(incomplete) is None


def test_local_absent_artwork_backfill_tries_providers_once_and_stamps_exhausted(store, tmp_path, monkeypatch):
    from yt_playlist.enrich.artwork import retry_due

    monkeypatch.setattr(LocalMusic, '_schedule_retry', lambda self: None)
    with store.conn:
        rec1 = store.conn.execute(
            "INSERT INTO recordings(identity_key,title,artist,effective_title,effective_artist,has_saved_source) "
            "VALUES ('k1','Found Art','Artist A','Found Art','Artist A',1)"
        ).lastrowid
        e1 = store.conn.execute(
            "INSERT INTO track_sources(recording_id,source_type,local_id,local_root,local_path,"
            "local_present,library_origin,title,artist,duration_s,available,effective_available,artwork_status,artwork_error) "
            "VALUES (?,'local','loc-1',?,'/tmp/1.mp3',1,'local_music','Found Art','Artist A',200,1,0,'absent','')",
            (rec1, str(tmp_path)),
        ).lastrowid
        rec2 = store.conn.execute(
            "INSERT INTO recordings(identity_key,title,artist,effective_title,effective_artist,has_saved_source) "
            "VALUES ('k2','No Art','Artist B','No Art','Artist B',1)"
        ).lastrowid
        e2 = store.conn.execute(
            "INSERT INTO track_sources(recording_id,source_type,local_id,local_root,local_path,"
            "local_present,library_origin,title,artist,duration_s,available,effective_available,artwork_status,artwork_error) "
            "VALUES (?,'local','loc-2',?,'/tmp/2.mp3',1,'local_music','No Art','Artist B',200,1,0,'absent','')",
            (rec2, str(tmp_path)),
        ).lastrowid

    assert store.enrichment_state.artwork_retry_status()['count'] == 2

    monkeypatch.setattr(deezer, 'available', lambda _s=None: True)
    monkeypatch.setattr(deezer, 'tripped', lambda: False)
    monkeypatch.setattr(
        deezer, 'lookup',
        lambda title, artist, **_k: {'art': 'https://dz.example/cover.jpg'} if title == 'Found Art' else {},
    )
    monkeypatch.setattr(itunes, 'tripped', lambda: False)
    monkeypatch.setattr(itunes._iao, 'lookup', lambda *a, **k: None)
    monkeypatch.setattr(coverart, 'lookup', lambda _ids: coverart.CoverResult('absent'))

    assert retry_due(store, lambda: 2000.0) == 1
    assert store.tracks.catalog_subject(e1)['thumbnail'] == 'https://dz.example/cover.jpg'
    assert store.tracks.artwork_source(e1) == 'deezer'
    assert store.enrichment_state.repository.artwork_state(e1)['status'] == 'found'

    assert retry_due(store, lambda: 2000.0) == 1
    state2 = store.enrichment_state.repository.artwork_state(e2)
    assert state2['status'] == 'absent'
    assert store.conn.execute('SELECT artwork_error FROM track_sources WHERE id=?', (e2,)).fetchone()[0] == 'exhausted'
    assert store.enrichment_state.artwork_retry_status()['count'] == 0
    assert store.enrichment_state.due_artwork_retries(3000.0, limit=10) == []


def test_radio_select_queue_fill_and_transitions_notify_playback():
    notified = []

    class FakeLive:
        def notify(self, topic):
            notified.append(topic)

    mgr = SimpleNamespace(
        ctx=SimpleNamespace(now_fn=lambda: 100.0, live_events=FakeLive()),
        listening=SimpleNamespace(write_menu_capture=lambda *a, **k: None),
        recordings=SimpleNamespace(entries=lambda *a, **k: []),
    )
    mgr._notify_ui = lambda **kw: PlaylistRadio._notify_ui(mgr, **kw)
    PlaylistRadio._finish_select(mgr, SimpleNamespace(), {'ok': True}, None, None, None, {'active': True})
    assert 'radio' in notified and 'playback' in notified

    from contextlib import nullcontext
    import threading

    queue_notified = []
    rq = RadioQueue(
        SimpleNamespace(accepting=True, worker_run=lambda _name: nullcontext()),
        SimpleNamespace(lock=threading.RLock(), policy=None),
        SimpleNamespace(),
        None,
        current=lambda _s: True,
        persist=lambda _s: None,
        notify=lambda *, playback=False: queue_notified.append(playback),
        deliver=lambda _s: None,
    )
    rq.fill_forward = lambda _s, _pos: True
    sess = SimpleNamespace(position=0, stop=SimpleNamespace(is_set=lambda: False), directions=SimpleNamespace(slots=()))
    rq.directions.active_replacing = lambda _s: False
    rq._refill(sess)
    assert queue_notified == [True]

    # Legacy 0-arg notify callbacks remain supported.
    legacy_calls = []
    rq_legacy = RadioQueue(
        SimpleNamespace(accepting=True, worker_run=lambda _name: nullcontext()),
        SimpleNamespace(lock=threading.RLock(), policy=None),
        SimpleNamespace(),
        None,
        current=lambda _s: True,
        persist=lambda _s: None,
        notify=lambda: legacy_calls.append(True),
        deliver=lambda _s: None,
    )
    rq_legacy.fill_forward = lambda _s, _pos: True
    rq_legacy.directions.active_replacing = lambda _s: False
    rq_legacy._refill(sess)
    assert legacy_calls == [True]

    # radio_transitions notifies playback=True on unplayed recovery.
    import threading
    from contextlib import nullcontext
    from yt_playlist.web.radio_state import Phase, Session

    trans_notified = []
    cand = SimpleNamespace(retain=lambda *a, **k: None, close=lambda: None)
    s = Session(cand, 'Radio Session', local_id=10, phase=Phase.PLAYING, episode_id='ep-1', tracks=[
        {'key': 'k1', 'recording_id': 1}, {'key': 'k2', 'recording_id': 2},
    ])
    fake_radio = SimpleNamespace(
        session=s,
        lock=threading.RLock(),
        operation=nullcontext(),
        ctx=SimpleNamespace(
            store=SimpleNamespace(
                playlists=SimpleNamespace(device_playlist=lambda _pid: {
                    'entries': [
                        {'id': 101, 'recording_id': 1, 'identity_key': 'k1'},
                        {'id': 102, 'recording_id': 2, 'identity_key': 'k2'},
                    ]
                }),
            ),
            now_fn=lambda: 100.0,
        ),
        recordings=SimpleNamespace(entries=lambda *_a, **_k: [{'recordingId': 2}]),
        queue=SimpleNamespace(prepare=lambda *_a: None),
        work=SimpleNamespace(submit=lambda *_a, **_k: SimpleNamespace(add_done_callback=lambda _cb: None)),
        _save_recording_progress=lambda *_a: None,
        _recording_progress_finished=lambda *_a: None,
        _is_current=lambda curr: curr is s,
        _end_occurrence=lambda *_a: True,
        _ensure_monitor=lambda *_a, **_k: None,
        _notify_ui=lambda *, playback=False: trans_notified.append(playback),
    )
    assert prepared_recording_transition(
        fake_radio, 'ep-1', 101, unplayed=True, unplayed_reason='youtube_unplayable', ending=None,
    )['ok'] is True
    assert trans_notified == [True]


def test_playback_controller_next_after_stream_switch_to_local_and_post_reload_adoption():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js required')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let fetchCalls = [];
let nextCalls = 0;
let continueCalls = [];
let localStarted = [];

class FakeAudio {
  constructor() { this.listeners = new Map(); this.duration = 180; this.currentTime = 0; this.volume = 1; this.playbackRate = 1; }
  addEventListener(type, fn) { (this.listeners.get(type) || this.listeners.set(type, new Set()).get(type)).add(fn); }
  removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }
  getAttribute(name) { return name === 'src' ? this.src ?? null : null; }
  removeAttribute(name) { if (name === 'src') delete this.src; }
  remove() { assert.equal(this.getAttribute('src'), null); }
  load() {}
  pause() {}
  async play() { localStarted.push(this.src); }
}

const storage = new Map();
const localStore = {
  getItem: k => storage.get(k) ?? null,
  setItem: (k, v) => storage.set(k, v),
  removeItem: k => storage.delete(k),
};

const nowPlaying = {
  video_id: 'yt1',
  playback_id: 'tok1',
  playlist_ytm_id: 'PL1',
  output_ready: true,
  paused: false,
  ended: false,
  snapshot_age: 0.1,
  queue_entry: {
    source: 'youtube',
    videoId: 'yt1',
    recordingId: 1,
    playlistId: 10,
    occurrenceId: 1,
    duration: 200,
    radio: {episode_id: 'ep1'},
    localAfter: false,
  },
};

const window = {
  location: {origin: 'http://127.0.0.1:8765', href: 'http://127.0.0.1:8765/'},
  localStorage: localStore,
  sessionStorage: localStore,
  navigator: {locks: {async request(_name, _opts, fn) { return await fn({}); }}},
  addEventListener() {},
  dispatchEvent() {},
  playbackStatus: {
    snapshot: {connected: true, now_playing: nowPlaying},
    refresh() {},
  },
};

const context = vm.createContext({
  window,
  Audio: FakeAudio,
  document: {
    currentScript: {src: 'http://127.0.0.1:8765/static/playback-controller.js?v=test'},
    body: {appendChild: el => el},
    createElement: () => new FakeAudio(),
    addEventListener() {},
    querySelectorAll() { return []; },
  },
  navigator: window.navigator,
  performance: {now: () => 1000},
  crypto: require('node:crypto').webcrypto,
  localStorage: localStore,
  sessionStorage: localStore,
  URL, URLSearchParams, AbortController, AbortSignal,
  CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o?.detail; } },
  setTimeout, clearTimeout, console,
  fetch: async (url, opts) => {
    const path = String(url);
    fetchCalls.push({path, opts});
    if (path.startsWith('/playback/playlist/')) {
      const occ2 = path.includes('/2');
      return {ok: true, json: async () => ({entry: occ2 ? {
        source: 'local', recordingId: 2, playlistId: 10, occurrenceId: 2,
        title: 'Local Up Next', artist: 'Local Artist', mediaUrl: '/local-audio/2', radio: {episode_id: 'ep1'},
      } : {
        source: 'youtube', videoId: 'yt1', recordingId: 1, playlistId: 10, occurrenceId: 1,
        duration: 200, radio: {episode_id: 'ep1'},
      }})};
    }
    if (path.startsWith('/play')) return {ok: true, json: async () => ({ok: true, playback_id: 'tok1'})};
    if (path.startsWith('/now-playing/next')) { nextCalls++; return {ok: true, json: async () => ({ok: true})}; }
    if (path.startsWith('/now-playing/toggle')) return {ok: true, json: async () => ({ok: true, paused: true})};
    if (path.startsWith('/radio/continue')) {
      continueCalls.push(JSON.parse(opts.body));
      return {ok: true, json: async () => ({ok: true, entries: [{
        source: 'local', recordingId: 2, playlistId: 10, occurrenceId: 2,
        title: 'Local Up Next', artist: 'Local Artist', mediaUrl: '/local-audio/2', radio: {episode_id: 'ep1'},
      }]})};
    }
    return {ok: true, json: async () => ({ok: true})};
  },
});

for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}

(async () => {
  const yt = window.playbackController;

  // 1) Start with YouTube entry + localAfter=false, then switch stream so localAfter becomes true.
  await yt.play([
    {
      source: 'youtube', videoId: 'yt1', recordingId: 1, playlistId: 10, occurrenceId: 1,
      duration: 200, radio: {episode_id: 'ep1'}, localAfter: false,
    },
    {
      source: 'local', recordingId: 2, playlistId: 10, occurrenceId: 2,
      title: 'Local Up Next', artist: 'Local Artist', mediaUrl: '/local-audio/2', radio: {episode_id: 'ep1'},
    },
  ]);

  // Switch back to a YouTube-head stream first -> truncates cached local successor and calls /now-playing/next.
  nowPlaying.queue_entry = {...nowPlaying.queue_entry, localAfter: false};
  await yt.observeYouTube({connected: true, now_playing: nowPlaying}, 2000);
  await yt.command('next', 'yt1');
  assert.equal(nextCalls, 1, 'After switching to a YouTube-head stream, Next must route to /now-playing/next');
  assert.equal(continueCalls.length, 0);

  // Switch stream to a local-only head -> pushed playback snapshot flips localAfter=true.
  nowPlaying.queue_entry = {...nowPlaying.queue_entry, localAfter: true};
  await yt.observeYouTube({connected: true, now_playing: nowPlaying}, 3000);
  await yt.command('next', 'yt1');
  assert.equal(nextCalls, 1, 'Next after switching to local-only stream must NOT call /now-playing/next');
  assert.equal(continueCalls.length, 1, 'Next after switching to local-only stream must advance via /radio/continue');
  assert.deepEqual(localStarted, ['/local-audio/2']);

  // 2) Dislike-skip (ratingAdvance=true) while Up Next is local also hands off to local audio.
  continueCalls = [];
  localStarted = [];
  await yt.play([{
    source: 'youtube', videoId: 'yt1', recordingId: 1, playlistId: 10, occurrenceId: 1,
    duration: 200, radio: {episode_id: 'ep1'},
  }]);
  nowPlaying.queue_entry = {...nowPlaying.queue_entry, localAfter: true};
  await yt.observeYouTube({connected: true, now_playing: nowPlaying}, 4000);
  await yt.command('next', 'yt1', true);
  assert.equal(nextCalls, 1, 'Dislike-skip before local track must not call /now-playing/next');
  assert.equal(continueCalls.length, 1);
  assert.deepEqual(localStarted, ['/local-audio/2']);

  // 3) Post-reload / empty #current: live snapshot has queue_entry.localAfter=true.
  await yt.stop();
  continueCalls = [];
  localStarted = [];
  nowPlaying.queue_entry = {...nowPlaying.queue_entry, localAfter: true};
  await yt.command('next', 'yt1');
  assert.equal(nextCalls, 1, 'Post-reload Next before local track must adopt and use /radio/continue');
  assert.equal(continueCalls.length, 1);
  assert.deepEqual(localStarted, ['/local-audio/2']);

  process.exit(0);
})().catch(err => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run([node, '-e', script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout



def test_2653_youtube_coverart_retry_does_not_call_deezer_or_itunes(store, monkeypatch):
    from yt_playlist.enrich.artwork import retry_due
    from yt_playlist.providers import coverart, deezer

    tid = store.tracks.upsert_track('yt-retry-1', 'Retry Song', 'Retry Artist', None, 210)
    store.enrichment_state.record_artwork_result(
        tid, ['rel-1'], coverart.CoverResult('retry', retry_in=60, error='busy'), 1000.0
    )

    monkeypatch.setattr(deezer, 'lookup', lambda *_a, **_kw: pytest.fail('deezer must not run on CoverArt retry'))
    monkeypatch.setattr(itunes._iao, 'lookup', lambda *_a, **_kw: pytest.fail('itunes must not run on CoverArt retry'))
    monkeypatch.setattr(
        coverart, 'lookup',
        lambda release_ids: coverart.CoverResult('found', 'https://cover.example/rel-1.jpg')
        if release_ids == ['rel-1'] else pytest.fail(release_ids),
    )

    assert retry_due(store, lambda: 1060.0) == 1
    assert store.tracks.catalog_subject(tid)['thumbnail'] == 'https://cover.example/rel-1.jpg'
    assert not deezer.tripped()
    assert not itunes.tripped()


def test_2653_local_artwork_backfill_respects_disabled_providers(store, tmp_path, monkeypatch):
    from yt_playlist.enrich.artwork import retry_due
    from yt_playlist.providers import deezer, enrichment

    monkeypatch.setattr(LocalMusic, '_schedule_retry', lambda self: None)
    enrichment.save_config(store, [
        {'name': 'musicbrainz', 'enabled': True},
        {'name': 'deezer', 'enabled': False},
        {'name': 'itunes', 'enabled': False},
    ])
    with store.conn:
        rec = store.conn.execute(
            "INSERT INTO recordings(identity_key,title,artist,effective_title,effective_artist,has_saved_source) "
            "VALUES ('k-disabled','Hidden Art','Artist D','Hidden Art','Artist D',1)"
        ).lastrowid
        eid = store.conn.execute(
            "INSERT INTO track_sources(recording_id,source_type,local_id,local_root,local_path,"
            "local_present,library_origin,title,artist,duration_s,available,effective_available,artwork_status,artwork_error) "
            "VALUES (?,'local','loc-dis',?,'/tmp/dis.mp3',1,'local_music','Hidden Art','Artist D',200,1,0,'absent','')",
            (rec, str(tmp_path)),
        ).lastrowid

    monkeypatch.setattr(deezer, 'lookup', lambda *_a, **_kw: pytest.fail('disabled deezer must not be called'))
    monkeypatch.setattr(itunes._iao, 'lookup', lambda *_a, **_kw: pytest.fail('disabled itunes must not be called'))

    assert retry_due(store, lambda: 100.0) == 1
    row = store.conn.execute('SELECT artwork_status, artwork_error FROM track_sources WHERE id=?', (eid,)).fetchone()
    assert dict(row) == {'artwork_status': 'absent', 'artwork_error': 'exhausted'}
    assert store.enrichment_state.due_artwork_retries(100.0, limit=10) == []
