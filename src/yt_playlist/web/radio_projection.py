"""Client views of live and saved radio state; no lifecycle transitions or I/O."""
from yt_playlist.rec import radio_tuning
from yt_playlist.rec.radio_directions import DEPTH, decay_progress
from yt_playlist.web.radio_state import Session, selected_slot
from yt_playlist.web.radio_recovery import observed_queue, resume_player


def home_view(bootstrap):
    """Serialize display metadata, leaving complete session evidence server-side.

    Radio launch/selection sends stable song and menu identities. Its browser
    never consumes model inputs, yet those repeated inputs can dominate Home's
    HTML and Alpine initialization even when another panel is selected.
    """
    fields = {'key', 'identity_key', 'recording_id', 'video_id', 'title', 'artist', 'album', 'thumbnail',
              'duration', 'genre', 'year', 'album_browse', 'album_browse_id', 'saved',
              'available', 'plays', 'liked', 'reason', 'artist_links', 'radio_position'}

    def track(value):
        return {key: child for key, child in value.items() if key in fields}

    state = dict(bootstrap['state'])
    for field in ('tracks', 'history'):
        if field in state:
            state[field] = [track(value) for value in state[field]]
    if 'directions' in state:
        state['directions'] = [{**branch,
            **({'anchor': track(branch['anchor'])} if branch.get('anchor') else {}),
            'tracks': [track(value) for value in branch['tracks']]}
            for branch in state['directions']]
    return {**bootstrap, 'state': state, 'seeds': [track(value) for value in bootstrap['seeds']]}


def history_tracks(tracks, heard, position, furthest):
    """Project playback observations without turning catalog changes into plays.

    A source's recording/key may change after local matching or enrichment.
    Its exact video still identifies the same queued playback. Use that queue
    row's current identity and rating for display, leaving heard evidence intact.
    Separate observations (including a genuine replay) remain separate rows.
    Attempted songs stay visible in their saved queue positions even if their
    source could not play. Displaying them does not add listening evidence.
    """
    indices = {track['key']: i for i, track in enumerate(tracks)}
    video_keys = {track['video_id']: track['key'] for track in tracks if track.get('video_id')}
    end = min(len(tracks), max(1, furthest + 1, position + 1))
    prefix = tracks[:end]
    history, seen, cursor = [], set(), 0

    def queue_key(track):
        video = track.get('_radio_queue_video_id') or track.get('video_id')
        return video_keys.get(video) or track['key']

    def append_prefix(track):
        if track['key'] not in seen:
            history.append(track)
            seen.add(track['key'])

    for track in heard:
        index = indices.get(queue_key(track))
        if index is not None:
            for previous in prefix[cursor:index]:
                append_prefix(previous)
            cursor = max(cursor, index + 1)
            queued = tracks[index]
            if track.get('video_id') and track['video_id'] == queued.get('video_id'):
                track = {**track, **queued}
            # A different video observed at this slot proves position only;
            # it must keep its own recording identity and rating.
        # Observations are consecutive-playback occurrences. A return to an
        # earlier song after another listen belongs in the timeline as well.
        history.append(track)
        seen.add(track['key'])
    for track in prefix[cursor:]:
        append_prefix(track)
    # Observations can repeat a song or outlive its removal from the queue.
    # History row numbers are therefore not saved playlist positions.
    positions = {track['key']: i for i, track in enumerate(prefix)}
    return [{**track, 'radio_position': positions.get(queue_key(track))} for track in history]


def upcoming_tracks(tracks, history, scheduled=(), *, excluded=()):
    """Acknowledge playback before background planning refreshes the preview.

    Plans can briefly contain a consumed song. Do not present it as upcoming;
    retain an explicit later queued occurrence when the user is replaying one.
    Display and selection share this rule; neither reranks or replaces the plan.
    """
    heard = {track['key'] for track in history}
    queued = {track['key'] for track in scheduled}
    return [track for track in tracks if track['key'] not in excluded and
            (track.get('saved') or track['key'] in queued or track['key'] not in heard)]


