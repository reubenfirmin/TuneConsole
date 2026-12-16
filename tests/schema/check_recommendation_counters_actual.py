"""Run with scripts/test-library.py on a private installed library snapshot."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition import recurring_choice_composition
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import PERMANENT_WORK
from yt_playlist.rec import permanent_taste, recurring_choices, recurring_listening_fit


def test_live_writes_during_replay_and_restart(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    identifiers = 'SELECT album_id,provider,provider_id FROM album_provider_ids'
    preferred = identifiers + ' WHERE is_primary=1'
    with closing(sqlite3.connect(path)) as conn:
        mappings = set(conn.execute(identifiers))
        expected = set(conn.execute(preferred))
        # The upgrade repairs missing local preferences without replacing existing ones.
        expected.update(conn.execute(
            "SELECT album_id,provider,min(provider_id) FROM album_provider_ids "
            "WHERE provider='local' GROUP BY album_id HAVING sum(is_primary)=0"))
        prepared = conn.execute('SELECT count(*),max(input_revision) FROM prepared_recording_inputs').fetchone()
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        assert set(map(tuple, conn.execute(identifiers))) == mappings
        assert set(map(tuple, conn.execute(preferred))) == expected
        assert tuple(conn.execute('SELECT count(*),max(input_revision) FROM prepared_recording_inputs'
                                  ).fetchone()) == prepared
        assert not conn.execute("SELECT key FROM settings WHERE key IN "
                                "('recommendation_evidence_revision','content_input_revision')").fetchall()
        previous = recurring_choices.publication(store)
        now = max(time.time(), previous['document']['expires_at'] if previous else 0)
        account = conn.execute('SELECT id FROM accounts ORDER BY is_master DESC LIMIT 1').fetchone()[0]
        writer = Store(path)
        with closing(writer.conn):
            writer.init_schema()
            track = writer.tracks.upsert_track('counter-play', 'Replay case', 'Replay artist', 'Album', 220)
            key = writer.tracks.identity_key_for_video('counter-play')
            writer.tracks.record_item_ratings(account, {'counter-play': 'LIKE'}, source='api', now=now - 30)
            assert permanent_taste.prepare(store, now, page_size=25)
            before = store.rec_proposals.get_proposals(PERMANENT_WORK)
            fit = recurring_listening_fit.fit

            def concurrent_fit(*args, **kwargs):
                result = fit(*args, **kwargs)
                provisional = writer.artists.ensure_artist('Counter test provisional')
                target = writer.artists.ensure_artist('Counter test artist', provider='youtube', provider_id='counter')
                assert writer.artists.reconcile_provisional(provisional, target, source='youtube', now=now) == target
                other = writer.tracks.upsert_track('counter-extra', 'Other song', 'Other artist', 'Test', 220)
                playlist = writer.playlists.upsert_playlist(account, 'PLcounter', 'Test playlist', 2, 'test', now)
                writer.playlists.set_playlist_tracks(playlist, [track, other])
                writer.tracks.set_track_genre(other, 'Rock')
                other_key = writer.tracks.identity_key_for_video('counter-extra')
                pending = writer.conn.execute('SELECT identity_key,revision FROM content_refreshes '
                                              'WHERE identity_key=?', (other_key,)).fetchone()
                rows = writer.prepared_content.capture([tuple(pending)])
                assert writer.prepared_content.publish_capture(rows, now) == 1
                assert writer.prepared_content.serial() > (prepared[1] or 0)
                assert writer.history.record_play_event(account, key, 'counter-play', now + 1, source_timezone='UTC')
                assert recurring_choices.publication(writer) == previous
                return result

            with monkeypatch.context() as patch:
                patch.setattr(recurring_listening_fit, 'fit', concurrent_fit)
                recurring_choice_composition.prepare(store, now)
            saved = recurring_choices.publication(store)
            assert saved and (not previous or saved['id'] > previous['id'])
            assert recurring_choices.listening_changed(store, saved['document'], now + 2)
            permanent_taste.prepare(store, now + 2, page_size=25)
            work = store.rec_proposals.get_proposals(PERMANENT_WORK)
            assert work['until'] == before['until']
            assert work['after'] > before['after']
    reopened = Store(path)
    with closing(reopened.conn) as conn:
        reopened.init_schema()
        assert recurring_choices.publication(reopened) == saved
        assert reopened.rec_proposals.get_proposals(PERMANENT_WORK) == work
        recurring_choice_composition.prepare(reopened, now + 2)
        updated = recurring_choices.publication(reopened)
        assert updated['id'] > saved['id']
        assert updated['document']['listening']['direct'] == saved['document']['listening']['direct'] + 1
        with conn.atomic():
            assert conn.execute("DELETE FROM play_events WHERE video_id='counter-play'").rowcount == 1
        assert recurring_choices.listening_changed(reopened, updated['document'], now + 2)
        recurring_choice_composition.prepare(reopened, now + 2)
        corrected = recurring_choices.publication(reopened)
        assert corrected['document']['listening']['direct'] == saved['document']['listening']['direct']
        print(report['managed_library'], 'prepared', prepared, 'cursor', before['after'], work['after'],
              'reports', saved['id'], updated['id'], corrected['id'])
