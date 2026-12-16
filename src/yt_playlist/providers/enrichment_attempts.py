"""Apply a provider answer or reuse its evidence for one recording."""
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256

from yt_playlist.core import provider_queries
from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.core.metadata_contract import SUSTAINED_OUTAGE_FAILURES
from yt_playlist.core.metadata_observations import SubjectChanged
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.providers import acousticbrainz, base, enrichment_genres, wikidata
from yt_playlist.util import net
from yt_playlist.util.matching import identity_key

# Plumbing a provider hands to another step rather than a finding about the track. Never logged (it
# would pollute the field comparison UI). Retained in the full provider attempt evidence.
_INTERNAL = ("mb_release_ids", "artist_credits")


def _provider_credential_digest(mod, store):
    secret = (mod.api_key(store) if mod.name == 'lastfm' and hasattr(mod, 'api_key') else
              mod.token(store) if mod.name == 'discogs' and hasattr(mod, 'token') else None)
    return sha256(secret.encode()).hexdigest()[:16] if secret else ''


def _auth_cooldown_retry_at(mod, store, cooldowns):
    saved = cooldowns.get(f'{mod.name}:auth')
    if not saved:
        return 0
    tag = _provider_credential_digest(mod, store)
    return saved.get('retry_at', 0) if tag and (saved.get('error') or '').startswith(f'{tag}|') else 0


def _host_degraded(name, cooldowns, now):
    host = cooldowns.get(name)
    return bool(host and host.get('retry_at', 0) > now
                and (host.get('failures') or 0) >= SUSTAINED_OUTAGE_FAILURES)


def _provider_degraded(mod, store, cooldowns, now):
    return _auth_cooldown_retry_at(mod, store, cooldowns) > now or _host_degraded(mod.name, cooldowns, now)


class TrackSink:
    """Persist shared findings and item-scoped evidence for either catalog membership."""
    def __init__(self, store, track, providers=()):
        self.store, self.track = store, track
        self.providers = providers
        self.results = {}

    def capture_result(self, run_id, provider, fields, now, *, genre_tags=()):
        captured = self.store.enrichment_state.capture_provider_result(
            self.track['id'], provider, fields, run_id=run_id, now=now, genre_tags=genre_tags)
        if captured is not None:
            self.results[provider] = captured

    def result_delivery(self, provider):
        return self.results.get(provider, (None, {}))[0]

    @finalizer
    def apply_fields(self, provider, fields):
        with self.store.enrichment_state.subject_guard(self.track['id'], self.track['recording_id']):
            self.store.enrichment.apply_provider_fields(self.track['id'],provider,fields,
                providers=self.providers, delivery_id=self.result_delivery(provider))

    def reuse_fields(self, provider, fields, now, *, select=True):
        observations = self.store.enrichment.reuse_provider_fields(
            self.track['id'], provider, fields, providers=self.providers, now=now, select=select)
        if observations is not None:
            self.results[provider] = None, observations

    def record_observations(self, run_id, provider, observations, now):
        self.store.enrichment_state.record_metadata_observations(
            self.track['id'], provider, observations, run_id=run_id, now=now,
            expected_recording_id=self.track['recording_id'])

    @finalizer
    def set_art(self, url, *, source):
        with self.store.enrichment_state.subject_guard(self.track['id'], self.track['recording_id']):
            self.store.tracks.set_track_art(self.track["id"], url, source=source)

    @finalizer
    def record_artwork(self, release_ids, outcome, now):
        with self.store.enrichment_state.subject_guard(self.track['id'], self.track['recording_id']):
            self.store.enrichment_state.record_artwork_result(self.track["id"], release_ids, outcome, now)

    def log(self, run_id, provider, field, value):
        self.store.enrichment_state.log_enrichment(self.track["id"], run_id, provider, field, value,
                                                   delivery_id=self.result_delivery(provider))

    def upsert_conflict(self, field, candidates, *, refreshed_providers=None):
        canonical = 'mb_year' if field == 'year' else field
        candidates = [{**candidate, 'observation_id': self.results[candidate['provider']][1][canonical]}
                      if canonical in self.results.get(candidate['provider'], (None, {}))[1] else candidate
                      for candidate in candidates]
        self.store.enrichment.upsert_conflict(self.track["id"], field, candidates,
                                   refreshed_providers=refreshed_providers)

    def retire_agreed_conflicts(self, evidence):
        self.store.enrichment.retire_agreed_conflicts(self.track["id"], evidence)

    def effective_enrichment(self):
        return self.store.tracks.get_track_enrichment(self.track["id"])


