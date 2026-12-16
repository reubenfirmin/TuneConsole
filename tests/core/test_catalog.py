import json

import pytest

from tests.enrichment_support import complete_entries, seed_audio, seed_enrichment


def test_exact_videos_versions_and_verified_grouping_keep_item_choices_and_likes(store):
    s = store
    iid = s.accounts.upsert_account('main',None,True)
    a = s.tracks.upsert_track('a','Song','Artist','Original',200,True)
    assert s.tracks.upsert_track('a','Changed title','Changed credit','Original',201,True) == a
    b = s.tracks.upsert_track('b','Song (Live)','Artist','Live',250,True)
    c = s.tracks.upsert_track('c','Song','Artist','Reissue',202,True)
    assert len({s.tracks.catalog_subject(t)['recording_id'] for t in (a,b,c)}) == 3
    assert s.tracks.match_recording('Song','Artist') is None
    assert s.tracks.match_recording('Song (Live)','Artist') == s.tracks.catalog_subject(b)['identity_key']
    pid = s.playlists.upsert_playlist(iid,'LM','Liked',3,'hash',1)
    s.playlists.set_playlist_tracks(pid,[a,b,c])
    seed_audio(s, a, bpm=123)
    seed_audio(s, c, danceability=.7)
    c_key = s.tracks.catalog_subject(c)['identity_key']
    s.enrichment_state.record_enrichment_attempt(c_key,'provider',{'danceability':.7},video_id='c',now=1)
    assert s.conn.execute("SELECT status FROM enrichment_provider_state WHERE provider='provider'").fetchone()
    s.tracks.set_track_genre(c,'')
    s.tracks.set_track_year(a,'1990')
    s.tracks.set_track_year(c,'2020')
    s.tracks.associate_youtube_item('c',s.tracks.catalog_subject(a)['recording_id'],source='verified',evidence={'isrc':'independently verified'},now=2,same_recording=True)
    assert s.tracks.resolve_identity_key(c_key) == s.tracks.catalog_subject(a)['identity_key']
    assert s.playlists.get_playlist_track_ids(pid) == [a,b,c]
    assert s.tracks.get_track_audio(c)[0] == 123
    target_recording = s.tracks.catalog_subject(a)['recording_id']
    assert s.conn.execute("SELECT 1 FROM enrichment_provider_state WHERE recording_id=? AND provider='provider'",
                          (target_recording,)).fetchone()
    assert s.enrichment_state.enrichment_attempts(s.tracks.catalog_subject(a)['identity_key'])['provider']['fields'] == {'danceability':.7}
    assert s.conn.execute('SELECT danceability FROM catalog_tracks WHERE id=?',(a,)).fetchone()[0] == .7
    seed_enrichment(s, a, 'House', None)
    seed_audio(s, c, danceability=.5)
    assert s.tracks.get_track_enrichment(a) == ('House','1990')
    assert s.tracks.get_track_enrichment(c) == ('House','2020')
    s.playlists.set_song_liked(iid,'a',False)
    assert s.playlists.get_playlist_track_ids(pid) == [b,c]
    assert len(s.enrichment_queue.next_enrich_batch(20)) == 2
    assert not s.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_discovery_promotion_expiry_and_attempts_share_catalog_without_ownership(store):
    s = store
    key = s.discovery.upsert_discovered_track('cold|artist','cold','Cold','Artist','Album',None,None,None,'radio:a',1)
    s.discovery.upsert_discovered_track('new spelling|artist','cold','Cold','Artist','Album',None,None,None,'radio:b',2)
    assert not s.rec_query.library_keys()
    s.enrichment_state.record_enrichment_attempt(key,'provider',{'art':'cover','isrc':['ONE']},video_id='cold',now=3)
    s.enrichment_state.record_enrichment_attempt(key,'provider',{},video_id='cold',now=4)
    assert s.conn.execute("SELECT COUNT(*) FROM enrichment_provider_state WHERE provider='provider'").fetchone()[0] == 1
    assert s.enrichment_state.enrichment_attempts(key, video_id='cold')['provider']['fields'] == {
        'art': 'cover', 'isrc': ['ONE']}
    tid = s.tracks.upsert_track('cold','Cold','Artist','Album',200)
    assert len(s.enrichment_queue.next_enrich_batch(20)) == 1
    assert key in s.rec_query.library_keys()
    assert key in s.discovery.discovered_tracks_by_keys([key])
    s.discovery.mark_offered('track', [key], 5)
    s.discovery.gc_discovery_pool(100*86400,30,set())
    assert not s.discovery.get_discovered_tracks()
    assert s.tracks.identity_key_for_video('cold') == key
    assert s.enrichment_state.enrichment_attempts(key)['provider']['status'] == 'no_match'
    assert s.conn.execute('SELECT COUNT(*) FROM track_sources WHERE video_id IS NOT NULL').fetchone()[0] == 1


