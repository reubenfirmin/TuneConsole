"""Bind Taste queries to the existing feature query and repository owners."""
from types import SimpleNamespace

from yt_playlist.controllers.taste import Taste
from yt_playlist.controllers.taste_queries import TasteQueries
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.library import eclecticism
from yt_playlist.composition import taste_reading_composition
from yt_playlist.rec import (album_choices, album_tuning, group_serving, group_viz,
    model_health, model_selection, progressive, rec_params, recurring_choice_display,
    scorecard, surfaces, taste_analysis, vibe_accuracy)
from yt_playlist.util import genre_catalog


def liked_landscape(store, now):
    rows = store.listening_analytics.liked_landscape(now)
    # Read the current relationships between groups with likes once.
    groups = {group_id: group_name for _family, group_id, group_name, _count in rows if group_id is not None}
    crossings = store.listening_analytics.liked_group_crossings(groups) if groups else []
    landscape = taste_analysis.liked_landscape(rows, family_labels=genre_catalog.family_labels())
    if landscape['group_mapped']:
        landscape['graph'] = taste_analysis.liked_group_graph(landscape, sorted(groups.items()), crossings)
    else:
        landscape['graph'] = {'nodes': [], 'edges': []}
    return landscape


def taste(store, *, rec_worker=None):
    ranked = lambda now, *args: surfaces.taste_comparison(store, now, *args)
    changes = Taste(store.settings, store.rec_model, ranked=ranked, selection=store.model_selection,
                   steering=store.player_events.record_steering, adjusting=lambda: atomic_write(store))
    readings = SimpleNamespace(
        engine=lambda: taste_reading_composition.read(store, 'engine_panel'),
        maintenance=lambda: progressive.maintenance_view(store),
        groups_published=lambda: group_viz.prepared(store), group_view=lambda: group_serving.view(store),
        group_progress=lambda: group_serving.progress(store),
        group_summary=lambda: group_serving.summary(store),
        mix_choices=lambda now: taste_reading_composition.read(store, 'mix_choices', now),
        overview=lambda now, **kw: taste_reading_composition.read(store, 'overview', now, **kw),
        transparency=lambda now: taste_reading_composition.read(store, 'model_transparency', now),
        liked_landscape=lambda now: liked_landscape(store, now),
        eclecticism=lambda now: eclecticism.view(
            store, now,
            background_enabled=bool(rec_worker and rec_worker.enabled),
            on_stale=(rec_worker.trigger_eclecticism_refresh if rec_worker is not None else None)),
        source_weights=lambda now: taste_reading_composition.read(store, 'source_weights', now),
        generated_playlists=lambda now: taste_reading_composition.read(store, 'generated_playlists', now),
        learning=lambda now: taste_reading_composition.read(store, 'learning_progress', now),
        listening_patterns=lambda now: recurring_choice_display.view(store, now),
        listening_layers=lambda now, **kw: taste_reading_composition.read(store, 'listening_windows', now, **kw),
        facet_evidence=lambda facet, through: taste_reading_composition.read(store, 'facet_evidence', facet, through),
        selection=lambda now, **kw: model_selection.view(store, now, **kw),
        vibe_training=store.vibe_predictions.training_coverage,
        vibe_accuracy=lambda: [vibe_accuracy.history(store.vibe_models.accuracy, key)
                               for key in vibe_accuracy.PRESETS],
        album_feedback=lambda: album_choices.feedback_state(store),
        recent_sound=lambda now: taste_reading_composition.read(store, 'centroid_tilt_panel', now),
        playlist_influence=lambda: taste_reading_composition.read(store, 'playlist_influence_panel'),
        sample=lambda now, **kw: surfaces.taste_sample(store, now, **kw),
        health=lambda now, **kw: model_health.view(store, now, **kw),
        graduation_counts=store.rec_signals.graduation_log_counts,
        scorecard=lambda start, end: scorecard.recommendation_scorecard(store, start, end))
    queries = TasteQueries(store.rec_model, store.rec_query, store.discovery, store.rec_proposals,
        store.rec_evidence, store.history, store.settings, coverage=store.enrichment_reports, readings=readings,
        parameter=lambda name: rec_params.get_param(store, name),
        parameters=lambda names: rec_params.get_params(store, names),
        breadth=lambda: taste_analysis.prepared_breadth(store),
        ranked=ranked, tuning=lambda now: album_tuning.state(store, now))
    return changes, queries
