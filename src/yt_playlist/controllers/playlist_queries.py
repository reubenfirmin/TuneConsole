"""Coherent saved-playlist queries and detached table projections."""
import hashlib
import json
import re
from datetime import datetime

from yt_playlist.controllers.charts import _PLAYLIST_SESSION_GAP_SECONDS
from yt_playlist.library.cleanup_analysis import SYSTEM_PLAYLIST_IDS
from yt_playlist.controllers.youtube.accounts import account_access
from yt_playlist.repos.base import GENERATED_GROUP
from yt_playlist.util.navigation import artist_credit_links


def feedback_version(tracks):
    fields = sorted((t['identity_key'], t.get('genre') or '', t.get('year') or '') for t in tracks)
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()[:20]


def playlist_rows(result, *, now):
    for row in result['rows']:
        row['is_video'] = bool(row['is_video'])
        row['is_generated'] = bool(row['is_generated'])
        created = row['created']
        if row['is_generated'] and created is None:
            created = row['generated_created']
            if created is None:
                dated = re.search(r' - ([A-Za-z]+ \d{1,2} \d{4})(?: #\d+)?$', row['title'] or '')
                if dated:
                    try:
                        created = datetime.strptime(dated[1], '%B %d %Y').timestamp()
                    except ValueError:
                        pass
        row['generated_created'] = created
        row['is_new'] = (not row['is_generated'] and row['ytm'] not in SYSTEM_PLAYLIST_IDS
            and row['created'] is not None and now - 7 * 86400 <= row['created'] <= now)
    result['has_groups'] = any(row['group'] and row['group'] != GENERATED_GROUP for row in result['rows'])
    return result


