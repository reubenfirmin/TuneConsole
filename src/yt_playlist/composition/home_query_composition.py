"""Compose Home and its display lookups through one committed read session."""
from contextlib import ExitStack, contextmanager
from functools import cache

from yt_playlist.core.db_context import request_view

from yt_playlist.controllers.home_query import HomeQuery, PANELS
from yt_playlist.controllers.home_navigation import HomeNavigation
from yt_playlist.composition import updatecheck
from yt_playlist.composition.home_album_composition import album_menu
from yt_playlist.composition.home_board_composition import board
from yt_playlist.composition.story_composition import stories
from yt_playlist.rec import account_growth, actions, choice_evidence, home_preferences, home_prepared, mix_tuning, onboarding, tv
from yt_playlist.rec.home_cards import _epoch
from yt_playlist.controllers.spotify_transfer import TransferReports


def navigation(ctx, reader=None):
    store = reader if reader is not None else ctx.store
    prepared_stories = stories(store)
    return HomeNavigation(store.settings, store.rec_proposals, store.rec_ledger,
        capture=ctx.store.choice_capture,
        retained=lambda panel: account_growth.retained_access(store, panel),
        stories=lambda now, epoch: prepared_stories.load(now, epoch=epoch),
        group_stories=prepared_stories.groups,
        epoch=lambda: _epoch(store, 'into_recently'),
        respond=lambda *args, **kw: choice_evidence.safe_respond(ctx.store, *args, **kw))


def action_notices(ctx, reader, now):
    return actions.take_action(reader, now, {} if reader.activity_paused else ctx.auth_expired)


def panel_access(ctx, panel):
    return account_growth.retained_access(ctx.store, panel)


@contextmanager
def open_home(ctx, now, *, jobs, timing, defer, **options):
    store = ctx.store
    activity_paused = store.activity_paused
    paused = store._db_path is not None and (activity_paused or getattr(store, '_evidence_maintenance', 0))
    with ExitStack() as session:
        with timing.measure('read_admission'):
            # Each response owns its WAL view independently of worker locks.
            with timing.measure('reader_acquire'):
                current = request_view(store)
            with timing.measure('reader_pin' if current is not None else 'reader_open_and_pin'):
                reader = session.enter_context(store.read_view(pinned=True))
        writer = reader if paused else store
        # Home can enqueue the offered cards while the evidence worker owns maintenance.
        board_writer = store if not activity_paused and getattr(store, 'choice_capture', None) else writer
        commands, _ = board(reader, board_writer, jobs=jobs, worker=ctx.rec_worker, logger=ctx.logger, defer=defer)
        albums = album_menu(reader, writer, now_playing=lambda: ctx.bridge.now_playing or {},
                            worker_available=ctx.rec_worker is not None, logger=ctx.logger)
        stories = navigation(ctx, reader).story_query
        @cache
        def radio():
            return ctx.radio.bootstrap(reader=reader)

        @cache
        def progress():
            return reader.onboarding_progress.read()

        visited_cards = ()

        def visit(panel):
            nonlocal visited_cards
            if paused:
                return
            visited_cards = {'directions': ('wheelhouse', 'explore', 'comfort', 'fresh', 'cards'),
                     'discover': ('discover', 'new_artists'), 'rediscover': ('rediscover',),
                     'recent': ('into_recently',)}.get(panel, ())
        def spotify_history_job(*, status_only=False):
            from yt_playlist.controllers.history_imports import spotify_history_job_state
            job = ctx.jobs.latest('history_import', {'source': 'spotify'}) if hasattr(ctx, 'jobs') else None
            active = job is not None and not job.done
            progress = job.events[-1]['text'] if job and job.events else ''
            state = spotify_history_job_state(reader.settings, active=active, progress=progress, include_dismissed=True)
            if state and status_only:
                return {k: state[k] for k in ('status', 'dismissed') if k in state}
            return state

        query = HomeQuery(reader.settings, reader.accounts, reader.rec_model, commands,
            artists_required=lambda: progress()['facts'].get('artists_required', False),
            setup_completed=lambda: onboarding.setup_completed(reader),
            update=lambda: updatecheck.update_nudge(reader), recap=lambda now: home_prepared.recap_notice(reader, now),
            spotify=lambda *, status_only=False: (reader.settings.spotify_import_status()
                                                   if status_only else TransferReports(reader.settings, None, now=None).load()),
            spotify_history=spotify_history_job,
            radio=lambda launch: home_prepared.with_launch_playlist(reader, radio(), launch),
            radio_tracks=lambda state: ctx.radio.history_tracks(state, reader=reader),
            radio_active=getattr(ctx.radio, 'is_active', None),
            vibes_access=lambda: account_growth.retained_access(reader, 'vibes'),
            revisit=lambda now: home_prepared.revisit(reader, now),
            access=lambda panel: account_growth.retained_access(reader, panel),
            earned=lambda: [panel for panel in PANELS if account_growth.retained_access(reader, panel)],
            visit=visit,
            growth=lambda now: account_growth.view(reader, now),
            reminders=lambda now: account_growth.integration_recommendations(reader, now),
            albums=albums.query, stories=stories,
            preferred=lambda: home_preferences.PANELS[home_preferences.default_format(reader)],
            tv_minutes=lambda: tv.max_minutes(reader),
            actions=lambda now: action_notices(ctx, reader, now),
            sync=lambda now: actions.sync_status(reader, now),
            writable=lambda: not board_writer.activity_paused)
        model = query.page(now, **options)
        if visited_cards:
            # Persist the displayed menu before this visit can advance the rotation.
            defer('visit accounting', home_prepared.record_visit, store, now, visited_cards)
        yield model, reader
