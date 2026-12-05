"""Exercise real scheduled stories with cached and newly acquired articles."""
import logging
import traceback
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND, require_compute_phase
from yt_playlist.providers import wikipedia
from yt_playlist.rec import into_recently
from yt_playlist.rec.rec_worker import RecWorker


@pytest.mark.parametrize('article', ['cached', 'provider-hit', 'provider-miss'])
def test_normal_grooming_saves_story_results_and_publishes_playable_pool(
        file_backed_store, monkeypatch, record_property, caplog, article):
    store = file_backed_store
    now = 1800000000.
    account = store.accounts.upsert_account('Main', None, True)
    source = store.tracks.upsert_track('heard', 'Recently heard', 'Recently heard artist',
                                       thumbnail='https://artwork.invalid/song.jpg')
    store.tracks.set_track_genre(source, 'Shoegaze')
    key = store.tracks.identity_key_for_video('heard')
    assert store.history.record_play_event(account, key, 'heard', now - 86400, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'heard': 'LIKE'}, source='api', now=now - 86000)
    candidates = into_recently.ranked_subjects(store, now)
    assert any(subject['subject'] == 'genre:shoegaze' for subject in candidates), candidates
    summary = {'title': 'Shoegaze', 'extract': 'Shoegaze is a style of alternative rock music.',
               'thumbnail': 'https://artwork.invalid/shoegaze.jpg',
               'url': 'https://en.wikipedia.org/wiki/Shoegaze'}
    if article == 'cached':
        store.wiki.put('genre:shoegaze', 'genre', 'shoegaze', summary, now)
    ctx = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: now,
                          logger=logging.getLogger(__name__))
    worker = RecWorker(ctx)
    work, finished = worker.work, Event()
    periodic, advance, finalize = worker._periodic, worker._advance, work.coordinator.finalize
    turns, publications, providers = [], [], []

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def selected_periodic(name, callback, interval, delay):
        if name == 'recommendation grooming':
            def groom():
                turns.append(phase('normal scheduled grooming'))
                try:
                    return callback()
                finally:
                    work.coordinator.cancel('rec: ' + name)
            periodic(name, groom, interval, delay)

    def observed_advance():
        turns.append(phase('normal pending dispatch'))
        result = advance()
        if result is None:
            finished.set()
        return result

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    def fetch(kind, display, **kwargs):
        require_compute_phase()
        providers.append((*phase(kind + ':' + display), store.conn.in_transaction))
        assert kind == 'genre' and display == 'shoegaze'
        return None if article == 'provider-miss' else summary

    for name in ('full_due', 'groups_due', 'bundles_due', 'choices_due', 'tv_due'):
        monkeypatch.setattr(MaintenanceCommands, name, lambda *_args, **_kwargs: False)
    monkeypatch.setattr(worker.preparation, 'due', lambda *_args: False)
    monkeypatch.setattr(worker.tasks, 'taste', lambda: False)
    monkeypatch.setattr(worker.tasks, 'home', lambda: False)
    monkeypatch.setattr(worker, '_poll_tv', lambda: False)
    monkeypatch.setattr(worker, '_periodic', selected_periodic)
    monkeypatch.setattr(worker, '_advance', observed_advance)
    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    monkeypatch.setattr(wikipedia, 'fetch_summary', fetch)
    try:
        worker.start_ticker()
        assert finished.wait(20), 'The normal story preparation dispatch did not finish'
        assert work.wait(5)
        # Cache persistence is deliberately dispatched after story publication.
        work.coordinator.submit(lambda: None, priority=BACKGROUND).result(5)
        saved = store.rec_proposals.get_proposals(into_recently.SURFACE)
        wiki = store.wiki.get('genre:shoegaze')
        cards, pending = into_recently.load(store, now)
        failures = [row.getMessage() for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('entry_point', 'RecWorker.start_ticker -> actual scheduled recommendation grooming -> real stories_due/ranking -> actual PendingDispatch -> real StoryPreparation and cache/pool publication')
        record_property('article_case', article)
        record_property('real_ranked_candidates', candidates)
        record_property('saved_article', wiki)
        record_property('saved_pool', saved)
        record_property('ordinary_reader', {'cards': cards, 'pending': pending})
        record_property('scheduled_turns', turns)
        record_property('provider_phases', providers)
        record_property('publication_phases', publications)
        record_property('worker_failures', failures)
        record_property('worker_exception_traces', [
            ''.join(traceback.format_exception(*row.exc_info))
            for row in caplog.records if row.exc_info and row.levelno >= 30])
        assert not failures, failures
        assert wiki and bool(wiki['found']) == (article != 'provider-miss')
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert all(row[1:3] == (1, True) and row[4] is False for row in providers)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        assert len(providers) == (0 if article == 'cached' else 1)
        if article == 'provider-miss':
            assert cards == [] and not pending
        else:
            assert not pending and len(cards) == 1
            assert cards[0]['subject'] == 'genre:shoegaze'
            assert cards[0]['url'] == summary['url']
            assert [song['key'] for song in cards[0]['songs']] == [key]
    finally:
        worker.shutdown()
        worker.join(5)
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)

    store.conn.close()
    reopened = Store(store._db_path)
    try:
        reopened.init_schema()
        assert reopened.wiki.get('genre:shoegaze') == wiki
        assert reopened.rec_proposals.get_proposals(into_recently.SURFACE) == saved
        assert into_recently.load(reopened, now) == (cards, pending)
        record_property('reopened_reader_matches', True)
    finally:
        reopened.conn.close()
