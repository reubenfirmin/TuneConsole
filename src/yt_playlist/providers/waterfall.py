"""The enrichment waterfall: run the configured providers, in order, over a set of tracks.

This is the reusable orchestrator the background worker will call. For each track it walks the
enabled providers in the user's configured order; each provider's ``probe`` returns what it
found without applying catalog metadata. Its IAO owns operational access state. The waterfall
maps each provider's ranked recording tags through the enabled genre catalog, selects a genre
from the available track evidence, records source observations and disagreements, and applies
other metadata fields to the canonical track. A later provider can see an MBID resolved earlier.

Web-agnostic: it takes a track list, an ``on_progress`` callback (same event shapes the SSE renderer
already understands), and an optional ``should_stop``. Application execution and urgent handoffs
belong to the WorkerCoordinator.
"""
import uuid
import time
from collections.abc import Mapping
from hashlib import sha256

from yt_playlist.core.metadata_observations import SubjectChanged
from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded
from yt_playlist.core.worker_coordinator import checkpoint, finalize, finalizer
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.providers import musicbrainz, lastfm, discogs, deezer, acousticbrainz, enrichment, itunes
from yt_playlist.providers import base, coverart, genres
from yt_playlist.providers import wikidata
from yt_playlist.core import provider_queries
from yt_playlist.providers import enrichment_genres
from yt_playlist.util.thumbnails import needs_art
from yt_playlist.util import net
from yt_playlist.util.matching import identity_key

REGISTRY: dict[str, base.Provider] = {
    m.name: m for m in (musicbrainz, lastfm, discogs, deezer, acousticbrainz, itunes, wikidata)}

# Plumbing a provider hands to another step rather than a finding about the track. Never logged (it
# would pollute the field comparison UI). Retained in the full provider attempt evidence.
_INTERNAL = ("mb_release_ids", "artist_credits")

# Providers that return a ready-to-use cover URL, in priority order. Art is deliberately NOT applied
# per-provider like the other fields: providers run in the user's configured order (musicbrainz
# first, deezer last, by default), so a fill-only write would let whoever ran first win. Art is
# picked once per track, after every provider has answered, by THIS order instead.
_ART_SOURCES = ("deezer",)
SUSTAINED_OUTAGE_FAILURES = 3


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
def _publish_for_subject(store, track, action):
    with store.enrichment_state.subject_guard(track['id'], track['recording_id']):
        return action()


def _apply(sink, track, res) -> None:
    """Fill-only-apply a provider's findings through `sink`, and mirror an mb_recording_id onto the
    in-memory track dict so later providers in this run can key off it (the sink handles persistence)."""
    sink.apply_fields(res.provider, res.fields)
    if res.fields.get('mb_recording_id'):
        track['mb_recording_id'] = sink.store.tracks.track_for_waterfall(track['id'])['mb_recording_id']


def _pick_art(results):
    """A cover from the highest-priority provider that found one."""
    for name in _ART_SOURCES:
        for r in results:
            art = r.fields.get("art")
            if r.provider == name and art:
                return art
    return None


def artwork_plan(track, results):
    """Detached artwork priority and archive-demand selection over acquired answers."""
    if not needs_art(track):
        return track.get('thumbnail'), [], 'retained'
    return _pick_art(results), next((result.fields['mb_release_ids'] for result in results
                                   if result.fields.get('mb_release_ids')), []), 'provider'


def _resolve_art(sink, track, results, now_fn=time.time):
    """Give the track a cover if it has none. YouTube serves a generic grey disc rather than nothing
    when it has no art (always, for privately owned releases), so a thumbnail is not proof of a cover.

    Cover Art Archive is the fallback only: it costs an HTTP call per candidate release, so it runs
    only when the primary found nothing AND the track actually needs art."""
    from yt_playlist.providers.artwork import resolve

    def lookup(release_ids):
        with coverart.access(getattr(sink, 'store', None)):
            return coverart.lookup(release_ids)

    return resolve(sink, artwork_plan(track, results), lookup, coverart.CoverResult, now_fn)


def _changed_subject(store, track, on_progress, i, total):
    store.enrichment_queue.requeue_enrichment([track['id']])
    on_progress({'type': 'info', 'warning': True,
                 'text': 'Recording changed during lookup; retrying the current recording.'})
    on_progress({'type': 'track', 'i': i, 'n': total, 'track_id': track['id'],
                 'job_id': track.get('job_id', track['id']), 'identity_key': track.get('identity_key'),
                 'genre': None, 'year': None,
                 'video_id': track.get('video_id'), 'fully_attempted': False,
                 'text': 'Recording changed; lookup remains queued.'})


