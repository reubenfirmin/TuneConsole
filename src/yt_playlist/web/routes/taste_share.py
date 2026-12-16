"""Export a fitted taste share and open one as a temporary guest collection."""
from __future__ import annotations

import logging
import re
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from yt_playlist.core.activity import activity_for

from yt_playlist.controllers.youtube.accounts import client_for
from yt_playlist.core.accounts import select_account_id
from yt_playlist.library.taste_share import FORMAT, MAX_SHARE_FILE, GuestProfile, build_profile, decode_profile, encode_profile, validate_profile
from yt_playlist.library.cleanup_analysis import SYSTEM_PLAYLIST_IDS
from yt_playlist.library.playlist_creation import create_playlist_from_tracks
from yt_playlist.library.track_detail import detail as track_detail
from yt_playlist.rec import home_vibe

logger = logging.getLogger(__name__)
VIDEO_ID = re.compile(r'^[A-Za-z0-9_-]{11}$')


def _import_text(data, filename, kind):
    if kind not in ('playlist', 'album'):
        raise ValueError('Choose playlist or album for a text share.')
    try:
        lines = data.decode('utf-8-sig').splitlines()
    except UnicodeDecodeError as exc:
        raise ValueError('This text share is not UTF-8.') from exc
    videos, browse = [], None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith('# TuneConsole album: '):
            browse = line.removeprefix('# TuneConsole album: ').strip()
            continue
        if line.startswith('#'):
            continue
        url = urlsplit(line)
        if url.hostname not in ('music.youtube.com', 'youtube.com', 'www.youtube.com') or url.path != '/watch':
            raise ValueError('A text share contains an unsupported link.')
        video = parse_qs(url.query).get('v', [''])[0]
        if not VIDEO_ID.fullmatch(video):
            raise ValueError('A text share contains an invalid song link.')
        videos.append(video)
    if not videos:
        raise ValueError('The text share contains no songs.')
    title = (filename.rsplit('.', 1)[0] or 'Shared music')[:150]
    tracks = [{'key': video, 'video_id': video, 'title': 'Unknown track', 'artist': ''}
              for video in videos]
    album = {'title': title, 'artist': '', 'browse': browse, 'tracks': tracks}
    return {'format': FORMAT, 'created_at': None,
            'playlists': [{'title': title, 'tracks': tracks}] if kind == 'playlist' else [],
            'liked_songs': [], 'albums': [album] if kind == 'album' else [],
            'catalog': tracks, 'version_groups': {}, 'vibes': {},
            'groups': {'members': {}, 'allocation': {}, 'names': {}},
            'taste': {'cooccurrence': {'titles': [], 'weights': [], 'centroids': []},
                      'content': {'titles': [], 'weights': [], 'centroids': []},
                      'weights': {}, 'leans': {}, 'axis_multipliers': {},
                      'axis_weight_cap': 1.4, 'muted_artists': [], 'suppressed_keys': []},
            'vectors': {'cooccurrence': {'keys': [], 'rows': []},
                        'content': {'keys': [], 'rows': []},
                        'artist_cooccurrence': {'keys': [], 'rows': []},
                        'artist_content': {'keys': [], 'rows': []}},
            'content_encoder': None, 'artist_encoder': None}


def _source(guest, name, selected=()):
    document = guest.document
    if name == 'liked':
        return document['liked_songs']
    if name == 'mix':
        return guest.ranked(limit=40)
    if name == 'on_air':
        return guest.radio_rows()
    if name == 'selection':
        available = {song['video_id']: song for song in document['catalog'] if song.get('video_id')}
        for collection in (*document['playlists'], *document['albums']):
            available.update((song['video_id'], song) for song in collection['tracks'] if song.get('video_id'))
        available.update((song['video_id'], song) for song in document['liked_songs'] if song.get('video_id'))
        return [available[video] for video in selected if video in available]
    if ':' in name:
        kind, index = name.split(':', 1)
        if index.isdecimal() and kind in ('playlist', 'album'):
            rows = document['playlists'] if kind == 'playlist' else document['albums']
            if int(index) < len(rows):
                return rows[int(index)]['tracks']
    return []


