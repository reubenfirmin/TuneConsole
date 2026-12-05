"""Guide new accounts until useful listening offers arrive, then retain setup completion."""
import random

from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.rec import mix_tuning, rec_params
from yt_playlist.rec.onboarding_outputs import starter_album

INTEGRATION_REMINDER_DELAY_S = 7 * 86400


def integration_reminder_due(*, recommendation_at, dismissed_at, now):
    """Show one later reminder until the listener dismisses or completes it."""
    return bool(recommendation_at is not None
                and now >= recommendation_at + INTEGRATION_REMINDER_DELAY_S
                and not dismissed_at)


def lastfm_nudge_due(store, now):
    from yt_playlist.rec import account_growth
    node = next(node for node in account_growth.view(store, now)['nodes'] if node['id'] == 'lastfm')
    return integration_reminder_due(recommendation_at=node['recommendation_at'],
        dismissed_at=store.settings.get_setting('lastfm_nudge_dismissed_at'),
        now=now)


def takeout_nag_due(store, now):
    from yt_playlist.rec import account_growth
    node = next(node for node in account_growth.view(store, now)['nodes'] if node['id'] == 'takeout')
    return integration_reminder_due(recommendation_at=node['recommendation_at'],
        dismissed_at=store.settings.get_setting('takeout_nag_dismissed_at'),
        now=now)


def starter(store, radio, now):
    """Complete starter query, including local facts used to build its listening offer."""
    from yt_playlist.rec import home_cards, artist_start
    result = starter_kind(store, radio.bootstrap)
    if result['kind'] == 'artists':
        return {**result, 'artist_choices': store.discovery.starter_artists(),
                'song_choices': artist_start.saved_songs(store),
                'minimum_artists': artist_start.MIN_ARTISTS}
    if result['kind'] == 'albums':
        return {**result, 'album': starter_album(store)}
    if result['kind'] == 'radio':
        return {**result, 'radio_bootstrap': result['bootstrap'],
                'radio_tracks': radio.history_tracks(result['bootstrap']['state'])}
    tracks = library_sample(store, n=home_cards.PROTO_SIZE)
    if not tracks and (first := artist_start.first_set(store, now)):
        # A first live start completes the picker before generated songs become
        # adopted Library music. Keep the explicit picks usable during that gap.
        tracks = first['tracks'][:home_cards.PROTO_SIZE]
    # First Sounds can begin with any playable collection and continues as more
    # recordings arrive; account import bookkeeping is not listening readiness.
    return {**result, 'proto': home_cards._proto(store, 'onboard_library', 'First sounds', tracks, now)
            if tracks else None}


def sample(store, kind, clients, now):
    from yt_playlist.core.accounts import main_client
    from yt_playlist.rec import home_cards
    tracks = (radio_sample(store, main_client(store, clients()), now, n=home_cards.PROTO_SIZE)
              if kind == 'onboard_radio' else library_sample(store, n=home_cards.PROTO_SIZE))
    return home_cards._proto(store, kind, 'Something to listen to', tracks, now) if tracks else None


def status(store, now, jobs, worker):
    from yt_playlist.rec import home_preferences
    result = arrival_status(store, now)
    result['setup']['listening_format'] = home_preferences.default_format(store)
    result['setup'].update({key: value for key, value in import_progress(store, jobs, worker).items()
                            if key != 'complete'})
    return result


def import_progress(store, jobs, worker):
    """Cheap import evidence must remain available while readiness is computing."""
    job = jobs.find_active_library()
    events = job.events.since(0)[1] if job else []
    progress = next((event for _, event in reversed(events) if event.get('stage')), {})
    activity = progress.get('stage')
    current = progress.get('i', progress.get('index'))
    target = progress.get('total', progress.get('count'))
    completed = progress.get('completed', max(0, (current or 1) - 1))
    saved = store.onboarding_progress.read()
    imported = saved['facts'].get('imported', False)
    return dict(running=bool(job), training=bool(worker and worker.busy),
        complete=saved['setup_complete'],
        imported=imported,
        step=next((event.get('text', '') for _, event in reversed(events) if event.get('text')), ''),
        activity=activity, current=current, target=target, completed=completed)


def starter_kind(store, radio_bootstrap):
    """Which First-run starter experience Home should offer right now.

    `radio_bootstrap` is a zero-arg callable so it's only invoked when the
    preferred format is actually radio, matching the prior route's laziness.
    """
    from yt_playlist.rec import artist_start, home_preferences

    if artist_start.required(store):
        return select_starter(artists_required=True)
    preference = home_preferences.default_format(store)
    if preference == 'albums':
        return select_starter(preference=preference)
    if preference == 'radio':
        bootstrap = radio_bootstrap()
        return select_starter(preference=preference, bootstrap=bootstrap)
    return select_starter(preference=preference)


def select_starter(*, artists_required=False, preference='mixes', bootstrap=None):
    if artists_required:
        return {'kind': 'artists'}
    if preference == 'albums':
        return {'kind': 'albums'}
    if preference == 'radio' and bootstrap and (
            bootstrap['seeds'] and bootstrap.get('seedMenu') or bootstrap['state'].get('active')):
        return {'kind': 'radio', 'bootstrap': bootstrap}
    return {'kind': 'library', 'radio_fallback': preference == 'radio'}


def dismiss_lastfm_nudge(store, now):
    store.settings.set_setting('lastfm_nudge_dismissed_at', str(now))


def dismiss_takeout_nag(store, now):
    store.settings.set_setting('takeout_nag_dismissed_at', str(now))


