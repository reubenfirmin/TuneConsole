"""Discogs enrichment: release years and genres from matched songs/singles.

Discogs search results carry structured `genre`, `style` and `year` fields. The
styles describe a release. They can classify its identity-matched single or
only track, but never an album's individual songs. Native tags retain their
release scope and the track/format evidence supporting their use. Among
matched releases, take the earliest year.

Search requires a personal token via $DISCOGS_TOKEN or `discogs_token` in config.toml / settings.
Linked master/release facts remain publicly readable without a token.
"""
import logging
from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers.access_configuration import AccessConfiguration, resolve
from yt_playlist.integrations.discogs import DiscogsIAO, TIMEOUT_S
from yt_playlist.providers import descriptive_tags
from yt_playlist.providers.base import EnrichmentResult, IAOProvider
from yt_playlist.util import net
from yt_playlist.util.matching import artist_key, recording_title

name = "discogs"

logger = logging.getLogger(__name__)

_iao = DiscogsIAO()
_provider = IAOProvider(
    lambda: _iao,
    credential=lambda store: AccessConfiguration(getattr(store, 'settings', None)).credential_source(
        'DISCOGS_TOKEN', 'discogs_token'),
)
access = _provider.access
tripped = _provider.tripped


def token(store=None, config_path=None):
    """Optional Discogs token: $DISCOGS_TOKEN, then the settings table, then config.toml."""
    if store is None and config_path is None and _iao._scope.get() is not None:
        return _iao.token()
    return resolve(env_name='DISCOGS_TOKEN', setting_name='discogs_token', store=store, config_path=config_path)


def available(store=None) -> bool:
    """Track enrichment needs search credentials; linked public reads do not."""
    return token(store) is not None


def probe(track, store=None, tok=None) -> EnrichmentResult:
    """Read-only lookup: year, credits and eligible song/single genre labels."""
    tok = tok or token(store)
    observations = []
    credits = []
    genre_tags = []
    with access(store):
        year = enrich(track["title"], track["artist"], tok, observations=observations,
                      credits=credits, genre_tags=genre_tags)
    fields = {}
    if credits:
        fields['artist_credits'] = credits
    if year:
        fields["year"] = year
    return EnrichmentResult("discogs", fields, tuple(observations), genre_tags=tuple(genre_tags))


def search_releases(query=None, *, artist=None, title=None, limit=5,
                    store=None, tok=None, timeout=TIMEOUT_S):
    params = {'type': 'release', 'per_page': str(limit)}
    if query is not None:
        params['q'] = query
    if artist is not None:
        params['artist'] = artist
    if title is not None:
        params['release_title'] = title
    with access(store):
        return (_get('database/search', params, tok, timeout=timeout) or {}).get('results') or []


def master_details(identity, *, store=None, tok=None, timeout=TIMEOUT_S):
    with access(store):
        return _get(f'masters/{identity}', {}, tok, timeout=timeout)


def release_details(identity, *, store=None, tok=None, timeout=TIMEOUT_S):
    with access(store):
        return _get(f'releases/{identity}', {}, tok, timeout=timeout)


def artist_details(identity, *, store=None, tok=None, timeout=TIMEOUT_S):
    with access(store):
        return _get(f'artists/{identity}', {}, tok, timeout=timeout)


def _search(query, tok):
    return search_releases(query, tok=tok)


def _get(path, params, tok, *, timeout=TIMEOUT_S):
    return _iao.get(path, params, tok, timeout=timeout)


def _record_failure(exc):
    if not isinstance(exc, IntegrationUnavailable):
        net.record_probe_failure(exc)


def _matches_release(result, title, artist, *, release=None):
    """Discogs searches all release text, so even highly ranked hits can be unrelated records."""
    result_artist, separator, result_title = (result.get("title") or "").partition(" - ")
    wanted_artist = artist_key(artist)
    wanted_title = recording_title(title)
    if not separator or not wanted_artist or not wanted_title:
        return False
    same_artist = artist_key(result_artist) == wanted_artist
    if same_artist and recording_title(result_title) == wanted_title:
        return True
    # Album search hits can be legitimate, but must actually contain this artist's track.
    # Only inspect plausible albums/compilations; an unrelated artist's record needs no lookup.
    if not release or not needs_tracklist(result, title, artist):
        return False
    return _has_track(release.get("tracklist") or [], release.get("artists") or [],
                      wanted_title, wanted_artist)


