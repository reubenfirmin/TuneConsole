"""Shared-model composition for offline owners and rebuild connections."""
from yt_playlist.controllers.vibe_models import VibeModels, same_receipt as _same_receipt
from yt_playlist.repos import vibe_model_file_writes
from yt_playlist.repos import vibe_model_queries as sql
from yt_playlist.core import file_paths, vibe_model_files as files
from yt_playlist.core.vibe_model_files import (
    HEAD_PREFIX, STATE_PREFIX, REVISION, MAX_BYTES, relative, encode, receipt, measurement_ids, is_receipt,
)


def directory(conn):
    return file_paths.directory(conn, 'vibe-models')


class OfflineModelQueries:
    def __init__(self, conn):
        self.conn = conn
        self.prior_file_ids, self.has_file_ids, self.has_inline_heads = sql.offline_schema(conn)

    def assert_idle(self):
        return sql.assert_idle(self.conn)

    def file_reference(self, generation):
        if self.has_file_ids:
            return vibe_model_file_writes.selected(self.conn, generation)
        if self.prior_file_ids:
            return sql.legacy_file_reference(self.conn, generation)
        return None

    def file_digest(self, identity):
        if self.has_file_ids:
            return vibe_model_file_writes.digest(self.conn, identity)
        if self.prior_file_ids:
            return sql.legacy_file_digest(self.conn, identity)
        return None

    def measurements(self, identities):
        return sql.measurement_rows(self.conn, identities)

    def receipt_facts(self, prediction, artists):
        return sql.receipt_facts(self.conn, prediction, artists)

    def install_receipts(self, generations, roots, markers):
        return sql.install_receipts(self.conn, generations, roots, markers)

    def referenced(self, generation):
        return sql.referenced_file(self.conn, generation, self.file_reference, self.file_digest,
                                   inline_heads=self.has_inline_heads)


def service(conn, provenance=None):
    return VibeModels(OfflineModelQueries(conn), files.VibeModelFiles(directory(conn)), provenance)


def read(conn, generation):
    return service(conn).read(generation)


def stage(conn, value):
    return files.stage(directory(conn), value)


def collect(conn, now, limit=16):
    return service(conn).collect(now, limit)


def references(conn):
    queries = OfflineModelQueries(conn)
    root = directory(conn)
    for generation in sql.referenced_generations(conn, inline_heads=queries.has_inline_heads):
        yield root / relative(queries.file_reference(generation) or generation)


def same_receipt(conn, prediction, value):
    return _same_receipt(sql.receipt_marker(conn, prediction), value)


def linked(conn, prediction):
    return sql.linked(conn, prediction)


subject = sql.subject
available = sql.available
