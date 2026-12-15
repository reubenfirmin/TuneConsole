"""Retained file, inbox and construction lifetimes shared by application readers."""
import shutil
import uuid

from yt_playlist.composition import file_owners
from yt_playlist.composition.store_composition import bind
from yt_playlist.controllers.playback_inbox import PlaybackInbox
from yt_playlist.core.playback_inbox_file import InboxFile, inbox_path
from yt_playlist.library.command_hooks import CommandHooks


def inbox_for_database(database, memory_key):
    file = InboxFile(inbox_path(database, memory_key))
    return PlaybackInbox(file)


class ApplicationLifecycle:
    bind = staticmethod(bind)
    readers = staticmethod(file_owners.readers)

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
        session.command_hooks = CommandHooks()
        session._evidence_key = uuid.uuid4().hex
        session.conn._policy_memory_key = session._evidence_key
        session.transient_radio_playlists = set()
        for root in file_owners.private_roots(session):
            session.conn._close_callbacks.append(lambda root=root: shutil.rmtree(root, ignore_errors=True))
        session._playback_feedback = inbox_for_database(session._db_path, session._evidence_key)
        session.choice_capture = session._playback_feedback

    @staticmethod
    def attach_reader(source, reader):
        reader.command_hooks = CommandHooks()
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