def needs_tracklist(result, title, artist):
    result_artist, separator, _ = (result.get('title') or '').partition(' - ')
    return bool(separator and result.get('id') and artist_key(artist) and recording_title(title)
                and artist_key(result_artist) in (artist_key(artist), 'various'))


def _track_rows(tracklist, artists):
    for track in tracklist:
        credits = track.get("artists") or artists
        if track.get('type_') == 'heading':
            continue
        if track.get('sub_tracks'):
            yield from _track_rows(track['sub_tracks'], credits)
        else:
            yield track, credits


def _has_track(tracklist, artists, wanted_title, wanted_artist):
    for track, credits in _track_rows(tracklist, artists):
        if (recording_title(track.get("title")) == wanted_title
                and wanted_artist in {*(artist_key(a.get('name')) for a in credits),
                    artist_key(''.join((a.get('anv') or a.get('name') or '') + (a.get('join') or '') for a in credits))}):
            return True
    return False


def enrich(title, artist, tok=None, *, observations=None, credits=None, genre_tags=None):
    """Return the earliest matched release year, if one exists."""
    from yt_playlist.providers.provider_acquisition import discogs_enrich
    from types import SimpleNamespace
    policy = SimpleNamespace(_matches_release=_matches_release, needs_tracklist=needs_tracklist,
        _record_failure=_record_failure, project=project, logger=logger)
    return discogs_enrich(policy, _search, release_details, title, artist, tok,
                          observations=observations, credits=credits, genre_tags=genre_tags)


def _release_formats(result, release):
    formats = {str(value).casefold() for value in result.get('format') or []}
    for medium in (release or {}).get('formats') or []:
        formats.add(str(medium.get('name') or '').casefold())
        formats.update(str(value).casefold() for value in medium.get('descriptions') or [])
    return formats


def _genre_basis(result, release, title, artist):
    """A song on an album is not evidence for that song's genre.

    Admit an exact artist/title single only when its tracklist verifies the
    requested version. A one-track release is also attributable to that track.
    B-sides and remixes cannot borrow the title track's classification merely
    because they appear on the same single.
    """
    if not release or not _matches_release(result, title, artist):
        return None
    formats = _release_formats(result, release)
    if formats & {'album', 'compilation', 'ep', 'lp', 'mini-album'}:
        return None
    tracklist = release.get('tracklist') or []
    if not _has_track(tracklist, release.get('artists') or [], recording_title(title), artist_key(artist)):
        return None

    if len(list(_track_rows(tracklist, release.get('artists') or []))) == 1:
        return 'only_track'
    return 'verified_single_track' if 'single' in formats else None


def project(results, title, artist, *, observations=None, genre_tags=None):
    for result, release in results:
        release_artist, separator, release_title = (result.get('title') or '').partition(' - ')
        basis = ('exact_release_title' if separator and artist_key(release_artist) == artist_key(artist)
                 and recording_title(release_title) == recording_title(title) else 'verified_tracklist')
        detailed_tags = release is not None and any(field in release for field in ('styles', 'genres'))
        tags = [{'name': value, 'kind': field} for field in ('style', 'genre')
                for value in ((release.get(field + 's') or []) if detailed_tags else result.get(field) or [])]
        genre_basis = _genre_basis(result, release, title, artist)
        formats = _release_formats(result, release)
        if genre_basis and genre_tags is not None:
            genre_tags.extend(tag['name'] for tag in tags if tag['name'] not in genre_tags)
        descriptive_tags.retain(observations, scope='release', entity_id=result.get('id'), tags=tags,
            source_path='releases:styles+genres' if detailed_tags else 'database/search:style+genre',
            match_evidence={'method': 'matched_release_or_tracklist',
                            'basis': basis, 'input_title': title, 'input_artist': artist,
                            'release_id': result.get('id'), 'release_title': result.get('title'),
                            'genre_basis': genre_basis,
                            'compilation': bool(formats & {'compilation'})})
    years = [int(str(r.get("year"))) for r, _release in results
             if str(r.get("year") or "").isdigit() and 1900 <= int(r["year"]) <= 2099]
    return str(min(years)) if years else None


