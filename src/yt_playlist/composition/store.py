"""Public application database assembly; SQLite owns no feature construction."""
from yt_playlist.core.sqlite_database import SQLiteDatabase
from yt_playlist.composition.application_lifecycle import ApplicationLifecycle


class Store(SQLiteDatabase):
    def __init__(self, db_path):
        super().__init__(db_path, ApplicationLifecycle())

    @property
    def activity_paused(self):
        source = getattr(self, '_evidence_source', self)
        return getattr(source, '_activity_paused', False)

    @activity_paused.setter
    def activity_paused(self, value):
        self._activity_paused = value

    @property
    def _prepared_mix_listening(self):
        source = getattr(self, '_evidence_source', self)
        return source.__dict__.get('_prepared_mix_listening_value')

    @_prepared_mix_listening.setter
    def _prepared_mix_listening(self, value):
        source = getattr(self, '_evidence_source', self)
        source.__dict__['_prepared_mix_listening_value'] = value
