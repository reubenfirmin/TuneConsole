"""Retained file, inbox and construction lifetimes shared by application readers."""
import shutil
import tempfile
import uuid
from contextlib import contextmanager, ExitStack

from yt_playlist.core import collection_recovery, evidence_ledger, file_paths, group_documents
from yt_playlist.composition import file_owners
from yt_playlist.repos import metadata_runtime_files, recommendation_outputs, served_facts
from yt_playlist.core.file_collection import retained_reader
from yt_playlist.composition.playback_inbox_composition import inbox_for_database
from yt_playlist.composition.store_composition import bind


class ApplicationLifecycle:
    bind = staticmethod(bind)

    @staticmethod
    def prepare_migration(session, name, now):
        if name == 'compact_choice_capture':
            from yt_playlist.core.migrations.choice_capture_upgrade import capture
            from yt_playlist.rec.choice_evidence import freeze_context
            session._bind_repositories()
            return capture(session, freeze_context)
        if name == 'onboarding_progress_file':
            from yt_playlist.core.migrations.onboarding_upgrade import capture
            from yt_playlist.composition import onboarding_inputs
            session._bind_repositories()
            return capture(session, now, onboarding_inputs)

    @staticmethod
    def attach(session):
        session._evidence_key = uuid.uuid4().hex
        session.conn._policy_memory_key = session._evidence_key
        session.transient_radio_playlists = set()
        if session._db_path is None:
            # Register all retained owners before deriving their private memory roots.
            owners = (evidence_ledger, served_facts, collection_recovery, group_documents,
                      recommendation_outputs, metadata_runtime_files)
            roots = [owner.root_for_database(None, session._evidence_key) for owner in owners]
            roots.append(file_paths.root_for_database(None, session._evidence_key, 'playback-feedback'))
            roots.extend(file_paths.root_for_database(None, session._evidence_key, domain)
                         for domain in file_owners.owners())
            for root in dict.fromkeys(roots):
                session.conn._close_callbacks.append(lambda root=root: shutil.rmtree(root, ignore_errors=True))
        session._playback_feedback = inbox_for_database(session._db_path, session._evidence_key)
        session.choice_capture = session._playback_feedback

    @staticmethod
    def attach_reader(source, reader):
        reader._evidence_key = source._evidence_key
        reader.transient_radio_playlists = source.transient_radio_playlists
        reader.choice_capture = source.choice_capture
        reader.conn._policy_memory_key = source._evidence_key

    @staticmethod
    def copy_memory_state(source, reader):
        reader.conn._wiki_cards = source.conn._wiki_cards.copy()

    @staticmethod
    def repair(session):
        from yt_playlist.repos import repair
        repair.run_once(session)

    @staticmethod
    @contextmanager
    def readers(session):
        """Pin every retained owner before opening or rebinding the SQL reader."""
        path, key = session._db_path, session._evidence_key
        owners = (evidence_ledger, served_facts, collection_recovery, group_documents,
                  recommendation_outputs, metadata_runtime_files)
        resolvers = tuple(owner.root_for_database for owner in owners)
        cache_key = (path, key, tempfile.gettempdir() if path is None else None, resolvers)
        cached = getattr(session, '_retained_reader_roots', None)
        if cached is not None and cached[0] == cache_key:
            roots = cached[1]
        else:
            roots = tuple(resolver(path, key) for resolver in resolvers)
            session._retained_reader_roots = (cache_key, roots)
        with ExitStack() as retained:
            retained.enter_context(file_owners.readers(path, key))
            for root in roots:
                retained.enter_context(retained_reader(root))
            yield