def _finish(sink, results, successful, complete, *, matcher=None, now=None):
    youtube_year = (sink.store.enrichment_state.youtube_year_candidate(sink.track['id'])
                    if isinstance(sink, TrackSink) else None)
    if youtube_year is not None:
        # YouTube's exact release date is an ordinary competing year. Adding it
        # only for comparison preserves provider selection and listener choices,
        # and prevents other providers' agreement from hiding its disagreement.
        results = [*results, base.EnrichmentResult('youtube', {'year': youtube_year['value']})]
        successful = successful | {'youtube'}

    def candidate(result, field):
        return (youtube_year if result.provider == 'youtube' and field == 'year'
                else {'provider': result.provider, 'value': result.fields[field]})

    choice = None
    if isinstance(sink, TrackSink):
        successful_results = [result for result in results if result.provider in successful]
        choice = enrichment_genres.agreed_choice(successful_results, matcher, sink.providers)
        if choice:
            label, provider = choice
            source = next(result for result in results if result.provider == provider)
            tag = (next((tag for tag in source.genre_tags if genres.match_tag(tag, matcher) == label), None)
                   if source.fields.get('genre') != label else None)
            sink.store.enrichment.refresh_genre(sink.track['recording_id'], {provider: label},
                                                (provider,), now=now, source_tag=tag,
                                                source_run_id=source.source_run_id)
        elif not (sink.effective_enrichment()[0] or '').strip():
            try:
                stored_obs = sink.store.enrichment_state.metadata_observations(
                    sink.track['identity_key'], limit=100)
            except WorkBudgetExceeded:
                stored_obs = ()
            fallback = enrichment_genres.fallback_choice(
                successful_results, stored_obs, matcher, sink.providers,
                title=sink.track.get('title') or '', artist=sink.track.get('artist') or '',
            )
            if fallback:
                label, provider, tag, run_id = fallback
                sink.store.enrichment.refresh_genre(sink.track['recording_id'], {provider: label},
                                                    (provider,), now=now, source_tag=tag,
                                                    source_run_id=run_id)
    conflicts, refreshed, agreeing = base.conflict_plan(results, successful, complete)
    if (choice and 'genre' in conflicts and all(
            enrichment_genres.supports(result, choice[0], matcher) for result in results
            if result.provider in successful and result.fields.get('genre'))):
        conflicts.pop('genre')
        refreshed.pop('genre')
        if agreeing is not None:
            agreeing['genre'] = {result.provider: choice[0] for result in results
                                  if result.provider in successful and result.fields.get('genre')}
    for field, candidates in conflicts.items():
        if field == 'year' and youtube_year is not None:
            candidates = [youtube_year if item['provider'] == 'youtube' else item for item in candidates]
        sink.upsert_conflict(field, candidates, refreshed_providers=refreshed[field])
    if isinstance(sink, TrackSink):
        sink.store.enrichment.refresh_conflict_evidence(sink.track['id'], {
            field: [candidate(result, field)
                    for result in results if result.provider in successful
                    and result.fields.get(field) not in (None, '')]
            for field in base.FIELD_SPECS if field not in conflicts}, now=now)
    if agreeing is not None:
        sink.retire_agreed_conflicts(agreeing)
    return len(conflicts), sink.effective_enrichment()


