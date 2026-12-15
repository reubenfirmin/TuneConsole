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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import time
from typing import Any
import uuid

from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.metadata_observations import SubjectChanged
from yt_playlist.core.worker_coordinator import checkpoint
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.providers import musicbrainz, lastfm, discogs, deezer, acousticbrainz, itunes
from yt_playlist.providers import base, coverart, genres
from yt_playlist.providers import wikidata
from yt_playlist.providers.enrichment_attempts import ProviderRun, TrackAttempts, TrackSink, publish_for_subject
from yt_playlist.providers import enrichment_genres
from yt_playlist.util.thumbnails import needs_art

REGISTRY: dict[str, base.Provider] = {
    m.name: m for m in (musicbrainz, lastfm, discogs, deezer, acousticbrainz, itunes, wikidata)}

# Providers that return a ready-to-use cover URL, in priority order. Art is deliberately NOT applied
# per-provider like the other fields: providers run in the user's configured order (musicbrainz
# first, deezer last, by default), so a fill-only write would let whoever ran first win. Art is
# picked once per track, after every provider has answered, by THIS order instead.
_ART_SOURCES = ("deezer", "itunes")

def _pick_art(results):
    """A cover from the highest-priority provider that found one."""
    for name in _ART_SOURCES:
        for r in results:
            art = r.fields.get("art")
            if r.provider == name and art:
                return name, art
    return None, None


def artwork_plan(track, results):
    """Detached artwork priority and archive-demand selection over acquired answers."""
    if not needs_art(track):
        return track.get('thumbnail'), [], 'retained'
    source, art = _pick_art(results)
    release_ids = next((result.fields['mb_release_ids'] for result in results
                        if result.fields.get('mb_release_ids')), [])
    return art, release_ids, source or 'provider'


def _resolve_art(sink, track, results, now_fn=time.time, *, allow_absent=True):
    """Give the track a cover if it has none. YouTube serves a generic grey disc rather than nothing
    when it has no art (always, for privately owned releases), so a thumbnail is not proof of a cover.

    Cover Art Archive is the fallback only: it costs an HTTP call per candidate release, so it runs
    only when the primary found nothing AND the track actually needs art."""
    from yt_playlist.providers.artwork import resolve

    def lookup(release_ids):
        with coverart.access(getattr(sink, 'store', None)):
            return coverart.lookup(release_ids)

    return resolve(sink, artwork_plan(track, results), lookup, coverart.CoverResult, now_fn,
                   allow_absent=allow_absent)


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


@dataclass(frozen=True)
class WaterfallOptions:
    should_stop: Callable[[], bool] | None = None
    run_id: str | None = None
    registry: Mapping[str, base.Provider] | None = None
    sink_for: Callable[[dict[str, Any]], Any] | None = None
    now_fn: Callable[[], float] = time.time
    reuse_completed: bool = False
    include_artwork: bool = True


def _select_providers(store, config, registry, on_progress):
    chosen: list[base.Provider] = []
    for entry in config:
        if not entry.get("enabled"):
            continue
        mod = registry.get(entry["name"])
        if mod is None:
            continue
        if not mod.available(store):
            on_progress({"type": "info",
                         "warning": True,
                         "text": f"{entry.get('label', entry['name'])} is enabled but has no API key, skipping."})
            continue
        chosen.append(mod)
    return chosen


def _resolve_track_art(sink, t, results, on_progress, i, total, opts: WaterfallOptions, *, allow_absent=True):
    if opts.include_artwork and needs_art(t):
        on_progress({"type": "activity", "title": t["title"],
                     "artist": t.get("artist", ""), "i": i, "n": total,
                     "text": f"Checking cover art for {t['title']}."})
    art_result = (_resolve_art(sink, t, results, opts.now_fn, allow_absent=allow_absent)
                  if opts.include_artwork else None)
    if art_result and art_result.status == "retry":
        on_progress({"type": "info", "warning": True,
                     "text": f"Artwork for {t['title']} will retry separately: {art_result.error}"})


