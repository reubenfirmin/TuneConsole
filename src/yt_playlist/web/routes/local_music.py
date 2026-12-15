"""Local folder setup and playback through the TuneConsole app shell."""

from collections import OrderedDict
from collections import Counter
import heapq
from pathlib import Path
import re
import threading
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from yt_playlist.library.local_audio_files import AUDIO_FORMATS, open_registered_audio, read_artwork
from yt_playlist.library import local_filename_formats
from yt_playlist.providers import acoustid
from yt_playlist.util.navigation import track_url
from yt_playlist.web.commands import journal_endpoint
from yt_playlist.web.context import is_htmx


def youtube_entry(video, *, title, artist, album, thumbnail):
    """YouTube playback entry metadata."""
    return {'source': 'youtube', 'videoId': video, 'href': track_url(video),
            'title': title, 'artist': artist, 'album': album, 'thumbnail': thumbnail}


TRACKS_PER_PAGE = 100


class _Desc:
    __slots__ = ('value',)

    def __init__(self, value):
        self.value = value

    def __lt__(self, other):
        return self.value > other.value

    def __eq__(self, other):
        return self.value == other.value


def _local_track_sort_key(sort, direction):
    descending = direction == 'desc'
    if not descending and sort == 'title':
        return lambda row: (row['title'].casefold(), row['folder'].casefold(), row['file'].casefold(), row['id'])
    if not descending:
        return lambda row: (
            row[sort].casefold() if isinstance(row[sort], str) else row[sort],
            row['title'].casefold(), row['folder'].casefold(), row['file'].casefold(), row['id'],
        )
    return lambda row: (
        _Desc(row[sort].casefold() if isinstance(row[sort], str) else row[sort]),
        row['title'].casefold(), row['folder'].casefold(), row['file'].casefold(), row['id'],
    )
TRACK_COLUMNS = {'title': 'Song', 'artist': 'Artist', 'album': 'Album', 'year': 'Year',
                 'genre': 'Genre', 'folder': 'Folder', 'plays': 'Plays', 'duration': 'Length'}
IDENTIFICATION_LABELS = {
    'identified': 'Identified', 'fingerprint_pending': 'Waiting for fingerprint lookup',
    'metadata_pending': 'Checking recording details', 'ambiguous': 'Recording match needs review',
    'weak_match': 'No strong fingerprint match', 'no_match': 'No fingerprint match',
    'tag_conflict': 'File tags conflict with the match', 'rejected': 'Match rejected',
    'missing_metadata': 'Recording details are incomplete', 'metadata_duration': 'Recording length could not be verified',
    'acoustid_deferred': 'Waiting for AcoustID', 'musicbrainz_deferred': 'Waiting for MusicBrainz',
    'fingerprint_unavailable': 'Fingerprint unavailable', 'key_needed': 'AcoustID key needed',
    'file_changed': 'File changed. Scan again.', 'unverified': 'Previous match could not be verified',
}


class LocalListen(BaseModel):
    capture: UUID
    recording: UUID
    audible: float = Field(gt=0, le=86400, allow_inf_nan=False)
    generated: bool = False
    completed: bool = False
    timezone: str = Field(default='', max_length=100)
    playlist: int | None = Field(default=None, gt=0)


class _AudioResponse(StreamingResponse):
    def __init__(self, file, start, length, **options):
        self.file = file

        def chunks():
            file.seek(start)
            remaining = length
            while remaining and (chunk := file.read(min(remaining, 64 * 1024))):
                remaining -= len(chunk)
                yield chunk

        super().__init__(chunks(), **options)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.file.close()


def _byte_range(value, size):
    if not value:
        return 0, size
    match = re.fullmatch(r'bytes=([0-9]{0,19})-([0-9]{0,19})', value)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if not first:
        start, end = max(0, size - int(last)), size
    else:
        start, end = int(first), min(size, int(last) + 1) if last else size
    return (start, end) if start < end else None


