"""Paid description preferences and the publication work their changes wake."""
from yt_playlist.core import paid_description_policy


class DescriptionConfiguration:
    def __init__(self, settings, notes, query, *, now):
        self.settings, self.notes, self.query = settings, notes, query
        self.now = now

    def save(self, **change):
        values = paid_description_policy.configuration_change(**change)
        self.settings.set_values(values)
        if not change.get('disconnect'):
            self.notes.wake(self.now())
        return None if change.get('key_only') else self.query(self.now())