def _videos(guest):
    document = guest.document
    return {song.get('video_id') for song in document['catalog']} | {
        song.get('video_id') for collection in (*document['playlists'], *document['albums'])
        for song in collection['tracks']} | {song.get('video_id') for song in document['liked_songs']}


def _track_rows(rows):
    return [{'videoId': row['video_id'], 'title': row.get('title') or '',
             'artist': row.get('artist') or '', 'album': row.get('album') or '',
             'thumbnail': row.get('thumbnail')}
            for row in rows if row.get('video_id')]


def _copy_item(row):
    return {'video_id': row.get('videoId') or row.get('video_id'),
            'title': row.get('title') or 'Unknown song', 'artist': row.get('artist') or ''}


def _copy_result(destination, added, already, unavailable):
    details = {'added': [_copy_item(row) for row in added],
               'already_present': [_copy_item(row) for row in already],
               'unavailable': [_copy_item(row) for row in unavailable]}
    status = 'saved' if added else 'already_present' if already else 'unavailable'
    return {'status': status, 'destination': destination, 'tracks': details,
            'added': len(added), 'already_present': len(already), 'unavailable': len(unavailable),
            'playlist_id': destination['id']}


def _playback_entries(rows):
    entries = []
    for row in rows:
        if not row.get('video_id'):
            continue
        entry = {'source': 'youtube', 'videoId': row['video_id'],
                 'href': 'https://music.youtube.com/watch?v=' + row['video_id'],
                 'title': row.get('title') or '', 'artist': row.get('artist') or '',
                 'album': row.get('album') or '', 'thumbnail': row.get('thumbnail')}
        if radio := row.get('guest_radio'):
            entry['guestRadio'] = radio
        entries.append(entry)
    return entries


def _artwork(guest):
    cached = getattr(guest, '_artwork_cache', None)
    if cached is not None:
        return cached
    artwork = {song['video_id']: song['thumbnail'] for song in guest.document['catalog']
               if isinstance(song.get('thumbnail'), str) and song['thumbnail'].startswith('https://')}
    if hasattr(guest, '_artwork_cache'):
        guest._artwork_cache = artwork
    return artwork


def _collections(guest, artwork):
    cached = getattr(guest, '_collections_cache', None)
    if cached is not None:
        return cached

    def cover(tracks):
        return next((artwork[song['video_id']] for song in tracks
                     if song.get('video_id') in artwork), None)

    collections = []
    if guest.document['liked_songs']:
        collections.append({'kind': 'liked', 'source': 'liked', 'title': 'Liked Songs',
                            'artist': '', 'count': len(guest.document['liked_songs']),
                            'thumbnail': cover(guest.document['liked_songs'])})
    for index, playlist in enumerate(guest.document['playlists']):
        collections.append({'kind': 'playlist', 'source': f'playlist:{index}',
                            'title': playlist['title'], 'artist': '',
                            'count': len(playlist['tracks']), 'thumbnail': cover(playlist['tracks'])})
    for index, album in enumerate(guest.document['albums']):
        collections.append({'kind': 'album', 'source': f'album:{index}',
                            'title': album['title'], 'artist': album.get('artist') or '',
                            'count': len(album['tracks']),
                            'thumbnail': (album.get('thumbnail')
                                          if isinstance(album.get('thumbnail'), str)
                                          and album['thumbnail'].startswith('https://')
                                          else cover(album['tracks'])),
                            'browse': album.get('browse')})
    if hasattr(guest, '_collections_cache'):
        guest._collections_cache = collections
    return collections


