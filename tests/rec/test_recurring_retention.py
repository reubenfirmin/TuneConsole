"""Accumulated Listening patterns survive maintenance and publish during new evidence."""
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tests.conftest import seed_catalog_track
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.activity import WorkClosing
from yt_playlist.composition.playback_feedback import drain
from yt_playlist.composition.store import Store
from yt_playlist.composition import recurring_choice_composition
from yt_playlist.rec import choice_evidence, recurring_choice_display, recurring_choices
from yt_playlist.rec import recurring_listening_fit, recurring_vibe_selections
from yt_playlist.rec.worker_tasks import ServingTasks
from yt_playlist.repos import artist_catalog, choice_learning_publications, recommendation_invalidation


DAY = 86400
MORNING = datetime(2026, 10, 1, 7, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def report(file_backed_store, monkeypatch):
    store = file_backed_store
    monkeypatch.setattr(recurring_choice_composition, 'choice_timezone', lambda _: 'UTC')
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda _: 'UTC')
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
    monkeypatch.setattr('yt_playlist.rec.choice_evidence.daily_due', lambda *_: False)
    monkeypatch.setattr('yt_playlist.rec.daily_model_selection.due', lambda *_: False)
    recurring_vibe_selections.record(store, 'relax', None, MORNING)
    recurring_vibe_selections.record(store, 'relax', 'relax', MORNING + DAY)
    now = MORNING + DAY + 600
    recurring_choice_composition.prepare(store, now)
    saved = recurring_choices.publication(store)
    assert saved['document']['vibe_selections']['developing']
    assert recurring_choice_display.view(store, now)['sources']
    return store, now, saved


@pytest.mark.parametrize('entry', ['controller_artist', 'catalog_artist', 'discard_outputs',
                                  'clear_findings', 'retain_findings', 'catalog_changed'])
def test_background_cleanup_retains_report_and_expired_findings(report, entry):
    store, now, saved = report
    expired = now + 2 * DAY
    before = recurring_choice_display.view(store, expired)
    assert before['sources']
    if entry in {'controller_artist', 'catalog_artist'}:
        previous = store.artists.ensure_artist('Provisional artist')
        target = store.artists.ensure_artist('Identified artist', provider='youtube', provider_id='channel')
        if entry == 'controller_artist':
            assert store.artists.ensure_artist('Identified artist', provider='youtube',
                                               provider_id='channel', previous=previous) == target
        else:
            with store.conn.atomic():
                assert artist_catalog.reconcile_provisional(
                    store.conn, previous, target, source='youtube', now=now) == target
        assert store.artists.resolve(previous) == target
    elif entry == 'discard_outputs':
        store.rec_proposals.discard_learned_outputs()
    else:
        with store.conn.atomic():
            if entry == 'catalog_changed':
                recommendation_invalidation.catalog_changed(store.conn)
            else:
                recommendation_invalidation.clear_findings(store.conn, retain_serving=entry == 'retain_findings')
    assert recurring_choices.publication(store) == saved
    assert recurring_choice_display.view(store, expired) == before
    assert MaintenanceCommands(store, lambda: expired, None).choices_due()


def test_history_corrections_revisit_saved_plays(report):
    store, now, _ = report
    account = store.accounts.upsert_account('Listener', None, True)
    seed_catalog_track(store, 'song', 'Song', 'Artist', video_id='song', duration_s=180)
    store.history.record_play_event(account, 'song', 'song', now - 100, source_timezone='UTC')
    recurring_choice_composition.prepare(store, now)
    direct = recurring_choices.publication(store)['document']
    assert direct['listening']['direct'] == 1
    with store.conn.atomic():
        store.conn.execute("UPDATE play_events SET is_generated=1 WHERE video_id='song'")
    assert recurring_choices.listening_changed(store, direct, now)
    recurring_choice_composition.prepare(store, now)
    corrected = recurring_choices.publication(store)['document']
    assert corrected['listening']['direct'] == 0
    with store.conn.atomic():
        store.conn.execute("DELETE FROM play_events WHERE video_id='song'")
    assert recurring_choices.listening_changed(store, corrected, now)


