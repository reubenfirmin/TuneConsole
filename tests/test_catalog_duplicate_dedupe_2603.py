"""Tests for #2603: absent YouTube Music credits and conservative duplicate consolidation."""
from types import SimpleNamespace

from yt_playlist.integrations.youtube_music_errors import YouTubeMusicResponseError
from yt_playlist.integrations.youtube_music_sdk import BridgeClient
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.repos import recording_relationships


def _fake_bridge_client(response):
    client = object.__new__(BridgeClient)
    client._send_request = lambda endpoint, body: response
    client.parser = SimpleNamespace(
        get_song_credit_section_map=lambda: {'Written by': 'written_by', 'Performed by': 'performed_by'}
    )
    return client


def test_bridge_client_get_song_credits_treats_valid_empty_sheet_as_completed_absence():
    client = _fake_bridge_client({'responseContext': {'serviceTrackingParams': []}})
    assert client.get_song_credits('MPTCvideo-1') == {'other_sections': []}


def test_bridge_client_get_song_credits_parses_present_sections():
    client = _fake_bridge_client({
        'responseContext': {'serviceTrackingParams': []},
        'engagementPanels': [
            {
                'engagementPanelSectionListRenderer': {
                    'content': {
                        'structuredDescriptionContentRenderer': {
                            'items': [
                                {
                                    'expandableVideoDescriptionBodyRenderer': {},
                                },
                            ]
                        }
                    }
                }
            }
        ],
        'onResponseReceivedActions': [
            {
                'openPopupAction': {
                    'popup': {
                        'dismissableDialogRenderer': {
                            'sections': [
                                {
                                    'dismissableDialogContentSectionRenderer': {
                                        'title': {'runs': [{'text': 'Written by'}]},
                                        'subtitle': {'runs': [{'text': 'Ada Lovelace'}]},
                                    }
                                }
                            ]
                        }
                    }
                }
            }
        ],
    })
    assert client.get_song_credits('MPTCvideo-1') == {
        'other_sections': [],
        'written_by': {'localized_title': 'Written by', 'data': ['Ada Lovelace']},
    }


def test_bridge_client_get_song_credits_rejects_corrupt_or_missing_context_response():
    import pytest

    for payload in ({}, {'error': {'message': 'Server error'}}, None, []):
        client = _fake_bridge_client(payload)
        with pytest.raises(YouTubeMusicResponseError):
            client.get_song_credits('MPTCvideo-1')


def test_run_credits_one_completes_cleanly_when_song_credits_sheet_is_absent(store, monkeypatch, caplog):
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', lambda *a, **kw: [])
    entry = store.tracks.upsert_track(
        'atv-no-credits', 'Midnight', 'Artist', 'Album', 210, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-1', album_browse_id='album-1',
    )
    store.tracks.upsert_track(
        'peer-midnight', 'Midnight', 'Peer', 'Peer Album', 210, True,
    )
    subject = store.tracks.catalog_subject(entry)
    sdk_client = _fake_bridge_client({'responseContext': {'serviceTrackingParams': []}})
    youtube = SimpleNamespace(
        get_song=lambda vid: {
            'videoDetails': {
                'videoId': vid,
                'channelId': 'artist-1',
                'musicVideoType': 'MUSIC_VIDEO_TYPE_ATV',
                'title': 'Midnight',
                'lengthSeconds': '210',
            }
        },
        get_song_credits=lambda vid: sdk_client.get_song_credits('MPTC' + vid),
    )

    with caplog.at_level('WARNING', logger=catalog_work_grooming.__name__):
        assert catalog_work_grooming._run_credits_one(store, 100.0, youtube)
    assert caplog.records == []
    assert not store.tracks.catalog_credit_retry_pending(subject['recording_id'], 100.0)
    fact = store.enrichment_state.source_observation_fact(
        entry, 'youtube', 'item', 'atv-no-credits', 'song_credits'
    )
    assert fact is not None and fact['value'] is None