def dismiss_identities_nudge(store):
    store.settings.set_setting('identities_nudge_dismissed', '1')


def dismiss_intro_nudge(store):
    store.settings.set_setting('intro_dismissed', '1')


def dismiss_recap_nudge(store, month):
    if month:
        store.settings.set_setting('recap_dismissed_month', month)


def dismiss_update_nudge(store, version):
    dismissed = version or store.enrichment_state.release_check()[2]
    if dismissed:
        store.settings.set_setting('backend_update_dismissed_version', dismissed)


def complete(store):
    store.settings.set_setting('onboard_dismissed', '1')


def setup_completed(store) -> bool:
    return store.onboarding_progress.read()['setup_complete']


def library_size(store) -> int:
    return store.rec_query.tracks_total()


def arrival_status(store, now=None) -> dict:
    """Present saved setup evidence without opening the music library."""
    saved = store.onboarding_progress.read()
    facts, usable = saved['facts'], saved['usable']
    imported = facts.get('imported', False)
    artists_required = facts.get('artists_required', False)
    mixes, albums = 'listening' in usable, 'albums' in usable
    complete = saved['setup_complete']
    return {'songs': 0, 'playlists': 0, 'albums': 0, 'covers': [], 'outcome': None,
        **facts.get('arrival', {}), 'setup': {
            'complete': complete,
            'phase': 'ready' if complete else 'artists' if artists_required else 'learn' if imported else 'import',
            'imported': imported, 'artists_required': artists_required,
            'analyzed': facts.get('processed', 0), 'total': facts.get('total', 0),
            'genres': facts.get('genres', 0), 'model_tracks': facts.get('model_tracks', 0),
            'modes': facts.get('modes', 0), 'mixes_ready': mixes, 'albums_ready': albums,
            'offers_ready': mixes or albums, 'discoveries': facts.get('discoveries', 0)}}


def prepared_albums_ready(store, now=None) -> bool:
    """Album listeners can graduate independently of prepared mixes and fitted modes."""
    return 'albums' in store.onboarding_progress.read()['usable']


def initial_setup_pending(store, now=None) -> bool:
    """Keep setup until useful offers arrive once, independently of modes."""
    return not setup_completed(store)


def cleanup_count(store) -> int:
    """The CACHED playlist-cleanup count (the worker / cleanup page run the O(n^2) scan and cache it;
    home only ever reads the cached number, never the scan)."""
    from yt_playlist.rec.actions import CLEANUP_SURFACE
    return (store.rec_proposals.get_proposals(CLEANUP_SURFACE) or {}).get("count", 0)


def _has_synced(store) -> bool:
    # A sync of EITHER kind has run (matches actions.sync_status). NOT enrichment-processed: an empty
    # account has nothing to enrich, but is still synced and must see onboarding (radio).
    return any(store.settings.get_setting(k) is not None for k in ("last_sync_at", "last_plays_sync_at"))


def onboarding_active(store, now) -> bool:
    """Keep a synced account in setup until useful offers arrive or it dismisses setup."""
    if setup_completed(store) or store.settings.get_setting("onboard_dismissed") == "1":
        return False
    if not _has_synced(store):
        return False
    return initial_setup_pending(store, now)


def library_sample(store, n=12) -> list[dict]:
    """A genre-diverse sample of owned tracks: round-robin across genre families, so ratings teach
    breadth. Falls back to any owned tracks when genres are sparse."""
    from yt_playlist.controllers.growth_readiness import OnboardingSamples
    return OnboardingSamples(store.readiness, random.Random()).sample(n)


def _discovered_sample(store, now, n):
    """Keep candidate selection and its duration eligibility in one local read view."""
    from yt_playlist.rec import surfaces

    if not getattr(store, '_read_only', False) and not store._lock.held_by_current_thread:
        with store.read_view() as reader:
            return _discovered_sample(reader, now, n)
    candidates = surfaces.cold_candidates(store, now, limit=n)
    metadata = store.rec_eligibility.offer_metadata([it.video_id for it in candidates])
    maximum = rec_params.max_track_duration_s(store)
    out = []
    for it in candidates:
        duration = metadata.get(it.video_id, {}).get('duration')
        if duration is not None and duration > maximum:
            continue
        out.append({"video_id": it.video_id, "title": it.title, "artist": it.artist,
                    "album": getattr(it, "album", "") or "", "thumbnail": it.thumbnail,
                    "key": it.key, "duration": duration})
    return out


def radio_sample(store, client, now, n=12) -> list[dict]:
    """Top up the locally discovered starter tracks from the account's YouTube Music Home feed."""
    if client is None:
        return []
    try:
        out = _discovered_sample(store, now, n)
    except Exception:  # noqa: BLE001 - cold pool is best-effort
        out = []
    if len(out) >= n:
        return out[:n]
    try:
        tracks = YouTubeMusicAccess.for_client(client).home_tracks()
    except Exception:  # noqa: BLE001 - keep any local tracks when the provider is unavailable
        return out
    seen = {track['video_id'] for track in out}
    maximum = rec_params.max_track_duration_s(store)
    for track in tracks:
        video, duration = track['video_id'], track['duration']
        if video in seen:
            continue
        if duration is None:
            duration = store.tracks.duration_for_video(video)
        if duration is not None and duration > maximum:
            continue
        out.append(dict(track, album='', thumbnail=None, key='', duration=duration))
        seen.add(video)
        if len(out) == n:
            break
    return out
