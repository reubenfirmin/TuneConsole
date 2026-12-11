"""Read the former live readiness projection once during the installed upgrade.

Only the migration imports this reader. Normal requests consume saved progress.
"""
import json

from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.providers import deepseek, enrichment, lastfm
from yt_playlist.composition import into_recently
from yt_playlist.rec import account_growth, artist_start, home_prepared, home_vibe, tv
from yt_playlist.library import onboarding_upgrade_readiness as growth_readiness
from yt_playlist.repos.recommendation_impressions import STORY_VIEW_COOLDOWN_S


def prior_story_unlock_at(views, now, *, first_live_at=None):
    """Preserve the former completion clock during the one-time cutover."""
    if first_live_at is not None and now - first_live_at < account_growth.MAIN_UNLOCKS_GRACE_S:
        return now
    evidence = [view['last_shown'] - (STORY_VIEW_COOLDOWN_S if view['views'] > 1 else 0)
                for view in views.values()
                if view['last_shown'] is not None and 0 < view['last_shown'] <= now]
    return min([max(1, now - account_growth.MAIN_UNLOCKS_GRACE_S), *evidence])


def capture(store, now):
    from yt_playlist.library.onboarding_upgrade_outputs import mixes_ready, setup_completed
    from yt_playlist.core.migrations.onboarding_unlocks import timeline
    from yt_playlist.rec.onboarding_outputs import starter_album

    with home_vibe.natural(), store.read_view(preparation=True, seconds=None) as reader:
        total, processed = reader.readiness.coverage()
        imported = reader.settings.get_setting('last_sync_at') is not None
        mixes = mixes_ready(reader, now)
        albums = growth_readiness.albums(reader, now)
        try:
            radio = json.loads(reader.settings.get_setting('radio_seed_offer') or '{}')
        except (ValueError, TypeError):
            radio = {}
        from yt_playlist.rec.radio_startup import eligible_seeds
        seeds = eligible_seeds(reader, radio.get('tracks') or radio.get('seeds') or [], now, automatic=True)
        menu = radio.get('offer_id') or radio.get('menu_id')
        format_usage = reader.rec_proposals.choice_usage()
        usage = format_usage.get('episodes') or {}
        radio_ready = bool(menu and len({item['key'] for item in seeds}) >= growth_readiness.MIN_RADIO_SEEDS
                           and (usage.get('radio') or total and processed * 10 >= total * 9))
        history = reader.readiness.journey_history()
        has_collection = bool(reader.readiness.playable_owned(exclude_generated=True)
                              or reader.collection.get_saved_albums())
        first_ready = bool(reader.readiness.playable_owned() or starter_album(reader)
                           or artist_start.first_set(reader, now))
        collections = home_prepared.collections(reader, None, now)
        groups = into_recently.story_groups(into_recently.load(reader, now)[0])
        recent_ready = (len(groups) >= growth_readiness.MIN_STORY_GROUPS
                        and all(any(card.get('songs') for card in group) for group in groups))
        current_lastfm = enrichment.provider_configuration(reader, {'lastfm': lastfm})['lastfm']
        lastfm_available = current_lastfm['status'] == 'available'
        lastfm_config, lastfm_done = history['lastfm_config'], history['lastfm_checked']
        lastfm_ready = bool(lastfm_available and total and lastfm_done * 10 >= total * 9
            and lastfm_config and tuple(lastfm_config) == (current_lastfm['status'], current_lastfm['fingerprint'])
            and not reader.enrichment_state.provider_refresh_pending('lastfm'))
        measured, predicted = reader.readiness.vibe_evidence()
        descriptions, pending = reader.album_descriptions.summary()
        home_choice = reader.settings.get_setting('home_format')
        created, likes = history['created_playlists'], len(reader.rec_model.recent_liked_keys())
        achievements = [
            {'id': 'playlist', 'label': 'Make it yours', 'count': created, 'goal': 1,
             'detail': 'Save your first playlist from a set you enjoy.'},
            {'id': 'likes', 'label': 'A set of favorites', 'count': likes, 'goal': 12,
             'detail': 'Like twelve songs as you listen.'},
            {'id': 'audio', 'label': 'Hear the detail', 'count': measured, 'goal': 12,
             'detail': 'Play music with TuneConsole open while we learn how twelve songs sound.'}]
        for item in achievements:
            item['complete'] = item['count'] >= item['goal']
        facts = dict(total=total, processed=processed, imported=imported, mixes=mixes, albums=albums,
            radio_ready=radio_ready, usage=usage, format_usage=format_usage,
            has_starts=history['live_starts'], has_collection=has_collection,
            has_artist_picks=len(reader.discovery.starter_artists()) >= artist_start.MIN_ARTISTS,
            first_ready=first_ready, foundation_ready=growth_readiness.foundation(reader, now),
            discover_ready=growth_readiness.discover(collections), revisit_ready=growth_readiness.revisit(collections),
            recent_ready=recent_ready, tv_ready=len(tv.queue(reader, now)) >= tv.QUEUE_SIZE,
            tv_used=tv.draw_number(reader) > 0, takeout=history['takeout'], takeout_started=history['takeout_started'],
            lastfm_config=lastfm_config, lastfm_available=lastfm_available, lastfm_done=lastfm_done,
            lastfm_ready=lastfm_ready, measured=measured, predicted=predicted,
            vibes_ready=bool(measured + predicted and mixes and growth_readiness.vibes(reader, now)),
            deep=deepseek.settings(reader, now), descriptions=descriptions, descriptions_pending=pending,
            home_choice=home_choice, explicit_home=home_choice in {*account_growth.home_preferences.PANELS, 'both', 'auto'},
            achievements=achievements, achievements_done=all(item['complete'] for item in achievements),
            first_live_at=history['first_live_at'],
            takeout_imported=bool(history['takeout'] or reader.settings.get_setting('takeout_imported_at')))
        state = account_growth.journey(now=now, **facts)
        from yt_playlist.library.onboarding_evidence import arrival
        facts.update(arrival(reader))
        coverage = reader.enrichment_reports.coverage_stats()
        from yt_playlist.rec import group_viz
        head = group_viz.prepared(reader) or {}
        facts.update(genres=coverage['genre'], model_tracks=reader.rec_model.rec_content_vectors_count(),
            discoveries=reader.rec_model.rec_discovered_content_vectors_count(),
            modes=sum('generation' not in head or group.get('leaf', False) for group in head.get('groups', ())))
        since, reset = timeline(reader.conn)
        unlocked = [node['id'] for node in state['nodes'] if node['unlocked']]
        if since is not None:
            unlocked = list(set(unlocked) | set(MAIN_PATH))
        elif all(stop in unlocked for stop in MAIN_PATH):
            since = now if reset is not None else prior_story_unlock_at(
                reader.rec_ledger.story_views(), now, first_live_at=history['first_live_at'])
        return dict(facts=facts, usable=[node['id'] for node in state['nodes'] if node['usable']],
            used=[node['id'] for node in state['nodes'] if node['used']], unlocked=unlocked,
            setup_complete=setup_completed(reader), complete_at=since)
