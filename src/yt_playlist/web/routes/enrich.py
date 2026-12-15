"""Tools › Enrichment: corpus coverage charts + worker state/pause, all served from the store's
enrichment stats. The page polls /enrich/stats so the bars advance live as the worker drains."""
import math

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

from yt_playlist.core.activity import activity_for
from yt_playlist.providers import enrichment, genres as genre_lib
from yt_playlist.web.routes.genres import genre_list_context
from yt_playlist.web.context import is_htmx
from yt_playlist.web.enrichment_chart import ALL_COLOR, COLORS, history_chart, run_colors


def _genre_progress(event):
    """Project provider progress without forwarding diagnostic text or fields."""
    kind = event.get('type')
    kind = kind if kind in {'track', 'activity', 'done', 'err'} else 'info'
    warning = bool(event.get('warning') or event.get('deferred'))
    text = ('Genre lookup did not finish. Your changes are kept.' if kind == 'err' else
            'Some suggestions are not available yet. Checking the rest…' if warning else
            'Genre lookup finished.' if kind == 'done' else 'Looking up genres…')
    result = {'type': kind, 'warning': warning, 'text': text}
    if kind == 'track':
        for key in ('i', 'n'):
            value = event.get(key)
            result[key] = value if type(value) is int and value >= 0 else 0
    return result


