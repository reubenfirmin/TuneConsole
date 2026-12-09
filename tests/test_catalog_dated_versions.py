"""Dated mix titles need exact-video writers as well as performing identity."""
from contextlib import closing
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.store_fixture_support import file_consumer_store as store  # noqa: F401
from tests.test_catalog_song_versions import grouped, official, sweep
from yt_playlist.composition.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.repos import catalog_grooming, recording_relationships, worker_settings
from yt_playlist.util.song_versions import song_family, song_title


def offshore_sources(store, monkeypatch, *, title=None, artist=None):
    capture = json.loads((Path(__file__).parent / 'fixtures/offshore_song_credits.json').read_text())
    sources = capture['sources']
    if title:
        sources[0]['details']['title'] = title
    if artist:
        sources[0]['details']['channelId'] = artist
    tracks = []
    for index, source in enumerate(sources):
        details = source['details']
        entry = store.tracks.upsert_track(source['video_id'], details['title'], 'Chicane',
            'Far From The Maddening Crowds' + (' (Evolution Mixes)' if index else ''),
            int(details['lengthSeconds']), True, video_type=details['musicVideoType'],
            artist_browse_id=details['channelId'], album_browse_id='release-' + str(index), library=True)
        tracks.append(store.tracks.catalog_subject(entry))
    by_video = {source['video_id']: source for source in sources}
    youtube = SimpleNamespace(get_song=lambda video: {'videoDetails': by_video[video]['details']},
        get_song_credits=lambda browse: by_video[browse.removeprefix('MPTC')]['credits'],
        get_watch_playlist=lambda *_, **__: {'tracks': []},
        get_album=lambda *_: {'tracks': []},
        get_artist=lambda *_: {})

    def unavailable(*_, **__):
        raise IntegrationUnavailable('musicbrainz', 'Controlled MusicBrainz HTTP 503', 100)

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', unavailable)
    return tracks, sources, lambda: {1: youtube}


def investigate(store, tracks, clients, now=100):
    youtube = catalog_work_grooming.YouTubeMusicAccess.for_client(
        catalog_work_grooming.catalog_client(clients()))
    for track in tracks:
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.CREDIT_STATE,
                json.dumps({'cursor': track['recording_id'] - 1}))
        catalog_work_grooming._run_credits_one(store, now, youtube)
    sweep(store, now)


@pytest.mark.parametrize('apostrophe', ["'", '’'])
def test_offshore_dated_mix_joins_only_after_attributed_writer_evidence(store, monkeypatch, apostrophe):
    title = f'Offshore {apostrophe}97 (Extended Mix)'
    tracks, sources, clients = offshore_sources(store, monkeypatch, title=title)
    first, second, third = tracks
    sweep(store)
    assert not grouped(store, first, second)
    assert grouped(store, second, third)
    assert song_title(title) == (f'offshore {apostrophe}97', True)
    investigate(store, tracks, clients)
    assert all(grouped(store, first, other) for other in (second, third))
    evidence = next(row['evidence'] for row in store.tracks.recording_relationships(first['video_id'])['relationships']
        if row['status'] == 'accepted' and row['evidence'].get('matching_evidence') == 'attributed_dated_version')
    assert {source['video_id'] for source in evidence['sources']} == {source['video_id'] for source in sources}
    assert all(len(source['songwriter_credit']['writers']) == 2 for source in evidence['sources'])
    assert [store.tracks.catalog_subject(track['id']) for track in tracks] == tracks
    with closing(Store(store._db_path).conn) as reopened:
        assert recording_relationships.policy(reopened) == store.tracks.version_policy()


@pytest.mark.parametrize('case', ['missing-writers', 'different-writers', 'wrong-channel', 'wrong-duration',
    'wrong-performer', 'distinct-artist', 'bare-year', 'named-part', 'medley', 'different-title', 'full-year',
    'conflicting-work', 'component', 'corrected-title'])
