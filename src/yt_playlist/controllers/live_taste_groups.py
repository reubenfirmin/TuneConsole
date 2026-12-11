"""Current group descriptions and prepared Library evidence for grooming."""

from yt_playlist.repos import live_group_queries


class LiveTasteGroups:
    def __init__(self, repository):
        self.repository = repository

    def head(self, *, members=False):
        groups = live_group_queries.definitions(self.repository.conn)
        return {'groups': groups} if groups else None

    def corpus(self):
        return self.repository.corpus()