@finalizer
def publish_for_subject(store, track, action):
    with store.enrichment_state.subject_guard(track['id'], track['recording_id']):
        return action()


def _apply(sink, track, res) -> None:
    """Fill-only-apply a provider's findings through `sink`, and mirror an mb_recording_id onto the
    in-memory track dict so later providers in this run can key off it (the sink handles persistence)."""
    sink.apply_fields(res.provider, res.fields)
    if res.fields.get('mb_recording_id'):
        track['mb_recording_id'] = sink.store.tracks.track_for_waterfall(track['id'])['mb_recording_id']


@dataclass
class ProviderRun:
    """Configuration and tripped providers shared across a batch."""
    store: object
    run_id: str
    providers: list[str]
    labels: dict[str, str]
    matcher: object
    on_progress: Callable
    now_fn: Callable
    total: int
    reuse_completed: bool
    dead: set[str] = field(default_factory=set)


class TrackAttempts:
    """Collect provider evidence and completion counts for one track."""

    def __init__(self, run: ProviderRun, track, sink, position, cooldowns):
        self.run, self.track, self.sink = run, track, sink
        self.position, self.cooldowns = position, cooldowns
        store, t = run.store, track
        self.results = []
        self.successful = set()
        self.attempted = 0
        self.fresh_completed = 0
        self.reused_current_cycle = 0
        self.degraded_skipped = set()
        self.key = t.get("identity_key") or identity_key(t["title"], t.get("artist", ""))
        self.coverage = t.get("provider_jobs")
        self.saved = store.enrichment_state.enrichment_provider_state(t["recording_id"], include_previous=self.coverage is not None, entry_id=t['id'])
        if self.coverage is not None:
            # Historical attempts predate explicit coverage scheduling. Their retained answers
            # still supply context. Recheck old genre answers without ranked tags so the
            # newly available provider can vote against the complete track evidence.
            self.saved = {**{name: attempt for name, attempt in store.enrichment_state.enrichment_attempts(self.key).items()
                        if name not in self.coverage}, **self.saved}
            missing = publish_for_subject(store, t, lambda:
                store.enrichment_state.queue_missing_ranked_genres(
                    t['recording_id'], self.saved, self.run.providers, self.coverage))
            self.coverage = set(self.coverage) | set(missing)
        self.input_recording = provider_queries.recording_mbid(t.get('mb_recording_id'))

    def attempt(self, m: base.Provider):
        store, t, sink = self.run.store, self.track, self.sink
        with store.enrichment_state.subject_guard(t['id'], t['recording_id']):
            pass
        if m.name == 'wikidata' and not wikidata.mbid(t.get('mb_recording_id')):
            self.run.on_progress({"type": "info", "provider": m.name, "deferred": "metadata",
                         "text": f"{self.run.labels[m.name]}: Waiting for a MusicBrainz recording ID."})
            store.enrichment_state.finish_provider_job(t['id'], t['recording_id'], m.name)
            self.attempted += 1
            return
        reason = provider_queries.deferred_reason(m.name, t)
        if reason:
            self.run.on_progress({"type": "info", "provider": m.name, "deferred": "metadata",
                         "text": f"{self.run.labels[m.name]}: {reason}"})
            return
        prior = self.saved.get(m.name, {})
        if (m.name == 'wikidata' and
                provider_queries.recording_mbid(t.get('mb_recording_id')) != self.input_recording):
            # MusicBrainz can acquire/correct the ID during this pass.
            # Its prior Wikidata miss or retry belongs to the old input.
            prior = {}
            if self.coverage is not None:
                self.coverage = set(self.coverage) | {'wikidata'}
        if self.coverage is not None and m.name not in self.coverage:
            if prior.get("status") in ("found", "no_match"):
                if isinstance(sink, TrackSink):
                    publish_for_subject(store, t, lambda:
                        sink.reuse_fields(m.name, prior['fields'], self.run.now_fn(), select=False))
                self.results.append(base.EnrichmentResult(m.name, prior["fields"],
                                                     genre_tags=prior.get('genre_tags', ()),
                                                     source_run_id=prior.get('run_id')))
                self.successful.add(m.name)
            self.attempted += 1
            return
        if (self.run.reuse_completed and self.coverage is None and not prior.get('queued')
                and prior.get('evidence_available', True)
                and prior.get("status") in ("found", "no_match")
                and (prior['status'] == 'no_match' or bool(prior['fields']))
                and ('genre_tags' in prior or not prior['fields'].get('genre'))):
            res = base.EnrichmentResult(m.name, prior["fields"],
                                        genre_tags=prior.get('genre_tags', ()),
                                        source_run_id=prior.get('run_id'))
            def _reuse_completed():
                if isinstance(sink, TrackSink):
                    sink.reuse_fields(m.name, res.fields, self.run.now_fn())
                    if res.fields.get('mb_recording_id'):
                        t['mb_recording_id'] = store.tracks.track_for_waterfall(t['id'])['mb_recording_id']
                else:
                    _apply(sink, t, res)
            publish_for_subject(store, t, _reuse_completed)
            self.results.append(res)
            self.successful.add(m.name)
            self.attempted += 1
            self.reused_current_cycle += 1
            return
        if not self._skip_probe(m, prior):
            self._probe(m, prior)

    def _skip_probe(self, m, prior):
        store, t, sink = self.run.store, self.track, self.sink
        if m is acousticbrainz and not (t.get('mb_recording_id') or '').strip():
            if 'musicbrainz' in self.run.providers and 'musicbrainz' in self.successful:
                now = self.run.now_fn()
                publish_for_subject(store, t, lambda:
                    store.enrichment_state.record_enrichment_attempt(
                        self.key, m.name, {}, retry=False, video_id=t.get("video_id"), now=now,
                        providers=self.run.providers,
                        **({'run_id': self.run.run_id} if isinstance(sink, TrackSink) else {})))
                self.attempted += 1
                self.fresh_completed += 1
                self.successful.add(m.name)
                return True
            now = self.run.now_fn()
            mb_deadline = self.cooldowns.get('musicbrainz', {}).get('retry_at', 0)
            if 'musicbrainz' in self.run.providers or mb_deadline > now:
                self.run.on_progress({"type": "info", "provider": m.name, "deferred": "metadata",
                             **({'retry_at': mb_deadline} if mb_deadline > now else {}),
                             "text": f"{self.run.labels[m.name]}: Waiting for a MusicBrainz recording ID."})
                if _host_degraded('musicbrainz', self.cooldowns, now) or 'musicbrainz' in self.degraded_skipped:
                    self.degraded_skipped.add(m.name)
                return True
        if m.name in self.run.dead:
            if _provider_degraded(m, store, self.cooldowns, self.run.now_fn()):
                self.degraded_skipped.add(m.name)
            return True
        now = self.run.now_fn()
        deadline = max(prior.get("retry_at", 0),
                       self.cooldowns.get(m.name, {}).get("retry_at", 0),
                       _auth_cooldown_retry_at(m, store, self.cooldowns))
        if deadline > now:
            self.run.on_progress({"type": "info", "warning": True, "retry_at": deadline,
                         "text": f"{self.run.labels[m.name]} deferred for {t['title']}; "
                                 f"retry in {max(1, int(deadline - now))} seconds."})
            if _provider_degraded(m, store, self.cooldowns, now):
                self.degraded_skipped.add(m.name)
            return True
        mb_deadline = self.cooldowns.get('musicbrainz', {}).get('retry_at', 0)
        if m is wikidata and mb_deadline > now and not wikidata.has_saved_work(t, store):
            self.run.on_progress({"type": "info", "warning": True, "retry_at": mb_deadline,
                         "text": f"{self.run.labels[m.name]} deferred for {t['title']} while MusicBrainz backs off; "
                                 f"retry in {max(1, int(mb_deadline - now))} seconds."})
            if _host_degraded('musicbrainz', self.cooldowns, now) or 'musicbrainz' in self.degraded_skipped:
                self.degraded_skipped.add(m.name)
            return True
        return False

    def _probe(self, m, prior):
        store, t, sink = self.run.store, self.track, self.sink
        run_id = self.run.run_id
        self.run.on_progress({"type": "activity", "provider": m.name,
                     "retrying": prior.get('status') == 'retry' or bool(self.cooldowns.get(m.name, {}).get('failures')),
                     "title": t["title"],
                     "artist": t.get("artist", ""), "i": self.position, "n": self.run.total,
                     "text": f"Looking up {t['title']} with {self.run.labels[m.name]}."})
        fields = {}
        res = None
        with net.probe_errors() as errors:
            try:
                res = m.probe(t, store)
                res.source_run_id = run_id
                if res.deferred_reason:
                    self.run.on_progress({"type": "info", "provider": m.name, "deferred": "metadata",
                                 "text": f"{self.run.labels[m.name]}: {res.deferred_reason}"})
                    return
                if res.genre_tags:
                    choice = enrichment_genres.provider_choice(
                        res, self.results, self.run.matcher, self.run.providers)
                    if choice:
                        res.fields['genre'] = choice
                fields = dict(res.fields)
                def _publish_probe_result():
                    if isinstance(sink, TrackSink):
                        sink.capture_result(run_id, m.name, fields, self.run.now_fn(), genre_tags=res.genre_tags)
                    if res.observations:
                        sink.record_observations(run_id, m.name, res.observations, self.run.now_fn())
                    for provider, observations in res.supporting_observations.items():
                        sink.record_observations(run_id, provider, observations, self.run.now_fn())
                    for fld, val in fields.items():
                        if fld not in _INTERNAL:
                            sink.log(run_id, m.name, fld, val)
                    _apply(sink, t, res)
                    self.results.append(res)
                publish_for_subject(store, t, _publish_probe_result)
            except (SubjectChanged, WorkClosing, WorkBudgetExceeded):
                raise
            except Exception as exc:
                # One malformed answer must not abort healthy providers or later tracks.
                # A result captured before native validation/application
                # remains the supplying evidence for its retry outcome.
                # Replacing it with an empty answer would change the
                # immutable delivery under the same actual run identity.
                if not isinstance(sink, TrackSink) or sink.result_delivery(m.name) is None:
                    fields = {}
                if not any(error is exc for error in errors):
                    net.record_probe_failure(exc)
        retry = bool(errors) or m.tripped()
        now = self.run.now_fn()
        error = "; ".join(str(e) or type(e).__name__ for e in errors)
        if m.tripped() and not error:
            error = "Provider looks unreachable"
        publish_for_subject(store, t, lambda:
            store.enrichment_state.record_enrichment_attempt(
                self.key, m.name, fields, retry=retry, video_id=t.get("video_id"), now=now,
                error=error,
                retry_after=max((net.retry_after(e, now) for e in errors), default=0),
                providers=self.run.providers,
                genre_tags=res.genre_tags if res is not None and not retry else (),
                **({'run_id': run_id, 'delivery_id': sink.result_delivery(m.name)}
                   if isinstance(sink, TrackSink) else {})))
        if not retry:
            self.attempted += 1
            self.fresh_completed += 1
            self.successful.add(m.name)
        else:
            self.cooldowns = store.enrichment_state.enrichment_cooldowns()
            if (_provider_degraded(m, store, self.cooldowns, now)
                    or (m.name in ('acousticbrainz', 'wikidata') and errors
                        and all(isinstance(err, net.IntegrationUnavailable)
                                and err.provider == 'musicbrainz' for err in errors)
                        and (_host_degraded('musicbrainz', self.cooldowns, now)
                             or 'musicbrainz' in self.degraded_skipped))):
                self.degraded_skipped.add(m.name)
            state = store.enrichment_state.enrichment_provider_state(t["recording_id"]).get(m.name, {})
            retry_at = state.get('retry_at', now + 30)
            self.run.on_progress({"type": "info", "warning": True,
                         "retry_at": retry_at,
                         "text": f"{self.run.labels[m.name]} lookup failed for {t['title']}: {error}. "
                                 f"Retry in {max(1, int(retry_at - now))} seconds."})
        if m.tripped():                   # host unreachable. Drop it for the rest of the run
            self.run.dead.add(m.name)
            self.run.on_progress({"type": "info", "warning": True,
                         "text": f"{m.name} looks unreachable. "
                         "Skipping it for the rest of this run."})