def run_waterfall(store, tracks, config, on_progress, should_stop=None, run_id=None,
                  registry: Mapping[str, base.Provider] | None = None,
                  sink_for=None, now_fn=time.time, reuse_completed=False, include_artwork=True):
    """Enrich `tracks` through the enabled providers in `config` order. `config` is the list from
    enrichment.load_config(store). `registry` (name -> provider module) is injectable for tests.
    `sink_for(track) -> sink` supports injected persistence; the default TrackSink writes to the
    shared catalog regardless of library/discovery membership.

    Returns explicit recording job IDs (entry IDs for direct callers without a job) for which every selected/available
    provider answered without request failures. A circuit breaker can skip later tracks in the batch;
    callers must not mark those tracks processed, because they still need a prompt retry."""
    registry = registry or REGISTRY
    sink_for = sink_for or (lambda t: TrackSink(store, t, [m.name for m in chosen]))
    run_id = run_id or uuid.uuid4().hex
    labels = {p["name"]: p.get("label", p["name"]) for p in config}
    chosen: list[base.Provider] = []
    for p in config:
        if not p.get("enabled"):
            continue
        mod = registry.get(p["name"])
        if mod is None:
            continue
        if not mod.available(store):
            on_progress({"type": "info",
                         "warning": True,
                         "text": f"{p.get('label', p['name'])} is enabled but has no API key, skipping."})
            continue
        chosen.append(mod)

    total = len(tracks)
    if not total:
        on_progress({"type": "done", "text": "Everything is already enriched.", "total": 0})
        return []
    if not chosen:
        on_progress({"type": "done", "text": "No enrichment providers are available. Check Setup.",
                     "blocked": True, "total": 0})
        return []

    matcher = genres.snapshot(store)
    cooldowns = store.enrichment_state.enrichment_cooldowns()
    names = ", ".join(m.name for m in chosen)
    on_progress({"type": "info", "text": f"Enriching {total} track(s) via {names}…", "total": total})
    dead = set()                                  # providers whose breaker tripped mid-run
    chosen_names = {m.name for m in chosen}
    conflicts_found = 0
    fully_attempted = []
    with work_span('provider waterfall'):
        for i, t in enumerate(tracks, 1):
            checkpoint()
            if should_stop and should_stop():
                on_progress({"type": "info", "text": "Stopped."})
                return fully_attempted
            cooldowns = store.enrichment_state.enrichment_cooldowns()
            subject = store.tracks.catalog_subject(t['id']) or {}
            if t.get('recording_id') is not None and t['recording_id'] != subject.get('recording_id'):
                _changed_subject(store, t, on_progress, i, total)
                continue
            t = {**t, **subject}
            sink = sink_for(t)
            if isinstance(sink, TrackSink):
                sink.providers = [m.name for m in chosen]
            results = []
            successful = set()
            attempted = 0
            fresh_completed = 0
            degraded_skipped = set()
            stale = False
            key = t.get("identity_key") or identity_key(t["title"], t.get("artist", ""))
            coverage = t.get("provider_jobs")
            saved = store.enrichment_state.enrichment_provider_state(t["recording_id"], include_previous=coverage is not None, entry_id=t['id'])
            if coverage is not None:
                # Historical attempts predate explicit coverage scheduling. Their retained answers
                # still supply context. Recheck old genre answers without ranked tags so the
                # newly available provider can vote against the complete track evidence.
                saved = {**{name: attempt for name, attempt in store.enrichment_state.enrichment_attempts(key).items()
                            if name not in coverage}, **saved}
                try:
                    missing = _publish_for_subject(store, t, lambda:
                        store.enrichment_state.queue_missing_ranked_genres(
                            t['recording_id'], saved, [m.name for m in chosen], coverage))
                except SubjectChanged:
                    _changed_subject(store, t, on_progress, i, total)
                    continue
                coverage = set(coverage) | set(missing)
            input_recording = provider_queries.recording_mbid(t.get('mb_recording_id'))
            for m in chosen:
                checkpoint()
                try:
                    with store.enrichment_state.subject_guard(t['id'], t['recording_id']):
                        pass
                except SubjectChanged:
                    stale = True
                    break
                if m.name == 'wikidata' and not wikidata.mbid(t.get('mb_recording_id')):
                    on_progress({"type": "info", "provider": m.name, "deferred": "metadata",
                                 "text": f"{labels[m.name]}: Waiting for a MusicBrainz recording ID."})
                    try:
                        store.enrichment_state.finish_provider_job(t['id'], t['recording_id'], m.name)
                    except SubjectChanged:
                        stale = True
                        break
                    attempted += 1
                    continue
                reason = provider_queries.deferred_reason(m.name, t)
                if reason:
                    on_progress({"type": "info", "provider": m.name, "deferred": "metadata",
                                 "text": f"{labels[m.name]}: {reason}"})
                    continue
                prior = saved.get(m.name, {})
                if (m.name == 'wikidata' and
                        provider_queries.recording_mbid(t.get('mb_recording_id')) != input_recording):
                    # MusicBrainz can acquire/correct the ID during this pass.
                    # Its prior Wikidata miss or retry belongs to the old input.
                    prior = {}
                    if coverage is not None:
                        coverage = set(coverage) | {'wikidata'}
                if coverage is not None and m.name not in coverage:
                    if prior.get("status") in ("found", "no_match"):
                        if isinstance(sink, TrackSink):
                            try:
                                _publish_for_subject(store, t, lambda:
                                    sink.reuse_fields(m.name, prior['fields'], now_fn(), select=False))
                            except SubjectChanged:
                                stale = True
                                break
                        results.append(base.EnrichmentResult(m.name, prior["fields"],
                                                             genre_tags=prior.get('genre_tags', ()),
                                                             source_run_id=prior.get('run_id')))
                        successful.add(m.name)
                    attempted += 1
                    continue
                if (reuse_completed and coverage is None and not prior.get('queued')
                        and prior.get('evidence_available', True)
                        and prior.get("status") in ("found", "no_match")
                        and (prior['status'] == 'no_match' or bool(prior['fields']))
                        and ('genre_tags' in prior or not prior['fields'].get('genre'))):
                    res = base.EnrichmentResult(m.name, prior["fields"],
                                                genre_tags=prior.get('genre_tags', ()),
                                                source_run_id=prior.get('run_id'))
                    try:
                        def _reuse_completed():
                            if isinstance(sink, TrackSink):
                                sink.reuse_fields(m.name, res.fields, now_fn())
                                if res.fields.get('mb_recording_id'):
                                    t['mb_recording_id'] = store.tracks.track_for_waterfall(t['id'])['mb_recording_id']
                            else:
                                _apply(sink, t, res)
                        _publish_for_subject(store, t, _reuse_completed)
                    except SubjectChanged:
                        stale = True
                        break
                    results.append(res)
                    successful.add(m.name)
                    attempted += 1
                    continue
                if m is acousticbrainz and not (t.get('mb_recording_id') or '').strip():
                    if 'musicbrainz' in chosen_names and 'musicbrainz' in successful:
                        now = now_fn()
                        try:
                            _publish_for_subject(store, t, lambda:
                                store.enrichment_state.record_enrichment_attempt(
                                    key, m.name, {}, retry=False, video_id=t.get("video_id"), now=now,
                                    providers=[mod.name for mod in chosen],
                                    **({'run_id': run_id} if isinstance(sink, TrackSink) else {})))
                        except SubjectChanged:
                            stale = True
                            break
                        attempted += 1
                        fresh_completed += 1
                        successful.add(m.name)
                        continue
                    now = now_fn()
                    mb_deadline = cooldowns.get('musicbrainz', {}).get('retry_at', 0)
                    if 'musicbrainz' in chosen_names or mb_deadline > now:
                        on_progress({"type": "info", "provider": m.name, "deferred": "metadata",
                                     **({'retry_at': mb_deadline} if mb_deadline > now else {}),
                                     "text": f"{labels[m.name]}: Waiting for a MusicBrainz recording ID."})
                        if _host_degraded('musicbrainz', cooldowns, now) or 'musicbrainz' in degraded_skipped:
                            degraded_skipped.add(m.name)
                        continue
                if m.name in dead:
                    if _provider_degraded(m, store, cooldowns, now_fn()):
                        degraded_skipped.add(m.name)
                    continue
                now = now_fn()
                deadline = max(prior.get("retry_at", 0),
                               cooldowns.get(m.name, {}).get("retry_at", 0),
                               _auth_cooldown_retry_at(m, store, cooldowns))
                if deadline > now:
                    on_progress({"type": "info", "warning": True, "retry_at": deadline,
                                 "text": f"{labels[m.name]} deferred for {t['title']}; "
                                         f"retry in {max(1, int(deadline - now))} seconds."})
                    if _provider_degraded(m, store, cooldowns, now):
                        degraded_skipped.add(m.name)
                    continue
                mb_deadline = cooldowns.get('musicbrainz', {}).get('retry_at', 0)
                if m is wikidata and mb_deadline > now and not wikidata.has_saved_work(t, store):
                    on_progress({"type": "info", "warning": True, "retry_at": mb_deadline,
                                 "text": f"{labels[m.name]} deferred for {t['title']} while MusicBrainz backs off; "
                                         f"retry in {max(1, int(mb_deadline - now))} seconds."})
                    if _host_degraded('musicbrainz', cooldowns, now) or 'musicbrainz' in degraded_skipped:
                        degraded_skipped.add(m.name)
                    continue
                on_progress({"type": "activity", "provider": m.name,
                             "retrying": prior.get('status') == 'retry' or bool(cooldowns.get(m.name, {}).get('failures')),
                             "title": t["title"],
                             "artist": t.get("artist", ""), "i": i, "n": total,
                             "text": f"Looking up {t['title']} with {labels[m.name]}."})
                fields = {}
                res = None
                with net.probe_errors() as errors:
                    try:
                        res = m.probe(t, store)
                        res.source_run_id = run_id
                        if res.deferred_reason:
                            on_progress({"type": "info", "provider": m.name, "deferred": "metadata",
                                         "text": f"{labels[m.name]}: {res.deferred_reason}"})
                            continue
                        if res.genre_tags:
                            choice = enrichment_genres.provider_choice(
                                res, results, matcher, [mod.name for mod in chosen])
                            if choice:
                                res.fields['genre'] = choice
                        fields = dict(res.fields)
                        def _publish_probe_result():
                            if isinstance(sink, TrackSink):
                                sink.capture_result(run_id, m.name, fields, now_fn(), genre_tags=res.genre_tags)
                            if res.observations:
                                sink.record_observations(run_id, m.name, res.observations, now_fn())
                            for provider, observations in res.supporting_observations.items():
                                sink.record_observations(run_id, provider, observations, now_fn())
                            for fld, val in fields.items():
                                if fld not in _INTERNAL:
                                    sink.log(run_id, m.name, fld, val)
                            _apply(sink, t, res)
                            results.append(res)
                        _publish_for_subject(store, t, _publish_probe_result)
                    except SubjectChanged:
                        stale = True
                        break
                    except (WorkClosing, WorkBudgetExceeded):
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
                now = now_fn()
                error = "; ".join(str(e) or type(e).__name__ for e in errors)
                if m.tripped() and not error:
                    error = "Provider looks unreachable"
                try:
                    _publish_for_subject(store, t, lambda:
                        store.enrichment_state.record_enrichment_attempt(
                            key, m.name, fields, retry=retry, video_id=t.get("video_id"), now=now,
                            error=error,
                            retry_after=max((net.retry_after(e, now) for e in errors), default=0),
                            providers=[mod.name for mod in chosen],
                            genre_tags=res.genre_tags if res is not None and not retry else (),
                            **({'run_id': run_id, 'delivery_id': sink.result_delivery(m.name)}
                               if isinstance(sink, TrackSink) else {})))
                except SubjectChanged:
                    stale = True
                    break
                if not retry:
                    attempted += 1
                    fresh_completed += 1
                    successful.add(m.name)
                else:
                    cooldowns = store.enrichment_state.enrichment_cooldowns()
                    if (_provider_degraded(m, store, cooldowns, now)
                            or (m.name in ('acousticbrainz', 'wikidata') and errors
                                and all(isinstance(err, net.IntegrationUnavailable)
                                        and err.provider == 'musicbrainz' for err in errors)
                                and (_host_degraded('musicbrainz', cooldowns, now)
                                     or 'musicbrainz' in degraded_skipped))):
                        degraded_skipped.add(m.name)
                    state = store.enrichment_state.enrichment_provider_state(t["recording_id"]).get(m.name, {})
                    retry_at = state.get('retry_at', now + 30)
                    on_progress({"type": "info", "warning": True,
                                 "retry_at": retry_at,
                                 "text": f"{labels[m.name]} lookup failed for {t['title']}: {error}. "
                                         f"Retry in {max(1, int(retry_at - now))} seconds."})
                if m.tripped():                   # host unreachable. Drop it for the rest of the run
                    dead.add(m.name)
                    on_progress({"type": "info", "warning": True,
                                 "text": f"{m.name} looks unreachable. "
                                 "Skipping it for the rest of this run."})
            if stale:
                _changed_subject(store, t, on_progress, i, total)
                continue
            checkpoint()
            if include_artwork and needs_art(t):
                on_progress({"type": "activity", "title": t["title"],
                             "artist": t.get("artist", ""), "i": i, "n": total,
                             "text": f"Checking cover art for {t['title']}."})
            try:
                art_result = _resolve_art(sink, t, results, now_fn) if include_artwork else None
                if art_result and art_result.status == "retry":
                    on_progress({"type":"info", "warning":True,
                        "text": f"Artwork for {t['title']} will retry separately: {art_result.error}"})
            except SubjectChanged:
                _changed_subject(store, t, on_progress, i, total)
                continue
            except Exception as exc:
                on_progress({"type": "info", "warning": True,
                             "text": f"Cover art lookup failed for {t['title']}: {exc}"})
            all_attempted = attempted == len(chosen)
            degraded_complete = (
                not all_attempted
                and bool(degraded_skipped)
                and attempted > 0
                and attempted + len(degraded_skipped) == len(chosen)
                and (fresh_completed > 0 or t.get('last_enriched_at') is None)
            )
            try:
                count, (eff_genre, eff_year) = _publish_for_subject(store, t, lambda:
                    _finish(sink, results, successful,
                        all_attempted, matcher=matcher, now=now_fn()))
                conflicts_found += count
            except SubjectChanged:
                _changed_subject(store, t, on_progress, i, total)
                continue
            if degraded_complete:
                try:
                    store.enrichment_state.queue_provider_jobs(
                        t['id'], t['recording_id'], sorted(degraded_skipped))
                except SubjectChanged:
                    _changed_subject(store, t, on_progress, i, total)
                    continue
            completed_recording = all_attempted or degraded_complete
            if completed_recording:
                fully_attempted.append(t.get("job_id", t["id"]))
            on_progress({"type": "track", "i": i, "n": total, "video_id": t["video_id"],
                         "track_id": t.get("id"), "job_id": t.get("job_id", t["id"]), "identity_key": t.get("identity_key"),
                         "fully_attempted": completed_recording,
                         "genre": eff_genre, "year": eff_year, "text": f"{i}/{total} {t['title']}"})
        note = f" · {conflicts_found} disagreement(s) to review" if conflicts_found else ""
        remaining = total - len(fully_attempted)
        retry_note = f" {remaining} track(s) remain queued for retry." if remaining else ""
        on_progress({"type": "done", "text": f"Checked {len(fully_attempted)} track(s).{note}{retry_note}",
                     "total": len(fully_attempted), "remaining": remaining, "conflicts": conflicts_found})
        return fully_attempted


