"""Focused checks for #2202: truthful Local identification progress and duplicate-file disambiguation."""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from yt_playlist.library import local_music
from yt_playlist.providers import acoustid, musicbrainz
from yt_playlist.web.app import create_app


MBID_A = '11111111-1111-4111-8111-111111111111'
MBID_B = '22222222-2222-4222-8222-222222222222'
MBID_C = '33333333-3333-4333-8333-333333333333'
MBID_D = '44444444-4444-4444-8444-444444444444'


def _make_file(folder, name):
    path = folder / name
    path.write_bytes(f'audio-fixture-{name}'.encode())
    return {
        'root': str(folder),
        'file': name,
        'revision': local_music.file_revision(path.stat()),
        'title': path.stem,
        'artist': '',
        'duration': 200,
        'tagged': False,
    }


def _verified(mbid, title, artist, album='Everyday EP', year='2025'):
    return {
        'verified': True,
        'recording_id': mbid,
        'title': title,
        'artist': artist,
        'album': album,
        'year': year,
        'duration': 200,
        'release_details': [{'id': f'rel-{mbid}', 'title': album, 'date': f'{year}-01-01'}],
    }


def test_identified_tracks_running_background_catalog_search_do_not_show_identifying_banner(
        store, tmp_path, monkeypatch):
    """When all tracks are already Identified (Unidentified == 0), background catalog-review
    or release-detail follow-up must run quietly without exposing identification_progress."""
    row1 = {**_make_file(tmp_path, 'one.mp3'), 'identification': _verified(MBID_A, 'One', 'Artist')}
    row2 = {**_make_file(tmp_path, 'two.mp3'), 'identification': _verified(MBID_B, 'Two', 'Artist')}
    store.tracks.publish_local_music(
        {'folders': {str(tmp_path): {'available': True, 'indexed': 2}},
         'files': {'local-1': row1, 'local-2': row2}}, 1)
    monkeypatch.setattr(acoustid, 'configured', lambda *_a: True)

    observed_progress = []
    launched = []

    class ManualWork:
        accepting = True
        coordinator = SimpleNamespace(cancel=lambda *a, **kw: None)

        def checkpoint(self):
            pass

        def schedule(self, _name, fn, delay=0):
            pass

        def start_worker(self, target, args=(), **_kw):
            launched.append((target, args))

    music = local_music.LocalMusic(store, ManualWork(), lambda: False, now=lambda: 100.0)
    # Pending items exist only for background catalog-review population on already-identified tracks.
    assert len(list(music._pending_identification())) == 2

    music._resume_identification()
    assert len(launched) == 1
    assert music.identification_progress is None
    assert music._identification_active is True

    # Run the queued 1-item follow-up work and verify progress stays None throughout.
    orig_find = music._find_catalog_candidates
    def spy_find(*a, **kw):
        observed_progress.append(music.identification_progress)
        return orig_find(*a, **kw)
    monkeypatch.setattr(music, '_find_catalog_candidates', spy_find)

    target, args = launched.pop(0)
    target(*args)
    assert observed_progress == [None]
    assert music.identification_progress is None
    assert music._identification_active is False

    # Local tracks page must show Identified 2 / Unidentified 0 and NO "Identifying local tracks…" banner.
    app = create_app(store, dict, background_work=False, now_fn=lambda: 100.0)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        html = client.get('/library/local').text
    assert 'Identifying local tracks' not in html
    assert 'Identified <span>2</span>' in html
    assert 'Unidentified <span>0</span>' in html