def status_view(s: Session | None, *, active: bool, connected: bool, now: float) -> dict:
    history = history_tracks(s.tracks, s.heard, s.position, s.furthest) if s else []
    directions = (s.directions.public(s.tracks[max(0, s.furthest) + 1:], transition=s.transition)
                  if s and s.directions else [])
    selected = selected_slot(s) if s else None
    unplayed = {t['key'] for t in s.tracks if t.get('unplayed')} if s else set()
    for branch in directions:
        branch['tracks'] = upcoming_tracks(branch['tracks'], history, excluded=unplayed)
        branch["active"] = branch["slot"] == selected
        # The plan-wide flag identifies menu exposures. Progress depends on the rows still missing here.
        branch["more_pending"] = branch["filling"] and len(branch["tracks"]) < DEPTH
    return {
        "can_play_songs": True,
        "active": active, "stopped": bool(s and s.stopped_by_user),
        "launch_id": s.launch_id if s else None,
        "starting": bool(s and (s.starting or now < s.launch_deadline)),
        "playlist_id": (s.local_id if s.app_owned else s.playlist) if s else None,
        "local_id": s.local_id if s else None, 'app_owned': bool(s and s.app_owned),
        'episode_id': s.episode_id if s else None,
        "title": s.title if s else None,
        "playlist_url": f"https://music.youtube.com/playlist?list={s.playlist}" if s and s.playlist else None,
        "position": s.position if s else -1,
        "resume_player": resume_player(s.tracks, s.heard, s.position, playlist=s.playlist,
            title=s.title, episode=s.episode_id, stopped=s.stopped_by_user) if s and not s.app_owned else None,
        "ahead": max(0, len(s.tracks) - s.position - 1) if s and s.position >= 0 else None,
        "tracks": list(s.tracks) if s else [],
        "history": history, "history_count": len(history),
        "error": s.error if s else None, "observer_error": s.observer_error if s else None,
        "selection_error": s.selection_error if s else None,
        "exhausted": bool(s and s.exhausted), "connected": connected or bool(s and s.app_owned),
        "browser": s.browser if s else None,
        "browser_age": now - s.browser_seen_at if s and s.browser_seen_at is not None else None,
        "directions": directions, "menu_id": s.directions.menu_id if s and s.directions else None,
        "revision": s.directions.revision if s and s.directions else 0,
        "tuning": dict(s.candidates.tuning) if s else dict(radio_tuning.DEFAULTS),
        "metadata_revision": s.metadata_revision if s else 0,
        "updating": bool(s and (s.replacement or s.requested_direction)),
        "pending_slot": selected if s and (s.replacement or s.requested_direction) else None,
    }


def saved_view(saved: dict, *, active: bool) -> dict:
    plan = saved.get("directions") or {}
    tracks = saved.get("tracks", [])
    unplayed = {t['key'] for t in tracks if t.get('unplayed')}
    history = history_tracks(tracks, saved.get("heard", []), saved.get("position", -1), saved.get("furthest", -1))
    scheduled = {t['key'] for t in tracks[max(0, saved.get("furthest", -1)) + 1:]}
    replacement = saved.get("requested_direction") or saved.get("replacement")
    selected = replacement["slot"] if replacement else plan.get("active", 0)
    filling = bool(plan.get("filling"))
    directions = []
    for slot, branch in enumerate(plan.get('slots', [])):
        if not branch:
            continue
        upcoming = upcoming_tracks([{**track, 'saved': track['key'] in scheduled} for track in branch['tracks']],
                                   history, excluded=unplayed)
        directions.append({**branch, 'slot': slot, 'active': slot == selected,
            'filling': filling, 'more_pending': filling and len(upcoming) < DEPTH,
            **decay_progress(plan.get('decay', {}).get(str(slot)), saved.get('transition', 0)),
            'tracks': upcoming})
    return {"active": active, "stopped": bool(saved.get("stopped")),
        "launch_id": saved.get("launch_id"),
        "can_play_songs": True,
        "starting": bool(active and saved.get("initial_tracks")), "local_id": saved.get("local_id"),
        "playlist_id": saved.get('local_id') if saved.get('app_owned') else saved.get('playlist'),
        'app_owned': saved.get('app_owned', False), 'episode_id': saved.get('episode_id'),
        "title": saved.get("title"), "tracks": tracks,
        "position": saved.get("position", -1), "menu_id": plan.get("menu_id"),
        "resume_player": resume_player(tracks, saved.get('heard', []), saved.get('position', -1),
            playlist=saved.get('playlist'), title=saved.get('title'), episode=saved.get('episode_id'),
            stopped=saved.get('stopped')) if not saved.get('app_owned') else None,
        "tuning": saved.get("tuning", radio_tuning.DEFAULTS), "metadata_revision": 0,
        "history": history, "history_count": len(history),
        "updating": bool(replacement), "pending_slot": replacement["slot"] if replacement else None,
        "directions": directions}
