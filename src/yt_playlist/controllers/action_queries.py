"""Capture action-log facts independently of its HTML presentation."""

from yt_playlist.core.action_policy import generated_copy
from yt_playlist.util.action_kinds import GC_GENERATED


def visible(action):
    return action is not None and action.status != 'draft' and action.kind != GC_GENERATED and not generated_copy(action)


class ActionQueries:
    def __init__(self, read_view):
        self.read_view = read_view

    def listing(self):
        with self.read_view() as reader:
            actions = [action for action in reader.actions.get_actions() if visible(action)]
            return actions, {p.id: p for p in reader.playlists.get_playlists()}

    def action(self, action_id):
        with self.read_view() as reader:
            action = reader.actions.get_action(action_id)
            if not visible(action):
                return None, {}
            return action, {p.id: p for p in reader.playlists.get_playlists()}
