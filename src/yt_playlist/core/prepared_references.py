"""Resolve explicit recommendation publication references for prepared output."""

FIELDS = ('context', 'choice_context', 'album_choice_context')
PREPARED = frozenset({'album_prepared', 'adaptive_group_preview'})


def context(store, captured, *, ledger=None):
    """Resolve captured publication IDs without expanding model matrices."""
    from yt_playlist.controllers.group_reference_context import resolve
    ledger = store.rec_ledger.evidence() if ledger is None else ledger
    return resolve(captured, ledger)
