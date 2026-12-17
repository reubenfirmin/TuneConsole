"""Tools > Taste Model: full visibility into the recommendation model + tinkering controls."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from yt_playlist.controllers.taste import GENRE_PREFERENCES
from yt_playlist.controllers.taste_experiments import PARAMETERS, ProfileSelectionError, TasteExperiments
from yt_playlist.rec import experiments, rec_params, scorecard
from yt_playlist.web import artist_links
from yt_playlist.web.routes import taste_views
from yt_playlist.core.activity import activity_for
from yt_playlist.web.context import form_float, request_form
from yt_playlist.composition.taste_composition import taste as compose_taste
from yt_playlist.library import taste_experiment_preview


def _refresh():
    return Response(status_code=200, headers={"HX-Refresh": "true"})


def _stale():
    # Save without reloading the page: just flag the live sample as out of date (the user
    # refreshes it manually). Avoids the full-page reload that made every bar re-animate.
    return Response(status_code=200, headers={"HX-Trigger": "taste-stale"})


class TastePanels:
    def __init__(self, ctx, taste, queries, profiles):
        self.ctx, self.taste, self.queries = ctx, taste, queries
        self.profiles = profiles

    def _panel_context(self, request: Request, panel: str, *, page: int = 1):
        if panel == "experiment":
            data = {**taste_views.profile_context(self.profiles), "checkpoint": self.taste.checkpoint()}
        else:
            if panel not in self.queries.PANELS:
                raise HTTPException(status_code=404)
            try:
                data = self.queries.panel(panel, self.ctx.now(), page=page)
            except TypeError:
                data = self.queries.panel(panel, self.ctx.now())
        if panel == 'overview':
            data['mode_refreshing'] = bool(self.ctx.rec_worker and self.ctx.rec_worker.busy)
        elif panel == 'profile':
            data.update(taste_views.viz_context(data['viz']))
        elif panel == 'vibes':
            data = taste_views.vibe_training_context(data)
        elif panel == 'settings':
            data = taste_views.settings_context(data)
        elif panel == 'health':
            data = taste_views.selection_context(data)
        elif panel == 'feedback':
            data = taste_views.feedback_context(data, self.ctx.now())
            artist_links.preload(
                request, self.ctx.store.artists,
                tracks=data.get('bans') or (),
                albums=data.get('album_feedback') or (),
            )
        return data

    def taste_page(self, request: Request):
        # Render Overview inline so opening /taste avoids an initial shell-to-tab waterfall.
        data = self._panel_context(request, "overview")
        return self.ctx.templates.TemplateResponse(request, "taste.html", {"initial_panel": "overview", **data})

    def taste_panel(self, request: Request, panel: str, page: int = 1):
        data = self._panel_context(request, panel, page=max(1, page))
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_panel.html", {"panel": panel, **data})

    def taste_checkpoint(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_checkpoint.html", {"checkpoint": self.taste.checkpoint()})

    def learning_evidence(self, request: Request, facet: str, through: float):
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_facet_evidence.html",
                                          self.queries.facet_evidence(facet, through))

    def experiment_profiles(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, '_partials/taste_experiment_profiles.html', taste_views.profile_context(self.profiles))

    async def save_experiment_profile(self, request: Request, form=Depends(request_form)):
        message = None
        def _save():
            with self.ctx.store._lock:
                self.profiles.save(form.get('name', ''), form.get('id') or None)
        try:
            await activity_for(self.ctx).to_thread(_save)
        except ValueError as exc:
            message = str(exc)
        return self.ctx.templates.TemplateResponse(request, '_partials/taste_experiment_profiles.html',
            {**taste_views.profile_context(self.profiles), 'profile_message': message},
            headers={'HX-Trigger': 'taste-profiles-changed'} if message is None else {})

    async def delete_experiment_profile(self, request: Request, identity: str, compare: bool = False):
        def _delete():
            with self.ctx.store._lock:
                self.profiles.delete(identity)
        await activity_for(self.ctx).to_thread(_delete)
        if compare:
            return self.ctx.templates.TemplateResponse(request, '_partials/taste_experiment_selection.html',
                taste_views.profile_context(self.profiles), headers={'HX-Trigger': 'taste-experiment-list-stale'})
        return self.ctx.templates.TemplateResponse(request, '_partials/taste_experiment_profiles.html',
            taste_views.profile_context(self.profiles), headers={'HX-Trigger': 'taste-profiles-changed'})

    def select_experiment_profiles(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, '_partials/taste_experiment_selection.html', taste_views.profile_context(self.profiles))

    async def apply_experiment_profile(self, request: Request, identity: str):
        def _apply():
            with self.ctx.store._lock:
                values = self.profiles.captured_values(identity)
                self.taste.apply_parameters(values, self.ctx.now())
        try:
            await activity_for(self.ctx).to_thread(_apply)
        except ProfileSelectionError as exc:
            return self.ctx.templates.TemplateResponse(request, '_partials/taste_experiment_selection.html',
                {**taste_views.profile_context(self.profiles), 'selection_message': str(exc)})
        return _refresh()

    def compare_experiment_profiles(self, request: Request, form=Depends(request_form)):
        try:
            selected, rows = taste_experiment_preview.compare(self.ctx.store, self.ctx.now(), form.getlist('profile'))
        except ProfileSelectionError as exc:
            data = {'message': str(exc)}
        else:
            changed = [spec for spec in PARAMETERS if len({p['values'][spec.name] for p in selected}) > 1]
            data = {'selected': selected, 'rows': rows, 'changed': changed, 'limit': taste_experiment_preview.LIMIT,
                    'lane_labels': {name: label for name, label, _ in rec_params.LANES},
                    **taste_experiment_preview.presentation(selected, rows)}
        return self.ctx.templates.TemplateResponse(request, '_partials/taste_experiment_results.html', data)

    def grouping_preview(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, '_partials/taste_grouping_preview.html',
                                          self.queries.grouping())

    def taste_save_checkpoint(self, request: Request):
        self.taste.save_checkpoint(self.ctx.now(), replace=True)
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_checkpoint.html", {"checkpoint": self.taste.checkpoint()})

    def taste_restore_checkpoint(self):
        self.taste.restore_checkpoint()
        return _refresh()

    def taste_recent_sound(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_recent_sound.html",
                                          self.queries.recent_sound(self.ctx.now()))

    def taste_listening_effects(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_listening_comparison.html",
                                          self.queries.listening_effects(self.ctx.now()))

    def taste_playlist_influence(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_playlist_influence.html",
                                          self.queries.playlist_influence())

    def taste_recall(self, request: Request, v: str = ''):
        now = self.ctx.now()
        if self.ctx.rec_worker:
            self.ctx.rec_worker.trigger_health_refresh()
        data = self.queries.recall(now, failed=bool(
            self.ctx.rec_worker and self.ctx.rec_worker.health_refresh_failed))
        if v and v == data.get('recall_version'):
            return Response(status_code=204)
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_recall.html", data)

    def taste_preview(self, request: Request):
        # Manual-refresh live sample of For You under the current knobs (recomputed only on demand).
        # A random slice of the matching pool (not the top-N) so every refresh shows a new set,
        # even when the knobs haven't changed.
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_preview.html", self.queries.preview(self.ctx.now()))


class TasteReports:
    def __init__(self, ctx):
        self.ctx = ctx

    def served_scorecard(self, start: float | None = None, end: float | None = None):
        end = self.ctx.now() if end is None else end
        start = end - 30 * 86400 if start is None else start
        if not (0 <= start < end and end - start <= 90 * 86400):
            raise HTTPException(422, "Choose an ordered date range of at most 90 days.")
        return scorecard.recommendation_scorecard(self.ctx.store, start, end)

    def served_trace(self, impression_id: int):
        trace = scorecard.served_recommendation(self.ctx.store, impression_id)
        if trace is None:
            raise HTTPException(404, "Recommendation impression not found.")
        return trace

    def experiment_report(self, start: float | None = None, end: float | None = None):
        now = self.ctx.now()
        end = now if end is None else end
        start = max(0, end - 30 * 86400) if start is None else start
        if not (0 <= start < end <= now and end - start <= 90 * 86400):
            raise HTTPException(422, "Choose a past date range of at most 90 days.")
        return {**scorecard.experiment_report(self.ctx.store, start, end, now), **experiments.lifecycle(self.ctx.store),
                "decisions": experiments.decisions(self.ctx.store)}

    def experiment_decision(self, request: Request, form=Depends(request_form)):
        try:
            return experiments.decide(self.ctx.store, form.get("decision"), form.get("cohort", ""),
                                      form.get("reason", ""), self.ctx.now(), share=form.get("share"))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


class TasteSettings:
    def __init__(self, ctx, taste, queries):
        self.ctx, self.taste, self.queries = ctx, taste, queries

    def reset_album_tuning(self):
        self.taste.reset_album_tuning()
        return _refresh()

    def taste_weight(self, request: Request, form=Depends(request_form)):
        axis, weight = form.get("axis"), form_float(form.get("weight"))
        if axis and weight is not None:
            if axis.startswith("lane:") and axis.removeprefix("lane:") not in rec_params.LANE_NAMES:
                raise HTTPException(status_code=400, detail="Unknown recommendation source")
            self.taste.set_weight(axis, weight, self.ctx.now())
            if (radio := getattr(self.ctx, 'radio', None)) is not None and hasattr(radio, 'notify_feedback'):
                radio.notify_feedback()
        return _stale()

    def taste_genre_preference(self, request: Request, form=Depends(request_form)):
        family, position = form.get('family'), form.get('choice')
        choice = {'0': 'less', '1': 'usual', '2': 'more', 'exclude': 'exclude'}.get(position)
        if not isinstance(family, str) or not family or choice not in GENRE_PREFERENCES:
            raise HTTPException(400, 'Unknown genre preference')
        now = self.ctx.now()
        self.taste.set_genre_preference(family, choice, now, half_life=rec_params.get_param(self.ctx.store, 'weight_revert_halflife_d'))
        if (radio := getattr(self.ctx, 'radio', None)) is not None and hasattr(radio, 'notify_feedback'):
            radio.notify_feedback()
        return self.ctx.templates.TemplateResponse(request, "_partials/taste_genre_preference.html",
            {"g": self.queries.genre_preference(family, now)}, headers={"HX-Trigger": "taste-stale"})

    def taste_param(self, request: Request, form=Depends(request_form)):
        name, val = form.get("name"), form.get("value")
        if name in rec_params.PARAMS_BY_NAME:
            self.taste.set_param(name, val, self.ctx.now())
        return _stale()

    def taste_reset_param(self, request: Request, form=Depends(request_form)):
        name = form.get("name")
        if name in rec_params.PARAMS_BY_NAME:
            self.taste.reset_param(name, self.ctx.now())
        return _stale()

    def taste_reset_all(self):
        # Everything back to defaults: lane + genre weights and every scalar knob. Full reload so the
        # sliders visibly snap back. Leaves vectors / feedback alone (they have their own controls).
        self.taste.reset_all(self.ctx.now())
        return _refresh()

    def _autotune_status(self, request):
        data = taste_views.selection_context(self.queries.selection(self.ctx.now()))
        resp = self.ctx.templates.TemplateResponse(request, "_partials/autotune_status.html",
                                          data)
        if (data["selection"]["state"] not in ("running", "restoring")
                and request.query_params.get("version") != data["selection"]["version"]):
            # The poll's final (done) response tells the Model status card to refresh its vector
            # count / dim and recompute recall@20 against the freshly tuned model.
            resp.headers["HX-Trigger"] = "autotune-done"
        return resp

    def taste_autotune(self, request: Request):
        raise HTTPException(status_code=409, detail="Model selection now runs automatically when there is enough listening evidence.")

    def restore_model_selection(self, request: Request):
        try:
            self.taste.restore_selection()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return self._autotune_status(request)

    def pause_model_selection(self, request: Request):
        self.taste.pause_selection()
        return self._autotune_status(request)

    def resume_model_selection(self, request: Request):
        try:
            self.taste.resume_selection()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return self._autotune_status(request)

    def taste_autotune_status(self, request: Request):
        return self._autotune_status(request)

    def model_selection_history(self, request: Request, page: int = 1):
        per_page = 25
        current_page = max(1, page)
        total = self.ctx.store.model_selection.selection_runs_count() if hasattr(
            self.ctx.store.model_selection, 'selection_runs_count') else None
        pages = max(1, (total + per_page - 1) // per_page) if total is not None else 1
        current_page = min(current_page, pages)
        data = taste_views.selection_context(
            self.queries.selection(self.ctx.now(), limit=per_page, offset=(current_page - 1) * per_page))
        return self.ctx.templates.TemplateResponse(request, "model_selection_history.html", {
            **data, 'history_page': current_page, 'history_pages': pages, 'history_total': total,
        })

    def taste_model_status(self, request: Request):
        # Re-rendered when Auto-tune finishes (autotune-done) so the stat-grid reflects the new model.
        return self.ctx.templates.TemplateResponse(request, "_partials/model_status.html", self.queries.model_status())

    def taste_content_maintenance(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, '_partials/content_maintenance.html',
                                          self.queries.maintenance())

    def taste_clear_feedback(self):
        self.taste.clear_feedback()
        if (radio := getattr(self.ctx, 'radio', None)) is not None and hasattr(radio, 'notify_feedback'):
            radio.notify_feedback()
        return _refresh()

    def taste_unban(self, request: Request, form=Depends(request_form)):
        key = form.get("key")
        if key:
            self.taste.unban(key, self.ctx.now())
            if (radio := getattr(self.ctx, 'radio', None)) is not None and hasattr(radio, 'notify_feedback'):
                radio.notify_feedback()
        return _refresh()


def build(ctx) -> APIRouter:
    router = APIRouter()
    taste, queries = compose_taste(ctx.store, rec_worker=ctx.rec_worker)
    profiles = TasteExperiments(ctx.store.settings, ctx.store.rec_model)
    panels = TastePanels(ctx, taste, queries, profiles)
    reports = TasteReports(ctx)
    settings = TasteSettings(ctx, taste, queries)
    router.post("/taste/reset-album-tuning")(settings.reset_album_tuning)
    router.get("/taste")(panels.taste_page)
    router.get("/taste/panels/{panel}")(panels.taste_panel)
    router.get("/taste/checkpoint")(panels.taste_checkpoint)
    router.get("/taste/learning/evidence")(panels.learning_evidence)
    router.get("/taste/experiment-profiles")(panels.experiment_profiles)
    router.post("/taste/experiment-profiles")(panels.save_experiment_profile)
    router.delete("/taste/experiment-profiles/{identity}")(panels.delete_experiment_profile)
    router.get("/taste/experiment-profiles/selection")(panels.select_experiment_profiles)
    router.post("/taste/experiment-profiles/{identity}/apply")(panels.apply_experiment_profile)
    router.post("/taste/experiment-profiles/compare")(panels.compare_experiment_profiles)
    router.get("/taste/grouping-preview")(panels.grouping_preview)
    router.post("/taste/checkpoint")(panels.taste_save_checkpoint)
    router.post("/taste/checkpoint/restore")(panels.taste_restore_checkpoint)
    router.get("/taste/viz/recent-sound")(panels.taste_recent_sound)
    router.get("/taste/viz/listening-effects")(panels.taste_listening_effects)
    router.get("/taste/viz/playlist-influence")(panels.taste_playlist_influence)
    router.get("/taste/recall")(panels.taste_recall)
    router.get("/taste/preview")(panels.taste_preview)
    router.get("/taste/scorecard")(reports.served_scorecard)
    router.get("/taste/served/{impression_id}")(reports.served_trace)
    router.get("/taste/experiments")(reports.experiment_report)
    router.post("/taste/experiments/decision")(reports.experiment_decision)
    router.post("/taste/weight")(settings.taste_weight)
    router.post("/taste/genre-preference")(settings.taste_genre_preference)
    router.post("/taste/param")(settings.taste_param)
    router.post("/taste/reset-param")(settings.taste_reset_param)
    router.post("/taste/reset-all")(settings.taste_reset_all)
    router.post("/taste/autotune")(settings.taste_autotune)
    router.post("/taste/model-selection/restore")(settings.restore_model_selection)
    router.post("/taste/model-selection/pause")(settings.pause_model_selection)
    router.post("/taste/model-selection/resume")(settings.resume_model_selection)
    router.get("/taste/autotune-status")(settings.taste_autotune_status)
    router.get("/taste/model-selection/history")(settings.model_selection_history)
    router.get("/taste/model-status")(settings.taste_model_status)
    router.get("/taste/content-maintenance")(settings.taste_content_maintenance)
    router.post("/taste/clear-feedback")(settings.taste_clear_feedback)
    router.post("/taste/unban")(settings.taste_unban)
    return router
