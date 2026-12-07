"""Bind repository and existing model-analysis capabilities to Taste reading commands."""
from types import SimpleNamespace as NS

from yt_playlist.controllers.taste_readings import TasteReadings
from yt_playlist.library import listening_composition as layers
from yt_playlist.library import listening_effect_inputs
from yt_playlist.rec import (choice_bandit, embedding_training, embedding_vectors, group_learning, group_viz, mix_tuning,
    mode_eval, mode_profiles, rec_params, scoring, surfaces, taste_analysis, transient)
from yt_playlist.rec.eligibility import home_exclusions
from yt_playlist.util.genre_catalog import family_labels


def group_choices(store, now, preview):
    state = group_learning.current_state(store, preview, now)
    return group_viz.choice_facts(now, preview, state, parameters=choice_bandit.parameters(store),
                                  window=rec_params.get_param(store, 'bandit_window_d'))


def readings(store):
    q = NS(**{name: getattr(store, attribute, None) for name, attribute in (
        ('model', 'rec_model'), ('signals', 'rec_signals'), ('modes', 'modes'), ('history', 'history'),
        ('charts', 'charts'), ('settings', 'settings'), ('query', 'rec_query'), ('player_events', 'player_events'),
        ('proposals', 'rec_proposals'), ('recommendations', 'recommendations'), ('playlists', 'playlists'))})
    a = NS(group_prepared=lambda: group_viz.prepared(store),
        group_choices=lambda now, preview: group_choices(store, now, preview),
        group_layers=lambda now, preview, **kw: group_viz.mode_layers(store, now, preview, **kw),
        listening_windows=lambda now, preview, **kw: listening_effect_inputs.read(store, now, preview, **kw),
        choice_evidence=lambda now: mode_eval.choice_evidence(store, now),
        mode_profiles=lambda: mode_profiles.describe_modes(store),
        playlist_taste=lambda: scoring.playlist_taste(store), home_exclusions=lambda keys, now: home_exclusions(store, keys, now),
        breadth=lambda: taste_analysis.taste_breadth(store), era_shares=lambda: taste_analysis.era_distribution(store),
        facet_breakdown=lambda now, **kw: scoring.facet_breakdown(store, now, **kw),
        today_coverage=lambda now: layers.today_coverage(store, now),
        recent_sources=lambda now: transient.recent_sources(store, now),
        recent_feedback=lambda now: transient.recent_feedback(store, now),
        recent_steering=lambda now: transient.recent_steering(store, now),
        vectors=lambda: embedding_vectors.load_vectors(store),
        today_plays=lambda now: layers.layer_plays(store, now).today,
        session_tilt=lambda now, matrix, index: layers.session_tilt(store, now, matrix, index),
        transient_tilt=lambda now, matrix, index, sources, feedback: transient.centroid_tilt(
            store, now, matrix, index, sources=sources, feedback=feedback),
        axes=lambda labels: store.genres.feature_axes(labels), family_labels=family_labels)
    configuration = NS(lanes=rec_params.LANES, lane_default=rec_params.LANE_DEFAULT,
        training_dim=embedding_training.DIM, catalog_content_percent=round(surfaces.CATALOG_CONTENT_FRAC * 100))
    return TasteReadings(queries=q, analysis=a, parameter=lambda name: rec_params.get_param(store, name),
        configuration=configuration)


def read(store, operation, *args, **kwargs):
    if operation in ('overview', 'model_transparency', 'playlist_influence_panel', 'centroid_tilt_panel', '_stored_examples',
                     'learning_progress', 'listening_windows', 'facet_evidence'):
        if not getattr(store, '_read_only', False) and not store._lock.held_by_current_thread:
            with store.read_view() as reader:
                return getattr(readings(reader), operation)(*args, **kwargs)
    return getattr(readings(store), operation)(*args, **kwargs)
