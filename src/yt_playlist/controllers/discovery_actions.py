"""Discovery page facts and visible impressions."""


class DiscoveryActions:
    def __init__(self, discovery, collection, *, retention_days, capture):
        self.discovery = discovery
        self.collection = collection
        self.retention_days = retention_days
        self.capture = capture

    def page(self, now):
        days = self.retention_days()
        return {'gc_days': days, 'now': now,
                'tracks': self.discovery.discovery_track_view(now, days),
                'albums': self.discovery.discovery_album_view(now, days),
                'saved_owners': self.collection.saved_album_owners(),
                'artists': self.discovery.discovery_artist_view(now, days)}

    def impressions(self, kind, ids, view_id, now, *, recording_ids=(), surface=None, offer_id=None):
        return self.capture.record('discovery', {'kind': kind, 'ids': list(ids), 'view_id': view_id,
            'recording_ids': list(recording_ids), 'surface': surface, 'offer_id': offer_id}, now)
