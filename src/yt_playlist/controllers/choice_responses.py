"""Admit listening observations through explicit queues and evidence lifetimes."""
from copy import deepcopy
import logging
import math

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.core.choice_capture_contract import ACTIONS

logger = logging.getLogger(__name__)


class ChoiceResponses:
    def __init__(self, ledger, *, capture, paused, admission, persist):
        self.ledger, self.capture, self.paused = ledger, capture, paused
        self.admission = admission
        self.persist = persist

    def opportunity(self, identity):
        saved = self.ledger.get('opportunity', identity)
        if saved is not None:
            return saved
        pending = self.capture.get(identity)
        if pending is not None:
            return self.ledger.project_opportunity(pending)
        # The worker may have saved the menu and removed it from the inbox between reads.
        return self.ledger.get('opportunity', identity)

    def respond(self, opportunity_id, kind, now, *, option_id=None, action_id=None,
                visible=(), details=None, synchronous=False):
        if self.paused():
            return None
        if kind not in ACTIONS or not math.isfinite(now):
            raise ValueError('Unknown listening response')
        if kind not in {'visible', 'withdraw', 'close'} and option_id is None:
            raise ValueError('A listening response must name its option')
        if (synchronous and self.ledger.get('opportunity', opportunity_id) is None
                and self.capture.get(opportunity_id) is not None):
            # Wait for an unpublished offer, not a later queued reuse of one
            # already saved: FIFO replay cannot reach that later copy first.
            return None
        options = dict(option_id=str(option_id) if option_id is not None else None,
            action_id=action_id, visible=tuple(map(str, visible)), details=deepcopy(details))
        if not synchronous:
            # Capture is mandatory, even when the writer happens to be idle.
            # Only the journal projector explicitly requests synchronous local
            # application. A missing capture port is a composition error, never
            # permission to turn a request into a second SQL write path.
            capture = self.capture
            from yt_playlist.controllers.choice_evidence import response_record
            offer = self.opportunity(opportunity_id)
            if offer is None:
                return False
            # Invalid input must never poison the ordered journal and prevent
            # later, valid observations from being applied.
            response_record(offer, kind, now, **options)
            return capture.record('choice_response', {'opportunity_id': opportunity_id, 'kind': kind,
                **options}, now,
                validate=lambda: capture.get(opportunity_id) is not None
                    or self.ledger.get('opportunity', opportunity_id) is not None)
        try:
            with self.admission(blocking=False):
                return self._persist(opportunity_id, kind, now, **options)
        except WorkBudgetExceeded:
            return None

    def _persist(self, *args, **kwargs):
        with self.admission():
            return self.persist(*args, **kwargs)

    def safe_respond(self, *args, **kwargs):
        try:
            return self.respond(*args, **kwargs)
        except WorkClosing:
            raise
        except Exception:
            logger.warning('listening response measurement failed', exc_info=True)
            return False