def _enrich_one_track(store, run, chosen, matcher, t, i, total, sink_for, opts: WaterfallOptions):
    on_progress = run.on_progress
    cooldowns = store.enrichment_state.enrichment_cooldowns()
    subject = store.tracks.catalog_subject(t['id']) or {}
    if t.get('recording_id') is not None and t['recording_id'] != subject.get('recording_id'):
        _changed_subject(store, t, on_progress, i, total)
        return 0, False
    t = {**t, **subject}
    sink = sink_for(t)
    if isinstance(sink, TrackSink):
        sink.providers = run.providers
    try:
        attempts = TrackAttempts(run, t, sink, i, cooldowns)
        for provider in chosen:
            checkpoint()
            attempts.attempt(provider)
    except SubjectChanged:
        _changed_subject(store, t, on_progress, i, total)
        return 0, False
    checkpoint()
    art_providers = {m.name for m in chosen} & {'deezer', 'itunes', 'musicbrainz'}
    allow_absent = not (art_providers - attempts.successful)
    try:
        _resolve_track_art(sink, t, attempts.results, on_progress, i, total, opts,
                           allow_absent=allow_absent)
    except SubjectChanged:
        _changed_subject(store, t, on_progress, i, total)
        return 0, False
    except Exception as exc:
        on_progress({"type": "info", "warning": True,
                     "text": f"Cover art lookup failed for {t['title']}: {exc}"})
    all_attempted = attempts.attempted == len(chosen)
    degraded_complete = (
        not all_attempted
        and bool(attempts.degraded_skipped)
        and attempts.attempted > 0
        and attempts.attempted + len(attempts.degraded_skipped) == len(chosen)
        and (
            attempts.fresh_completed > 0
            or attempts.reused_current_cycle > 0
            or t.get('last_enriched_at') is None
        )
    )
    try:
        count, (eff_genre, eff_year) = publish_for_subject(store, t, lambda:
            _finish(sink, attempts.results, attempts.successful,
                    all_attempted, matcher=matcher, now=opts.now_fn()))
        if degraded_complete:
            store.enrichment_state.queue_provider_jobs(
                t['id'], t['recording_id'], sorted(attempts.degraded_skipped))
    except SubjectChanged:
        _changed_subject(store, t, on_progress, i, total)
        return 0, False
    completed_recording = all_attempted or degraded_complete
    on_progress({"type": "track", "i": i, "n": total, "video_id": t["video_id"],
                 "track_id": t.get("id"), "job_id": t.get("job_id", t["id"]), "identity_key": t.get("identity_key"),
                 "fully_attempted": completed_recording,
                 "genre": eff_genre, "year": eff_year, "text": f"{i}/{total} {t['title']}"})
    return count, completed_recording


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
    opts = WaterfallOptions(
        should_stop=should_stop,
        run_id=run_id or uuid.uuid4().hex,
        registry=registry or REGISTRY,
        sink_for=sink_for,
        now_fn=now_fn,
        reuse_completed=reuse_completed,
        include_artwork=include_artwork,
    )
    labels = {p["name"]: p.get("label", p["name"]) for p in config}
    chosen = _select_providers(store, config, opts.registry, on_progress)

    total = len(tracks)
    if not total:
        on_progress({"type": "done", "text": "Everything is already enriched.", "total": 0})
        return []
    if not chosen:
        on_progress({"type": "done", "text": "No enrichment providers are available. Check Setup.",
                     "blocked": True, "total": 0})
        return []

    matcher = genres.snapshot(store)
    names = ", ".join(m.name for m in chosen)
    on_progress({"type": "info", "text": f"Enriching {total} track(s) via {names}…", "total": total})
    run = ProviderRun(store, opts.run_id, [m.name for m in chosen], labels, matcher,
                      on_progress, opts.now_fn, total, opts.reuse_completed)
    track_sink_for = opts.sink_for or (lambda t: TrackSink(store, t, run.providers))
    conflicts_found = 0
    fully_attempted = []
    with work_span('provider waterfall'):
        for i, t in enumerate(tracks, 1):
            checkpoint()
            if opts.should_stop and opts.should_stop():
                on_progress({"type": "info", "text": "Stopped."})
                return fully_attempted
            count, completed_recording = _enrich_one_track(
                store, run, chosen, matcher, t, i, total, track_sink_for, opts)
            conflicts_found += count
            if completed_recording:
                fully_attempted.append(t.get("job_id", t["id"]))
        note = f" · {conflicts_found} disagreement(s) to review" if conflicts_found else ""
        remaining = total - len(fully_attempted)
        retry_note = f" {remaining} track(s) remain queued for retry." if remaining else ""
        on_progress({"type": "done", "text": f"Checked {len(fully_attempted)} track(s).{note}{retry_note}",
                     "total": len(fully_attempted), "remaining": remaining, "conflicts": conflicts_found})
        return fully_attempted
