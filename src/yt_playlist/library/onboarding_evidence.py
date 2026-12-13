"""Record onboarding facts at the existing commands and preparation publications."""
import math

from yt_playlist.rec import artist_start, growth_readiness


def first_sounds(store, now):
    prior = store.onboarding_progress.read()
    if 'first' in prior['usable'] and prior['facts'].get('has_collection'):
        return
    from yt_playlist.rec.onboarding_outputs import select_starter_album
    saved = store.collection.get_saved_albums()
    collection = bool(saved or store.readiness.playable_owned(exclude_generated=True))
    picks = len(store.discovery.starter_artists()) >= artist_start.MIN_ARTISTS
    starter = bool(store.discovery.starter_tracks()) if picks else bool(store.discovery.starter_song_videos())
    artists_required = bool(artist_start.required(store))
    if (store.readiness.playable_owned() or select_starter_album(saved, saved=True)
            or (starter and not artists_required)):
        store.onboarding_progress.record(now, usable=('first',), facts={
            'has_collection': collection, 'has_artist_picks': picks,
            'artists_required': artists_required})


def listened(store, now):
    first_sounds(store, now)
    store.onboarding_progress.record(now, facts={'artists_required': bool(artist_start.required(store))})


def configuration(store, now):
    from yt_playlist.providers import deepseek, enrichment, lastfm
    provider = enrichment.provider_configuration(store, {'lastfm': lastfm})['lastfm']
    facts = store.onboarding_progress.read()['facts']
    configuration = provider['status'], provider['fingerprint']
    store.onboarding_progress.record(now, facts={
        'lastfm_available': provider['status'] == 'available',
        'lastfm_ready': bool(facts.get('lastfm_ready') and tuple(facts.get('lastfm_config') or ()) == configuration),
        'deep': deepseek.settings(store, now),
        'home_choice': store.settings.get_setting('home_format'),
        'explicit_home': store.settings.get_setting('home_format') in ('mixes', 'albums', 'radio', 'both', 'auto'),
        'imported': store.settings.get_setting('last_sync_at') is not None,
        'artists_required': bool(artist_start.required(store)),
        'takeout_imported': bool(facts.get('takeout') or store.settings.get_setting('takeout_imported_at'))})


def library_changed(store, now):
    """Capture collection evidence after an import/checkpoint or local-file change."""
    saved = store.collection.get_saved_albums()
    owned = store.readiness.playable_owned()
    picks = len(store.discovery.starter_artists()) >= artist_start.MIN_ARTISTS
    starter = bool(store.discovery.starter_tracks()) if picks else False
    first = bool(owned or starter or any(item.get('title') and item.get('browse') for item in saved))
    total, processed = store.readiness.coverage()
    store.onboarding_progress.record(now, facts={
        'first_ready': first, 'has_collection': bool(saved or store.readiness.playable_owned(exclude_generated=True)),
        'has_artist_picks': picks, 'imported': store.settings.get_setting('last_sync_at') is not None,
        'total': total, 'processed': processed, **arrival(store)})


def arrival(store):
    facts = store.readiness.arrival()
    return {'artists_required': bool(artist_start.required(store)), 'arrival': {
        'songs': facts['songs'], 'playlists': len(store.playlists.get_playlists()),
        'albums': len(store.collection.get_saved_albums()),
        'covers': list(dict.fromkeys(row['thumbnail'] or
            f"https://i.ytimg.com/vi/{row['video_id']}/hqdefault.jpg" for row in facts['covers'])),
        'outcome': store.settings.get_setting('last_sync_outcome')}}


def ranked(store, now, payload):
    """Count the ranks the normal producer just published; never assemble cards."""
    first_sounds(store, now)
    pools = payload.get('all') or {}
    keys = lambda items: {item['key'] for item in items}
    fresh = {item['key'] for item in pools.get('fresh', ())
             if type(item.get('score')) in (int, float) and math.isfinite(item['score'])}
    lanes = [keys(pools.get(lane, ())) for lane in ('wheelhouse', 'explore', 'fresh')]
    fourth = keys(pools.get('comfort', ()))
    if len(fourth) < 4:
        fourth = set().union(*(keys(pools.get('temporal:' + str(index), ())) for index in range(3)))
    lanes.append(fourth)
    mixes = all(len(lane) >= 4 for lane in lanes) and len(set().union(*lanes)) >= 16
    radio = len(set((payload.get('_radio') or {}).get('members', {}).get('all', ())))
    from yt_playlist.rec import home_vibe
    from yt_playlist.rec.vibe_support import supported
    vibe_pools = (payload.get('_vibes') or {}).get('pools') or {}
    supported_pools = []
    for preset in home_vibe.PRESETS:
        prepared = vibe_pools.get(preset) or {}
        families = [prepared.get(lane, ()) for lane in ('wheelhouse', 'explore', 'fresh')]
        comfort = prepared.get('comfort', ())
        families.append(comfort if len(keys(comfort)) >= 4 else
                        [item for index in range(3) for item in prepared.get('temporal:' + str(index), ())])
        if (any(len({item['key'] for item in items if supported(item, preset)}) < 4
                for items in families) or len(set().union(*(keys(items) for items in families))) < 16):
            break
        supported_pools.append(tuple(tuple(item['key'] for item in items) for items in families))
    vibes = (mixes and len(supported_pools) == len(home_vibe.PRESETS)
             and len(set(supported_pools)) > 1)
    counts = payload.get('_counts') or {'fresh_count': len(fresh), 'radio_candidates': radio}
    store.onboarding_progress.record(now, facts={**counts, 'mixes': mixes, 'vibes_ready': vibes})


