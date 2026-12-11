"""Investigate duplicate artist candidates without holding a database lock."""
import logging
from urllib.error import HTTPError
from weakref import WeakKeyDictionary

from yt_playlist.core.accounts import catalog_client
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.integrations.base import Availability, IntegrationUnavailable
from yt_playlist.providers import artist_identity


logger = logging.getLogger(__name__)
_CONNECTED_DEFERRALS = WeakKeyDictionary()


def _subject_key(subject):
    providers = tuple((artist['id'], tuple((provider, identity) for provider, identity in artist['providers']))
                      for artist in subject['artists'])
    return (subject['artist_id'], providers)


def _musicbrainz_cooldown(store, now):
    enrichment_state = getattr(store, 'enrichment_state', None)
    saved = enrichment_state.integration_cooldown('musicbrainz') if enrichment_state is not None else None
    if saved and now < saved['retry_at']:
        return Availability(saved['retry_at'], saved['error'])
    return None


def run_one(store, now, clients):
    youtube = YouTubeMusicAccess.for_client(catalog_client(clients))
    try:
        return _run_one(store, now, youtube)
    except (HTTPError, IntegrationUnavailable) as error:
        # A connected provider failure keeps its subject pending. The separate
        # independent position can still reach another artist's usable proof.
        if youtube is not None and _run_one(store, now, None):
            if isinstance(error, IntegrationUnavailable) and error.deferred:
                logger.debug('Artist lookup deferred while independent evidence progresses: %s', error)
            else:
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
    defer_key = _subject_key(subject)
    deferrals = _CONNECTED_DEFERRALS.get(store)
    if not independent_only and deferrals is not None:
        deferred = deferrals.get(defer_key)
        if deferred is not None:
            provider_name, message, retry_at = deferred
            if now < retry_at:
                raise IntegrationUnavailable(provider_name, message, retry_at, outage=True, deferred=True)
            deferrals.pop(defer_key, None)
    mb_cooldown = _musicbrainz_cooldown(store, now)
    if independent_only and mb_cooldown is not None:
        providers_present = {
            provider for artist in subject['artists'] for provider, _ in artist['providers']
            if provider != 'youtube'
        }
        if providers_present == {'musicbrainz'}:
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
            if provider == 'musicbrainz' and mb_cooldown is not None:
                unavailable = unavailable or IntegrationUnavailable(
                    'musicbrainz', mb_cooldown.error or 'MusicBrainz unavailable',
                    mb_cooldown.retry_at, outage=True, deferred=True)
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
            if deferrals is not None:
                deferrals.pop(defer_key, None)
            return True
    if unavailable is not None:
        if not independent_only:
            retry_at = getattr(unavailable, 'retry_at', None)
            if isinstance(retry_at, (int, float)) and retry_at > now:
                store_deferrals = _CONNECTED_DEFERRALS.setdefault(store, {})
                for key in [key for key, (_, _, until) in store_deferrals.items() if now >= until]:
                    store_deferrals.pop(key, None)
                store_deferrals[defer_key] = (
                    getattr(unavailable, 'provider', 'provider'), str(unavailable), retry_at)
            raise unavailable
        # An independent provider outage must not pin every later candidate.
        # Keep its identities unchanged and retry on the next hourly scan;
        # advancing this position does not consume the connected lookup.
        if isinstance(unavailable, IntegrationUnavailable) and unavailable.deferred:
            logger.debug('Artist identity lookup deferred for artist %s: %s', own, unavailable)
        else:
            logger.warning('Artist identity lookup deferred for artist %s: %s', own, unavailable)
    # Failed/absent links are not identity evidence. A later hourly pass can
    # reconsider provider updates and deferred independent lookups.
    store.artists.finish_groom_subject(subject, independent_only=independent_only)
    # Advancing a completed independent investigation is work, even without a
    # link. Let the recurring worker continue to the next candidate immediately.
    return True
