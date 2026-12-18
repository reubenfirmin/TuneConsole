"""Cleanup acquisition, detached analysis and preference commands."""
import logging
from contextlib import nullcontext

from yt_playlist.controllers.youtube.playlist_snapshot import read_playlist, saved_video

logger = logging.getLogger(__name__)


def prepare_cleanup(store):
    """Compatibility composition for background consumers and snapshot checks."""
    from yt_playlist.library import cleanup_analysis as analysis
    context = nullcontext(store) if getattr(store, '_read_only', False) else store.read_snapshot()
    with context as reader:
        reader = getattr(reader, 'store', reader)
        memberships = reader.playlists.cleanup_memberships()
        preferences = reader.overlaps.cleanup_preferences()
    return analysis.CleanupAnalysis(memberships, preferences)


class Cleanup:
    def __init__(self, preferences, accounts, *, capture, publish, paused, now, store, clients, command):
        self.preferences, self.accounts = preferences, accounts
        self.capture, self.publish, self.paused, self.now = capture, publish, paused, now
        self.store = store
        self.clients, self.command = clients, command

    def _confirm_copies(self, candidates, sequences):
        """Read only potential exact copies, once per remote playlist and outside the writer."""
        try:
            clients = self.clients()
        except Exception:
            logger.warning('Cannot check playlist copies', exc_info=True)
            return {}, False
        with self.store.read_view() as reader:
            revisions = {p.id: reader.playlists.playlist_revision(p.account_id, p.provider_playlist_id)
                         for p in candidates if p.provider_playlist_id and p.account_id in clients}
        details = {}
        for p in candidates:
            if p.id in revisions:
                try:
                    details[p.id] = read_playlist(clients[p.account_id], p.provider_playlist_id)
                except Exception:
                    logger.warning('Cannot verify playlist %s', p.provider_playlist_id, exc_info=True)
        if not details:
            return {}, False
        return self.command(self._apply_reads, candidates, sequences, revisions, details)

    def _apply_reads(self, candidates, sequences, revisions, details):
        videos = {pid: [saved_video(t) for t in detail['tracks']] for pid, detail in details.items()}
        keys = self.store.tracks.identity_keys_for_videos({v for items in videos.values() for v in items})
        confirmed, changed = {}, False
        for p in candidates:
            if p.id not in details:
                continue
            if self.store.playlists.playlist_revision(p.account_id, p.provider_playlist_id) != revisions[p.id]:
                changed = True
                continue
            if self.store.actions.get_pending_deletion(p.account_id, p.provider_playlist_id):
                continue
            remote = tuple(keys.get(v) for v in videos[p.id])
            if remote == sequences[p.id]:
                if all(remote):
                    confirmed[p.id] = remote
                continue
            # Publish a complete remote change through the existing mirror. Never
            # overwrite an outstanding local edit or an unconfirmed mirror write.
            state = self.store.youtube.mirror_state(p.id)
            if not state or state['mirror_attempt']:
                continue
            baseline = state['mirror_baseline'] or {}
            if state['local_revision'] != baseline.get('local_revision'):
                continue
            try:
                self.store.youtube.accept_confirmed_remote_edit(p.id, details[p.id])
                changed = True
                if all(remote):
                    confirmed[p.id] = remote
            except ValueError:
                logger.warning('Could not refresh playlist %s', p.provider_playlist_id, exc_info=True)
        return confirmed, changed

    def page(self):
        from yt_playlist.library import cleanup_analysis as analysis
        memberships, preferences = self.capture()
        state = analysis.CleanupAnalysis(memberships, preferences)
        groups = analysis.find_identical_groups(state, {m['signature'] for m in preferences.merges})
        if groups:
            confirmed, changed = self._confirm_copies(
                [p for group in groups for p in group.playlists], memberships.keys)
            if changed:
                memberships, preferences = self.capture()
            state = analysis.CleanupAnalysis(memberships, preferences, confirmed=confirmed)
        result = analysis.analyze_cleanup(state)
        if not self.paused():
            self.publish(result.summary().as_payload(), self.now())
        return result, self.accounts.get_accounts()

    def change(self, operation, *values):
        method = getattr(self.preferences, operation)
        timed = {'ignore_overlap_playlist', 'keep_overlap_pair', 'suppress_overlap',
                 'suppress_overlaps', 'ignore_cleanup', 'ignore_merge'}
        return method(*values, self.now()) if operation in timed else method(*values)

    def mute_others(self, a, b):
        at = self.now()
        self.preferences.keep_overlap_pair(a, b, at)
        self.preferences.ignore_overlap_playlist(a, at)
        self.preferences.ignore_overlap_playlist(b, at)

    def ignore_merge(self, members):
        from yt_playlist.library import cleanup_analysis as analysis
        self.change('ignore_merge', analysis.merge_signature(members), members)
