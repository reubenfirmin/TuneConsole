"""Collection commands, including confirmed-action effects."""
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.library.album_writes import saved_album
from yt_playlist.controllers.youtube.ratings import confirm_saved

class CollectionCommands:
    def __init__(self, collection, access, *, now, respond):
        self.collection, self.access = collection, access
        self.now, self.respond = now, respond

    def albums(self, view, *, playable_only=False):
        if view == 'saved':
            return dict(view=view, saved=self.collection.get_saved_albums(),
                        saved_owners=self.collection.saved_album_owners())
        return dict(view='playlists', albums=self.collection.collection_albums(playable_only=playable_only))

    def artists(self, *, playable_only=False):
        return self.collection.collection_artists(playable_only=playable_only)

    def state(self, browse_id):
        owners = self.collection.saved_album_owners(browse_id).get(browse_id, [])
        return dict(browse_id=browse_id, saved=bool(owners), owners=owners)

    def prepare(self, browse_id):
        # Pin the account before dispatch, so a lost response or a later main-account
        # change cannot send a confirmation read to a different account.
        from yt_playlist.core.accounts import select_account_id
        return dict(account_id=select_account_id(accounts=self.access.accounts.get_accounts()))

    def reconcile(self, browse_id, *, saved, account_id, opportunity=None):
        state = self.state(browse_id)
        if not saved and not any(owner['account_id'] == account_id for owner in state['owners']):
            # A confirmed removal stays complete while another account is still
            # unresolved, even if this account has since disconnected.
            return dict(state, outcome='confirmed')
        account_id, client = self.access.resolve(account_id=account_id)
        album = client.get_album(browse_id)
        status = album.get('likeStatus')
        if status not in ('LIKE', 'INDIFFERENT', 'DISLIKE') or (status == 'LIKE') != saved:
            return dict(self.state(browse_id), outcome='pending')
        owners = self.collection.saved_album_owners(browse_id).get(browse_id, [])
        if any(owner['account_id'] == account_id for owner in owners) != saved:
            self._publish(browse_id, album, saved=saved, account_id=account_id, opportunity=opportunity)
        return dict(self.state(browse_id), outcome='confirmed')

    def save(self, browse_id, opportunity=None, account_id=None):
        if self.collection.set_local_album_saved(browse_id, True, now=self.now()):
            if opportunity:
                self.respond(opportunity, 'save', self.now(), option_id=browse_id)
            return dict(account_id=None, browse_id=browse_id, saved=True)
        return self._change(browse_id, saved=True, opportunity=opportunity, account_id=account_id)

    def remove(self, browse_id, account_ids=None):
        if self.collection.set_local_album_saved(browse_id, False, now=self.now()):
            return dict(account_id=None, browse_id=browse_id, saved=False)
        owners = self.collection.saved_album_owners(browse_id).get(browse_id, [])
        if account_ids is not None:
            targets = set(account_ids)
            if not targets <= {owner['account_id'] for owner in owners}:
                raise ActionInputError('album_owner_mismatch')
            owners = [owner for owner in owners if owner['account_id'] in targets]
        errors = []
        # Unsave is one album action, not an account choice. Retain each confirmed
        # removal and continue with the other owners if one cannot complete.
        for owner in owners:
            try:
                if owner['account_id'] is None:
                    raise ActionInputError('album_owner_unknown')
                self._change(browse_id, saved=False, account_id=owner['account_id'])
            except Exception as error:  # noqa: BLE001
                errors.append(error)
        if errors:
            # An uncertain provider write must remain read-only reconciliation,
            # even when a different account explicitly rejected its removal.
            raise next((error for error in errors if not isinstance(error, ActionInputError)), errors[0])
        return dict(browse_id=browse_id, saved=False)

    def _change(self, browse_id, *, saved, account_id=None, opportunity=None):
        account_id, client = self.access.resolve(account_id=account_id)
        album = client.get_album(browse_id)
        confirm_saved(client, album, saved=saved)
        self._publish(browse_id, album, saved=saved, account_id=account_id, opportunity=opportunity)
        return dict(account_id=account_id, browse_id=browse_id, saved=saved)

    def _publish(self, browse_id, album, *, saved, account_id, opportunity=None):
        if saved:
            self.collection.add_saved_album(saved_album(browse_id, album), account_id=account_id)
            if opportunity:
                self.respond(opportunity, 'save', self.now(), option_id=browse_id)
        else:
            self.collection.remove_saved_album(browse_id, account_id=account_id)
