"""Saved menus remain authoritative while old duplicate captures are replayed."""
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.composition.home_query_composition import navigation
from yt_playlist.composition.playback_feedback import drain
from yt_playlist.composition.store import Store
from yt_playlist.rec import choice_evidence as choices
from yt_playlist.rec import recurring_choice_fit, recurring_choices


@contextmanager
def journal(store):
    work = Activity()
    work.coordinator.writer = store
    try:
        yield lambda **kwargs: work.run_worker('playback_feedback', drain, store, **kwargs)
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


@pytest.mark.parametrize('format', ['radio', 'albums', 'mixes'])
def test_reused_menu_is_captured_once_before_and_after_publication(file_backed_store, format):
    store = file_backed_store
    context = {'at': 90, 'layers': {'now': {'events': 2}}}
    options = [{'id': 'a', 'score': .9}, {'id': 'b', 'score': .8}]

    def show(now):
        if format == 'radio':
            return choices.issue(store, format, options, now, context=context,
                                 opportunity_id='same-menu', reuse=True)
        return choices.present(store, format, options, now, context=context, window=1)

    with journal(store) as run:
        identity = show(100)
        assert show(110) == identity
        assert store.playback_feedback.pending() == 1
        assert run() == 1
        original = store.rec_ledger.evidence().get('opportunity', identity)
        assert show(120) == identity
        assert store.playback_feedback.pending() == 0
        assert choices.opportunity(store, identity) == original
        assert choices.respond(store, identity, 'choice', 101, option_id='a')
        assert run() == 1
        assert store.rec_ledger.evidence().get('opportunity', identity) == original
        response = store.rec_ledger.evidence().records('response')
        assert [(row['opportunity_id'], row['option_id'], row['at']) for row in response] == [
            (identity, 'a', 101)]


@pytest.mark.parametrize('restart', [False, True])
def test_saved_menu_allows_fifo_responses_before_a_retained_duplicate(file_backed_store, restart):
    store = file_backed_store
    store.tracks.upsert_track('video', 'Song', 'Artist', duration_s=20)
    context = {'at': 90, 'layers': {'now': {'events': 2}}}
    with journal(store) as run:
        identity = choices.issue(store, 'radio', [{'id': 'a'}], 100, context=context,
                                 opportunity_id='retained-menu', reuse=True)
        assert run() == 1
    original = store.rec_ledger.evidence().get('opportunity', identity)
    assert choices.respond(store, identity, 'choice', 101, option_id='a', action_id='selected')
    # Seed the already-retained shape produced before submission deduplication
    # checked saved menus. Its newer clock must not replace the original one.
    duplicate = {**deepcopy(original), 'at': 110, 'observed_at': 110}
    store.choice_capture.record('choice_offer', {'record': duplicate, 'context': context,
        'reuse': True, 'window': None}, 110)
    assert choices.opportunity(store, identity) == original
    assert choices.respond(store, identity, 'choice', 111, option_id='a', action_id='selected')
    store.choice_capture.record('duration', {'video_id': 'video', 'duration': 180}, 112)

    subject = Store.open_current(store._db_path) if restart else store
    try:
        with journal(subject) as run:
            assert run(limit=1) == 1
            ledger = subject.rec_ledger.evidence()
            response = ledger.get('response', 'selected')
            assert (response['opportunity_id'], response['option_id'], response['at']) == (identity, 'a', 101)
            assert subject.playback_feedback.next_observation()['kind'] == 'choice_offer'
            assert subject.tracks.duration_for_video('video') == 20
            assert run(limit=1) == 1
            assert subject.playback_feedback.next_observation()['kind'] == 'choice_response'
            assert run() == 2
            assert subject.playback_feedback.pending() == 0
            assert ledger.get('opportunity', identity) == original
            assert choices.resolve_context(subject, {'artifact': original['context']}) == context
            assert ledger.records('response') == [response]
            assert subject.tracks.duration_for_video('video') == 180
    finally:
        if restart:
            subject.conn.close()


def test_response_waits_for_a_genuinely_unpublished_menu(file_backed_store):
    store = file_backed_store
    identity = choices.issue(store, 'radio', [{'id': 'a'}], 100, context={})
    with journal(store) as run:
        assert choices.respond(store, identity, 'choice', 101, option_id='a', synchronous=True) is None
        assert not store.rec_ledger.evidence().records('response')
        assert store.playback_feedback.pending() == 1
        assert choices.opportunity(store, identity)['at'] == 100
        assert run() == 1
        assert choices.respond(store, identity, 'choice', 101, option_id='a')
        assert run() == 1
        assert len(store.rec_ledger.evidence().records('response')) == 1


@pytest.mark.parametrize('during', ['lookup', 'visibility'])
def test_radio_starters_survive_publication_between_reads(file_backed_store, monkeypatch, during):
    store = file_backed_store
    ids = ['a', 'b', 'c', 'd']
    recurring = recurring_choices.snapshot('radio_seed', recurring_choices.context(100, 'UTC'),
        {key: {'cues': {key: 1.}} for key in ids})
    identity = choices.issue(store, 'radio',
        [{'id': key, 'position': i} for i, key in enumerate(ids, 1)], 100, context={}, recurring=recurring)
    menu = navigation(SimpleNamespace(store=store))
    pending = store.choice_capture.get
    with journal(store) as run:
        def publish_before_pending_read(key):
            monkeypatch.setattr(store.choice_capture, 'get', pending)
            assert run() == 1
            return pending(key)

        monkeypatch.setattr(store.choice_capture, 'get', publish_before_pending_read)
        if during == 'lookup':
            offer = choices.opportunity(store, identity)
            assert [row['id'] for row in offer['options']] == ids
            return

        for key in ids:
            assert menu.response(identity, key, 'visible', 101)
        assert menu.response(identity, 'c', 'choice', 102)
        run()
        ledger = store.rec_ledger.evidence()
        observed = recurring_choice_fit.observations(ledger.records('opportunity'),
            ledger.records('response'), 103, attribution=3600, since=100)
        choice, = observed['radio_seed']
        assert [position for position, _ in choice.options] == [1, 2, 3, 4]
        assert choice.selected == 2


def test_menu_saved_during_duplicate_lookup_is_not_queued_again(file_backed_store, monkeypatch):
    store = file_backed_store
    identity = choices.issue(store, 'radio', [{'id': 'a'}], 100, context={},
                             opportunity_id='publication-race', reuse=True)
    with journal(store) as run:
        pending = store.choice_capture.get

        def publish_before_pending_read(identity):
            assert run() == 1
            return pending(identity)

        monkeypatch.setattr(store.choice_capture, 'get', publish_before_pending_read)
        assert choices.issue(store, 'radio', [{'id': 'a'}], 110, context={},
                             opportunity_id=identity, reuse=True) == identity
        assert store.playback_feedback.pending() == 0
        assert store.rec_ledger.evidence().get('opportunity', identity)['at'] == 100