class EnrichHandlers:
    """Route handlers for corpus enrichment views, conflicts, and SSE jobs."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.store = ctx.store
        self.templates = ctx.templates
        self.commands = ctx.enrichment_commands()
        self.provider_labels = {
            **{p["name"]: p["label"] for p in enrichment.PROVIDERS},
            'youtube': 'YouTube Music',
        }

    def _age(self, timestamp):
        if timestamp is None:
            return "never"
        seconds = max(0, int(self.ctx.now_fn() - timestamp))
        if seconds < 60:
            return f"{seconds}s ago"
        if seconds < 3600:
            return f"{seconds // 60}m ago"
        if seconds < 86400:
            return f"{seconds // 3600}h ago"
        return f"{seconds // 86400}d ago"

    def _ctx(self):
        facts = self.commands.query()
        cov = facts['cov']
        library_cov = facts['library_cov']
        timeline = facts['timeline']
        history = timeline[-1] if timeline else {'n': 0, 'refresh': 0}

        def pct(k):
            if k == 'checked':
                return math.floor(1000 * history['n'] / cov['total']) / 10 if cov['total'] else 0
            return round(100 * library_cov[k] / library_cov['total']) if library_cov['total'] else 0

        queue = facts['queue']
        remaining = queue["total"]
        all_runs = facts['runs']
        chart = history_chart(timeline, all_runs, cov['total'])
        active_series = next((series for series in chart['chart_series']
                              if series.get('id') == facts['active_run_id'] and not series['first']), None)
        run_coverage = facts['run_coverage'] if active_series and facts['run_coverage']['total'] else None
        return {
            "cov": cov,
            "library_cov": library_cov,
            "discovery_cov": facts['discovery_cov'],
            "pct": {k: pct(k) for k in
                    ("checked", "genre", "year", "bpm", "danceability")},
            "run_coverage": run_coverage,
            "run_color": active_series['color'] if run_coverage else None,
            "run_pct": {key: round(100 * run_coverage[key] / library_cov['total'], 1)
                        for key in ('genre', 'year', 'bpm', 'danceability')}
                       if run_coverage and library_cov['total'] else {},
            "remaining": remaining, "queue": queue,
            "conflicts": facts['conflicts'],
            "enabled": facts['enabled'], "state": facts['state'],
            "recent_enriched": facts['recent_enriched'],
            "history": history,
            **chart,
        }

    def enrich_page(self, request: Request):
        ctx = self._ctx()
        if request.query_params.get('advanced') == 'genres':
            ctx.update(genre_list_context(self.store))
            ctx['builtin_count'] = len(genre_lib.builtin_names())
        return self.templates.TemplateResponse(request, "enrich.html", ctx)

    def enrich_advanced_genres(self, request: Request):
        return self.templates.TemplateResponse(request, "_partials/genre_editor.html", {
            **genre_list_context(self.store),
            "builtin_count": len(genre_lib.builtin_names()),
        })

    def enrich_stats(self, request: Request):
        return self.templates.TemplateResponse(request, "_partials/enrich_stats.html", self._ctx())

    def conflict_breakdown(self, request: Request):
        counts = self.store.enrichment_reports.conflict_support_breakdown()
        total = sum(counts.values())
        parts = []
        position = 0
        for key, label, color in (
                ('corroborated', 'Two or more sources agree', 'var(--enrich-support-corroborated)'),
                ('single', 'One source agrees', 'var(--enrich-support-single)'),
                ('no_value', 'Song detail is missing', 'var(--enrich-support-missing)'),
                ('no_support', 'No saved source answer agrees', 'var(--enrich-support-none)')):
            end = position + 100 * counts[key] / total if total else position
            parts.append({'label': label, 'count': counts[key], 'color': color,
                          'pct': round(100 * counts[key] / total, 1) if total else 0,
                          'start': position, 'end': end})
            position = end
        return self.templates.TemplateResponse(request, "_partials/enrich_conflict_breakdown.html",
                                               {'parts': parts, 'total': total})

    def provider_outcomes(self, request: Request):
        def persist_missing(rows):
            if self.ctx.work.accepting:
                self.ctx.work.schedule(
                    'enrichment provider outcomes backfill',
                    lambda: self.store.enrichment_reports.save_missing_provider_outcomes(rows),
                )

        ledger = self.store.enrichment_reports.provider_outcomes(
            persist=False, on_missing=persist_missing)
        outcomes = {row['provider']: row for row in ledger['providers']}
        providers = [dict(provider=row['name'], label=row['label']) for row in enrichment.PROVIDERS]
        rows = []
        for provider in providers:
            result = outcomes.get(provider['provider'], {})
            result = {**dict.fromkeys(('checked', 'offered', 'used', 'run_checked', 'run_offered', 'run_used'), 0),
                      'offer_pct': None, 'run_offer_pct': None,
                      'win_pct': 0. if ledger['wins'] else None,
                      'run_win_pct': 0. if ledger['run_wins'] else None, **result, **provider}
            result['metrics'] = []
            for metric, label in (('offer', 'Genre suggestions'), ('win', 'Selected genres')):
                explanation = (
                    f'Checks where {provider["label"]} suggested a genre / completed checks for {provider["label"]}.'
                    if metric == 'offer' else
                    f'Genres selected from {provider["label"]} / genres selected from all providers. '
                    'Manual choices and older genres without a matching provider result are excluded.')
                for current in (False, True) if ledger['run_id'] and ledger['has_prior'] else (False,):
                    prefix = 'run_' if current else ''
                    result['metrics'].append({'label': label, 'current': current,
                        'explanation': ('Current run: ' if current else 'All: ') + explanation,
                        'pct': result[prefix + ('offer_pct' if metric == 'offer' else 'win_pct')],
                        'count': result[prefix + ('offered' if metric == 'offer' else 'used')],
                        'total': result[prefix + 'checked'] if metric == 'offer' else ledger['run_wins' if current else 'wins']})
            rows.append(result)
        from yt_playlist.controllers.enrichment_reports import EnrichmentReports as _EnrichmentReports

        reports = self.store.enrichment_reports
        use_lightweight = (
            type(reports).run_timelines is _EnrichmentReports.run_timelines
            and 'run_timelines' not in getattr(reports, '__dict__', {})
            and hasattr(reports, 'run_ids')
        )
        runs = reports.run_ids() if use_lightweight else reports.run_timelines()
        return self.templates.TemplateResponse(request, '_partials/enrich_providers.html',
            {'providers': rows, 'comparison': bool(ledger['run_id'] and ledger['has_prior']),
             'all_color': ALL_COLOR, 'current_color': run_colors(runs).get(ledger['run_id'], COLORS[len(runs) % len(COLORS)])})

    def _detail(self, request, view, page):
        return self.templates.TemplateResponse(request, "enrich_detail.html", {
            **self.commands.detail(view, page), "age": self._age,
            "provider_labels": self.provider_labels,
        })

    def enrich_queue(self, request: Request, page: int = Query(1, ge=1)):
        return self._detail(request, "queue", page)

    def enrich_processed(self, request: Request, page: int = Query(1, ge=1)):
        return self._detail(request, "processed", page)

    def enrich_conflicts(self, request: Request, page: int = Query(1, ge=1)):
        return self._detail(request, "conflicts", page)

    async def resolve_enrich_conflict(self, request: Request, track_id: int, field: str,
                                      page: int = Query(1, ge=1)):
        value = (await request.form()).get("value")
        try:
            conflict = await activity_for(self.ctx).to_thread(self.commands.resolve_conflict, track_id, field, value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if is_htmx(request):
            return self.templates.TemplateResponse(request, "_partials/enrich_conflict.html", {
                "c": conflict, "saved": True,
                "provider_labels": self.provider_labels, "page": page,
            })
        return RedirectResponse(f"/enrich/conflicts?page={page}", status_code=303)

    def enrich_toggle(self, request: Request):
        self.commands.toggle()
        return self.templates.TemplateResponse(request, "_partials/enrich_stats.html", self._ctx())

    def genre_lookup(self, track_id: int):
        """Start the normal provider waterfall for one track; progress streams over SSE."""
        job = self.commands.lookup_genre(self.store, track_id)
        if job is None:
            return Response(status_code=404)
        return JSONResponse({"job_id": job.id})

    async def genre_lookup_events(self, request: Request, job_id: int):
        job = self.ctx.jobs.get(job_id)
        if job is None or job.source != "genre-lookup":
            raise HTTPException(status_code=404, detail="Genre lookup is missing or expired.")

        from yt_playlist.web.job_events import stream_job
        return StreamingResponse(stream_job(job, request, transform=_genre_progress,
            terminal=lambda: {'type': 'end', 'error': bool(job.error)}), media_type="text/event-stream")


def build(ctx) -> APIRouter:
    router = APIRouter()
    handlers = EnrichHandlers(ctx)
    router.get("/enrich")(handlers.enrich_page)
    router.get("/enrich/advanced/genres")(handlers.enrich_advanced_genres)
    router.get("/enrich/stats")(handlers.enrich_stats)
    router.get("/enrich/conflict-breakdown")(handlers.conflict_breakdown)
    router.get('/enrich/providers')(handlers.provider_outcomes)
    router.get("/enrich/queue")(handlers.enrich_queue)
    router.get("/enrich/processed")(handlers.enrich_processed)
    router.get("/enrich/conflicts")(handlers.enrich_conflicts)
    router.post("/enrich/conflicts/{track_id}/{field}")(handlers.resolve_enrich_conflict)
    router.post("/enrich/toggle")(handlers.enrich_toggle)
    router.post("/track/{track_id}/genre-lookup")(handlers.genre_lookup)
    router.get("/track/genre-lookup/events/{job_id}")(handlers.genre_lookup_events)
    return router