def record_progress(logger, job, event):
    job.events.append(event)
    if event.get("warning") or event.get("deferred") or event.get("type") == "err":
        logger.warning("Enrichment job %s: %s", job.id, event.get("text"))


def start_or_rejoin_enrichment(jobs, store, logger, start_worker, *, playlist_id=None, album_browse=None,
                              album_entries=None):
    """A complete Enrichment command for a playlist or album target: reserve or
    rejoin its deduplicated job, then run the waterfall over its tracks.

    Owns job creation/dedup itself (via `jobs.create_or_rejoin_playlist`/
    `create_or_rejoin_album`) rather than leaving it to the caller. Exactly one
    of `playlist_id`/`album_browse` is given; `jobs`/`store`/`logger`/
    `start_worker` are explicit capabilities, never a whole `ctx`.
    """
    if (playlist_id is None) == (album_browse is None):
        raise ValueError("Give exactly one of playlist_id or album_browse")
    if album_browse is not None and album_entries is None:
        raise ValueError("Album enrichment requires its displayed entries")
    if playlist_id is not None:
        job, created = jobs.create_or_rejoin_playlist(playlist_id)
        load_tracks = lambda: store.tracks.tracks_for_waterfall(playlist_id)
    else:
        job, created = jobs.create_or_rejoin_album(album_browse)
        def load_tracks():
            return store.tracks.entries_for_waterfall(album_entries(album_browse))
    return start_enrichment_job(store, logger, start_worker, job, created, load_tracks)