class PlaylistQueries:
    def __init__(self, read_view, access, jobs, *, now, measure, facets, mood, moods,
                 pending, initial_setup, gc_days):
        self.read_view, self.access, self.jobs, self.now = read_view, access, jobs, now
        self.measure, self.facets, self.mood, self.moods = measure, facets, mood, moods
        self.pending, self.initial_setup, self.gc_days = pending, initial_setup, gc_days

    def listing(self, result_id='', *, playlist_ids=None, reader=None):
        def _read(r):
            result = playlist_rows(r.playlists.listing_rows(gap_seconds=_PLAYLIST_SESSION_GAP_SECONDS,
                playlist_ids=playlist_ids), now=self.now())
            result['gc_days'] = self.gc_days(r)
            return result
        if reader is not None:
            result = _read(reader)
        else:
            with self.read_view() as owned:
                result = _read(owned)
        job = self.jobs.get(int(result_id)) if str(result_id).isdigit() else None
        result['action_result'] = job.result if job and job.kind == 'playlist_action_result' else None
        return result

    def detail(self, pid):
        with self.read_view() as reader:
            pl = reader.playlists.get_playlist(pid)
            if pl is None:
                return None
            tracks = reader.charts.playlist_tracks_detail(pid)
            editable = reader.playlists.device_playlist(pid)
            generated = reader.playlists.is_quarantined_playlist(pl.playlist_scope_id)
            recipe = reader.playlist_recipes.get_recipe(pl.playlist_scope_id)
            result = dict(pl=pl, tracks=tracks, edit_revision=editable['content_hash'] if editable else None,
                is_generated=generated, build_recipe=recipe,
                recipe=recipe if generated else None,
                show_playlist_radio=not generated or not self.initial_setup(reader, self.now()),
                facets=self.facets(reader, pid) if generated else None,
                feedback_version=feedback_version(tracks) if generated else None,
                mood_state=self.mood(reader, pid, self.now()) if generated else 0,
                mood_states=self.moods(reader, self.now()) if generated else {},
                is_video=(recipe or {}).get('media') == 'video',
                has_cluster_canvas=bool(reader.playlist_recipes.get_cluster_canvas(pl.playlist_scope_id)) if generated else False,
                kind=reader.playlists.playlist_kind(pid), total_plays=sum(t['plays'] for t in tracks),
                conflict_count=reader.enrichment_reports.conflict_count_for_playlist(pid),
                position_pending=len(self.pending(reader, pid)), active_job=self.jobs.find_active(pid),
                playback_plan=reader.youtube.playback_plan(pid))
        self.measure('open', self.now(), playlist_id=pid)
        return result

    def cells(self, pid):
        with self.read_view() as reader:
            if reader.playlists.get_playlist(pid) is None:
                return None
            cells_fn = getattr(reader.charts, 'playlist_track_cells', None)
            tracks = cells_fn(pid) if callable(cells_fn) else reader.charts.playlist_tracks_detail(pid)
        return dict(cells=[dict(video_id=t['video_id'], genre=t.get('genre') or '', year=t.get('year') or '') for t in tracks],
            pending=sum(not (t.get('genre') and t.get('year')) for t in tracks), feedback_version=feedback_version(tracks))

    def metadata(self, video=None, *, recording_id=None, local_id=None, file_metadata=None, proposed_genre=None):
        with self.read_view() as reader:
            if local_id is not None:
                linked = reader.tracks.metadata_for_local(local_id)
                track = {**(linked or {}), **file_metadata}
            else:
                track = reader.tracks.recording_detail(recording_id) if recording_id is not None else reader.tracks.metadata_for_video(video)
            if track and recording_id is not None:
                track = {**track, 'track_id': track['id']}
            provenance = reader.enrichment_reports.genre_provenance(track['track_id']) if track and track.get('track_id') else None
            if track:
                track = {**track, 'artist_links': artist_credit_links(
                    reader.artists.navigation(name=track.get('artist') or '', video=track.get('video_id') or video))}
            result = dict(metadata=track, genre_options=provenance['options'] if provenance else [],
                genres=sorted(set(reader.genres.get_genre_whitelist()) | set(reader.genres.all_genres()), key=str.casefold))
            if track and proposed_genre is not None:
                if local_id is not None:
                    result['genre_matches'] = proposed_genre == track['genre']
                else:
                    proposed_key, _ = reader.genres.resolve(proposed_genre)
                    saved_key = reader.tracks.effective_genre_key(track['track_id'])
                    result['genre_matches'] = proposed_key == saved_key and (
                        proposed_key is not None or proposed_genre == track['genre'])
            return result

    def row(self, video, *, pid=None, album=None):
        with self.read_view() as reader:
            pl = reader.playlists.get_playlist(pid) if pid is not None else None
            generated = bool(pl and reader.playlists.is_quarantined_playlist(pl.playlist_scope_id))
            if album is None and pid is not None:
                found = reader.charts.playlist_track_detail(pid, video)
                if found is None:
                    return None
                index, track = found
                return dict(t=track, idx=index, pl=pl, is_generated=generated,
                    mood_states=self.moods(reader, self.now()) if generated else {})
            tracks = reader.charts.album_tracks_detail(album) if album is not None else reader.charts.playlist_tracks_detail(pid)
            for index, track in enumerate(tracks, 1):
                if track['video_id'] == video:
                    return dict(t=track, idx=index, pl=pl, is_generated=generated,
                        mood_states=self.moods(reader, self.now()) if generated else {})

    def feedback(self, pid):
        with self.read_view() as reader:
            pl = reader.playlists.get_playlist(pid)
            if not pl or not reader.playlists.is_quarantined_playlist(pl.playlist_scope_id):
                return None
            cells_fn = getattr(reader.charts, 'playlist_track_cells', None)
            tracks = cells_fn(pid) if callable(cells_fn) else reader.charts.playlist_tracks_detail(pid)
            return dict(pid=pid, facets=self.facets(reader, pid),
                        feedback_version=feedback_version(tracks))

    def share(self, pid):
        with self.read_view() as reader:
            pl = reader.playlists.get_playlist(pid)
            if not pl:
                return None, []
            headers_fn = getattr(reader.charts, 'playlist_track_headers', None)
            tracks = headers_fn(pid) if callable(headers_fn) else reader.charts.playlist_tracks_detail(pid)
            return pl, tracks

    def heading(self, pid):
        with self.read_view() as reader:
            pl = reader.playlists.get_playlist(pid)
            if pl is None:
                return None
            headers_fn = getattr(reader.charts, 'playlist_track_headers', None)
            tracks = headers_fn(pid) if callable(headers_fn) else reader.charts.playlist_tracks_detail(pid)
            return dict(pl=pl, is_generated=reader.playlists.is_quarantined_playlist(pl.playlist_scope_id),
                        recipe=reader.playlist_recipes.get_recipe(pl.playlist_scope_id),
                        tracks=tracks)

    def snapshot(self, *, pid=None, account=None):
        if pid is not None:
            with self.read_view() as reader:
                playlist = reader.playlists.get_playlist(pid)
            if playlist is None:
                return None
            account, client = self.access.resolve(playlist_id=pid)
            remote = playlist.provider_playlist_id
        else:
            account, client = self.access.resolve(account_id=account)
            remote = 'LM'
        return dict(account_id=account, **({'playlist_id': pid} if pid is not None else {}),
                    reads=account_access(client).playlist_read_report(remote))
