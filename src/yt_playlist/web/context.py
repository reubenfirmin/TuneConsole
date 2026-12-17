"""Shared request-handling context for the route modules.

Route builders pass this context to handlers that need the store, per-identity
client provider, clock, Jinja templates, sync jobs or optional setup runtime.
"""
from __future__ import annotations

import hmac
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode

from fastapi import Request
from fastapi.templating import Jinja2Templates

from yt_playlist.library.ops import PlaylistOps
from yt_playlist.controllers.youtube.controls import YouTubeControls
from yt_playlist.core.activity import Activity
from yt_playlist.web.jobs import SyncJobs

logger = logging.getLogger("yt_playlist.web")



async def request_form(request: Request):
    """Parse the body before dispatching a synchronous form handler to the request pool."""
    return await request.form()


def is_htmx(request: Request) -> bool:
    """Return True only for genuine HTMX requests (strict 'true' header value)."""
    return request.headers.get("HX-Request") == "true"


def form_float(value):
    """Parse a form field to float, or None when it is missing or non-numeric. Lets a handler treat
    a malformed POST (a garbage slider value) as a no-op instead of raising and returning a 500."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def refresh_playlist_view(ctx, provider_playlist_id):
    """Refresh a connected extension's playlist after a confirmed mutation."""
    try:
        if provider_playlist_id:
            YouTubeControls(ctx.bridge).refresh(provider_playlist_id)
    except Exception:  # noqa: BLE001 - notification failure must not change the mutation result
        ctx.logger.debug("refresh-view control not sent for %s", provider_playlist_id, exc_info=True)


def _run_journal_turn(ctx, operation, label):
    from yt_playlist.core import fao
    from yt_playlist.core.work_errors import WorkBudgetExceeded
    from yt_playlist.core.worker_coordinator import Again
    try:
        return True, operation()
    except (fao.FileChanged, WorkBudgetExceeded):
        return False, Again(0.5)
    except Exception:
        ctx.logger.warning('%s retained for retry', label, exc_info=True)
        return False, Again(5)