def test_duplicate_consolidation_merges_identical_youtube_uploads_across_playlists(store):
    account = store.accounts.upsert_account('Main', None, True)
    p1 = store.playlists.upsert_playlist(account, 'PLA', 'Playlist A', 1, 'h1', 1.0)
    p2 = store.playlists.upsert_playlist(account, 'PLB', 'Playlist B', 1, 'h2', 1.0)
    t_omv = store.tracks.upsert_track(
        'omv-1', 'Strobe (Official Video)', 'deadmau5', 'Singles', 240, True,
        video_type='MUSIC_VIDEO_TYPE_OMV',
    )
    t_atv = store.tracks.upsert_track(
        'atv-1', 'Strobe', 'deadmau5', 'For Lack of a Better Name', 241, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='uc-deadmau5',
    )
    store.playlists.set_playlist_tracks(p1, [t_omv])
    store.playlists.set_playlist_tracks(p2, [t_atv])
    omv_rec = store.tracks.catalog_subject(t_omv)['recording_id']
    atv_rec = store.tracks.catalog_subject(t_atv)['recording_id']
    assert omv_rec != atv_rec

    assert catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1000.0)
    # Official ATV target kept active; OMV source reassociated onto ATV recording.
    assert store.tracks.resolve_recording(omv_rec) == atv_rec
    assert store.tracks.resolve_recording(atv_rec) == atv_rec
    assert store.tracks.catalog_subject(t_omv)['recording_id'] == atv_rec
    assert store.tracks.catalog_subject(t_atv)['recording_id'] == atv_rec
    # Third call finds no more duplicates, sets revisit window, and returns False.
    assert not catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1001.0)
    assert not catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1002.0)