def albums(store, now, payload):
    """The already prepared frontier supplies taste and distinct release evidence."""
    from yt_playlist.rec import choice_evidence, readiness_policy
    try:
        context = choice_evidence.resolve_context(store, payload.get('context') or {})
    except ValueError:
        context = {}
    recording = store.rec_model.recording_state()
    taste = readiness_policy.prepared_taste(context, recording.generation, recording.fit_fingerprint)
    items = payload.get('items') or []
    artists = {item.get('artist') or item['browse_id'] for item in items}
    store.onboarding_progress.record(now, facts={'taste_prepared': taste,
        'albums': len({item['browse_id'] for item in items}) >= 2 and len(artists) >= 2})


def discovery(store, now, payload):
    store.onboarding_progress.record(now, facts={'discover_ready': growth_readiness.discover(payload)})


def revisit(store, now, payload):
    store.onboarding_progress.record(now, facts={'revisit_ready': growth_readiness.revisit(payload)})


def choices(store, now):
    usage = store.rec_proposals.choice_usage()
    episodes = usage.get('episodes') or {}
    used = [stop for format, stop in (('mixes', 'listening'), ('albums', 'albums'), ('radio', 'radio'))
            if episodes.get(format)]
    if usage.get('vibe_episodes'):
        used.append('vibes')
    store.onboarding_progress.record(now, facts={'usage': episodes, 'format_usage': usage}, used=used)


def metadata(store, now):
    """A completed Home maintenance pass records counts already owned by enrichment."""
    library_changed(store, now)
    from yt_playlist.providers import deepseek, enrichment, lastfm
    from yt_playlist.rec import group_viz
    total, processed = store.readiness.coverage()
    measured, predicted = store.readiness.vibe_evidence()
    history = store.readiness.journey_history()
    provider = enrichment.provider_configuration(store, {'lastfm': lastfm})['lastfm']
    configured = history['lastfm_config']
    ready = bool(provider['status'] == 'available' and total and history['lastfm_checked'] * 10 >= total * 9
                 and configured and tuple(configured) == (provider['status'], provider['fingerprint'])
                 and not store.enrichment_state.provider_refresh_pending('lastfm'))
    descriptions, pending = store.album_descriptions.summary()
    coverage = store.enrichment_reports.coverage_stats()
    head = group_viz.prepared(store) or {}
    modes = sum('generation' not in head or group.get('leaf', False) for group in head.get('groups', ()))
    milestones = growth_readiness.achievements(
        history['created_playlists'], len(store.rec_model.recent_liked_keys()), measured)
    store.onboarding_progress.record(now, facts={
        'total': total, 'processed': processed, 'measured': measured, 'predicted': predicted,
        'lastfm_config': configured, 'lastfm_done': history['lastfm_checked'], 'lastfm_ready': ready,
        'lastfm_available': provider['status'] == 'available', 'takeout': history['takeout'],
        'takeout_started': history['takeout_started'], 'takeout_imported': bool(history['takeout']),
        'has_starts': history['live_starts'], 'first_live_at': history['first_live_at'],
        'deep': deepseek.settings(store, now), 'descriptions': descriptions, 'descriptions_pending': pending,
        'genres': coverage['genre'], 'model_tracks': store.rec_model.rec_content_vectors_count(),
        'discoveries': store.rec_model.rec_discovered_content_vectors_count(), 'modes': modes,
        'modes_prepared': bool(modes), 'achievements': milestones,
        'achievements_done': all(item['complete'] for item in milestones), **arrival(store)})


def stories(store, now, cards):
    from yt_playlist.rec import story_rules
    groups = story_rules.story_groups(cards, taxonomy=story_rules.capture_taxonomy())
    ready = len(groups) >= 3 and all(any(card.get('songs') for card in group) for group in groups)
    store.onboarding_progress.record(now, facts={'recent_ready': ready})


def television(store, now, items):
    from collections import Counter
    from yt_playlist.repos.recommendation_work import TV_QUEUE_LIMIT
    unique = {item['video_id']: item for item in items}
    artists = Counter(item['source_artist'] for item in unique.values())
    store.onboarding_progress.record(now, facts={'tv_ready': sum(min(3, count) for count in artists.values()) >= TV_QUEUE_LIMIT})
