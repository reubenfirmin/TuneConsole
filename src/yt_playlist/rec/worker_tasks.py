"""Small job adapters for the existing recommendation and library owners."""
class ServingTasks:
    def __init__(self, ctx, stage, *, checkpoint=None):
        self.ctx, self.stage = ctx, stage
        self.checkpoint = checkpoint

    def observations_pending(self):
        return self.ctx.store.choice_capture.has_choice_captures()

    def evidence(self, *, should_yield):
        from yt_playlist.core import worker_phases
        from yt_playlist.rec import choice_evidence
        result = self.stage('listening evidence storage', choice_evidence.maintain_storage,
                            self.ctx.store, self.ctx.now_fn(), should_yield=should_yield)
        if isinstance(result, dict) and result.get('skipped'):
            worker_phases.skip_current_record()
        return result

    def ratings(self):
        from yt_playlist.library import ratings
        keys = set()
        clients = self.ctx.client_provider() or {}
        for identity in self.ctx.store.accounts.get_accounts():
            keys.update(ratings.reconcile_pending(self.ctx.store, identity.id, clients.get(identity.id)))
        return keys

    def taste(self):
        from yt_playlist.rec import permanent_taste
        return self.stage("permanent listener evidence", permanent_taste.prepare,
                          self.ctx.store, self.ctx.now_fn())

    def home(self):
        from yt_playlist.rec import album_choices, choice_evidence, home_prepared, measurement
        from yt_playlist.composition.home_album_composition import note_preparation
        now = self.ctx.now_fn()
        self.stage('recommendation policy storage', measurement.maintain_storage, self.ctx.store, now)
        # Each producer captures/finalizes its context on its own snapshot.
        # A standalone prewarm is discarded by unchanged cached producers and
        # repeats the model read on every Home admission.
        albums = self.stage("Album choices", album_choices.prepare_cached, self.ctx.store, now)
        discovery = self.stage("Home Discovery", home_prepared.prepare_discovery, self.ctx.store, now)
        revisit = self.stage("Home revisit", home_prepared.prepare_revisit, self.ctx.store, now)
        # Reporting has its own retryable publication. A failed report must not
        # prevent missing playable collections from being prepared first.
        self.stage("listening choices", choice_evidence.refresh_report, self.ctx.store, now)
        from yt_playlist.library import onboarding_evidence
        onboarding_evidence.metadata(self.ctx.store, now)
        notes_pending = note_preparation(self.ctx.store,
            now_playing=lambda: getattr(getattr(self.ctx, 'bridge', None), 'now_playing', None) or {},
            clients=self.ctx.client_provider, now=self.ctx.now_fn, stage=self.stage).prepare(albums, now)
        return albums is None or notes_pending or discovery is None or revisit is False

    def artwork(self, artist_ids):
        from yt_playlist.rec import discover
        self.stage("artist images", discover.repair_artist_images, self.ctx, artist_ids, self.ctx.now_fn())

    def tv(self):
        from yt_playlist.controllers.youtube.accounts import catalog_client
        from yt_playlist.rec import tv, tv_artwork
        client = catalog_client(self.ctx.client_provider())
        if client is None:
            raise ValueError('TV preparation needs a connected catalog client')
        more = self.stage('TV video pool', tv.prepare, self.ctx.store, client, self.ctx.now_fn())
        # The playable pool is already published. Artist lookups cannot hold up
        # opening the embed or change its recording/playlist identity.
        names = [item['source_artist'] for item in (tv.cached(self.ctx.store) or {}).get('items', [])]
        art_pending = self.stage('TV artist artwork', tv_artwork.prepare,
            self.ctx.store, client, names, self.ctx.now_fn())
        still_more = more or art_pending
        return still_more, bool(still_more and len(tv.queue(self.ctx.store, self.ctx.now_fn())) < tv.QUEUE_SIZE)

    def choices(self):
        from yt_playlist.rec import choice_evidence, daily_model_selection, model_selection
        from yt_playlist.composition import recurring_choice_composition
        now = self.ctx.now_fn()
        before = self.ctx.store.settings.get_setting('rec_selection_active_run')
        self.stage('recurring NOW choices', recurring_choice_composition.prepare, self.ctx.store, now)
        daily = choice_evidence.daily_due(self.ctx.store, now)
        if not daily and not daily_model_selection.due(self.ctx.store, now):
            result = False
        else:
            self.stage('model selection storage', self.ctx.store.model_selection.maintain_selection, now)
            if daily:
                self.stage("daily listening choices", choice_evidence.daily, self.ctx.store, now)
            self.stage("daily model forecasts", model_selection.update_followup, self.ctx.store,
                       now, now_fn=self.ctx.now_fn)
            result = self.stage('daily model decision', daily_model_selection.maintain, self.ctx.store, now,
                                checkpoint=self.checkpoint)
        after = self.ctx.store.settings.get_setting('rec_selection_active_run')
        return before != after or bool(result and result.get('published_vectors'))

    def stories(self):
        from yt_playlist.composition import into_recently
        return self.stage("recent listening stories", into_recently.prepare, self.ctx.store, self.ctx.now_fn())

    def stories_due(self):
        from yt_playlist.composition import into_recently
        return self.stage("recent story refresh check", into_recently.refresh_due, self.ctx.store, self.ctx.now_fn())
