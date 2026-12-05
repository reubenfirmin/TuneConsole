"""Hourly admission for captured recommendation runs and their refresh inputs."""
import hashlib
import json

from yt_playlist.rec import album_feedback_state, artist_model, choice_learning, home_vibe, musical_character, rec_params
from yt_playlist.core.ranking_checkpoints import CHECKED_AT
from yt_playlist.core.rec_model_policy import session_identity
from yt_playlist.library.listening_window import listening_window
from yt_playlist.library import mix_listening
from yt_playlist.rec import radio_intensity

DECAY_TICK_S = 3600
CHECK_INTERVAL_S = 3600
_RANKING_PARAMETERS = {spec.name: rec_params.SETTING_PREFIX + spec.name for spec in rec_params.PARAMS
                       if spec.name not in rec_params.LEGACY_MODE_PARAMS}


def check_due(store, now):
    checked = store.settings.get_setting(CHECKED_AT)
    expires = store.settings.get_setting('rec_candidates_expire_at')
    return not checked or now >= float(checked) + CHECK_INTERVAL_S or bool(expires and now >= float(expires))


def checked(store, now):
    store.settings.publish_values({CHECKED_AT: str(now)})


def ranking_configuration(store):
    """Saved inputs shared by every prepared ranker and Taste settings operation.

    Keep the complete result-shaping registry here so a newly exposed control
    cannot silently leave an older pool current. These dependencies request
    ranking work; model fitting has its own narrower configuration contract.
    """
    if (store._db_path is not None and not getattr(store, '_read_only', False)
            and not store._lock.held_by_current_thread):
        with store.read_view() as reader:
            return ranking_configuration(reader)
    params = store.rec_model.parameter_values(tuple(_RANKING_PARAMETERS.values()))
    return {'records': store.rec_model.weight_records(),
            'cold_artist_neighborhood': [artist_model.PROJECTION_ANCHORS, artist_model.PROJECTION_NEIGHBORS],
            # The pool reader rejects older rank formats. The profile reader
            # also checks the input feature definition before using a score.
            'vibe_pool_format': home_vibe.VERSION,
            'musical_profile_format': musical_character.VERSION,
            'params': {name: rec_params.parameter_value(name, params.get(key))
                       for name, key in _RANKING_PARAMETERS.items()}}


def preferences(store, now, *, include_exposure=True):
    """Exposure history refreshes rankings without invalidating Home's held menu."""
    if (store._db_path is not None and not getattr(store, '_read_only', False)
            and not store._lock.held_by_current_thread):
        with store.read_view() as reader:
            return preferences(reader, now, include_exposure=include_exposure)
    listening = mix_listening.rank_input(store, now) if include_exposure else None
    return store.memoized_read(('candidate-preferences', now, include_exposure, listening,
                               artist_model.PROJECTION_ANCHORS, artist_model.PROJECTION_NEIGHBORS,
                               home_vibe.VERSION, musical_character.VERSION,
                               radio_intensity.VERSION if include_exposure else None),
                               lambda: _preferences(store, now, include_exposure, listening))


def _preferences(store, now, include_exposure, listening):
    ranking = ranking_configuration(store)
    ranking['listener_layers'] = listener_inputs(store, now)
    choices, bandit = store.rec_proposals.choice_refresh_inputs()
    recording = store.rec_model.recording_state()
    models = {'content': recording.generation, 'collaborative': recording.fit_fingerprint}
    if include_exposure:
        # On Air readers check the saved intensity format before using its bins.
        ranking['radio_intensity_format'] = radio_intensity.VERSION
        if ranking['listener_layers']['permanent'] is None and ranking['records']:
            # Compare the reconstructed startup weights at the existing decay cadence.
            ranking['startup_weights'] = store.rec_model.baseline_weights(
                int(now // DECAY_TICK_S) * DECAY_TICK_S, ranking['params']['weight_revert_halflife_d'],
                records=ranking['records'])
        ranking['recording_exclusions'] = sorted(store.rec_model.disliked_identity_keys(now=now))
        models.update(artist=store.rec_model.artist_state().fit_fingerprint,
                      vector_bases={name: store.embeddings.head(name) for name in (
                          'rec_vectors', 'rec_content_vectors', 'rec_discovered_content_vectors',
                          'rec_artist_vectors', 'rec_artist_content_vectors')})
        ranking['mix_listening'] = listening
    return preference_fingerprint(ranking, choices=choices, bandit=bandit,
        choice_decay=choice_learning.transient_active(store, choices, now),
        album_feedback=album_feedback_state.state(store),
        models=models,
        home={'genre_request': store.rec_proposals.get_proposals('home_genre_request'),
              'vibe': store.settings.get_setting('home_mix_vibe'),
              'tuning_at': store.settings.get_setting('home_mix_tuning_updated_at')},
        now=now, exposure=({'card_views': store.rec_ledger.card_views('cards')} if include_exposure else {}))


def listener_inputs(store, now):
    window = listening_window(store, now)
    return {'now': session_identity(window.active),
            'today': sorted(window.days.values()), 'permanent': store.rec_model.permanent(),
            'steering': store.rec_model.get_session_weights(now)}


def preference_fingerprint(ranking, *, choices, bandit, choice_decay, album_feedback, models,
                           home, now, exposure):
    """Freshness identity from captured inputs; wall-clock decay never needs a source write."""
    records = ranking['records']
    # Decay has no source-row mutation. Refresh at most hourly while there is
    # something to decay; permanent zero mutes do not fade back toward one.
    decaying = ranking.get('listener_layers', {}).get('permanent') is None and any(
                   row['weight'] != 1 and row['updated_at'] is not None
                   and not (axis.startswith('genre:') and row['weight'] == 0)
                   for axis, row in records.items())
    configuration = {**ranking,
                     'choices': choices.get('interest_version'),
                     'bandit': bandit.get('state_version'),
                     'bandit_active': bandit.get('expires_at') is None or now < bandit['expires_at'],
                     'album_feedback': album_feedback,
                     'models': models, 'home': home,
                     'decay_tick': int(now // DECAY_TICK_S) if decaying or choice_decay else None}
    configuration.update(exposure)
    fingerprint = hashlib.sha256(json.dumps(configuration, sort_keys=True).encode()).hexdigest()
    return fingerprint


def due(store, now):
    deadline = store.settings.get_setting('rec_candidates_expire_at')
    if deadline and float(deadline) <= now:
        return True
    return refresh_due(deadline, store.settings.get_setting('rec_candidate_preferences'), preferences(store, now), now)


def refresh_due(deadline, previous, current, now):
    return (bool(deadline) and float(deadline) <= now) or previous != current


def prepared_settings(reader, now):
    """Capture alongside the rankings, leaving later changes due for the next round."""
    deadline = reader.rec_model.next_feedback_expiry(now)
    day_or_session_end = listening_window(reader, now).expires_at
    deadline = min(deadline, day_or_session_end) if deadline is not None else day_or_session_end
    return {'rec_candidate_preferences': preferences(reader, now),
            'rec_candidates_expire_at': str(deadline) if deadline is not None else ''}
