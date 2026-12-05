"""#75 live play events: timestamped, identity-attributed play stream from the extension.
Consecutive re-reports of the same track (likeStatus changes) merge; replays after the
dedup window, or with another track in between, are new events."""


def test_record_and_read_back(store):
    iid = store.accounts.upsert_account("me", None, True)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1000.0,
                               playlist_ytm_id="PL123", like_status="INDIFFERENT") is True
    evs = store.history.play_events_since(0)
    assert len(evs) == 1
    e = evs[0]
    assert e["account_id"] == iid and e["identity_key"] == "song|artist"
    assert e["video_id"] == "v1" and e["played_at"] == 1000.0
    assert e["playlist_ytm_id"] == "PL123" and e["like_status"] == "INDIFFERENT"


def test_same_track_rereport_merges_and_updates_like_status(store):
    # content.js re-reports the same track when likeStatus changes; that is one play, not two
    iid = store.accounts.upsert_account("me", None, True)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1000.0, like_status="INDIFFERENT") is True
    assert store.history.record_play_event(iid, "song|artist", "v1", 1030.0, like_status="LIKE") is False
    evs = store.history.play_events_since(0)
    assert len(evs) == 1
    assert evs[0]["like_status"] == "LIKE"
    assert evs[0]["played_at"] == 1000.0          # merge keeps the original play time


def test_replay_after_window_is_a_new_event(store):
    iid = store.accounts.upsert_account("me", None, True)
    store.history.record_play_event(iid, "song|artist", "v1", 1000.0)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1000.0 + 1801) is True
    assert len(store.history.play_events_since(0)) == 2


def test_completed_same_song_replay_inside_window_is_new_but_reports_still_merge(store):
    iid = store.accounts.upsert_account("me", None, True)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1000.0,
                                           playlist_ytm_id="PL1") is True
    assert store.history.record_play_event(iid, "song|artist", "v1", 1030.0,
                                           playlist_ytm_id="PL1") is False
    store.player_events.record_player_event(iid, "ended", "v1", 200, 200, "PL1",
                                            '{"outputEnded":false}', 1199.0)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1200.0,
                                           playlist_ytm_id="PL1") is False
    store.player_events.record_player_event(iid, "ended", "v1", 200, 200, "PL1",
                                            '{"outputEnded":true}', 1201.0)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1205.0,
                                           playlist_ytm_id="PL1") is True
    assert store.history.record_play_event(iid, "song|artist", "v1", 1230.0,
                                           playlist_ytm_id="PL1") is False
    assert [(row['played_at'], row['playlist_ytm_id'])
            for row in store.history.play_events_since(0)] == [(1000.0, "PL1"), (1205.0, "PL1")]


def test_end_in_another_playlist_does_not_split_a_live_rereport(store):
    iid = store.accounts.upsert_account("me", None, True)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1000.0,
                                           playlist_ytm_id="PL1") is True
    store.player_events.record_player_event(iid, "ended", "v1", 200, 200, "PL2",
                                            '{"outputEnded":true}', 1201.0)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1205.0,
                                           playlist_ytm_id="PL1") is False
    assert len(store.history.play_events_since(0)) == 1


def test_confirmed_same_song_start_in_another_playlist_keeps_both_sources(store):
    iid = store.accounts.upsert_account("me", None, True)
    store.playlists.set_playlist_group("PL2", "Generated")
    store.playlists.mark_generated_playlist("PL2")
    assert store.history.record_play_event(iid, "song|artist", "v1", 1000.0,
                                           playlist_ytm_id="PL1") is True

    # A native start with a clock reset confirms a new queue occurrence.
    assert store.history.record_play_event(iid, "song|artist", "v1", 1205.0,
                                           playlist_ytm_id="PL2", new_queue_start=True) is True
    assert [(row["playlist_ytm_id"], row["is_generated"])
            for row in store.conn.execute(
                'SELECT playlist_ytm_id,is_generated FROM play_events ORDER BY played_at')
            ] == [("PL1", 0), ("PL2", 1)]


def test_playlist_metadata_change_during_one_play_keeps_original_source(store):
    iid = store.accounts.upsert_account("me", None, True)
    assert store.history.record_play_event(iid, "song|artist", "v1", 1000.0,
                                           playlist_ytm_id="PL1") is True
    assert store.history.record_play_event(iid, "song|artist", "v1", 1205.0,
                                           playlist_ytm_id="PL2") is False
    assert [(row['playlist_ytm_id'], row['played_at'])
            for row in store.history.play_events_since(0)] == [('PL1', 1000.0)]


def test_a_b_a_records_three_events(store):
    iid = store.accounts.upsert_account("me", None, True)
    assert store.history.record_play_event(iid, "a|x", "v1", 1000.0) is True
    assert store.history.record_play_event(iid, "b|y", "v2", 1200.0) is True
    assert store.history.record_play_event(iid, "a|x", "v1", 1400.0) is True
    assert len(store.history.play_events_since(0)) == 3