def test_missing_video_entries_are_repeatable_album_scoped_and_unplayable(store):
    a = store.tracks.upsert_track(None,'Song','Artist','Album A',200,album_browse_id='A')
    assert store.tracks.upsert_track('', 'Song','Artist','Album A',200,album_browse_id='A') == a
    b = store.tracks.upsert_track(None,'Song','Artist','Album B',200,album_browse_id='B')
    assert a != b
    assert not store.conn.execute('SELECT 1 FROM track_sources WHERE video_id IS NOT NULL').fetchone()
    assert store.conn.execute('SELECT SUM(available) FROM catalog_tracks WHERE id IN (SELECT id FROM track_sources WHERE library_origin IS NOT NULL)').fetchone()[0] == 0


def test_catalog_constraints_and_current_schema_are_checked(store):
    from yt_playlist.core.schema_contract import MigrationError
    from yt_playlist.core import sqlite as sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("INSERT INTO track_sources(video_id,recording_id) VALUES ('',1)")
    store.conn.rollback()
    assert not store.conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger'").fetchall()
    store.conn.execute('DROP VIEW content_refreshes')
    store.conn.commit()
    with pytest.raises(MigrationError,match='content_refreshes'):
        store.init_schema()


def test_confirmed_recording_has_one_coverage_count_and_a_coherent_playable_item(store):
    a = store.tracks.upsert_track('a','Song','Artist','First release',200,False,thumbnail='first-cover')
    b = store.tracks.upsert_track('b','Song','Artist','Second release',201,True,thumbnail='second-cover')
    store.tracks.set_track_year(a,'1990')
    store.tracks.set_track_year(b,'2020')
    store.tracks.associate_youtube_item('b',store.tracks.catalog_subject(a)['recording_id'],
                                source='verified',evidence={'review':'same recording'},now=2)
    assert store.enrichment_reports.coverage_stats()['total'] == 1
    assert store.enrichment_reports.coverage_stats()['year'] == 1
    songs = store.rec_query.tracks_by_keys([store.tracks.catalog_subject(a)['identity_key']])
    chosen = next(iter(songs.values()))
    assert chosen['video_id'] == 'b'
    assert chosen['thumbnail'] == 'second-cover'
    assert chosen['album'] == 'Second release'


def test_alias_disambiguation_and_verified_association_preserve_event_counts_and_state(store):
    iid = store.accounts.upsert_account('main',None,True)
    a = store.tracks.upsert_track('a','Song','Artist',None,200)
    original = store.tracks.catalog_subject(a)['identity_key']
    store.history.record_play_event(iid,original,'a',10)
    store.history.record_history_plays(iid,10,[original])
    store.rec_model.record_feedback('for_you',original,'less',now=11)
    store.playlist_recipes.set_cluster_canvas('saved',json.dumps({'nodes':[{'id':1,'keys':[original]}],'label':original}))
    b = store.tracks.upsert_track('b','Song','Artist',None,200)
    key = store.tracks.catalog_subject(a)['identity_key']
    assert key != original
    assert store.tracks.resolve_identity_key(original) is None
    assert store.conn.execute('SELECT identity_key,raw_identity_key FROM play_event_subjects').fetchone()[:] == (key,original)
    assert store.conn.execute('SELECT item_key FROM rec_feedback').fetchone()[0] == key
    store.tracks.associate_youtube_item('b',store.tracks.catalog_subject(a)['recording_id'],
                                source='verified',evidence={'review':'same recording'},now=12)
    assert store.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0] == 1
    assert store.conn.execute('SELECT COUNT(*) FROM listening_observations').fetchone()[0] == 1
    saved = json.loads(store.playlist_recipes.get_cluster_canvas('saved'))
    assert saved['nodes'][0]['keys'] == [key] and saved['label'] == original
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_repeated_observation_of_an_ambiguous_alias_keeps_rebuilt_vectors(store):
    a = store.tracks.upsert_track('a','Song','Artist',None,200)
    store.tracks.upsert_track('b','Song','Artist',None,200)
    key = store.tracks.catalog_subject(a)['identity_key']
    vector = b'\x00\x00\x80\x3f'
    store.rec_model.replace_rec_vectors([(key,vector)])
    store.tracks.upsert_track('a','Song','Artist',None,200)
    assert store.rec_model.get_rec_vectors() == [(key,vector)]