@dataclass
class Ctx:
    store: object
    client_provider: object
    now_fn: object
    templates: Jinja2Templates
    jobs: SyncJobs
    work: Activity = field(default_factory=Activity)
    setup: object | None = None
    logger: logging.Logger = field(default=logger)
    # identities whose YouTube session has expired (id -> label), set during sync, cleared on
    # a successful re-sync or re-auth. Drives the "session expired, re-authenticate" banner. Seeded
    # from (and written through to) the store so the banner survives a restart; mutate ONLY via the
    # flag_/clear_ helpers below so the persisted copy stays in sync.
    auth_expired: dict = field(default_factory=dict)
    rec_worker: object | None = None   # decoupled recommendation worker (set in create_app)
    enrich_worker: object | None = None  # background enrichment worker (set in create_app)
    bridge: object | None = None       # shared Bridge instance the WS route and runtime read from
    radio: object | None = None        # saved-playlist Radio Session, set in create_app
    first_sounds: object | None = None # onboarding continuation, independent of Radio access
    local_music: object | None = None
    discovery_catalog: object | None = None  # retains bounded album-scan scheduling between worker passes
    custom_commands: object | None = None
    music_player: object | None = None
    live_events: object | None = None
    guest_profile: object | None = None
    updater: object | None = None         # platform updater (Flatpak portal / macOS Sparkle)
    # A Spotify Account Data import may spend hours resolving tracks through the extension. This
    # both prevents duplicate jobs and lets packaged-app idle shutdown keep the process alive.
    spotify_import_lock: object = field(default_factory=threading.Lock)
    tv_refill_lock: object = field(default_factory=threading.Lock)
    _tv_commands: object | None = field(default=None, init=False, repr=False)
    _cleanup_key: bytes = field(default_factory=lambda: secrets.token_bytes(32), init=False, repr=False)

    def __post_init__(self):
        from yt_playlist.controllers.worker_executions import WorkerExecutions
        from yt_playlist.core.worker_ledger import WorkerLedger
        from yt_playlist.core.paths import logs_dir
        self.work.executions = WorkerExecutions(
            WorkerLedger(logs_dir() / 'worker-executions'), now=self.now_fn,
            phase_clock=self.work.coordinator.phase_clock)
        self.work.coordinator.writer = self.store
        from yt_playlist.web.background_jobs import BackgroundJobs
        self.background_jobs = BackgroundJobs(self)
        self.auth_sessions().load()
        if (playlists := getattr(self.store, 'playlists', None)) is not None:
            playlists.wake = lambda playlist_id=None: self.background_jobs.wake(
                'playlist mirror', playlist_id=playlist_id)
        if (capture := getattr(self.store, 'choice_capture', None)) is not None:
            capture._on_capture = self._wake_on_capture

    def _wake_on_capture(self, kind):
        if kind == 'recording_rating':
            return
        coordinator = self.work.coordinator
        if kind in {'rating', 'local_rating'}:
            coordinator.wake('frontend journal')
            coordinator.wake('observation journal')
            return
        coordinator.wake('observation journal')

    def _apply_frontend(self):
        from yt_playlist.composition.playback_feedback import apply_frontend
        from yt_playlist.core.worker_coordinator import Again
        ok, result = _run_journal_turn(self, lambda: apply_frontend(self.store), 'Frontend journal')
        if not ok:
            return result
        if result:
            if self.store.choice_capture.file.has_kinds(('recording_rating',)):
                self.work.coordinator.wake('rating delivery')
            return Again(0)

    def _apply_observations(self):
        from yt_playlist.composition.playback_feedback import drain
        from yt_playlist.core.worker_coordinator import Again

        feedback = getattr(self.store, 'playback_feedback', None)
        if feedback is not None and not feedback.has_pending_observations():
            return None
        if getattr(self.store, 'activity_paused', False):
            return None

        def rating_confirmed():
            if getattr(self, 'live_events', None) is not None:
                self.live_events.notify('playback')
            radio = getattr(self, 'radio', None)
            if radio is not None and hasattr(radio, 'notify_feedback'):
                radio.notify_feedback()

        ok, result = _run_journal_turn(
            self,
            lambda: self.work.run_worker(
                'playback_feedback', drain, self.store, skip_empty=True, rating_confirmed=rating_confirmed,
            ),
            'Observation journal',
        )
        if not ok:
            return result
        if result:
            radio = getattr(self, 'radio', None)
            if radio is not None and hasattr(radio, 'notify_feedback'):
                radio.notify_feedback()
            return Again(0)

    def _deliver_ratings(self):
        import asyncio
        from yt_playlist.core.worker_coordinator import Again
        from yt_playlist.library.rating_actions import deliver

        def advance_skip(video, status, account, advance, *, playlist=None, queue_index=None):
            if not advance or status != 'DISLIKE':
                return
            loop = getattr(self.bridge, '_loop', None)
            if loop is None or loop.is_closed():
                return
            future = asyncio.run_coroutine_threadsafe(self.playback_commands().controls.skip(
                video, account_id=account, rating_advance=True,
                playlist=playlist, queue_index=queue_index), loop)
            try:
                future.result(timeout=25)
            except Exception:
                future.cancel()
                self.logger.warning('Rating advance dispatch unavailable: video=%s', video, exc_info=True)

        if not self.store.choice_capture.file.has_kinds(('recording_rating',)):
            self.store.choice_capture._deferred_ratings = {}
            return None

        more_ready = False

        def mark_more():
            nonlocal more_ready
            more_ready = True

        ok, result = _run_journal_turn(
            self,
            lambda: deliver(
                self.store, self.clients(), mirror=advance_skip, provider_cooldown=5.0, has_more=mark_more,
            ),
            'Rating delivery',
        )
        if not ok:
            return result
        if self.store.choice_capture.file.has_kinds(('recording_rating',)):
            if result or more_ready:
                return Again(0)
            deferred = getattr(self.store.choice_capture, '_deferred_ratings', None) or {}
            retry_ats = [
                entry['retry_at']
                for entry in deferred.values()
                if isinstance(entry, dict) and not entry.get('waiting_client')
                and isinstance(entry.get('retry_at'), (int, float))
            ]
            if retry_ats:
                return Again(max(0.5, min(retry_ats) - time.monotonic()))

    def wake_deletions(self):
        self.background_jobs.wake('playlist deletion')
        self.background_jobs.wake('playlist deletion recheck')

    def auth_sessions(self):
        from yt_playlist.controllers.auth_sessions import AuthSessions
        return AuthSessions(self.store.accounts, self.auth_expired, self.logger)

    def flag_auth_expired(self, account_id, label):
        return self.work.command(self.auth_sessions().flag, account_id, label)

    def clear_auth_expired(self, account_id):
        return self.work.command(self.auth_sessions().clear, account_id)

    def clear_all_auth_expired(self):
        return self.work.command(self.auth_sessions().clear_all)

    def now(self):
        return self.now_fn()

    def clients(self):
        return self.client_provider()

    def update_checks(self):
        from yt_playlist.composition.update_composition import checks
        commands = checks(self.store)
        commands.worker_run = self.work.worker_run
        return commands

    def ops(self) -> PlaylistOps:
        """A PlaylistOps bound to this context's store, client provider, and clock."""
        return PlaylistOps(self.store, self.client_provider, self.now_fn)

    def suggestions(self):
        from yt_playlist.composition.suggestion_composition import suggestions
        return suggestions(self.store, self.client_provider)

    def home_tuning(self, prepared):
        from yt_playlist.controllers.home_tuning import HomeTuning
        from yt_playlist.rec import home_prepared, mix_tuning, rec_params
        from yt_playlist.rec.home_cards import _epoch
        from yt_playlist.providers import genres
        store = self.store
        def picker():
            inputs = prepared(self.now_fn())
            return genres.picker_options(store, (inputs or {}).get('fingerprint'))

        return HomeTuning(store.settings, store.rec_model, store.rec_proposals, store.rec_ledger, store.genres,
            adjusting=lambda now: mix_tuning.adjusting(store, now),
            parameter=lambda name: rec_params.get_param(store, name),
            set_parameter=lambda name, value: rec_params.set_param(store, name, value),
            epoch=lambda: _epoch(store, 'cards'), prepared=prepared,
            reset=lambda now=None: mix_tuning.reset(store, selected_at=now),
            fingerprint=lambda now: home_prepared.fingerprint(store, prepared(now), now),
            picker=picker, steering=store.player_events.record_steering)

    def cluster_commands(self):
        import logging
        from yt_playlist.controllers.clusters import Clusters
        from yt_playlist.core.activity import activity_for
        from yt_playlist.library import recording_playlists
        from yt_playlist.composition import cluster_composition
        from yt_playlist.composition.music_api_composition import music_api
        from yt_playlist.rec import measurement, recipes
        from yt_playlist.web.cluster_scans import ClusterScans
        store = self.store
        return Clusters(store.rec_query, store.discovery, store.playlist_recipes, store.cluster_evidence,
            store.rec_model, scans=ClusterScans(activity_for(self), store.read_snapshot),
            expand=cluster_composition.expansion, explain=cluster_composition.explanation,
            recipe=lambda *args, **kwargs: recipes.cluster_recipe(store, *args, **kwargs),
            record=lambda *args, **kwargs: measurement.record_recommendations(store, *args, **kwargs),
            saved_selection=lambda *args: Ctx.generated_playlists(self).saved_selection(*args),
            now=self.now_fn, logger=getattr(self, 'logger', logging.getLogger(__name__)),
            maximum_duration=store.rec_eligibility.maximum_duration,
            save_playlist=lambda *args, **kwargs: recording_playlists.save_generated(
                store, music_api(self), *args, **kwargs))

    def road_trip_commands(self, drafts):
        from yt_playlist.controllers.road_trip_commands import RoadTripCommands
        from yt_playlist.controllers.youtube.accounts import client_for
        from yt_playlist.library import recording_playlists
        from yt_playlist.composition.music_api_composition import music_api
        from yt_playlist.rec import road_trip_candidates
        return RoadTripCommands(self.store.road_trip, drafts,
            account=lambda: client_for(self.store, self.client_provider()),
            generated=lambda: Ctx.generated_playlists(self),
            artist_genre=lambda name: road_trip_candidates.artist_genre(self.store, name), logger=self.logger,
            artist_identity=self.store.artists.provider_identity,
            save_playlist=lambda *args, **kwargs: recording_playlists.save_generated(
                self.store, music_api(self), *args, **kwargs))

    def suggestion_feedback(self):
        from yt_playlist.composition.suggestion_composition import feedback
        return feedback(self.store)

    def discovery_actions(self):
        from yt_playlist.controllers.discovery_actions import DiscoveryActions
        from yt_playlist.rec import rec_params
        return DiscoveryActions(self.store.discovery, self.store.collection,
            capture=self.store.choice_capture,
            retention_days=lambda: rec_params.get_param(self.store, 'discovery_gc_days'))

    def collection_commands(self, *, reader=None):
        from yt_playlist.controllers.collection_commands import CollectionCommands
        from yt_playlist.controllers.youtube.accounts import AccountAccess
        from yt_playlist.rec import choice_evidence
        collection = self.store.collection if reader is None else reader.collection
        return CollectionCommands(collection,
            AccountAccess(self.store.accounts, self.store.playlists, self.client_provider()),
            now=getattr(self, 'now_fn', time.time),
            respond=lambda *args, **kwargs: choice_evidence.safe_respond(self.store, *args, **kwargs))

    def music_search(self):
        if not hasattr(self, '_music_search'):
            from yt_playlist.controllers.youtube.music_search import MusicSearch
            from yt_playlist.controllers.youtube.catalog_library import CatalogLibrary
            from yt_playlist.controllers.youtube.accounts import AccountAccess
            from yt_playlist.core.db_writes import atomic_write
            from yt_playlist.rec import artist_start

            def admit(item, onboarding):
                drafting = artist_start.required(self.store)
                if drafting:
                    self.store.settings.set_setting(artist_start.DRAFT, '1')
                values = {key: value for key, value in item.items() if key not in ('duration', 'available')}
                # Metadata files reserve and publish in their own transactions.
                # A pending save can resume this idempotent admission after a crash.
                self.store.tracks.upsert_track(**values, available=True, created_at=self.now_fn())
                if drafting:
                    with atomic_write(self.store):
                        artist_start.remember_song(self.store, item['video_id'], self.now_fn())

            access = AccountAccess(self.store.accounts, self.store.playlists, self.client_provider)

            def publish(kind, browse, account, client, detail):
                if kind == 'album':
                    from yt_playlist.library.album_writes import saved_album
                    self.store.collection.add_saved_album(saved_album(browse, detail), account_id=account)
                elif kind == 'playlist':
                    from yt_playlist.composition.sync_composition import synchronization
                    synchronization(self.store).refresh(account, client, browse.removeprefix('VL'),
                                                        detail['title'], self.now_fn())
                else:
                    self.store.artists.ensure_artist(detail['name'], provider='youtube', provider_id=browse)

            entities = CatalogLibrary(access, self.store.actions, now=self.now_fn, publish=publish, logger=self.logger)
            self._music_search = MusicSearch(
                access,
                self.store.tracks, self.store.actions, now=self.now_fn, admit=admit, logger=self.logger,
                withdraw=lambda item: self.store.tracks.remove_song_library_membership(item['video_id']),
                entities=entities, collection=self.store.collection)
        return self._music_search

    def library_actions(self):
        from yt_playlist.controllers.library_actions import LibraryActions
        from yt_playlist.composition.music_api_composition import music_api
        from yt_playlist.library.live_plays import resolve_identity
        from yt_playlist.rec import actions, choice_evidence, measurement
        store = self.store
        return LibraryActions(store.playlists, store.accounts, store.charts, store.tracks,
            store.playlist_recipes, store.player_events, store.enrichment_queue,
            ops=self.ops(), clients=self.clients, now=self.now_fn, logger=self.logger,
            measure=lambda *args, **kwargs: measurement.record_action(store, *args, **kwargs),
            respond=lambda *args, **kwargs: choice_evidence.safe_respond(store, *args, **kwargs),
            refresh_player=lambda provider_id: refresh_playlist_view(self, provider_id),
            refresh_cleanup=lambda: actions.refresh_cleanup(store, self.now_fn()),
            refresh_content=lambda **kwargs: store.rec_refresh.enqueue(),
            playlist_created=self.background_jobs.created,
            playlist_changed=self.background_jobs.changed,
            wake_enrichment=self.enrich_worker.trigger if self.enrich_worker else lambda: None,
            identity=lambda: resolve_identity(store, ''), music=lambda: music_api(self))

    def action_queries(self):
        from yt_playlist.controllers.action_queries import ActionQueries
        return ActionQueries(self.store.read_view)

    def album_commands(self):
        from yt_playlist.controllers.album_commands import AlbumCommands
        from yt_playlist.controllers.youtube.accounts import main_client, catalog_client
        from yt_playlist.library.album_fetch import fetch_album, is_owned_youtube_album
        from yt_playlist.library.album_catalog import registered_album, remember_album
        from yt_playlist.composition.music_api_composition import music_api
        from yt_playlist.rec import album_choices, album_notes, choice_evidence
        from yt_playlist.web.album_art import cover_and_mosaic
        store = self.store
        def client(browse):
            clients = self.client_provider()
            return main_client(store, clients) if is_owned_youtube_album(browse) else catalog_client(clients)
        return AlbumCommands(store.collection, store.tracks, store.charts, store.genres,
            store.enrichment_reports, store.album_notes, store.rec_ledger, self.jobs,
            client=client, fetch=fetch_album, remember=lambda browse, album:
                store.choice_capture.record('album_catalog', {'browse': browse, 'album': album}, self.now()),
            publish=lambda browse, album: remember_album(store, browse, album),
            now=self.now, paused=lambda: bool(getattr(store, 'activity_paused', False)),
            respond=lambda *args, **kwargs: choice_evidence.safe_respond(store, *args, **kwargs),
            present=lambda *args, **kwargs: choice_evidence.present(store, *args, **kwargs),
            feedback=lambda *args: album_choices.set_feedback(store, *args),
            feedback_state=lambda *args: album_choices.feedback_state(store, *args),
            prepared=lambda: album_choices.load(store, self.now()),
            read_notes=lambda *args: album_notes.read(store, *args),
            player=lambda: self.bridge, cover=cover_and_mosaic, logger=self.logger, capture=store.choice_capture,
            catalog=lambda browse: registered_album(store, browse),
            album_identity=lambda browse: music_api(self).album_identity(browse))

    def enrichment_configuration(self):
        from yt_playlist.providers.enrichment_configuration import EnrichmentConfiguration
        return EnrichmentConfiguration(self.store.settings, self.store.genres,
            wake=self.enrich_worker.trigger if self.enrich_worker else lambda: None)

    def enrichment_commands(self):
        from yt_playlist.controllers.enrichment import EnrichmentCommands, start_or_rejoin_enrichment
        store = self.store
        def album_entries(browse):
            return list(dict.fromkeys(t['track_id'] for t in store.charts.album_tracks_detail(browse)
                                      if t['track_id'] is not None))
        return EnrichmentCommands(store.enrichment_reports, store.enrichment_queue, store.enrichment_state,
            store.enrichment, store.tracks, store.settings, now=self.now_fn, worker=self.enrich_worker,
            refresh=lambda **kwargs: store.rec_refresh.enqueue(),
            jobs=self.jobs, logger=self.logger, start_worker=self.start_enrichment_worker, playlists=store.playlists,
            album_entries=album_entries,
            start_enrichment=lambda **kwargs: start_or_rejoin_enrichment(self.jobs, store, self.logger,
                self.start_enrichment_worker, album_entries=album_entries, **kwargs))

    def start_enrichment_worker(self, target):
        from yt_playlist.core.activity import activity_for
        return activity_for(self).start_worker(target, worker='playlist_enrichment', parallel=True)

    def generated_playlists(self):
        from yt_playlist.composition.generated_composition import generated_playlists
        from yt_playlist.composition.music_api_composition import music_api
        from yt_playlist.web.jobs import start_playlist_enrichment

        def navigate(client, remote_id, intent, first_video_id=None):
            if self.bridge is not None and self.bridge.connected:
                params = {'v': first_video_id, 'list': remote_id} if first_video_id else {'list': remote_id}
                watch_url = 'https://music.youtube.com/watch?' + urlencode(params)
                YouTubeControls(self.bridge).navigate(watch_url, intent)

        return generated_playlists(self.store, self.now_fn, clients=self.clients, music_api=lambda: music_api(self),
            enrich=lambda pid: start_playlist_enrichment(self, pid), navigate=navigate,
            playlist_launch=getattr(self.bridge, 'playlist_launch', None),
            begin_intent=self.bridge.begin_playback_intent if self.bridge is not None else lambda: None)

    def playlist_queries(self):
        from contextlib import nullcontext
        from yt_playlist.controllers.playlist_queries import PlaylistQueries
        from yt_playlist.controllers.youtube.accounts import AccountAccess
        from yt_playlist.controllers.youtube.playlist_positions import pending_insertions
        from yt_playlist.rec import measurement, onboarding, rec_params, taste_analysis
        return PlaylistQueries(lambda: self.store.read_view() if self.store._db_path is not None else nullcontext(self.store),
            AccountAccess(self.store.accounts, self.store.playlists, self.client_provider), self.jobs,
            now=self.now_fn, measure=lambda *args, **kwargs: measurement.record_action(self.store, *args, **kwargs),
            facets=taste_analysis.playlist_facets, mood=taste_analysis.playlist_mood_state,
            moods=taste_analysis.track_mood_states, pending=pending_insertions,
            initial_setup=onboarding.initial_setup_pending, gc_days=lambda reader: rec_params.get_param(reader, 'generated_gc_days'))

    def cleanup_choice(self, members):
        """Bind Keep this one to exactly the remote playlists shown together."""
        return hmac.digest(self._cleanup_key, members.encode(), 'sha256').hex()

    def cleanup(self):
        from yt_playlist.controllers.cleanup import Cleanup
        def capture():
            with self.store.read_view() as reader:
                return reader.playlists.cleanup_memberships(), reader.overlaps.cleanup_preferences()
        return Cleanup(self.store.overlaps, self.store.accounts, capture=capture,
            publish=lambda payload, now: self.work.schedule('cleanup summary',
                lambda: self.store.rec_proposals.put_proposals('cleanup', payload, now)),
            paused=lambda: self.store.activity_paused, now=self.now_fn, store=self.store,
            clients=self.client_provider, command=self.work.command)

    def radio_commands(self):
        from yt_playlist.controllers.radio_commands import RadioCommands
        from yt_playlist.rec import access, onboarding
        return RadioCommands(self.radio, self.bridge, self.store.settings,
            completed=lambda: onboarding.setup_completed(self.store),
            require=lambda feature, **kwargs: access.require(self.store, feature, now=self.now_fn(), **kwargs),
            logger=getattr(self, 'logger', logger),
            requested_playback=self.background_jobs.requested_playback)

    def transfer_commands(self):
        from yt_playlist.controllers.transfer_commands import TransferCommands
        return TransferCommands(self.store.playlists, self.store.accounts, move=self.ops().move,
            refresh=lambda remote: refresh_playlist_view(self, remote), logger=self.logger)

    def merge_drafts(self):
        from yt_playlist.controllers.merge_drafts import MergeDrafts
        return MergeDrafts(self.store.playlists, self.store.accounts, self.store.actions,
                           apply=self.ops().apply_merge, now=self.now_fn,
                           wake_deletions=lambda: self.background_jobs.wake('playlist deletion'))

    def playback_observations(self):
        from yt_playlist.composition.playback_composition import observations
        return observations(self.store, getattr(self, 'rec_worker', None))

    def audio_capture(self, *, choices=None, reader=None):
        from yt_playlist.composition.vibe_composition import audio_capture
        return audio_capture(self.store if reader is None else reader, now=self.now, choices=choices)

    def tv_commands(self):
        from yt_playlist.controllers.tv_commands import TVCommands
        from yt_playlist.controllers.tv_queries import event_item as tv_event_item, playlist_items
        from yt_playlist.controllers.youtube.accounts import AccountAccess
        from yt_playlist.core.activity import activity_for
        from yt_playlist.library import tv_launch, tv_stream
        from yt_playlist.rec import home_themes, taste_analysis, tv, tv_artwork, tv_visual
        cached = getattr(self, '_tv_commands', None)
        if cached is not None and cached.player is getattr(self, 'bridge', None):
            return cached
        refill_lock = getattr(self, 'tv_refill_lock', None)
        if refill_lock is None:
            refill_lock = threading.Lock()
            try:
                self.tv_refill_lock = refill_lock
            except Exception:
                pass
        inspector = tv_visual.Inspector()
        def contents(pid, *, artwork=True):
            with self.store.read_view() as reader:
                return playlist_items(reader, pid, artwork=artwork, images=tv_artwork.images,
                                      images_many=tv_artwork.images_many)

        def event_item(pid, video_id):
            with self.store.read_view() as reader:
                return tv_event_item(reader, pid, video_id)
        refresh = lambda: self.rec_worker.trigger_tv_refresh() if self.rec_worker else None
        work = activity_for(self)
        commands = TVCommands(self.store.playlists, self.store.playlist_recipes, self.store.accounts,
            self.store.settings, self.store.tv, self.store.rec_proposals, contents=contents,
            status=lambda: tv.status(self.store, self.now_fn()),
            queue=lambda **kwargs: tv.queue(self.store, self.now_fn(), **kwargs),
            preparation_message=lambda: tv.preparation_message(self.store, self.now_fn()),
            cached=lambda: tv.cached(self.store), artwork=lambda artist: tv_artwork.images(self.store, artist),
            # Frontend work queue: save demand here; the TV worker fetches photographs.
            request_artwork=lambda artist: work.command(tv_artwork.request, self.store, artist, self.now_fn()),
            inspect=lambda client, item, now: inspector.inspect(self.store, client, item, now),
            access=AccountAccess(self.store.accounts, self.store.playlists, self.client_provider),
            start=lambda *args: work.wrap('start TV session', tv_launch.start, self.store, self.client_provider(), *args)(),
            refill=lambda *args: work.wrap('continue TV playlist', tv_stream.refill, self.store, *args)(), refresh=refresh,
            observe=lambda *args: work.wrap('TV playback event', Ctx.playback_observations(self).observe, *args)(),
            player=self.bridge, paused=lambda: self.store.activity_paused,
            now=self.now_fn, logger=self.logger, refill_lock=refill_lock,
            tv_preparation=self.store.tv_preparation, genres_repo=self.store.genres,
            tuning_state=lambda: tv.tuning_state(self.store, self.now_fn()),
            genre_options=lambda: taste_analysis.library_summary(self.store)['genre_options'] or home_themes.genre_options(self.store),
            event_item=event_item,
            max_minutes=lambda: tv.max_minutes(self.store))
        try:
            self._tv_commands = commands
        except Exception:
            pass
        return commands

    def playback_commands(self, *, monotonic=time.monotonic, reader=None):
        from yt_playlist.controllers.playback_commands import PlaybackCommands
        from yt_playlist.composition import playback_feedback
        from yt_playlist.library import live_plays, ratings, rating_actions
        from yt_playlist.rec import measurement
        from yt_playlist.core.activity import activity_for
        from yt_playlist.controllers.youtube.first_song_playlist import create_first_song_playlist
        store = getattr(self, 'store', None) if reader is None else reader
        def duration(video):
            with store.read_view() as reader:
                return reader.tracks.duration_for_video(video)
        live = getattr(self, 'live_events', None)
        def save_rating(*args, **kwargs):
            result = rating_actions.save(store, *args, **kwargs)
            if isinstance(result, dict) and result.get('ok'):
                if live is not None:
                    live.notify('playback')
                radio = getattr(self, 'radio', None)
                if radio is not None and hasattr(radio, 'notify_feedback'):
                    radio.notify_feedback()
                if (work := getattr(self, 'work', None)) is not None:
                    work.coordinator.wake('rating delivery')
            return result
        return PlaybackCommands(self.bridge, getattr(store, 'accounts', None), getattr(store, 'tracks', None),
            getattr(store, 'playlists', None), getattr(store, 'playlist_recipes', None),
            getattr(store, 'collection', None), radio=getattr(self, 'radio', None), work=activity_for(self),
            now=getattr(self, 'now_fn', time.time), ops=lambda: self.ops(),
            rating=lambda video, brand_id=None: ratings.main_rating(store, video, brand_id=brand_id),
            identity=lambda brand: live_plays.resolve_identity(store, brand), duration=duration,
            record_next=lambda *args, **kwargs: playback_feedback.record_next(store, *args, **kwargs),
            paused=lambda: bool(getattr(store, 'activity_paused', False)),
            measure=lambda *args, **kwargs: measurement.record_action(store, *args, **kwargs),
            logger=getattr(self, 'logger', logger), monotonic=monotonic,
            clients=getattr(self, 'client_provider', dict), youtube=getattr(store, 'youtube', None),
            queue_mirror=self.background_jobs.playback if getattr(self, 'background_jobs', None) else None,
            remember_playback=self.background_jobs.remember if getattr(self, 'background_jobs', None) else None,
            first_mirror=lambda playlist_id, occurrence_id, video_id: create_first_song_playlist(
                activity_for(self), store.youtube, lambda: getattr(self, 'client_provider', dict)() or {},
                playlist_id, first=(occurrence_id, video_id)),
            playlist_playback=self.first_sounds.played if getattr(self, 'first_sounds', None) else None,
            save_rating=save_rating)

    def bridge_connection(self):
        from contextlib import nullcontext
        from yt_playlist.controllers.bridge_connection import BridgeConnection
        store = getattr(self, 'store', None)
        jobs = getattr(self, 'background_jobs', None)
        return BridgeConnection(store.settings if store is not None else None,
            guard=store._lock if store is not None else nullcontext(),
            paused=lambda: bool(getattr(store, 'activity_paused', False)),
            clear_authentication=getattr(self, 'clear_all_auth_expired', lambda: None),
            wake=(lambda: (jobs.wake('library sync'), jobs.wake('playlist mirror'), jobs.wake('rating delivery')))
            if jobs is not None else (lambda: None))

    def bridge_observations(self, *, connected=None):
        from yt_playlist.controllers.bridge_observations import BridgeObservations
        from yt_playlist.core.activity import activity_for
        from yt_playlist.composition.playback_composition import observations
        from yt_playlist.library import live_plays
        store = getattr(self, 'store', None)
        ledger = getattr(store, 'rec_ledger', None)
        selected_album = ledger.playback.watch_album() if ledger else lambda: None

        def selection():
            radio = getattr(self, 'radio', None)
            playlist = radio.playlist_at_receipt() if hasattr(radio, 'playlist_at_receipt') else None
            return live_plays.LiveSelection(selected_album(), playlist)

        def observe(kind, body, at):
            from yt_playlist.core.db_context import RequestRead, sql_only_request_read
            with sql_only_request_read(), RequestRead(self.store).entered():
                return capture_observation(kind, body, at)
        def capture_observation(kind, body, at):
            from yt_playlist.controllers.playback_observations import verified_duration
            result = None
            if kind != 'duration':
                if kind == 'live':
                    result = live_plays.handle_play_event(self, body, at)
                    if (radio := getattr(self, 'radio', None)) is not None and hasattr(radio, 'note_live_playback'):
                        radio.note_live_playback(body)
                    if (result and (body.get('likeStatus') or '').strip() in {'LIKE', 'DISLIKE'}
                            and getattr(self, 'background_jobs', None) is not None):
                        self.background_jobs.wake('observation journal')
                else:
                    result = observations(self.store, getattr(self, 'rec_worker', None)).observe('player', body, at)
                    if (result and (body.get('kind') or '').strip() == 'rate'
                            and getattr(self, 'background_jobs', None) is not None):
                        self.background_jobs.wake('observation journal')
            duration = verified_duration(body) if kind in {'live', 'duration'} else None
            if duration is not None:
                self.store.choice_capture.record('duration',
                    {'video_id': body['videoId'], 'duration': duration}, at)
                if getattr(self, 'radio', None) is not None:
                    self.radio.learn_duration(body['videoId'], duration)
            return result
        # The extension executes one-way commands. Its observations update
        # presentation and normal listening history, never command completion,
        # queue mutation, preparation or retry scheduling.
        return BridgeObservations(activity_for(self), observe=observe, selection=selection,
            connected=connected if connected is not None else Ctx.bridge_connection(self).record,
            logger=getattr(self, 'logger', logger))