def test_merge_backfills_playlist_but_never_clears_it(store):
    iid = store.accounts.upsert_account("me", None, True)
    store.history.record_play_event(iid, "a|x", "v1", 1000.0, playlist_ytm_id=None)
    store.history.record_play_event(iid, "a|x", "v1", 1010.0, playlist_ytm_id="PL9")
    assert store.history.play_events_since(0)[0]["playlist_ytm_id"] == "PL9"
    store.history.record_play_event(iid, "a|x", "v1", 1020.0, playlist_ytm_id=None)
    assert store.history.play_events_since(0)[0]["playlist_ytm_id"] == "PL9"


def test_merge_backfills_generated_policy_only_with_new_playlist_context(store):
    iid = store.accounts.upsert_account("me", None, True)
    store.playlists.set_playlist_group("PLGEN", "Generated")
    store.playlists.mark_generated_playlist('PLGEN')
    store.history.record_play_event(iid, "a|x", "v1", 1000)
    store.history.record_play_event(iid, "a|x", "v1", 1010, playlist_ytm_id="RDAMPLPLGEN")
    store.playlists.set_playlist_group("PLGEN", "")
    store.history.record_play_event(iid, "a|x", "v1", 1020, playlist_ytm_id="RDAMPLPLGEN")
    row = store.conn.execute("SELECT played_at,is_generated FROM play_events").fetchone()
    assert row["played_at"] == 1000
    assert row["is_generated"] == 1


def test_marking_playlist_generated_does_not_relabel_earlier_organic_play(store):
    iid = store.accounts.upsert_account("me", None, True)
    store.history.record_play_event(iid, "a|x", "v1", 1000, playlist_ytm_id="PLGEN")
    store.playlists.set_playlist_group("PLGEN", "Generated")
    store.playlists.mark_generated_playlist('PLGEN')
    store.history.record_play_event(iid, "a|x", "v1", 1010, playlist_ytm_id="PLGEN", like_status="LIKE")
    assert store.conn.execute("SELECT is_generated FROM play_events").fetchone()[0] == 0


def test_since_filter_and_ordering(store):
    iid = store.accounts.upsert_account("me", None, True)
    store.history.record_play_event(iid, "a|x", "v1", 1000.0)
    store.history.record_play_event(iid, "b|y", "v2", 2000.0)
    evs = store.history.play_events_since(1500.0)
    assert [e["identity_key"] for e in evs] == ["b|y"]


def test_identities_are_independent_for_dedup(store):
    # the merge check is per identity: another identity playing the same track is its own event
    iid1 = store.accounts.upsert_account("me1", None, True)
    iid2 = store.accounts.upsert_account("me2", None, False)
    assert store.history.record_play_event(iid1, "a|x", "v1", 1000.0) is True
    assert store.history.record_play_event(iid2, "a|x", "v1", 1010.0) is True
    assert len(store.history.play_events_since(0)) == 2


# --- #93v2 exclude_list_ids: the machine-queued-radio-plays-are-not-mood-evidence exclusion. ---

def _seed_exclusion_fixture(store):
    """One play with radio provenance, one with a different (deliberately-pressed) playlist's
    provenance, one with no provenance at all (a direct search/album play)."""
    iid = store.accounts.upsert_account("me", None, True)
    store.history.record_play_event(iid, "radio|x", "v1", 1000.0, playlist_ytm_id="PLRADIO")
    store.history.record_play_event(iid, "other|y", "v2", 1010.0, playlist_ytm_id="PLOTHER")
    store.history.record_play_event(iid, "none|z", "v3", 1020.0, playlist_ytm_id=None)
    return iid


def test_exclude_list_ids_drops_only_radio_provenance_rows(store):
    _seed_exclusion_fixture(store)
    evs = store.history.play_events_since(0, exclude_list_ids={"PLRADIO"})
    keys = {e["identity_key"] for e in evs}
    assert keys == {"other|y", "none|z"}          # radio-provenance row dropped


def test_exclude_list_ids_keeps_null_provenance_rows(store):
    _seed_exclusion_fixture(store)
    # Excluding EVERY playlist id in play (including the "other" one) still keeps the NULL row:
    # no provenance means the play cannot be attributed to any machine-queued playlist.
    evs = store.history.play_events_since(0, exclude_list_ids={"PLRADIO", "PLOTHER"})
    assert {e["identity_key"] for e in evs} == {"none|z"}


def test_empty_exclusion_is_byte_identical_to_no_exclusion_arg(store):
    _seed_exclusion_fixture(store)
    baseline = store.history.play_events_since(0)
    assert store.history.play_events_since(0, exclude_list_ids=None) == baseline
    assert store.history.play_events_since(0, exclude_list_ids=[]) == baseline
    assert store.history.play_events_since(0, exclude_list_ids=set()) == baseline