def start_enrichment_job(store, logger, start_worker, job, created, load_tracks, *, on_progress=None):
    """Admit the waterfall over `load_tracks()` to the coordinator, recording progress/errors/
    completion on `job`, if `job` was freshly created (not rejoined). Shared by playlist, album
    and single-track enrichment starts; `start_or_rejoin_enrichment` is the complete command for
    the playlist/album case, which also owns job creation/dedup. A single-track lookup has no
    dedup to speak of, so it still creates its own job and calls this directly. `load_tracks` is a
    zero-arg callable so a rejoin (not created) never queries for a track list nothing will use."""
    if not created:
        return job
    progress = on_progress or (lambda event: record_progress(logger, job, event))

    def run():
        try:
            run_waterfall(store, load_tracks(), enrichment.load_config(store), progress)
        except Exception as e:  # noqa: BLE001
            logger.exception("Enrichment job %s failed", job.id)
            detail = str(e) or type(e).__name__
            job.error = detail
            job.events.append({"type": "err", "text": f"enrichment failed: {detail}"})
        finally:
            job.done = True

        return job

    try:
        # This capability must be Activity.start_worker, never a thread factory.
        # Provider and track boundaries hand urgent commands back to that same
        # coordinator; a requested lookup does not acquire a private writer.
        start_worker(run)
    except BaseException as exc:
        job.error = str(exc) or type(exc).__name__
        job.done = True
        raise
    return job
