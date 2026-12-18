"""Bind listening-learning capture to explicit descriptor and taxonomy owners."""
from contextlib import contextmanager
from functools import partial
from yt_playlist.controllers.choice_learning import ChoiceLearning
from yt_playlist.controllers.choice_context import ChoiceContexts
from yt_playlist.controllers.feedback_publication import FeedbackPublication
from yt_playlist.core.work_errors import WorkBudgetExceeded
from yt_playlist.rec import choice_bandit


def learning(store):
    return ChoiceLearning(expand=store.rec_ledger.expand_mix_options,
        parameters=lambda: choice_bandit.parameters(store),
        axes=store.genres.feature_axes,
        rating_advances=store.player_events.rating_advance_exit_ids)


def resolve_context(store, context):
    return ChoiceContexts(store.rec_ledger.evidence()).resolve(context)


def evidence(store):
    from yt_playlist.controllers.choice_evidence import ChoiceEvidence
    return ChoiceEvidence(store.rec_ledger.evidence(), publish_mix=store.rec_ledger.publish_mix_menu)


def playback(store, *, synchronous=False, in_projection=False):
    from yt_playlist.controllers.playback_choices import PlaybackChoices
    from yt_playlist.rec import rec_params
    from yt_playlist.library.playback_context import matches_videos
    observations = None

    def response_command():
        nonlocal observations
        if observations is None:
            observations = responses(store)
        return observations

    def paused():
        value = getattr(store, 'activity_paused', False)
        if synchronous and value:
            raise WorkBudgetExceeded('Playback attribution is paused')
        return value

    def respond(*args, **kwargs):
        command = response_command()
        if not synchronous:
            return command.safe_respond(*args, **kwargs)
        result = command.respond(*args, synchronous=True, **kwargs)
        # False can mean an idempotent retry or an expired opportunity.
        if result is None:
            raise WorkBudgetExceeded('Playback attribution awaits evidence publication')
        return result

    def album_capture():
        if in_projection:
            return store.rec_ledger.album_playback_context(), rec_params.get_param(store, 'choice_attribution_h') * 3600
        with store.read_view() as reader:
            return reader.rec_ledger.album_playback_context(), rec_params.get_param(reader, 'choice_attribution_h') * 3600

    playlists = getattr(store, 'playlists', None)
    checkpoints = getattr(store, 'radio_checkpoints', None)
    tracks = getattr(store, 'tracks', None)

    def playlist_scope(pid):
        saved = playlists.get_playlist(pid)
        return saved.playlist_scope_id if saved is not None else None

    def radio_state():
        state, _revision = checkpoints.load()
        return state

    return PlaybackChoices(store.rec_ledger, paused=paused,
        opportunity=lambda identity: response_command().opportunity(identity),
        respond=respond, propagate_errors=synchronous,
        horizon=lambda: rec_params.get_param(store, 'choice_attribution_h') * 3600,
        album_capture=album_capture, source=store.collection.playback_source, recipe=store.playlist_recipes.get_recipe,
        browse_onset=store.history.browse_playback_onset,
        matches=lambda videos, body: matches_videos(store.tracks, videos, body),
        playlist_scope=playlist_scope if playlists is not None else None,
        radio_state=radio_state if checkpoints is not None else None,
        track_key=tracks.identity_key_for_video if tracks is not None else None)


def feedback(store):
    observations = responses(store)
    return FeedbackPublication(store.album_feedback,
        respond=observations.respond,
        evidence=lambda *args: store.rec_ledger.evidence().get(*args),
        paused=lambda: store.activity_paused,
        cursor=lambda: getattr(store, '_album_feedback_response_after', 0),
        advance=lambda value: setattr(store, '_album_feedback_response_after', value))


def responses(store):
    from yt_playlist.controllers.choice_responses import ChoiceResponses
    from yt_playlist.rec import group_roots
    return ChoiceResponses(store.rec_ledger.evidence(), capture=store.choice_capture,
        paused=lambda: store.activity_paused, admission=lambda **kw: group_roots.admission(store, **kw),
        persist=evidence(store).respond)


def reports(store):
    from yt_playlist.controllers.choice_reports import ChoiceReports
    from yt_playlist.rec import listener_familiarity, permanent_taste, rec_params
    from yt_playlist.library.listening_window import choice_playback_episodes, choice_timezone

    @contextmanager
    def learners():
        with store.read_view() as reader:
            from yt_playlist.rec import group_viz
            yield learning(reader), group_viz.prepared(reader), partial(listener_familiarity.prepare_views, reader)

    return ChoiceReports(store.rec_ledger.evidence(),
        parameters=lambda: (rec_params.get_param(store, 'choice_halflife_d'),
                            rec_params.get_param(store, 'choice_attribution_h') * 3600,
                            rec_params.get_param(store, 'recent_horizon_days'), permanent_taste.choice_rules(store)),
        album_ids=store.collection.preferred_album_ids, learners=learners, publish=store.choice_findings.publish,
        timezone=lambda: choice_timezone(store), calendars=store.history.listening_calendars,
        playback_episodes=lambda moments: choice_playback_episodes(store, moments),
        mix_descriptor=store.rec_ledger.mix_descriptor,
        recording_for_source=store.tracks.recording_for_source,
        choice_recordings=store.tracks.choice_recordings,
        measured_choices=store.player_events.measured_choices,
        resolve_recording=store.tracks.resolve_recording)


def replay(store):
    from yt_playlist.controllers.choice_replay import ChoiceReplay
    from yt_playlist.core.choice_checkpoints import checkpoint
    ledger = store.rec_ledger.evidence()
    contexts = ChoiceContexts(ledger)
    return ChoiceReplay(ledger, resolve=contexts.resolve, learning=contexts.learning,
        checkpoint=lambda identity: checkpoint(ledger, identity), expand=store.rec_ledger.expand_mix_options)


def storage(store):
    from yt_playlist.controllers.choice_storage import ChoiceStorage, EvidenceProtection
    from yt_playlist.rec import choice_retention, group_roots
    from yt_playlist.rec import rec_params
    capture_queue = store.choice_capture

    @contextmanager
    def capture():
        with store.read_view() as reader:
            yield EvidenceProtection(reader.rec_proposals, reader.radio_checkpoints,
                home=reader.rec_proposals.get_proposals)

    return ChoiceStorage(store.rec_ledger.evidence(), store.evidence_files,
        # Captured choice descriptors are the attribution record; live group
        # membership needs no historical root inventory or protection gate.
        inventory=lambda: False,
        acknowledge=lambda now: choice_retention.acknowledge(store, now,
            lambda _store, at: reports(store).compile(at)),
        more=lambda: getattr(store, '_choice_retention_more', False), capture=capture,
        pending=lambda: (capture_queue.artifacts(), capture_queue.opportunities()),
        protected=lambda: False,
        pending_protection=lambda: store.album_feedback.protection(capture_queue),
        retired=lambda offers, checkpoints: group_roots.retired(store, offers, checkpoints),
        phase=lambda value: setattr(store, '_evidence_phase', value),
        progress=lambda value: setattr(store, '_evidence_progress', value),
        retention_days=lambda: rec_params.get_param(store, 'choice_retention_d'),
        diagnostic_days=choice_retention.DIAGNOSTIC_DAYS, diagnostic_fraction=choice_retention.DIAGNOSTIC_FRACTION,
        admission=lambda: group_roots.admission(store))