class TasteShareHandlers:
    """Route handlers for taste share export, guest inspection, playback, and copying."""

    def __init__(self, ctx):
        self.ctx = ctx

    def _page(self, request, message=''):
        guest = self.ctx.guest_profile
        query = request.query_params.get('q', '').strip()[:100]
        index = request.query_params.get('page', '1')
        number = max(1, min(1000, int(index) if index.isdecimal() else 1))
        catalog_rows = []
        mix = []
        if guest:
            has_taste = any(guest.document['taste'][name]['titles'] for name in ('cooccurrence', 'content'))
            ranked_all = guest.ranked(limit=max(60, number * 60), offset=0) if (has_taste and not query and number == 1) else None
            if query:
                needle = query.casefold()
                matches = [song for song in guest.document['catalog'] if needle in (
                    (song.get('title') or '') + ' ' + (song.get('artist') or '')).casefold()]
                catalog_rows = matches[(number - 1) * 60:number * 60]
            elif ranked_all is not None:
                catalog_rows = ranked_all[:60]
            elif has_taste:
                catalog_rows = guest.ranked(limit=60, offset=(number - 1) * 60)
            else:
                catalog_rows = guest.document['catalog'][(number - 1) * 60:number * 60]
            mix = ranked_all[:40] if ranked_all is not None else guest.ranked(limit=40)
        artwork = _artwork(guest) if guest else {}
        collections = _collections(guest, artwork) if guest else []
        quarantined = self.ctx.store.playlists.quarantined_playlist_scope_ids()
        destinations = [p for p in self.ctx.store.playlists.get_playlists()
                        if p.provider_playlist_id not in SYSTEM_PLAYLIST_IDS and
                        p.playlist_scope_id not in quarantined]
        return self.ctx.templates.TemplateResponse(request, 'taste_share.html', {
            'guest': guest, 'message': message, 'destinations': destinations,
            'mix': mix,
            'on_air': guest.radio_rows() if guest else [],
            'catalog_rows': catalog_rows, 'query': query, 'catalog_page': number,
            'collections': collections, 'artwork': artwork,
            'interests': list(dict.fromkeys((guest.document['taste']['cooccurrence']['titles'] +
                guest.document['taste']['content']['titles']) if guest else [])),
            'vibe_presets': home_vibe.PRESETS,
        })

    def share_page(self, request: Request):
        return self._page(request)

    def collection_page(self, request: Request):
        guest = self.ctx.guest_profile
        source = request.query_params.get('source', '')
        if guest is None or not (source == 'liked' or re.fullmatch(r'(playlist|album):\d+', source)):
            return Response(status_code=404)
        index = request.query_params.get('page', '1')
        number = max(1, min(1000, int(index) if index.isdecimal() else 1))
        rows = _source(guest, source)
        start = (number - 1) * 100
        return self.ctx.templates.TemplateResponse(request, 'taste_share_collection_songs.html', {
            'songs': rows[start:start + 100], 'next_page': number + 1 if len(rows) > start + 100 else None,
            'artwork': _artwork(guest),
        })

    def download(self):
        data = encode_profile(build_profile(self.ctx.store, self.ctx.now()))
        return Response(data, media_type='application/zip', headers={
            'Content-Disposition': 'attachment; filename="tuneconsole-taste.tctaste"'})

    async def open_share(self, request: Request):
        form = await request.form()
        share_file = form.get('file')
        if not share_file or not hasattr(share_file, 'read'):
            return self._page(request, 'Choose a share file.')
        data = await share_file.read(MAX_SHARE_FILE + 1)
        if len(data) > MAX_SHARE_FILE:
            return self._page(request, 'The share file is too large.')
        try:
            if (share_file.filename or '').lower().endswith('.txt'):
                profile = _import_text(data, share_file.filename, form.get('kind', 'playlist'))
                # The text export carries URLs only. Resolve each distinct video
                # through the same local/live preview used by a bare track link.
                def resolve_tracks():
                    resolved = {}
                    for row in profile['catalog']:
                        video = row['video_id']
                        if video not in resolved:
                            track, _ = track_detail(self.ctx.store, self.ctx.clients, video, {}, logger)
                            resolved[video] = {field: track.get(field) or '' for field in
                                               ('title', 'artist', 'thumbnail')}
                        row.update(resolved[video])
                await activity_for(self.ctx).to_thread(resolve_tracks)
                validate_profile(profile)
            else:
                profile = decode_profile(data)
        except ValueError as exc:
            return self._page(request, str(exc))
        self.ctx.guest_profile = GuestProfile(profile)
        return RedirectResponse('/share', status_code=303)

    def leave(self):
        self.ctx.guest_profile = None
        return RedirectResponse('/share', status_code=303)

    async def focus(self, request: Request):
        guest = self.ctx.guest_profile
        if guest is None:
            return RedirectResponse('/share', status_code=303)
        form = await request.form()
        chosen = str(form.get('interest') or '')
        allowed = set(guest.document['taste']['cooccurrence']['titles']) | set(
            guest.document['taste']['content']['titles'])
        guest.focus = chosen if chosen in allowed else ''
        guest.steer_radio()
        return RedirectResponse('/share', status_code=303)

    async def vibe(self, request: Request):
        guest = self.ctx.guest_profile
        if guest is None:
            return RedirectResponse('/share', status_code=303)
        form = await request.form()
        selected = str(form.get('vibe') or '')
        guest.vibe = selected if selected in home_vibe.PRESETS else ''
        guest.steer_radio()
        return RedirectResponse('/share', status_code=303)

    def next_radio(self):
        if self.ctx.guest_profile is not None:
            self.ctx.guest_profile.next_radio_set()
        return RedirectResponse('/share', status_code=303)

    async def continue_radio(self, request: Request):
        guest = self.ctx.guest_profile
        if guest is None:
            return JSONResponse({'entries': []}, status_code=409)
        body = await request.json()
        rows = guest.advance_radio(str(body.get('session') or ''), str(body.get('occurrence') or ''))
        if rows is None:
            return JSONResponse({'entries': []}, status_code=409)
        return {'entries': _playback_entries(rows)}

    async def play(self, request: Request):
        guest = self.ctx.guest_profile
        if guest is None:
            return JSONResponse({'status': 'unavailable'}, status_code=409)
        form = await request.form()
        video = str(form.get('video_id') or '')
        if video:
            if video not in _videos(guest):
                return JSONResponse({'status': 'unavailable'}, status_code=422)
            rows = [next((row for row in guest.document['catalog'] if row['video_id'] == video),
                         {'video_id': video, 'title': video, 'artist': ''})]
        else:
            source = str(form.get('source') or '')
            rows = guest.radio_entries() if source == 'on_air' else _source(guest, source)
        queue = _playback_entries(rows)
        if not queue or self.ctx.music_player is None:
            return {'status': 'unavailable'}
        return await self.ctx.music_player.play(queue)

    async def like(self, request: Request):
        guest = self.ctx.guest_profile
        form = await request.form()
        video = str(form.get('video_id') or '')
        if guest is None or video not in _videos(guest):
            return JSONResponse({'status': 'unavailable'}, status_code=422)

        def _already_liked():
            account, _ = client_for(self.ctx.store, self.ctx.clients())
            rating = self.ctx.store.tracks.item_rating(account, video)
            return bool(rating and rating['status'] == 'LIKE')

        try:
            if await run_in_threadpool(_already_liked):
                return {'status': 'already_present'}
            result = await activity_for(self.ctx).to_thread(self.ctx.ops().set_liked, video, True)
        except Exception:
            logger.exception('Guest song like was not confirmed')
            return JSONResponse({'status': 'unconfirmed'}, status_code=503)
        return {'status': 'saved' if result['liked'] else 'unconfirmed'}

    async def save_album(self, request: Request):
        guest = self.ctx.guest_profile
        form = await request.form()
        browse = str(form.get('browse') or '')
        if guest is None or not browse or browse not in {
            album.get('browse') for album in guest.document['albums']}:
            return JSONResponse({'status': 'unavailable'}, status_code=422)
        saved_albums = await run_in_threadpool(self.ctx.store.collection.saved_album_ids)
        if browse in saved_albums:
            return {'status': 'already_present'}
        try:
            await activity_for(self.ctx).to_thread(self.ctx.collection_commands().save, browse)
        except Exception:
            logger.exception('Guest album save was not confirmed')
            return JSONResponse({'status': 'unconfirmed'}, status_code=503)
        return {'status': 'saved'}

    async def copy(self, request: Request):
        guest = self.ctx.guest_profile
        if guest is None:
            return JSONResponse({'status': 'unavailable'}, status_code=409)
        form = await request.form()
        selected = _source(guest, str(form.get('source') or ''), form.getlist('selected'))
        if not selected:
            return JSONResponse({'status': 'unavailable'}, status_code=422)
        # A recipient's explicit unavailable observation can exclude a video.
        # Unknown videos remain eligible; the sender's catalog is not the recipient's.
        selected_videos = [row['video_id'] for row in selected if row.get('video_id')]
        known = await run_in_threadpool(self.ctx.store.tracks.video_identity_and_availability, selected_videos)
        unavailable_videos = {video for video, (_key, available) in known.items() if available == 0}
        target = str(form.get('target') or 'new')
        try:
            if target == 'new':
                name = str(form.get('name') or 'Shared music').strip()[:150]
                already = []
                unavailable = [row for row in selected if not row.get('video_id')
                               or row['video_id'] in unavailable_videos]
                rows = _track_rows(row for row in selected if row.get('video_id')
                                   and row['video_id'] not in unavailable_videos)
                if not rows:
                    return _copy_result({'id': None, 'title': name}, [], [], unavailable)
                account = await run_in_threadpool(
                    lambda: select_account_id(accounts=self.ctx.store.accounts.get_accounts()))
                result = await activity_for(self.ctx).to_thread(create_playlist_from_tracks, self.ctx.store, name,
                    rows, self.ctx.now(), account)
                destination = {'id': result['db_pid'], 'title': result['title']}
                already = []
            else:
                if not target.isdecimal():
                    return JSONResponse({'status': 'unavailable'}, status_code=422)

                def _read_target_playlist(pid):
                    pl = self.ctx.store.playlists.get_playlist(pid)
                    if pl is None or pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS or (
                        self.ctx.store.playlists.is_quarantined_playlist(pl.playlist_scope_id)):
                        return None, None
                    return pl, {video for _, video, *_ in self.ctx.store.playlists.get_playlist_tracks_with_meta(pl.id)}

                playlist, existing = await run_in_threadpool(_read_target_playlist, int(target))
                if playlist is None:
                    return JSONResponse({'status': 'unavailable'}, status_code=422)
                already = [row for row in selected if row.get('video_id') in existing]
                unavailable = [row for row in selected if row.get('video_id') not in existing
                               and (not row.get('video_id') or row['video_id'] in unavailable_videos)]
                rows = _track_rows(row for row in selected if row.get('video_id')
                                   and row['video_id'] not in existing
                                   and row['video_id'] not in unavailable_videos)
                destination = {'id': playlist.id, 'title': playlist.title}
                if not rows:
                    return _copy_result(destination, [], already, unavailable)
                result = await activity_for(self.ctx).to_thread(self.ctx.ops().add_tracks, destination['id'], rows)
        except Exception:
            logger.exception('Guest playlist copy was not confirmed')
            return JSONResponse({'status': 'unconfirmed'}, status_code=503)
        return _copy_result(destination, rows, already, unavailable)


def build(ctx):
    router = APIRouter(prefix='/share')
    handlers = TasteShareHandlers(ctx)
    router.get('')(handlers.share_page)
    router.get('/collection')(handlers.collection_page)
    router.get('/download')(handlers.download)
    router.post('/open')(handlers.open_share)
    router.post('/leave')(handlers.leave)
    router.post('/focus')(handlers.focus)
    router.post('/vibe')(handlers.vibe)
    router.post('/next')(handlers.next_radio)
    router.post('/continue')(handlers.continue_radio)
    router.post('/play')(handlers.play)
    router.post('/like')(handlers.like)
    router.post('/save-album')(handlers.save_album)
    router.post('/copy')(handlers.copy)
    return router