class LocalMusicHandlers:
    """Route handlers for local music folders, tracks, reviews, playback, and media bytes."""

    def __init__(self, ctx, music):
        self.ctx = ctx
        self.music = music
        self.artwork_slots = threading.Semaphore(4)
        self.artwork_cache_lock = threading.Lock()
        self.artwork_cache = OrderedDict()
        self.artwork_cache_bytes = 0
        self.artwork_max_entries = 256
        self.artwork_max_bytes = 16 * 1024 * 1024

    def _setup(self, request, library=False, error=None):
        return self.ctx.templates.TemplateResponse(request, '_partials/local_music_setup.html', {
            **self.music.setup_status(), 'local_action_status': error, 'local_library_setup': library,
        }, headers={'HX-Trigger-After-Swap': 'local-tracks-changed'} if library else {})

    def scan_status(self, request: Request, library: bool = False):
        return self._setup(request, library)

    def filename_formats(self, request: Request, pattern: list[str] = Form(default=[]),
                         enabled: list[str] = Form(default=[]), sample: str = Form('', max_length=500),
                         action: Literal['preview', 'save'] = Form('preview')):
        rows = [{'pattern': value, 'enabled': value in enabled} for value in pattern]
        message, preview = None, None
        try:
            rows = local_filename_formats.validate(rows)
            preview = local_filename_formats.parse(sample, local_filename_formats.enabled(rows)) if sample.strip() else None
            if action == 'save':
                self.music.save_filename_formats(rows)
                message = 'Filename formats saved.'
        except ValueError as error:
            message = str(error)
        return self.ctx.templates.TemplateResponse(request, '_partials/local_filename_formats.html', {
            'local_filename_formats': rows, 'filename_sample': sample,
            'filename_preview': preview, 'filename_format_message': message,
        })

    def add_folder(self, request: Request, folder: str = Form(max_length=4096), library: bool = False):
        error = self.music.start_scan(folder)
        if error or is_htmx(request):
            return self._setup(request, library, error)
        return RedirectResponse('/library/local' if library else '/setup?tab=local-music', status_code=303)

    def remove_folder(self, request: Request, folder: str = Form(max_length=4096), library: bool = False):
        error = self.music.remove_folder(folder)
        if error or is_htmx(request):
            return self._setup(request, library, error)
        return RedirectResponse('/library/local' if library else '/setup?tab=local-music', status_code=303)

    def cancel_scan(self, request: Request, library: bool = False):
        self.music.cancel_scan()
        if is_htmx(request):
            return self._setup(request, library)
        return RedirectResponse('/library/local' if library else '/setup?tab=local-music', status_code=303)

    def local_tracks(self, request: Request, q: str = Query('', max_length=300), page: int = 1,
                     status: Literal['all', 'identified', 'unidentified'] = 'all',
                     sort: Literal['title', 'artist', 'album', 'year', 'folder', 'duration', 'identified'] = 'title',
                     direction: Literal['asc', 'desc'] = 'asc', revision: str = Query('', max_length=80)):
        configured = acoustid.configured(self.music.store.settings)
        identifying = self.music.identification_progress
        scan_active = self.music.progress is not None
        progress_key = f"{identifying['checked']}-{identifying['total']}" if identifying else 'idle'
        current_revision = f'{self.music.library_revision}-{int(configured)}-{progress_key}-{int(scan_active)}'
        partial = request.url.path.endswith('/tracks')
        if partial and revision == current_revision:
            return Response(status_code=204)
        snapshot, catalog = self.music.published_state()
        rows = list(self.music.local_tracks(catalog=catalog, snapshot=snapshot))
        terms = q.casefold().split()
        if terms:
            matching = []
            for row in rows:
                searchable = ' '.join(row[key] for key in ('title', 'artist', 'album', 'year', 'path')).casefold()
                if all(term in searchable for term in terms):
                    matching.append(row)
            rows = matching
        identified = sum(row['identified'] for row in rows)
        counts = {'all': len(rows), 'identified': identified, 'unidentified': len(rows) - identified}
        if status != 'all':
            rows = [row for row in rows if row['identified'] == (status == 'identified')]
        pages = max(1, (len(rows) + TRACKS_PER_PAGE - 1) // TRACKS_PER_PAGE)
        page = max(1, min(page, pages))
        first = (page - 1) * TRACKS_PER_PAGE
        end = first + TRACKS_PER_PAGE
        key = _local_track_sort_key(sort, direction)
        if end < len(rows) // 2:
            visible = heapq.nsmallest(end, rows, key=key)[first:end]
        else:
            rows.sort(key=key)
            visible = rows[first:end]
        # The playlist row projection already resolves one canonical recording per local file,
        # including ratings and play counts. Read only the visible page, not the whole folder.
        details = {track['requested_local_id']: track for track in
                   self.music.store.charts.registered_album_tracks([row['id'] for row in visible])}
        recording_counts = catalog.get('recording_counts')
        if recording_counts is None:
            recording_counts = Counter(
                track['recordingId'] for track in catalog['tracks'].values()
                if track.get('recordingId') is not None)
        copies = catalog['copies']
        stale_detail = False
        for row in visible:
            entry_recording_id = row['entry'].get('recordingId')
            detail = details.get(row['id'], {})
            # An in-flight identification can advance LocalMusic's snapshot after
            # this request opened its SQLite read view; never pair identified
            # state with a stale, now-orphaned temporary recording_id.
            if entry_recording_id is not None and detail.get('recording_id') != entry_recording_id:
                detail = {}
                stale_detail = True
            if row['identified'] and detail:
                row.update({field: detail[field] for field in ('title', 'artist', 'album', 'year')})
                row['entry'] = {**row['entry'], **{field: row[field] for field in
                    ('title', 'artist', 'album', 'year')}}
            recording_id = entry_recording_id if entry_recording_id is not None else detail.get('recording_id')
            ref = row['entry'].get('recordingReference')
            show_file = (
                (recording_id is not None and recording_counts.get(recording_id, 0) > 1)
                or (ref is not None and len(copies.get(ref, ())) > 1)
            )
            row.update(recording_id=recording_id, video_id=detail.get('video_id'),
                       genre=detail.get('genre') or '', plays=detail.get('plays') or 0,
                       liked=bool(detail.get('liked')), local_id=row['id'],
                       rating_status=detail.get('rating_status', 'INDIFFERENT'),
                       local_metadata=not row['identified'],
                       show_file=show_file,
                       thumbnail=row['entry'].get('thumbnail'))
        parameters = {'q': q, 'page': page, 'status': status, 'sort': sort, 'direction': direction}

        def tracks_url(partial=False, **changes):
            query = {**parameters, **changes}
            path = '/library/local/tracks' if partial else '/library/local'
            return f'{path}?{urlencode(query)}'

        refresh_revision = '' if stale_detail else current_revision
        return self.ctx.templates.TemplateResponse(request, '_partials/local_tracks.html' if partial else 'local_tracks.html', {
            **(self.music.setup_status(snapshot=snapshot) if not partial else {}),
            **parameters, 'columns': TRACK_COLUMNS, 'counts': counts, 'tracks_url': tracks_url,
            'rows': visible, 'first': first + 1,
            'last': min(first + TRACKS_PER_PAGE, len(rows)), 'total': len(rows), 'pages': pages,
            'refresh_url': tracks_url(partial=True, revision=refresh_revision),
            'local_acoustid_needed': not configured, 'identifying': identifying, 'scan_active': scan_active,
            'identification_labels': IDENTIFICATION_LABELS,
        })

    def _render_review(self, request, media_id):
        review = self.music.identity_review(media_id)
        if review is None:
            return Response(status_code=204)
        revision = f"{review['token']}-{review['reason']}-{int(review['can_retry'])}-{self.music.library_revision}"
        return self.ctx.templates.TemplateResponse(request, '_partials/local_recording_review.html', {
            'review': review, 'review_revision': revision,
            'identification_labels': IDENTIFICATION_LABELS,
        })

    def local_recording_review(self, request: Request, media_id: str):
        return self._render_review(request, media_id)

    def _render_association(self, request, media_id, previous='', message=None, *, changed=False, selected=None):
        review = self.music.identity_review(media_id)
        if review is None:
            return Response(status_code=204)
        revision = f"{review['token']}-{review['reason']}-{int(review['can_retry'])}-{self.music.library_revision}"
        if previous == revision:
            return Response(status_code=204)
        headers = {'HX-Trigger': 'local-tracks-changed'} if changed else {}
        if selected:
            headers['X-Local-Recording-Selected'] = selected
        return self.ctx.templates.TemplateResponse(request, '_partials/local_recording_association.html', {
            'review': review, 'review_revision': revision, 'action_message': message,
            'identification_labels': IDENTIFICATION_LABELS,
        }, headers=headers)

    def recording_association(self, request: Request, media_id: str, revision: str = Query('', max_length=90)):
        return self._render_association(request, media_id, previous=revision)

    def recording_association_decision(self, request: Request, media_id: str,
                                       action: Literal['confirm', 'confirm_conflict', 'reject', 'unlink', 'undo', 'unlink_source'],
                                       token: str = Form(max_length=40), recording: UUID | None = Form(None),
                                       video: str | None = Form(None, max_length=200)):
        saved = self.music.review_identity(media_id, token, action, str(recording) if recording else video)
        return self._render_association(request, media_id, message=None if saved else
                                        'This recording changed. Check the current details before choosing again.',
                                        changed=saved, selected=str(recording) if saved and action in (
                                            'confirm', 'confirm_conflict') else None)

    @journal_endpoint
    def record_local_listen(self, media_id: str, listen: LocalListen):
        outcome = self.music.record_listen(media_id, str(listen.capture), str(listen.recording), listen.audible,
                                           listen.generated, listen.completed, listen.timezone, playlist_id=listen.playlist)
        if outcome == 'retry':
            raise HTTPException(503)
        if outcome != 'accepted':
            raise HTTPException(409)
        return Response(status_code=204)

    def local_alternative(self, video_id: str, media_id: str, recording_id: str, resume: bool = False):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', video_id):
            raise HTTPException(404)
        with self.ctx.store.read_view() as reader:
            youtube_source = reader.tracks.track_detail(video_id)
            exact = reader.tracks.musicbrainz_recordings_for_videos((video_id,)).get(video_id)
        if exact is None or exact != recording_id:
            return {'entry': None}
        if entry := self.music.available_source(media_id, exact, allow_other_copy=not resume):
            return {'entry': entry}
        if not resume and youtube_source and youtube_source['available'] != 0:
            return {'entry': youtube_entry(video_id, title=youtube_source['title'], artist=youtube_source['artist'],
                                          album=youtube_source['album'], thumbnail=youtube_source['thumbnail'])}
        return {'entry': None}

    def serve_audio(self, request: Request, media_id: str):
        row = self.music.registered_source(media_id)
        if row is None:
            raise HTTPException(404)
        headers = {'Accept-Ranges': 'bytes', 'X-Content-Type-Options': 'nosniff',
                   'Cache-Control': 'no-store', 'Cross-Origin-Resource-Policy': 'same-origin'}
        try:
            file = open_registered_audio(Path(row['root']), row)
        except OSError:
            self.music.observe_unavailable_folder(row['root'])
            raise HTTPException(404, 'This local file is unavailable') from None
        try:
            size = row['revision'][2]
            requested = request.headers.get('range')
            bounds = _byte_range(requested, size)
            if bounds is None:
                file.close()
                return Response(status_code=416, headers={**headers, 'Content-Range': f'bytes */{size}'})
            start, end = bounds
            status = 206 if requested else 200
            if requested:
                headers['Content-Range'] = f'bytes {start}-{end - 1}/{size}'
            headers['Content-Length'] = str(end - start)
            media_type = AUDIO_FORMATS[Path(row['file']).suffix.lower()][0]
            if request.method == 'HEAD':
                file.close()
                return Response(status_code=status, headers=headers, media_type=media_type)
            return _AudioResponse(file, start, end - start, status_code=status, headers=headers, media_type=media_type)
        except BaseException:
            file.close()
            raise

    def artwork(self, media_id: str):
        row = self.music.registered_source(media_id)
        if row is None:
            raise HTTPException(404)
        cache_key = (media_id, tuple(row.get('revision') or ()))
        with self.artwork_cache_lock:
            cached = self.artwork_cache.get(cache_key)
            if cached is not None:
                self.artwork_cache.move_to_end(cache_key)
        if cached is not None:
            if not self.music._file_current(Path(row['root']), row):
                with self.artwork_cache_lock:
                    removed = self.artwork_cache.pop(cache_key, None)
                    if removed is not None:
                        self.artwork_cache_bytes -= len(removed)
                raise HTTPException(404)
            image = cached
        else:
            with self.artwork_slots:
                image = read_artwork(Path(row['root']), row)
            if image is not None and len(image) <= self.artwork_max_bytes:
                with self.artwork_cache_lock:
                    previous = self.artwork_cache.pop(cache_key, None)
                    if previous is not None:
                        self.artwork_cache_bytes -= len(previous)
                    self.artwork_cache[cache_key] = image
                    self.artwork_cache_bytes += len(image)
                    while (len(self.artwork_cache) > self.artwork_max_entries
                           or self.artwork_cache_bytes > self.artwork_max_bytes):
                        _, evicted = self.artwork_cache.popitem(last=False)
                        self.artwork_cache_bytes -= len(evicted)
        if image is None:
            raise HTTPException(404)
        return Response(image, media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=3600',
                                                                  'X-Content-Type-Options': 'nosniff'})


def build(ctx, music):
    router = APIRouter()
    handlers = LocalMusicHandlers(ctx, music)
    router.get('/setup/local-music')(handlers.scan_status)
    router.post('/setup/local-music/filename-formats')(handlers.filename_formats)
    router.post('/setup/local-music')(handlers.add_folder)
    router.post('/setup/local-music/remove')(handlers.remove_folder)
    router.post('/setup/local-music/cancel')(handlers.cancel_scan)
    router.get('/library/local')(handlers.local_tracks)
    router.get('/library/local/tracks')(handlers.local_tracks)
    router.get('/library/local/{media_id}/review')(handlers.local_recording_review)
    router.get('/track/{media_id}/recording-review')(handlers.recording_association)
    router.post('/track/{media_id}/recording-review/{action}')(handlers.recording_association_decision)
    router.post('/playback/local-listen/{media_id}', status_code=204)(handlers.record_local_listen)
    router.get('/playback/local-alternative/{video_id}')(handlers.local_alternative)
    router.api_route('/local-audio/{media_id}', methods=['GET', 'HEAD'])(handlers.serve_audio)
    router.get('/local-artwork/{media_id}')(handlers.artwork)
    return router
