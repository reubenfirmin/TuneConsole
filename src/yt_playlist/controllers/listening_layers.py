"""Read NOW and TODAY from the same captured listening windows."""
from yt_playlist.rec import layers


class ListeningLayers:
    def __init__(self, *, parameter, evidence):
        self.parameter, self.evidence = parameter, evidence

    def now_mode_mix(self, now, *, evidence=None):
        captured = evidence if evidence is not None else self.evidence(now)
        return layers.now_mode_mix(captured, now, window_h=0,
                                   min_events=int(self.parameter('now_min_events')))

    def now_mode_posterior(self, now):
        return self.now_mode_mix(now)[0]

    def evidence_coverage(self, now, *, evidence=None):
        captured = evidence if evidence is not None else self.evidence(now)
        return layers.evidence_coverage(captured, now, window_h=0)

    def session_mode_mix(self, now, *, evidence=None):
        captured = evidence if evidence is not None else self.evidence(now)
        return layers.session_mode_mix(captured, now,
            min_events=int(self.parameter('now_min_events')),
            halflife_h=self.parameter('session_halflife_h'))