def test_duplicate_consolidation_respects_all_safety_guardrails(store):
    # 1. Distinct versions must never merge.
    store.tracks.upsert_track('studio', 'Angel', 'Massive Attack', 'Mezzanine', 378, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    store.tracks.upsert_track('live', 'Angel (Live)', 'Massive Attack', 'Live', 378, True, video_type='MUSIC_VIDEO_TYPE_OMV')
    store.tracks.upsert_track('remix', 'Angel (Blur Remix)', 'Massive Attack', 'Remixes', 378, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    store.tracks.upsert_track('radio', 'Angel (Radio Edit)', 'Massive Attack', 'Single', 378, True, video_type='MUSIC_VIDEO_TYPE_ATV')

    # 2. Different or missing durations must never merge.
    store.tracks.upsert_track('dur-a', 'Time', 'Artist', 'Album', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    store.tracks.upsert_track('dur-b', 'Time', 'Artist', 'Album', 260, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    store.tracks.upsert_track('dur-missing', 'NoLen', 'Artist', 'Album', None, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    store.tracks.upsert_track('dur-present', 'NoLen', 'Artist', 'Album', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')

    # 3. Conflicting MusicBrainz IDs must never merge.
    mb1 = store.tracks.upsert_track('mb-1', 'Conflict Song', 'Artist', 'A', 210, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    mb2 = store.tracks.upsert_track('mb-2', 'Conflict Song', 'Artist', 'B', 210, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    store.enrichment.apply_provider_fields(
        mb1, 'musicbrainz', {'mb_recording_id': '11111111-1111-1111-1111-111111111111'}, providers=('musicbrainz',))
    store.enrichment.apply_provider_fields(
        mb2, 'musicbrainz', {'mb_recording_id': '22222222-2222-2222-2222-222222222222'}, providers=('musicbrainz',))

    # 4. Different canonical artist identities (homonym ATVs) must never merge.
    store.tracks.upsert_track(
        'hom-1', 'Home', 'Same Name', 'Album A', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='uc-artist-1',
        credits=[{'name': 'Same Name', 'id': 'uc-artist-1'}],
    )
    store.tracks.upsert_track(
        'hom-2', 'Home', 'Same Name', 'Album B', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='uc-artist-2',
        credits=[{'name': 'Same Name', 'id': 'uc-artist-2'}],
    )

    # 5. Manual user split / review / metadata edit protects recordings from auto-merge.
    sp1 = store.tracks.upsert_track('sp-1', 'Split Song', 'Artist', 'A', 205, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    sp2 = store.tracks.upsert_track('sp-2', 'Split Song', 'Artist', 'B', 205, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    r_sp1 = store.tracks.catalog_subject(sp1)['recording_id']
    with store.conn.atomic():
        recording_relationships._add(
            store.conn, r_sp1, 'version_group', 'version_group_id', 'manual:split-1',
            'accepted', {'decision': 'split'}, 'change-1', 50.0, source='user',
        )

    assert not catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 2000.0)
    distinct_pairs = [
        ('studio', 'live'), ('studio', 'remix'), ('studio', 'radio'),
        ('dur-a', 'dur-b'), ('dur-missing', 'dur-present'),
        ('mb-1', 'mb-2'), ('hom-1', 'hom-2'), ('sp-1', 'sp-2'),
    ]
    for left, right in distinct_pairs:
        r_left = store.tracks.catalog_subject(store.tracks.track_ids_for_videos([left])[left])['recording_id']
        r_right = store.tracks.catalog_subject(store.tracks.track_ids_for_videos([right])[right])['recording_id']
        assert r_left != r_right, f'{left} and {right} should stay distinct recordings'


def test_duplicate_consolidation_merges_youtube_upload_onto_local_only_recording(store, tmp_path):
    from yt_playlist.library.local_music import file_revision

    path = tmp_path / 'Teardrop.mp3'
    path.write_bytes(b'local audio fixture')
    yt_entry = store.tracks.upsert_track(
        'yt-teardrop', 'Teardrop (Official Video)', 'Massive Attack', 'Mezzanine', 330, True,
        video_type='MUSIC_VIDEO_TYPE_OMV',
    )
    yt_rec = store.tracks.catalog_subject(yt_entry)['recording_id']
    row = {'root': str(tmp_path), 'file': path.name, 'revision': file_revision(path.stat()),
           'title': 'Teardrop', 'artist': 'Massive Attack', 'album': 'Mezzanine', 'duration': 330, 'tagged': True}
    store.tracks.publish_local_sources({'folders': {str(tmp_path): {'available': True}}, 'files': {'local-td': row}}, 1)
    local_rec = store.tracks.recording_for_source('local-td')
    assert local_rec != yt_rec

    assert catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1000.0)
    assert store.tracks.resolve_recording(yt_rec) == local_rec
    assert store.tracks.recording_for_source('yt-teardrop') == local_rec
    assert store.tracks.recording_for_source('local-td') == local_rec
    assert not catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1001.0)


def test_duplicate_consolidation_respects_local_unlink_veto(store, tmp_path):
    from yt_playlist.library.local_music import file_revision

    path = tmp_path / 'Unlinked.mp3'
    path.write_bytes(b'local audio fixture')
    yt_entry = store.tracks.upsert_track(
        'yt-unlinked', 'Unfinished Sympathy (Official Video)', 'Massive Attack', 'Blue Lines', 310, True,
        video_type='MUSIC_VIDEO_TYPE_ATV',
    )
    yt_rec = store.tracks.catalog_subject(yt_entry)['recording_id']
    row = {'root': str(tmp_path), 'file': path.name, 'revision': file_revision(path.stat()),
           'title': 'Unfinished Sympathy', 'artist': 'Massive Attack', 'album': 'Blue Lines', 'duration': 310,
           'tagged': True,
           'identity_review': {'source_association': {'video_id': 'yt-unlinked', 'recording_id': yt_rec}}}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}}, 'files': {'local-un': row}}, 1)
    local_rec = store.tracks.recording_for_source('local-un')
    assert local_rec != yt_rec

    assert not catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1000.0)
    assert store.tracks.recording_for_source('yt-unlinked') == yt_rec
    assert store.tracks.recording_for_source('local-un') == local_rec


def test_2637_dedupe_passes_use_artist_aliases_without_building_full_recording_matcher(store, monkeypatch):
    def fail_matcher():
        raise AssertionError('full recording_matcher must not be called by catalog dedupe')

    monkeypatch.setattr(store.tracks, 'recording_matcher', fail_matcher)

    d1 = store.tracks.upsert_track('yt-dup-1', 'One Song', 'Some Artist', 'Album A', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    d2 = store.tracks.upsert_track('yt-dup-2', 'One Song', 'Some Artist', 'Album B', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    assert d1 != d2
    assert catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1000.0)
    assert store.tracks.recording_for_source('yt-dup-1') == store.tracks.recording_for_source('yt-dup-2')

    m1 = store.tracks.upsert_track('mb-dup-1', 'Same MB Track', 'MB Artist', 'Alb 1', 210, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    m2 = store.tracks.upsert_track('mb-dup-2', 'Same MB Track', 'MB Artist', 'Alb 2', 210, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    mbid = '33333333-3333-3333-3333-333333333333'
    store.enrichment.apply_provider_fields(m1, 'musicbrainz', {'mb_recording_id': mbid}, providers=('musicbrainz',))
    store.enrichment.apply_provider_fields(m2, 'musicbrainz', {'mb_recording_id': mbid}, providers=('musicbrainz',))
    assert catalog_work_grooming._run_mbid_dedupe_one(store, 1001.0)
    assert store.tracks.recording_for_source('mb-dup-1') == store.tracks.recording_for_source('mb-dup-2')


def test_2637_mbid_dedupe_backs_off_when_unmergeable_and_wakes_on_new_candidate(store, monkeypatch):
    u1 = store.tracks.upsert_track('u-1', 'Alpha Song', 'Artist One', 'A', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    u2 = store.tracks.upsert_track('u-2', 'Completely Different Title', 'Artist Two', 'B', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    mbid = '44444444-4444-4444-4444-444444444444'
    store.enrichment.apply_provider_fields(u1, 'musicbrainz', {'mb_recording_id': mbid}, providers=('musicbrainz',))
    store.enrichment.apply_provider_fields(u2, 'musicbrainz', {'mb_recording_id': mbid}, providers=('musicbrainz',))

    orig_candidates = store.tracks.repository.duplicate_mbid_candidates
    orig_aliases = store.tracks.artist_aliases
    counts = {'candidates': 0, 'aliases': 0}

    def counted_candidates():
        counts['candidates'] += 1
        return orig_candidates()

    def counted_aliases():
        counts['aliases'] += 1
        return orig_aliases()

    monkeypatch.setattr(store.tracks.repository, 'duplicate_mbid_candidates', counted_candidates)
    monkeypatch.setattr(store.tracks, 'artist_aliases', counted_aliases)

    assert not catalog_work_grooming._run_mbid_dedupe_one(store, 1000.0)
    assert counts == {'candidates': 1, 'aliases': 1}

    # Unchanged DB epoch within revisit window skips both SQL queries cleanly.
    assert not catalog_work_grooming._run_mbid_dedupe_one(store, 1060.0)
    assert counts == {'candidates': 1, 'aliases': 1}

    # Unrelated DB write bumps epoch, re-checks candidates signature, and still skips artist_aliases.
    store.settings.set_setting('unrelated_setting', '1')
    assert not catalog_work_grooming._run_mbid_dedupe_one(store, 1120.0)
    assert counts == {'candidates': 2, 'aliases': 1}

    # Adding a new mergeable MBID pair wakes immediately.
    m1 = store.tracks.upsert_track('w-1', 'Wake Track', 'Wake Artist', 'X', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    m2 = store.tracks.upsert_track('w-2', 'Wake Track', 'Wake Artist', 'Y', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV')
    new_mbid = '55555555-5555-5555-5555-555555555555'
    store.enrichment.apply_provider_fields(m1, 'musicbrainz', {'mb_recording_id': new_mbid}, providers=('musicbrainz',))
    store.enrichment.apply_provider_fields(m2, 'musicbrainz', {'mb_recording_id': new_mbid}, providers=('musicbrainz',))
    assert catalog_work_grooming._run_mbid_dedupe_one(store, 1180.0)
    assert counts == {'candidates': 3, 'aliases': 2}
    assert store.tracks.recording_for_source('w-1') == store.tracks.recording_for_source('w-2')


def test_2602_duplicate_consolidation_handles_cross_provider_artists_noisy_orig_titles_and_unresolved_sources(store):
    a_yt = store.artists.ensure_artist('Infected Mushroom')
    a_mb = store.conn.execute(
        "INSERT INTO artists(name, provisional) VALUES ('Infected Mushroom', 0)"
    ).lastrowid
    store.conn.execute("INSERT INTO artist_provider_ids VALUES ('youtube', 'UC-im-yt', ?)", (a_yt,))
    store.conn.execute("INSERT INTO artist_provider_ids VALUES ('musicbrainz', 'mb-im-1', ?)", (a_mb,))
    store.conn.commit()

    e1 = store.tracks.upsert_track(
        'pf-atv', 'Pink Froid', 'Infected Mushroom', 'Army of Mushrooms', 461, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='UC-im-yt',
        credits=[{'name': 'Infected Mushroom', 'id': 'UC-im-yt'}],
    )
    e2 = store.tracks.upsert_track(
        'pf-omv', 'Infected Mushroom - Pink Froid (Official Audio) [HD]', 'Infected Mushroom',
        'army', 461, True, video_type='MUSIC_VIDEO_TYPE_OMV',
    )
    r1 = store.tracks.catalog_subject(e1)['recording_id']
    r2 = store.tracks.catalog_subject(e2)['recording_id']
    assert r1 != r2

    # Clean effective_title matches target while keeping noisy orig_title on track_sources,
    # and attach both a MusicBrainz-provider artist credit and an orphaned unresolved source to r2.
    with store.conn.atomic():
        store.conn.execute("UPDATE recordings SET effective_title='Pink Froid' WHERE id=?", (r2,))
        store.conn.execute("DELETE FROM entry_artists WHERE entry_id=?", (e2,))
        store.conn.execute(
            "INSERT INTO entry_artists(entry_id, position, artist_id, credit, source) "
            "VALUES (?, 0, ?, 'Infected Mushroom', 'musicbrainz')",
            (e2, a_mb),
        )
        store.conn.execute(
            "INSERT INTO track_sources("
            "recording_id, source_type, source_ref, title, artist, duration_s, available, effective_duration_s"
            ") VALUES (?, 'unresolved', 'spotify:track:pf-old', 'Pink Froid', 'Infected Mushroom', 461, 0, 461)",
            (r2,),
        )

    assert catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1000.0)
    assert store.tracks.resolve_recording(r2) == r1
    assert store.tracks.recording_for_source('pf-omv') == r1
    assert store.conn.execute(
        "SELECT COUNT(*) FROM track_sources WHERE source_ref='spotify:track:pf-old'"
    ).fetchone()[0] == 0


def test_2602_duplicate_consolidation_blocks_version_orig_title_and_sweeps_past_empty_buckets(store):
    # A clean effective title whose raw orig_title carried (Live) must remain blocked.
    v_studio = store.tracks.upsert_track(
        'orig-studio', 'Echo Song', 'Band X', 'LP', 240, True, video_type='MUSIC_VIDEO_TYPE_ATV',
    )
    v_live = store.tracks.upsert_track(
        'orig-live', 'Echo Song (Live)', 'Band X', 'Live LP', 240, True, video_type='MUSIC_VIDEO_TYPE_ATV',
    )
    r_live = store.tracks.catalog_subject(v_live)['recording_id']
    r_studio = store.tracks.catalog_subject(v_studio)['recording_id']
    with store.conn.atomic():
        store.conn.execute("UPDATE recordings SET effective_title='Echo Song' WHERE id=?", (r_live,))

    # Create >50 non-merging buckets (different durations) before 1 mergeable bucket so cursor advancement is exercised.
    for idx in range(55):
        store.tracks.upsert_track(
            f'skip-a-{idx}', f'Different Dur {idx}', 'Skip Artist', 'A', 150, True, video_type='MUSIC_VIDEO_TYPE_ATV',
        )
        store.tracks.upsert_track(
            f'skip-b-{idx}', f'Different Dur {idx}', 'Skip Artist', 'B', 260, True, video_type='MUSIC_VIDEO_TYPE_ATV',
        )

    m1 = store.tracks.upsert_track(
        'late-dup-1', 'Late Match', 'Late Artist', 'Single', 200, True, video_type='MUSIC_VIDEO_TYPE_ATV',
    )
    m2 = store.tracks.upsert_track(
        'late-dup-2', 'Late Match', 'Late Artist', 'Best Of', 200, True, video_type='MUSIC_VIDEO_TYPE_OMV',
    )
    assert m1 != m2

    assert catalog_work_grooming._run_duplicate_recording_dedupe_one(store, 1000.0)
    assert store.tracks.recording_for_source('late-dup-1') == store.tracks.recording_for_source('late-dup-2')
    assert store.tracks.resolve_recording(r_live) != store.tracks.resolve_recording(r_studio)
