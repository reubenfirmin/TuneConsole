"""Spotify import regressions using saved export spellings and controlled provider responses."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest

from yt_playlist.controllers.history_imports import HistoryImports
from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.controllers.spotify_library import prepare_spotify_library
from yt_playlist.controllers.spotify_library_albums import resolve_album_evidence
from yt_playlist.core.recording_matching import import_spelling_agrees
from yt_playlist.core.work_budget import WorkClosing
from yt_playlist.library.spotify_transfer_policy import ImportProgress
from yt_playlist.util.retry import with_retry
from yt_playlist.web.jobs import SyncJobs


def test_two_spotify_submissions_share_one_queued_history_import():
    work = Mock()
    jobs = SyncJobs()
    command = HistoryImports(jobs=jobs, work=work, settings=Mock(), history=Mock(),
        importers={}, seed_spotify=Mock(), seed_takeout=Mock(), resolve_spotify=Mock(), now=lambda: 1)
    barrier = threading.Barrier(2)

    def submit():
        barrier.wait(timeout=3)
        return command.start('spotify', b'export')

    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(submit) for _ in range(2)]
        assert [r.result()['status'] for r in results] == ['queued', 'queued']
    work.start_worker.assert_called_once()
    job = jobs.latest('history_import', {'source': 'spotify'})
    job.events.append({'text': 'Matching 120 plays'})
    assert command.current_state('spotify')['message'] == 'Matching 120 plays'
    assert command.current_state('spotify')['status'] == 'running'


def test_storm_uses_available_catalog_remix_before_provider_search():
    wanted = dict(title='Afterglow (Kasblanca VIP Remix)', artist='Bob Moses',
                  artists=[{'name': 'Bob Moses'}, {'name': 'Kasablanca'}], duration_s=298.48)
    song = dict(video_id='Z2WlxLWIisY', title='Afterglow (Kasablanca VIP Remix)',
                artist='Bob Moses', duration_seconds=299, recording_id=2513)
    client = Mock()
    client.get_song.return_value = {'playabilityStatus': {'status': 'OK'},
                                    'videoDetails': {'videoId': song['video_id']}}
    matcher = RecordingMatcher([song])
    assert matcher.youtube(wanted, client, spelling=True)['match']['videoId'] == song['video_id']
    client.search.assert_not_called()
    client.get_song.assert_called_once_with(song['video_id'])
    for replacement in [dict(duration_seconds=287), dict(artist='Other'),
                        dict(title='Afterglow (Kasablanca Dub Remix)')]:
        assert not import_spelling_agrees(wanted, {**song, **replacement})
    client.search.return_value = []
    client.get_song.return_value = {'playabilityStatus': {'status': 'UNPLAYABLE'}}
    assert not RecordingMatcher([song]).youtube(wanted, client, spelling=True, enrich=False)['match']
    assert not import_spelling_agrees(
        dict(title='Out of Time (Club Mix)', artist='Artist', duration_s=299),
        dict(title='Out of Time (Club Remix)', artist='Artist', duration_s=299))


@pytest.mark.parametrize('title, artist, other_title, other_artist, seconds', [
    ('Trambolla', 'André Galluzzi, Dana Ruh', 'Trambolla', 'Andre Galuzzi, Dana Ruh', 551),
    ('Le Voie Le Soleil (W.O.W Edit)', 'Patrick Prins', 'Le oie Le Soleil (WOW Edit)', 'Patrick Prins', 351),
    ('Wave - R.A.F. Edit Mix', 'Sosa, Taucher', 'Wave (Raf Edit Mix)', 'Sosa, DJ Taucher', 359),
    ('Groove Is In The Heart ((Club Mix))', 'The InCrowd', 'Groove Is in the Heart (Club Mix)', 'In-Crowd', 355),
    ('Alpha Wave - Plastikman Acid House Remix', 'System 7, Richie Hawtin',
     'Alphawave (Plastikman Acid House Mix)', 'System 7', 643),
])
def test_spelling_corrections_require_timing(title, artist, other_title, other_artist, seconds):
    wanted = dict(title=title, artist=artist, duration_s=seconds - .5)
    candidate = dict(title=other_title, artist=other_artist, duration_seconds=seconds)
    assert import_spelling_agrees(wanted, candidate)
    assert not import_spelling_agrees(wanted, {**candidate, 'duration_seconds': None})


@pytest.mark.parametrize('title,artist,other_title,credit,release', [
    ("Don't Go", 'YAZ', "Don't Go", 'Yazoo', "Upstairs at Eric’s"),
    ('All Along the Watchtower', 'Jimi Hendrix', 'All Along the Watchtower',
     'The Jimi Hendrix Experience', 'Electric Ladyland'),
    ('Wounds [Mix Cut] - Original Mix', '16BL', 'Wounds [Mix Cut]', '16 Bit Lolitas',
     'Warung Brazil 2012 - presented by 16 Bit Lolitas (Mixed Version)'),
    ('La Weá', 'La Cumbia Chicharra', 'La Weá (feat. Émilie Rambaud)', 'Cumbia Chicharra', 'Hijo de Tigre'),
])
def test_shortened_credits_need_independent_release_support(title, artist, other_title, credit, release):
    wanted = dict(title=title, artist=artist, duration_s=357, album=release)
    if artist.startswith('La '):
        wanted['artists'] = [{'name': artist}, {'name': 'Emilie Rambaud'}]
    candidate = dict(title=other_title, artist=credit, duration_seconds=357, album=release)
    assert import_spelling_agrees(wanted, candidate)
    assert not import_spelling_agrees(wanted, {**candidate, 'album': 'Different'})
    assert not import_spelling_agrees(wanted, {**candidate, 'title': other_title + ' (Instrumental)'})


def test_shutdown_stops_retries_and_the_rest_of_the_export():
    stop = Mock(side_effect=WorkClosing('stop'))
    with pytest.raises(WorkClosing):
        with_retry(stop, sleep=pytest.fail)
    stop.assert_called_once()
    remote = Mock()
    remote.search.side_effect = WorkClosing('stop')
    track = dict(title='Song', artist='Artist', album='', uri='')
    with pytest.raises(WorkClosing):
        prepare_spotify_library(dict(playlists=[dict(name='Mix', tracks=[track, track])],
                                     albums=[dict(title='Album', artist='Artist')]), remote)
    remote.search.assert_called_once()


def test_cooldown_does_not_grow_the_original_traceback():
    outage = RuntimeError('503')
    evidence = Mock()
    evidence.resolve_linked_releases.return_value = SimpleNamespace(status='deferred', error=outage)
    for number in range(8):
        source = {'title': 'Album', 'artist': 'Artist', 'uri': f'spotify:album:{number}'}
        with pytest.raises(RuntimeError, match='503') as failure:
            resolve_album_evidence(Mock(), source, [dict(source, confident=True)], evidence)
        assert failure.value.__cause__ is outage
        assert outage.__traceback__ is None


def test_confirmed_spotify_receipt_ahead_of_job_checkpoint_keeps_local_additions():
    source = {'playlists': [dict(name='Mix', tracks=[])], 'albums': []}
    row = dict(name='Mix', status='failed', reason='transfer_failed', tracks_unmatched=0,
               tracks_added=1, pending_additions=2)
    progress = ImportProgress(source, {'details': {'playlists': [row]}}, Mock())
    report = progress.finish({'details': {'playlists': [dict(name='Mix', status='skipped',
        reason='previously_imported', tracks_added=0, tracks_unmatched=0)]}})
    assert report['playlists_imported'] == 1 and report['playlists_skipped'] == 0
    assert report['tracks_imported'] == 3
    assert report['details']['playlists'][0]['tracks_added'] == 3


def test_premature_report_resumes_by_position_and_preserves_completed_totals():
    source = {'playlists': [dict(name='Mix', tracks=[]) for _ in range(3)], 'albums': []}
    saved = dict(name='Mix', status='imported', tracks_added=5, tracks_unmatched=0)
    previous = {'details': {'playlists': [saved, dict(saved, status='failed', reason='transfer_failed'),
        dict(saved, status='partial', tracks_unmatched=1)], 'unmatched_tracks': [{'title': 'Afterglow'}]}}
    progress = ImportProgress(source, previous, Mock(), reassess=True)
    assert progress.positions['playlists'] == [1, 2]
    progress = ImportProgress(source, progress.snapshot(), Mock())
    assert progress.positions['playlists'] == [1, 2]
    report = progress.finish({'details': {'playlists': [dict(saved, tracks_added=2), dict(saved, tracks_added=1)]}})
    assert report['playlists_imported'] == 3
    assert report['tracks_imported'] == 18 and not report['tracks_unmatched']
