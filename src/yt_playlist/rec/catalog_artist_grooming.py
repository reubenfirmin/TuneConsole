"""Investigate duplicate artist candidates without holding a database lock."""
import logging
from urllib.error import HTTPError

from yt_playlist.core.accounts import catalog_client
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers import artist_identity


logger = logging.getLogger(__name__)


def run_one(store, now, clients):
    youtube = YouTubeMusicAccess.for_client(catalog_client(clients))
    try:
        return _run_one(store, now, youtube)
    except (HTTPError, IntegrationUnavailable) as error:
        # A connected provider failure keeps its subject pending. The separate
        # independent position can still reach another artist's usable proof.
        if youtube is not None and _run_one(store, now, None):
            logger.warning('Artist lookup deferred while independent evidence progresses: %s', error)
            return True
        raise


def _run_one(store, now, youtube):
    # Disconnected YouTube investigations stay pending. A separate position
    # visits candidates with attributed MusicBrainz/Discogs identities, rather
    # than repeatedly stopping at an earlier YouTube-only artist.
    independent_only = youtube is None
    subject = store.artists.next_groom_subject(now, independent_only=independent_only)
    if subject is None:
        return False
    evidence = {}
    unavailable = None
    for artist in subject['artists']:
        proofs = []
        for provider, identity in artist['providers']:
            if provider == 'youtube' and youtube is None:
                # This exact lookup was not attempted. Other providers can
                # still establish the link, but absence cannot clear its due.
                continue
            try:
                proof = artist_identity.lookup(provider, identity, store=store, youtube=youtube)
            except HTTPError as error:
                if error.code != 404:
                    # Keep this lookup retryable while collecting independent
                    # proof from the subject's other provider identities.
                    unavailable = unavailable or error
                proof = None
            except IntegrationUnavailable as error:
                # A provider outage must not suppress independent exact links.
                unavailable = unavailable or error
                proof = None
            if proof:
                proofs.append(proof)
        evidence[artist['id']] = proofs
    own = subject['artist_id']
    artists = {artist['id']: artist for artist in subject['artists']}
    for target in sorted(artists.keys() - {own}):
        if store.artists.reconcile_provider_identities(subject, own, target, evidence,
                now=now, independent_only=independent_only):
            return True
    if unavailable is not None:
        if not independent_only:
            raise unavailable
        # An independent provider outage must not pin every later candidate.
        # Keep its identities unchanged and retry on the next hourly scan;
        # advancing this position does not consume the connected lookup.
        logger.warning('Artist identity lookup deferred for artist %s: %s', own, unavailable)
    # Failed/absent links are not identity evidence. A later hourly pass can
    # reconsider provider updates and deferred independent lookups.
    store.artists.finish_groom_subject(subject, independent_only=independent_only)
    # Advancing a completed independent investigation is work, even without a
    # link. Let the recurring worker continue to the next candidate immediately.
    return True