@pytest.mark.parametrize('arrival', ['choice', 'steering', 'completion', 'listen', 'grooming'])
def test_worker_saves_completed_replay_before_incorporating_arrivals(report, monkeypatch, arrival):
    store, before, previous = report
    now = before + DAY
    if arrival == 'choice':
        offer = choice_evidence.issue(store, 'radio', [
            {'id': 'quiet', 'position': 1, 'label': 'Quiet'},
            {'id': 'loud', 'position': 2, 'label': 'Loud'}], now - 300, context={},
            recurring=recurring_choices.snapshot('radio_seed', recurring_choices.context(now - 300, 'UTC'),
                {'quiet': {'cues': {'era:1980': 1.}}, 'loud': {'cues': {'era:2000': 1.}}}))
        choice_evidence.respond(store, offer, 'visible', now - 250, visible=['quiet', 'loud'])
        assert drain(store) == 2

        def arrive():
            choice_evidence.respond(store, offer, 'choice', now - 100, option_id='quiet')
            assert drain(store) == 1
    elif arrival == 'steering':
        arrive = lambda: recurring_vibe_selections.record(store, 'energize', 'relax', now - 100)
    elif arrival == 'completion':
        account = store.accounts.upsert_account('Listener', None, True)
        seed_catalog_track(store, 'generated', 'Generated', 'Artist', video_id='generated', duration_s=200)
        store.playlists.upsert_playlist(account, 'PLMIX', 'Generated', 1, 'mix', now - 400)
        store.playlists.mark_generated_playlist('PLMIX')
        store.history.record_play_event(account, 'generated', 'generated', now - 300,
                                        playlist_ytm_id='PLMIX', source_timezone='UTC')
        arrive = lambda: store.player_events.record_player_event(
            account, 'ended', 'generated', 200, 200, 'PLMIX', None, now - 100)
    else:
        account = store.accounts.upsert_account('Listener', None, True)
        seed_catalog_track(store, 'song', 'Song', 'Artist', video_id='song', duration_s=180)

        def arrive():
            playlist = store.playlists.upsert_playlist(account, 'PL', 'New', 1, '', now)
            track = store.tracks.upsert_track('other', 'Other', 'Original', 'Album', 200)
            store.playlists.set_playlist_tracks(playlist, [track])
            store.tracks.set_track_genre(track, 'Jazz')
            pending = store.prepared_content.pending()
            assert store.prepared_content.publish_capture(store.prepared_content.capture(pending), now)
            if arrival == 'listen':
                assert store.history.record_play_event(account, 'song', 'song', now - 100, source_timezone='UTC')

    fit = recurring_listening_fit.fit
    visible = recurring_choice_display.view(store, now)

    def fit_with_arrival(*args, **kwargs):
        completed = fit(*args, **kwargs)
        arrive()
        assert recurring_choices.publication(store) == previous
        assert recurring_choice_display.view(store, now) == visible
        return completed

    monkeypatch.setattr(recurring_listening_fit, 'fit', fit_with_arrival)
    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: now),
                         lambda _name, fn, *args, **kwargs: fn(*args, **kwargs))
    tasks.choices()
    published = recurring_choices.publication(store)
    assert published['id'] > previous['id']
    assert published['document']['vibe_selections']['choices'] == 2
    assert published['document']['decisions']['radio_seed']['choices'] == 0
    assert published['document']['listening']['generated'] == 0
    assert recurring_choice_display.view(store, now)['sources']
    if arrival == 'grooming':
        assert not MaintenanceCommands(store, lambda: now, None).choices_due()
        return
    assert MaintenanceCommands(store, lambda: now, None).choices_due()

    monkeypatch.setattr(recurring_listening_fit, 'fit', fit)
    tasks.choices()
    updated = recurring_choices.publication(store)
    assert updated['id'] > published['id']
    assert updated['document']['vibe_selections']['choices'] == (3 if arrival == 'steering' else 2)
    assert updated['document']['decisions']['radio_seed']['choices'] == (1 if arrival == 'choice' else 0)
    assert updated['document']['listening']['generated'] == (1 if arrival == 'completion' else 0)
    assert updated['document']['listening']['direct'] == (1 if arrival == 'listen' else 0)
    assert not MaintenanceCommands(store, lambda: now, None).choices_due()


