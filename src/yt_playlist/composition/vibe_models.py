"""Shared-model composition for offline owners and rebuild connections."""
from yt_playlist.controllers.vibe_models import VibeModels, same_receipt as _same_receipt
from yt_playlist.repos import vibe_model_file_writes
from yt_playlist.repos import vibe_model_queries as sql
from yt_playlist.core import file_paths, vibe_model_files as files
from yt_playlist.core.vibe_model_files import relative, receipt


def directory(conn):
    return file_paths.directory(conn, 'vibe-models')


class OfflineModelQueries:
    def __init__(self, conn):
        self.conn = conn

    def assert_idle(self):
        return sql.assert_idle(self.conn)

    def file_reference(self, generation):
        return vibe_model_file_writes.selected(self.conn, generation)

    def file_digest(self, identity):
        return vibe_model_file_writes.digest(self.conn, identity)

    def measurements(self, identities):
        return sql.measurement_rows(self.conn, identities)

    def receipt_facts(self, prediction, artists):
        return sql.receipt_facts(self.conn, prediction, artists)

    def delete_files(self, identities):
        with self.conn.atomic():
            return vibe_model_file_writes.delete_identities(self.conn, identities)

    def referenced(self, generation):
        return sql.referenced_file(self.conn, generation, self.file_reference, self.file_digest)


def service(conn):
    return VibeModels(OfflineModelQueries(conn), files.VibeModelFiles(directory(conn)))


def read(conn, generation):
    return service(conn).read(generation)


def collect(conn, now, limit=16):
    return service(conn).collect(now, limit)


def references(conn):
    queries = OfflineModelQueries(conn)
    root = directory(conn)
    for generation in sql.referenced_generations(conn):
        yield root / relative(queries.file_reference(generation))


def same_receipt(conn, prediction, value):
    return _same_receipt(sql.receipt_marker(conn, prediction), value)


def linked(conn, prediction):
    return sql.linked(conn, prediction)


subject = sql.subject
available = sql.available
