"""Regression tests for #1995: AcousticBrainz rescore pages under intervening evidence and concrete guards."""
import json
from types import SimpleNamespace
import pytest

from tests.musical_support import record_acousticbrainz
from tests.rec.test_vibe_prediction import catalog_track, drain
from yt_playlist.composition.store import Store
from yt_playlist.rec import acousticbrainz_vibe_preparation as prep, acousticbrainz_vibes as ab
from yt_playlist.repos import acousticbrainz_projection


def _seed_acousticbrainz_tracks(store, count=3):
    entries, keys, rids = [], [], []
    account = store.accounts.upsert_account('Main', None, True)
    for i in range(count):
        entry, key = catalog_track(store, f'ab-track-{i}', genre='Jazz', artist=f'Artist {i}')
        record_acousticbrainz(store, entry, {field: 0.25 + 0.1 * i for field in ab.FIELDS})
        entries.append(entry)
        keys.append(key)
    drain(store).close()
    for entry in entries:
        rids.append(store.tracks.catalog_subject(entry)['recording_id'])
    return account, entries, keys, rids


def _install_shifted_model(store, shift, *, revision_tag):
    raw_before = store.vibe_predictions.acousticbrainz_model()
    base = ab.bundled()
    coeffs = {
        vibe: [row[0] + shift, *row[1:-1], row[-1] + shift]
        for vibe, row in base['coefficients'].items()
    }
    state = json.dumps({
        'seed': base['identity'], 'checked_at': 5000.0,
        'inputs': revision_tag, 'coefficients': coeffs,
    }, sort_keys=True, separators=(',', ':'), allow_nan=False)
    assert store.vibe_predictions.install_acousticbrainz_model(raw_before, state, refresh=True)
    return state


def _saved_estimates(store, rid):
    row = store.conn.execute('SELECT * FROM recordings WHERE id=?', (rid,)).fetchone()
    return acousticbrainz_projection.values(row)


def test_multipage_rescore_publishes_scores_and_cursor_across_intervening_metadata_and_listen(
        file_backed_store, monkeypatch):
    store = file_backed_store
    db_path = store._db_path
    account, entries, keys, rids = _seed_acousticbrainz_tracks(store, count=3)
    before = {rid: _saved_estimates(store, rid) for rid in rids}
    _install_shifted_model(store, 0.35, revision_tag='rev-1')

    real_score = ab.score
    page_calls = []

    def score_with_intervening_evidence(classifiers, coefficients):
        out = real_score(classifiers, coefficients)
        if len(page_calls) in (0, 2):
            external = Store.open_current(db_path)
            try:
                external.tracks.set_track_genre(entries[0], 'Rock' if len(page_calls) == 0 else 'Electronic')
                external.history.record_play_event(account, keys[0], f'ab-track-0', 6000.0 + len(page_calls))
            finally:
                external.conn.close()
        page_calls.append(True)
        return out

    monkeypatch.setattr(ab, 'score', score_with_intervening_evidence)

    # Page 1 (limit=2): updates first two recordings and advances cursor to rids[1] despite intervening writes.
    assert prep.rescore(store, limit=2) is True
    pending = store.vibe_predictions.acousticbrainz_pending()
    assert pending is not None and pending['cursor'] == str(rids[1])
    assert _saved_estimates(store, rids[0]) != before[rids[0]]
    assert _saved_estimates(store, rids[1]) != before[rids[1]]
    assert _saved_estimates(store, rids[2]) == before[rids[2]]

    # Page 2 (limit=2): updates final recording and clears completed *acousticbrainz pending cursor.
    assert prep.rescore(store, limit=2) is True
    assert store.vibe_predictions.acousticbrainz_pending() is None
    assert _saved_estimates(store, rids[2]) != before[rids[2]]
    assert store.rec_refresh.has_pending_changes()


def test_newer_model_request_cannot_be_cleared_or_skipped_by_older_rescore_page(
        file_backed_store, monkeypatch):
    store = file_backed_store
    db_path = store._db_path
    _, _, _, rids = _seed_acousticbrainz_tracks(store, count=2)
    before = {rid: _saved_estimates(store, rid) for rid in rids}
    _install_shifted_model(store, 0.25, revision_tag='rev-old')

    real_score = ab.score
    upgraded = []

    def score_while_newer_model_arrives(classifiers, coefficients):
        out = real_score(classifiers, coefficients)
        if not upgraded:
            external = Store.open_current(db_path)
            try:
                _install_shifted_model(external, -0.40, revision_tag='rev-new')
                upgraded.append(True)
            finally:
                external.conn.close()
        return out

    monkeypatch.setattr(ab, 'score', score_while_newer_model_arrives)
    # Older page must be rejected without writing stale scores or clearing the newer model's pending row.
    assert prep.rescore(store, limit=2) is False
    assert upgraded == [True]
    for rid in rids:
        assert _saved_estimates(store, rid) == before[rid]
    pending = store.vibe_predictions.acousticbrainz_pending()
    assert pending is not None and pending['cursor'] == ''

    # Follow-up pass under the newer model completes cleanly from cursor ''.
    monkeypatch.setattr(ab, 'score', real_score)
    assert prep.rescore(store, limit=4) is True
    assert store.vibe_predictions.acousticbrainz_pending() is None
    for rid in rids:
        assert _saved_estimates(store, rid) != before[rid]


@pytest.mark.parametrize('target_change', ['source_changed', 'recording_redirected'])
def test_rescore_skips_changed_or_removed_recording_while_publishing_valid_peers(
        file_backed_store, monkeypatch, target_change):
    store = file_backed_store
    db_path = store._db_path
    _, _, _, rids = _seed_acousticbrainz_tracks(store, count=2)
    before = {rid: _saved_estimates(store, rid) for rid in rids}
    _install_shifted_model(store, 0.30, revision_tag='rev-shift')

    real_score = ab.score
    mutated = []

    def score_with_target_drift(classifiers, coefficients):
        out = real_score(classifiers, coefficients)
        if not mutated:
            external = Store.open_current(db_path)
            try:
                with external.conn.atomic():
                    if target_change == 'source_changed':
                        from yt_playlist.repos import acousticbrainz_vibes
                        updated = (0.99,) * len(ab.FIELDS)
                        source, mbid = external.conn.execute('SELECT l.source_id,s.entity_id '
                            'FROM rec_musical_links l JOIN rec_musical_sources s ON s.id=l.source_id '
                            'WHERE l.recording_id=? AND l.classifier_danceability IS NOT NULL',
                            (rids[0],)).fetchone()
                        acousticbrainz_vibes.publish(external.conn, SimpleNamespace(deleted_inputs=(),
                            classifier_inputs=((rids[0], source, mbid.lower(), updated),),
                            deleted_estimates=(), estimates=()))
                    else:
                        from yt_playlist.repos.catalog_keys import redirect
                        redirect(external.conn, rids[0], rids[1], 'test', 'test')
                mutated.append(True)
            finally:
                external.conn.close()
        return out

    monkeypatch.setattr(ab, 'score', score_with_target_drift)
    assert prep.rescore(store, limit=4) is True
    assert mutated == [True]
    # Recording 0 (changed/redirected mid-page) never receives stale rescored values; recording 1 updates cleanly.
    if target_change == 'source_changed':
        assert _saved_estimates(store, rids[0]) == {}
    else:
        assert _saved_estimates(store, rids[0]) == before[rids[0]]
    assert _saved_estimates(store, rids[1]) != before[rids[1]]
    assert store.vibe_predictions.acousticbrainz_pending() is None
