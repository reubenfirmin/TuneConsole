"""Resolve explicit recommendation publication references in captured context."""
from yt_playlist.core import choice_checkpoints
from yt_playlist.repos import recommendation_references


def resolve(captured, ledger):
    if not isinstance(captured, dict):
        raise ValueError('Invalid listening context for musical group evidence')
    if captured.get('artifact'):
        original = ledger.get('artifact', captured['artifact'])
        if original is None:
            saved = choice_checkpoints.checkpoint(ledger, captured['artifact'])
            original = saved['context'] if saved else None
        if not isinstance(original, dict):
            raise ValueError('Listening group context is no longer retained')
        captured = {**original, **{key: value for key, value in captured.items() if key != 'artifact'}}
    return {'recommendation_generations': recommendation_references.references(captured)}