@pytest.mark.parametrize('keep_sibling', [False, True])
def test_video_correction_invalidates_both_derived_owners_and_resumes(store, monkeypatch, keep_sibling):
    from yt_playlist.repos import prepared_inputs

    old_entry = store.tracks.upsert_track('old-video', 'Old', 'Artist', None, 200)
    target_entry = store.tracks.upsert_track('target-video', 'Target', 'Artist', None, 200)
    old = store.tracks.catalog_subject(old_entry)
    target = store.tracks.catalog_subject(target_entry)
    if keep_sibling:
        sibling = store.tracks.upsert_track('retained-video', 'Retained', 'Artist', None, 200)
        store.tracks.associate_youtube_item('retained-video', old['recording_id'],
                                            source='fixture', evidence={'verified': True}, now=201)
    vector = b'\x00\x00\x80\x3f'
    expected = sorted([(old['identity_key'], vector), (target['identity_key'], vector)])
    store.rec_model.replace_rec_vectors(expected)
    with store.conn:
        for subject in (old, target):
            prepared_inputs.upsert(store.conn, subject['identity_key'],
                {'library': {'genre': 'Rock', 'year': None, 'audio': {}}, 'discovered': None},
                'a' * 64, 202, 1)
    prepared_query = 'SELECT * FROM prepared_recording_inputs ORDER BY recording_id'
    assert len(store.conn.execute(prepared_query).fetchall()) == 2

    def interrupted(*_args, **_kwargs):
        assigned = store.conn.execute(
            "SELECT recording_id FROM track_sources WHERE video_id='old-video'").fetchone()
        assert assigned[0] == target['recording_id']
        assert not store.conn.execute('SELECT 1 FROM recording_embedding_files').fetchone()
        assert not store.conn.execute(prepared_query).fetchall()
        raise RuntimeError('controlled correction interruption')

    with monkeypatch.context() as patch:
        patch.setattr(store.discovery, 'finish_track_reassociation', interrupted)
        with pytest.raises(RuntimeError, match='controlled correction interruption'):
            store.tracks.associate_youtube_item('old-video', target['recording_id'],
                                                source='fixture', evidence={'corrected': True}, now=203)
    assert store.tracks.catalog_subject(old_entry)['recording_id'] == target['recording_id']
    assert store.conn.execute('SELECT 1 FROM track_sources WHERE association_work_id IS NOT NULL').fetchone()
    store.tracks.associate_youtube_item('old-video', target['recording_id'],
                                        source='fixture', evidence={'corrected': True}, now=203)
    assert store.rec_model.get_rec_vectors() == []
    assert not store.conn.execute('SELECT 1 FROM prepared_recording_inputs').fetchone()
    assert not store.conn.execute('SELECT 1 FROM track_sources WHERE association_work_id IS NOT NULL').fetchone()
    assert store.tracks.catalog_subject(old_entry)['recording_id'] == target['recording_id']
    assert store.tracks.resolve_identity_key(old['identity_key']) == old['identity_key']
    if keep_sibling:
        assert store.tracks.catalog_subject(sibling)['recording_id'] == old['recording_id']


def test_enrichment_priority_counts_confirmed_recording_once_per_artist(store):
    iid = store.accounts.upsert_account('main',None,True)
    a = store.tracks.upsert_track('a','Song','Artist',None,200,created_at=1)
    b = store.tracks.upsert_track('b','Song','Artist',None,200,created_at=1)
    other = store.tracks.upsert_track('other','Other song','Other artist',None,200,created_at=1)
    store.tracks.associate_youtube_item('b',store.tracks.catalog_subject(a)['recording_id'],
                                source='verified',evidence={'review':'same recording'},now=2)
    key = store.tracks.catalog_subject(a)['identity_key']
    other_key = store.tracks.catalog_subject(other)['identity_key']
    store.history.record_history_plays(iid,86400,[key,other_key])
    store.history.record_history_plays(iid,172800,[other_key])
    complete_entries(store, [a, b, other], 3)
    preferred = store.tracks.upsert_track('other-new','New song','Other artist',None,200,created_at=10)
    store.tracks.upsert_track('artist-new','New song','Artist',None,200,created_at=20)
    store.enrichment_queue.save_caught_up_at(30)
    assert store.enrichment_queue.next_enrich_batch(1)[0]['id'] == preferred


