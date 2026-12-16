"""Album scans and merges publish evidence once and retain transactional safety."""
import pytest

from tests.test_local_source_storage import snapshot
from tests.core.test_vibe_evidence_repository_updates_2249 import (
    _evidence_entry, _evidence_plan, _evidence_revision, _evidence_rows,
)
from yt_playlist.core.vibe_publication import PreparedVibes
from yt_playlist.providers.base import MetadataObservation
from yt_playlist.rec import musical_profiles
from yt_playlist.repos import local_sources, vibe_model_queries
from yt_playlist.repos.album_aliases import AlbumAliasesRepo
from yt_playlist.repos import album_tracklists


def test_local_album_scan_marks_changed_heads_once_and_identical_scan_is_quiet(store, tmp_path):
    saved = snapshot(tmp_path)
    before = _evidence_revision(store)
    store.tracks.publish_local_music(saved, 10)
    assert _evidence_revision(store) == before+1
    with store.conn.atomic():
        local_sources.publish_albums(store.conn, saved, 11)
    assert _evidence_revision(store) == before+1
    empty = dict(saved, files={})
    with store.conn.atomic():
        local_sources.publish_albums(store.conn, empty, 12)
    assert _evidence_revision(store) == before+2
    with store.conn.atomic():
        local_sources.publish_albums(store.conn, empty, 13)
    assert _evidence_revision(store) == before+2
    with store.conn.atomic():
        local_sources.publish_albums(store.conn, saved, 14)
    assert _evidence_revision(store) == before+3
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_observation_timestamps_do_not_invalidate_unchanged_local_album_membership(store, tmp_path):
    saved = snapshot(tmp_path)
    store.tracks.publish_local_music(saved, 10)
    entries = [row[0] for row in store.conn.execute("SELECT id FROM track_sources WHERE source_type='local'")]
    store.collection.cache_album_tracklist('evidence-local-youtube', 'Album', 'Artist', None, [],
                                          entries=[{'entry_id': entry} for entry in entries])
    before = _evidence_revision(store)
    seen = store.conn.execute("SELECT max(last_seen) FROM album_item_observations WHERE provider='local'").fetchone()[0] + 10
    with store.conn.atomic():
        local_sources.publish_albums(store.conn, saved, seen)
    assert _evidence_revision(store) == before
    assert {row[0] for row in store.conn.execute("SELECT last_seen FROM album_item_observations WHERE provider='local'")} == {seen}


def test_alias_merge_moves_heads_and_observations_in_one_notification(store):
    entry, _ = _evidence_entry(store)
    for browse in ('evidence-target', 'evidence-retired'):
        store.collection.cache_album_tracklist(browse, 'Album', 'Evidence artist', None, [], entries=[{'entry_id': entry}])
        with store.conn.atomic():
            album_tracklists.associate(store.conn, store.collection.album_id(browse), entry, 'youtube')
    target, retired = [store.collection.album_id(browse) for browse in ('evidence-target', 'evidence-retired')]
    before = _evidence_revision(store)
    AlbumAliasesRepo(store).apply_merge(target, retired, 'verified-evidence-alias', 20)
    assert _evidence_revision(store) == before+1
    assert {row[0] for row in store.conn.execute('SELECT album_id FROM album_tracklists')} == {target}
    assert {row[0] for row in store.conn.execute('SELECT album_id FROM album_item_observations')} == {target}
    assert store.conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?', (retired,)).fetchone()[0] is None
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_source_profile_notification_failure_retains_previous_head_and_page(store, monkeypatch):
    entry, _ = _evidence_entry(store)
    store.enrichment_state.record_metadata_observations(entry, 'evidence-profile-rollback', [MetadataObservation(
        'tags', [{'name': 'Ambient'}], 'artist', 'a', 'reported')], run_id='run', now=10)
    key = store.musical_profiles.pending()
    source, pending, ids = store.musical_profiles.source_input(key)
    profile = musical_profiles.source_profile(source)
    before = _evidence_rows(store)
    def abort(conn):
        conn.execute('UPDATE rec_vibe_pending SET evidence_revision=evidence_revision+1 WHERE position=0')
        raise RuntimeError('profile notification rollback')
    monkeypatch.setattr(vibe_model_queries, 'evidence_changed', abort)
    with pytest.raises(RuntimeError, match='profile notification'):
        store.musical_profiles.publish_source(key, pending, ids, musical_profiles.canonical(profile),
            musical_profiles.VERSION, musical_profiles.digest(profile), 20)
    assert _evidence_rows(store) == before


def test_classifier_source_rejection_rolls_back_score_and_notification(store):
    _, rid = _evidence_entry(store)
    plan = _evidence_plan(store, rid)
    plan.classifier_inputs = [(rid, 999999, 'mbid', (0.5,) * 8)]
    before = _evidence_rows(store)
    with pytest.raises(ValueError, match='classifier source changed'):
        store.vibe_predictions.repository.publish_prepared(plan)
    assert _evidence_rows(store) == before
    prior = _evidence_revision(store)
    store.vibe_predictions.repository.publish_prepared(PreparedVibes([], [], [], [], [], set(), deleted_inputs=[(rid,)]))
    assert _evidence_revision(store) == prior


def test_source_reassociation_invalidates_after_implicit_selected_score_retirement(store):
    _, old = _evidence_entry(store)
    _, new = _evidence_entry(store, 'two')
    store.vibe_predictions.repository.publish_prepared(_evidence_plan(store, old))
    from yt_playlist.rec import vibe_heuristic
    warm = vibe_heuristic.evidence_indexes(store, ['relax'], {1})['relax']
    assert old in warm.by_artist[1]
    prior = _evidence_revision(store)
    store.tracks.associate_youtube_item('evidence-one', new, source='verified',
                                      evidence={'same_recording': True}, now=30)
    assert _evidence_revision(store) > prior
    refreshed = vibe_heuristic.evidence_indexes(store, ['relax'], {1})['relax']
    assert refreshed is not warm and old not in refreshed.by_artist[1]
    assert not store.conn.execute('SELECT 1 FROM recording_vibes WHERE recording_id=?', (old,)).fetchone()
