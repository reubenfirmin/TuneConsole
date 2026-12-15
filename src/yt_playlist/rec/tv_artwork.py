"""Bounded artist photography, prepared independently of TV playback."""
from yt_playlist.core.activity import check_cancellable_work, WorkBudgetExceeded, WorkClosing
from yt_playlist.controllers.youtube.accounts import account_access
from yt_playlist.providers import wikipedia
from yt_playlist.util import net
from yt_playlist.util.matching import search_squash

SURFACE = 'tv_artist_artwork'
LIMIT = 60
REQUESTS = 'tv_artist_artwork_requests'


def request(store, name, now):
    """Include a saved video's known artist even after its video leaves the pool."""
    if getattr(store, 'activity_paused', False):
        return False
    if store.artists.resolve(name) is None:
        return False
    key = search_squash(name)
    return store.tv.request_artwork(key, name, now)


def _artist_notes_by_key(store):
    notes = store.memoized_read('tv-artwork-notes',
        lambda: store.rec_proposals.get_proposals('album_notes') or {})
    by_key = {}
    for note in notes.values():
        art = note.get('artwork') or {}
        if art.get('kind') == 'artist' and art.get('url'):
            by_key.setdefault(search_squash(note.get('artist') or ''), []).append(art['url'])
    return by_key


def images_many(store, names):
    """Fetch artist artwork for many artists in one batched tile/cache lookup."""
    unique = [name for name in dict.fromkeys(names or ()) if name is not None]
    if not unique:
        return {}
    keys = {name: search_squash(name) for name in unique}
    aids = {}
    for name in unique:
        aid = store.artists.resolve(name)
        if aid is not None:
            aids[name] = aid
    tiles_by_aid = {}
    if aids:
        _, tiles_by_aid = store.discovery.present_home_tiles([], list(dict.fromkeys(aids.values())))
    notes_by_key = store.memoized_read('tv-artwork-notes-by-key', lambda: _artist_notes_by_key(store))
    artwork = store.memoized_read('tv-artwork-images',
        lambda: store.rec_proposals.get_proposals(SURFACE) or {})
    results = {}
    for name in unique:
        key = keys[name]
        photos = []
        aid = aids.get(name)
        if aid is not None:
            tile = tiles_by_aid.get(aid)
            if tile and tile.get('thumbnail'):
                photos.append(tile['thumbnail'])
            summary = store.wiki.get(f'artist:{store.artists.key(aid)}')
            if summary and summary.get('found') and summary.get('thumbnail'):
                photos.append(summary['thumbnail'])
        photos.extend(notes_by_key.get(key, ()))
        cached = artwork.get(key, {})
        photos.extend(cached.get('images', []))
        results[name] = (list(dict.fromkeys(photos))[:6], cached)
    return results


def images(store, name):
    return images_many(store, [name]).get(name, ([], {}))


def prepare(store, client, names, now):
    """One artist per slice; publish the playable pool before optional image I/O."""
    from yt_playlist.controllers.tv_artwork import TVArtwork
    return TVArtwork(store.rec_proposals, store.tv, images=lambda name: images(store, name),
        search=lambda name: _search(client, name), vendor=lambda name, at: _vendor(store, name, at)).prepare(names, now)


def _search(client, name):
    try:
        check_cancellable_work()
        return account_access(client).artist_artwork(name), False
    except (WorkClosing, WorkBudgetExceeded):
        raise
    except Exception:
        return [], True


def _vendor(store, name, now):
    photos, failed = [], False
    vendor_retry_at = 0
    with wikipedia.access(store), net.probe_errors() as errors:
        try:
            check_cancellable_work()
            if image := wikipedia.fetch_artwork(name):
                photos.append(image['url'])
        except (WorkClosing, WorkBudgetExceeded):
            raise
        except Exception as exc:
            failed = True
            vendor_retry_at = getattr(exc, 'retry_at', 0)
    failed = failed or bool(errors)
    vendor_retry_at = max([vendor_retry_at, *(net.retry_after(error, now) for error in errors)])
    return photos, failed, vendor_retry_at