def test_unidentified_progress_counts_up_cumulatively_and_excludes_already_identified_followup(
        store, tmp_path, monkeypatch):
    """Unidentified tracks are prioritized first and checked advances 0 -> 1 -> 2 -> None across
    consecutive 1-item turns, ignoring already-identified background follow-ups in the total."""
    files = {
        'local-verified': {**_make_file(tmp_path, 'already.mp3'),
                           'identification': _verified(MBID_D, 'Already', 'Artist')},
        'local-u1': _make_file(tmp_path, 'u1.mp3'),
        'local-u2': _make_file(tmp_path, 'u2.mp3'),
        'local-u3': _make_file(tmp_path, 'u3.mp3'),
    }
    mbids = {'local-u1': MBID_A, 'local-u2': MBID_B, 'local-u3': MBID_C}
    store.tracks.publish_local_music(
        {'folders': {str(tmp_path): {'available': True}}, 'files': files}, 1)
    monkeypatch.setattr(acoustid, 'configured', lambda *_a: True)

    launched = []

    class ManualWork:
        accepting = True
        coordinator = SimpleNamespace(cancel=lambda *a, **kw: None)

        def checkpoint(self):
            pass

        def schedule(self, _name, fn, delay=0):
            pass

        def start_worker(self, target, args=(), **_kw):
            launched.append((target, args))

    music = local_music.LocalMusic(store, ManualWork(), lambda: False, now=lambda: 100.0)

    def fake_audio(_root, row):
        key = next(k for k, f in files.items() if f['file'] == row['file'])
        return {
            'reason': 'metadata_pending',
            'candidates': [{'recording_id': mbids[key], 'score': 0.99, 'acoustid_id': 'ac', 'confirmable': True}],
        }

    monkeypatch.setattr(music, '_identify_audio', fake_audio)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda mbid, **_kw: {
        'id': mbid, 'title': f'Title {mbid[:4]}', 'artist-credit': [{'name': 'Artist'}], 'length': 200000,
    })

    # Turn 1: 3 unidentified tracks (already-identified track excluded from total!), starts at 0 of 3.
    music._resume_identification()
    assert music.identification_progress == {'checked': 0, 'total': 3}
    target, (batch1, epoch) = launched.pop(0)
    assert batch1[0][0] != 'local-verified'
    target(batch1, epoch)
    assert music.identification_progress == {'checked': 1, 'total': 3}

    # Turn 2: stays at 1 of 3 while second unidentified file runs, then advances to 2 of 3.
    music._resume_identification()
    assert music.identification_progress == {'checked': 1, 'total': 3}
    target, (batch2, epoch) = launched.pop(0)
    assert batch2[0][0] != 'local-verified'
    target(batch2, epoch)
    assert music.identification_progress == {'checked': 2, 'total': 3}

    # Turn 3: final unidentified track completes -> banner clears even though catalog-review
    # follow-ups remain for all 4 now-identified tracks.
    music._resume_identification()
    assert music.identification_progress == {'checked': 2, 'total': 3}
    target, (batch3, epoch) = launched.pop(0)
    assert batch3[0][0] != 'local-verified'
    target(batch3, epoch)
    assert music.identification_progress is None
    assert len(list(music._pending_identification())) > 0

    # Turn 4: follow-up work runs quietly with identification_progress staying None.
    music._resume_identification()
    assert len(launched) == 1
    assert music.identification_progress is None


def test_duplicate_local_files_for_same_recording_show_filename_in_folder_cell(store, tmp_path):
    """Option A: when two local files map to the same recording, show each file's filename in the
    Folder cell so both rows are distinguishable; keep single-file recordings uncluttered."""
    dup_a = {
        **_make_file(tmp_path, '11 - Stranger In A Strange World [luJ183Vc5uM].mp3'),
        'identification': _verified(MBID_A, 'Stranger in a Strange World', 'Guy J'),
    }
    dup_b = {
        **_make_file(tmp_path, 'Guy J - Stranger In A Strange World.mp3'),
        'identification': _verified(MBID_A, 'Stranger in a Strange World', 'Guy J'),
    }
    single = {
        **_make_file(tmp_path, 'Unique Song.mp3'),
        'identification': _verified(MBID_B, 'Unique Song', 'Other Artist'),
    }
    store.tracks.publish_local_music(
        {'folders': {str(tmp_path): {'available': True, 'indexed': 3}},
         'files': {'local-dup-a': dup_a, 'local-dup-b': dup_b, 'local-single': single}}, 1)

    app = create_app(store, dict, background_work=False, now_fn=lambda: 100.0)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        html = client.get('/library/local').text

    assert '11 - Stranger In A Strange World [luJ183Vc5uM].mp3' in html
    assert 'Guy J - Stranger In A Strange World.mp3' in html
    assert html.count('class="local-track-filename"') == 2
    assert '<span class="local-track-filename">Unique Song.mp3</span>' not in html


def test_local_tracks_stale_detail_mismatch_avoids_204_freeze(store, tmp_path, monkeypatch):
    """#2428: if SQLite detail lags behind LocalMusic's published recordingId, refresh_url must not
    carry the converged revision so the next HTMX poll renders 200 instead of freezing on 204."""
    row = {
        **_make_file(tmp_path, 'Z duplicate.wav'),
        'identification': _verified(MBID_A, 'First local', 'Artist'),
    }
    store.tracks.publish_local_music(
        {'folders': {str(tmp_path): {'available': True, 'indexed': 1}},
         'files': {'local-dup': row}}, 1)

    app = create_app(store, dict, background_work=False, now_fn=lambda: 100.0)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        orig_registered = store.charts.registered_album_tracks
        monkeypatch.setattr(
            store.charts, 'registered_album_tracks',
            lambda local_ids: [{**item, 'recording_id': -999} for item in orig_registered(local_ids)],
        )
        html = client.get('/library/local').text
        assert 'revision=&' in html or 'revision="' in html
        # Restoring aligned SQLite detail: polling the emitted empty-revision refresh_url returns 200, not 204.
        monkeypatch.setattr(store.charts, 'registered_album_tracks', orig_registered)
        resp = client.get('/library/local/tracks?q=&page=1&status=all&sort=title&direction=asc&revision=')
        assert resp.status_code == 200
