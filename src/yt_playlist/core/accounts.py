"""Select remote accounts explicitly; provider iteration order is never a write policy."""
from yt_playlist.core.action_errors import ActionInputError


def select_account_id(*, playlist=None, accounts, account_id=None):
    """Pure owner-selection rule: which account id a client must resolve to.

    A playlist's recorded owner always wins over an unspecified default, and an
    explicit mismatch is rejected outright. A missing recorded owner is never
    silently replaced by the current main account.
    """
    if playlist is not None:
        if account_id is not None and account_id != playlist.account_id:
            raise ActionInputError('playlist_account_mismatch')
        return playlist.account_id
    if account_id is not None:
        return account_id
    main = next((account for account in accounts if account.is_master), None)
    if main is None:
        raise ActionInputError('main_account_required')
    return main.id


def select_remaining_master(accounts):
    """Pure: which remaining account becomes master after an identity is removed."""
    return next((account for account in accounts if account.is_master), accounts[0])