def test_dated_candidates_do_not_erase_missing_or_contrary_evidence(store, monkeypatch, case):
    title = {
        'bare-year': "Offshore '97", 'named-part': "Offshore '97 (Part II) (Extended Mix)",
        'medley': "Offshore '97 (Live Medley)", 'different-title': "Inshore '97 (Extended Mix)",
        'full-year': 'Offshore 1997 (Extended Mix)',
    }.get(case)
    tracks, sources, clients = offshore_sources(store, monkeypatch, title=title,
        artist='different-chicane-identity' if case == 'distinct-artist' else None)
    first = sources[0]
    if case == 'missing-writers':
        del first['credits']['written_by']
    elif case == 'different-writers':
        first['credits']['written_by']['data'] = ['Different Writer']
    elif case == 'wrong-channel':
        first['details']['channelId'] = 'unrelated-channel'
    elif case == 'wrong-duration':
        first['details']['lengthSeconds'] = '42'
    elif case == 'wrong-performer':
        first['credits']['performed_by']['data'] = ['Unrelated Artist']
    elif case == 'corrected-title':
        store.metadata_choices.choose(tracks[0]['id'], 'title', 'A different composition')
    elif case in ('conflicting-work', 'component'):
        with store.conn.atomic():
            for index, track in enumerate(tracks[:2]):
                work = store.conn.execute('INSERT INTO musical_works(title) VALUES (?)', (str(index),)).lastrowid
                recording_relationships._add(store.conn, track['recording_id'],
                    'component_of' if case == 'component' and index == 0 else 'performance_of',
                    'work_id', work, 'accepted', {}, 'work-' + str(index), 20)
    investigate(store, tracks, clients)
    assert not grouped(store, tracks[0], tracks[1])
    assert grouped(store, tracks[1], tracks[2])


def test_dated_proof_rewinds_older_peer_and_respects_manual_split(store, monkeypatch):
    tracks, _, clients = offshore_sources(store, monkeypatch)
    first, second, _ = tracks
    investigate(store, tracks[:1], clients)
    sweep(store, 101)
    # Later metadata for the undated peer must revisit the older dated record.
    investigate(store, tracks[1:], clients, now=102)
    assert grouped(store, first, second)
    relationship = next(row['id'] for row in store.tracks.recording_relationships(first['video_id'])['relationships']
        if row['status'] == 'accepted' and row['kind'] == 'version_group')
    store.tracks.edit_recording_relationships(first['video_id'], 'split', relationship=relationship, now=110)
    investigate(store, tracks, clients, now=100 + catalog_grooming.REVISIT_SECONDS)
    assert not grouped(store, first, second)


def test_confirmed_changed_writers_withdraw_the_dated_link(store, monkeypatch):
    tracks, sources, clients = offshore_sources(store, monkeypatch)
    investigate(store, tracks, clients)
    assert grouped(store, tracks[0], tracks[1])
    sources[0]['credits']['written_by']['data'] = ['Different Writer']
    investigate(store, tracks, clients, now=100 + catalog_grooming.REVISIT_SECONDS)
    assert not grouped(store, tracks[0], tracks[1])
    assert grouped(store, tracks[1], tracks[2])


def test_wider_candidates_preserve_exact_dated_title_matches_without_writers(store):
    original = official(store, 'dated-original', "Song '97")
    mix = official(store, 'dated-mix', "Song '97 (Extended Mix)", duration=400)
    undated = official(store, 'other-song', 'Song (Extended Mix)', duration=600)
    sweep(store)
    assert grouped(store, original, mix)
    assert not grouped(store, original, undated)
    assert song_title("Song '97")[0] == "song '97"


@pytest.mark.parametrize('title', ['1999', 'Song 1997 (Extended Mix)',
    "Song '97 (Part II)", "Song '97 (Live Medley)"])
def test_candidate_discovery_preserves_composition_qualifiers(title):
    assert song_family(title) == song_title(title)[0]
