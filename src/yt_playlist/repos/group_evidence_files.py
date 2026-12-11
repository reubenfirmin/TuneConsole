"""Own the old group-file directory and current recommendation output files."""
from yt_playlist.repos import recommendation_outputs


class GroupEvidenceFiles:
    def __init__(self, groups, recommendations):
        self.groups, self.recommendations = groups, recommendations

    def collector(self):
        return recommendation_outputs.OrphanCollector(self.recommendations)