def test_identity_changes_preserve_but_refuse_incompatible_model_rollback(store):
    run = store.model_selection.start_selection(1,{'status':'applied'})
    store.tracks.upsert_track('a','Song','Artist',None,200)
    store.tracks.upsert_track('b','Song','Artist',None,200)
    assert store.model_selection.selection_run(run)['status'] == 'applied'
    with pytest.raises(ValueError,match='catalog identity change'):
        store.model_selection.restore_model_selection(run,3)


def test_unavailable_last_video_keeps_its_recording_and_history(store):
    account = store.accounts.upsert_account('main', None, True)
    video = 'only-video'
    entry = store.tracks.upsert_track(video, 'Song', 'Artist', None, 200, True)
    original = store.tracks.catalog_subject(entry)
    key = original['identity_key']
    store.history.record_history_plays(account, 86400, [key])

    store.tracks.upsert_track(video, 'Song', 'Artist', None, 200, False)

    current = store.tracks.catalog_subject(entry)
    assert current['recording_id'] == original['recording_id']
    assert store.tracks.track_detail(video)['available'] == 0
    assert store.tracks.resolve_identity_key(key) == key
    assert store.history.listening_day_counts(account) == {key: 1}


def test_retired_keys_deduplicate_ingestion_without_losing_exact_video_plays(store):
    iid = store.accounts.upsert_account('main',None,True)
    a = store.tracks.upsert_track('a','Song','Artist',None,200)
    b = store.tracks.upsert_track('b','Song','Artist',None,200)
    retired = store.tracks.catalog_subject(b)['identity_key']
    store.tracks.associate_youtube_item('b',store.tracks.catalog_subject(a)['recording_id'],
                                source='verified',evidence={'review':'same recording'},now=1,same_recording=True)
    assert store.history.import_play_events(iid,[(retired,'b',100)]) == 1
    assert store.history.import_play_events(iid,[(retired,'b',100)]) == 0
    assert not store.history.record_play_event(iid,retired,'b',101)
    assert store.history.record_play_event(iid,retired,'a',102)
    assert store.history.import_play_events(iid,[(retired,'b',104)]) == 1
    assert store.history.import_plays(iid,[(retired,86400)]) == 1
    assert store.history.import_plays(iid,[(retired,86400)]) == 0
    assert store.history.record_history_plays(iid,86400,[retired],source_timezone='UTC') == 0
    assert store.conn.execute('SELECT raw_identity_key FROM listening_observations').fetchone()[0] == retired
    assert store.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0] == 4
    assert store.history.listening_day_counts()=={store.tracks.catalog_subject(a)['identity_key']:2}


@pytest.mark.parametrize('video_id',[None,'',' ','unknown-video'])
def test_play_observations_only_use_text_when_video_is_missing(store,video_id):
    iid = store.accounts.upsert_account('main',None,True)
    tid = store.tracks.upsert_track('known','Song','Artist',None,200)
    subject = store.tracks.catalog_subject(tid)
    store.history.import_play_events(iid,[(subject['identity_key'],video_id,100)])
    expected = None if video_id == 'unknown-video' else subject['recording_id']
    assert store.conn.execute('SELECT recording_id FROM play_events').fetchone()[0] == expected
    if video_id == 'unknown-video':
        assert subject['identity_key'] not in dict(store.history.recent_plays_with_ts())
        assert store.history.import_play_events(iid,[(subject['identity_key'],video_id,100)]) == 0


def test_later_catalog_observation_only_resolves_history_for_the_exact_video(store):
    iid = store.accounts.upsert_account('main',None,True)
    store.history.import_play_events(iid,[('song|artist','unknown-video',100)])
    known = store.tracks.upsert_track('known','Song','Artist',None,200)
    assert store.tracks.catalog_subject(known)['identity_key'] not in dict(store.history.recent_plays_with_ts())
    observed = store.tracks.upsert_track('unknown-video','Song','Artist',None,200)
    row = store.conn.execute('SELECT identity_key,raw_identity_key,recording_id FROM play_event_subjects').fetchone()
    assert row[:] == (store.tracks.catalog_subject(observed)['identity_key'],'song|artist',store.tracks.catalog_subject(observed)['recording_id'])
    assert store.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0] == 1
