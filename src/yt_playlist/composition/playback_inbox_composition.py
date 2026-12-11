"""Bind the current FAO-managed playback inbox."""

from yt_playlist.controllers.playback_inbox import PlaybackInbox
from yt_playlist.core.playback_inbox_file import InboxFile, inbox_path


def inbox_for_database(database, memory_key):
    file = InboxFile(inbox_path(database, memory_key))
    return PlaybackInbox(file)
