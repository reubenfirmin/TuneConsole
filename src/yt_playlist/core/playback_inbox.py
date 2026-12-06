"""Application access to the separately composed playback inbox."""


class PlaybackFeedbackPending(RuntimeError):
    """Raised when un-replayed playback feedback prevents safe rating sync."""


def inbox(store):
    return getattr(store, '_evidence_source', store)._playback_feedback


def capture(store, kind, identity, body, now):
    return store.playback_feedback.capture(kind, identity, body, now)
