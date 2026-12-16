"""Capture action-log facts independently of its HTML presentation."""
import json

from yt_playlist.core.action_policy import generated_copy
from yt_playlist.util.action_kinds import GC_GENERATED, UNDO


def visible(action):
    return action is not None and action.status != 'draft' and action.kind != GC_GENERATED and not generated_copy(action)


class ActionQueries:
    def __init__(self, read_view):
        self.read_view = read_view

    def listing(self):
        with self.read_view() as reader:
            actions = [action for action in reader.actions.get_actions() if visible(action)]
            return actions, {p.id: p for p in reader.playlists.get_playlists()}

    def listing_page(self, *, page=1, per_page=50):
        with self.read_view() as reader:
            actions, total = reader.actions.get_actions_page(page=page, per_page=per_page)
            originals = {action.id: action for action in actions}
            missing_ids = set()
            for action in actions:
                if action.kind != UNDO:
                    continue
                try:
                    params = json.loads(action.params_json or '{}')
                except (ValueError, TypeError):
                    params = {}
                undid = params.get('undid') if isinstance(params, dict) else None
                if isinstance(undid, int) and undid not in originals:
                    missing_ids.add(undid)
            if missing_ids:
                for original in reader.actions.get_actions_by_ids(missing_ids):
                    if original is not None:
                        originals[original.id] = original
            return actions, total, {p.id: p for p in reader.playlists.get_playlists()}, originals

    def action(self, action_id):
        with self.read_view() as reader:
            action = reader.actions.get_action(action_id)
            if not visible(action):
                return None, {}
            return action, {p.id: p for p in reader.playlists.get_playlists()}