@pytest.mark.parametrize('arrival', ['steering', 'choice', 'completion'])
@pytest.mark.parametrize('arrival_stage', ['worker_stage', 'before_inputs', 'vibe_fit', 'listening_fit'])
def test_worker_incorporates_live_arrivals_between_replay_stages(report, monkeypatch, arrival_stage, arrival):
    store, before, previous = report
    clock = [before + DAY]
    now = clock[0]
    if arrival == 'choice':
        offer = choice_evidence.issue(store, 'radio', [
            {'id': 'quiet', 'position': 1, 'label': 'Quiet'},
            {'id': 'loud', 'position': 2, 'label': 'Loud'}], now - 300, context={},
            recurring=recurring_choices.snapshot('radio_seed', recurring_choices.context(now - 300, 'UTC'),
                {'quiet': {'cues': {'era:1980': 1.}}, 'loud': {'cues': {'era:2000': 1.}}}))
        choice_evidence.respond(store, offer, 'visible', now - 250, visible=['quiet', 'loud'])
        assert drain(store) == 2

        def arrive():
            choice_evidence.respond(store, offer, 'choice', clock[0], option_id='quiet')
            assert drain(store) == 1
        count = lambda doc: doc['decisions']['radio_seed']['choices']
        expected_before, expected_after = 0, 1
    elif arrival == 'completion':
        account = store.accounts.upsert_account('Listener', None, True)
        seed_catalog_track(store, 'generated', 'Generated', 'Artist', video_id='generated', duration_s=200)
        store.playlists.upsert_playlist(account, 'PLMIX', 'Generated', 1, 'mix', now - 400)
        store.playlists.mark_generated_playlist('PLMIX')
        store.history.record_play_event(account, 'generated', 'generated', now - 300,
                                        playlist_ytm_id='PLMIX', source_timezone='UTC')
        arrive = lambda: store.player_events.record_player_event(
            account, 'ended', 'generated', 200, 200, 'PLMIX', None, clock[0])
        count = lambda doc: doc['listening']['generated']
        expected_before, expected_after = 0, 1
    else:
        arrive = lambda: recurring_vibe_selections.record(store, 'energize', 'relax', clock[0])
        count = lambda doc: doc['vibe_selections']['choices']
        expected_before, expected_after = 2, 3

    def record_arrival():
        clock[0] += 10
        arrive()
        assert recurring_choices.publication(store) == previous

    def stage(name, fn, *args, **kwargs):
        if name == 'recurring NOW choices' and arrival_stage == 'worker_stage':
            record_arrival()
        return fn(*args, **kwargs)

    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: clock[0]), stage)

    with monkeypatch.context() as patch:
        if arrival_stage != 'worker_stage':
            owner, method = {
                'before_inputs': (recurring_choice_composition, 'choice_timezone'),
                'vibe_fit': (recurring_vibe_selections, 'fit'),
                'listening_fit': (recurring_listening_fit, 'fit'),
            }[arrival_stage]
            original = getattr(owner, method)

            def arrive_after_read(*args, **kwargs):
                completed = original(*args, **kwargs)
                record_arrival()
                return completed

            patch.setattr(owner, method, arrive_after_read)
        tasks.choices()
    completed = recurring_choices.publication(store)
    assert completed['id'] > previous['id']
    assert count(completed['document']) == expected_before
    commands = MaintenanceCommands(store, lambda: clock[0], None)
    assert commands.choices_due()
    arrival_stage = None
    tasks.choices()
    following = recurring_choices.publication(store)
    assert following['id'] > completed['id']
    assert count(following['document']) == expected_after
    assert not commands.choices_due()


@pytest.mark.parametrize('failure', ['calculation', 'publication', 'cancellation'])
def test_interrupted_refresh_keeps_expired_report_after_reopen(report, monkeypatch, failure):
    store, before, saved = report
    now = before + 2 * DAY
    visible = recurring_choice_display.view(store, now)
    error = WorkClosing if failure == 'cancellation' else RuntimeError

    def fail(*args, **kwargs):
        raise error('interrupted replay')

    if failure == 'publication':
        publish = store.rec_proposals.put_proposals

        def publish_then_fail(*args, **kwargs):
            publish(*args, **kwargs)
            fail()

        monkeypatch.setattr(store.rec_proposals, 'put_proposals', publish_then_fail)
    else:
        monkeypatch.setattr(recurring_listening_fit, 'fit', fail)
    with pytest.raises(error, match='interrupted replay'):
        recurring_choice_composition.prepare(store, now)
    assert recurring_choices.publication(store) == saved
    assert recurring_choice_display.view(store, now) == visible
    with closing(Store.open_current(store._db_path).conn) as conn:
        assert choice_learning_publications.recurring_publication(conn) == saved
