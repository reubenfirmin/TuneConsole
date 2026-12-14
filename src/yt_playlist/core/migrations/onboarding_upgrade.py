"""Read the former live readiness projection once during the installed upgrade.

Only the migration imports this reader. Normal requests consume saved progress.
"""
import json
from contextlib import contextmanager

from yt_playlist.core.onboarding_progress import MAIN_PATH
from .onboarding_unlocks import timeline
from .onboarding_upgrade_outputs import setup_completed
from . import onboarding_upgrade_readiness as readiness
from yt_playlist.repos.recommendation_impressions import STORY_VIEW_COOLDOWN_S

GRACE_SECONDS = 3 * 86400


def prior_story_unlock_at(views, now, *, first_live_at=None):
    """Preserve the former completion clock during the one-time cutover."""
    if first_live_at is not None and now - first_live_at < GRACE_SECONDS:
        return now
    evidence = [view['last_shown'] - (STORY_VIEW_COOLDOWN_S if view['views'] > 1 else 0)
                for view in views.values()
                if view['last_shown'] is not None and 0 < view['last_shown'] <= now]
    return min([max(1, now - GRACE_SECONDS), *evidence])


@contextmanager
def _prior_exposures(reader):
    """The onboarding change runs before the exposure table exists."""
    ledger = reader.rec_ledger
    cards = json.loads(reader.settings.get_setting('recommendation_impression_counts:card') or '{}')
    stories = json.loads(reader.settings.get_setting('recommendation_impression_counts:into_recently') or '{}')
    ledger.card_views = lambda card: cards.get(card, (0, None))[0]
    ledger.story_views = lambda: {key: {'views': count, 'last_shown': at}
                                  for key, (count, at) in stories.items()}
    try:
        yield
    finally:
        del ledger.card_views, ledger.story_views


def capture(store, now, inputs):
    with inputs.natural(), store.read_view(preparation=True, seconds=None) as reader, _prior_exposures(reader):
        # Onboarding predates the switch to a single current list. Project
        # its selected pools only for the lifetime of this migration reader.
        reader.conn.execute('PRAGMA query_only=OFF')
        try:
            reader.conn.execute("""CREATE TEMP VIEW recommendation_pools AS
                SELECT p.id,m.purpose AS pool_key,p.purpose,p.eligible_count,m.surface,m.mode_key,
                       g.year_low,g.year_high
                FROM main.recommendation_pools p JOIN recommendation_surface_pools m ON m.pool_id=p.id
                JOIN recommendation_generation_surfaces h USING(generation_id,surface)
                JOIN recommendation_generations g ON g.id=m.generation_id WHERE h.selected=1""")
            if not reader.conn.execute(
                "SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name='paid_description_access'"
            ).fetchone():
                reader.conn.execute("""CREATE TEMP VIEW paid_description_access AS
                    SELECT substr(access.key,1,instr(access.key,':')-1) AS scope,
                           substr(access.key,instr(access.key,':')+1) AS credential,
                           json_extract(access.value,'$.status') AS status,
                           json_extract(access.value,'$.retry_at') AS retry_at,
                           json_extract(access.value,'$.updated_at') AS updated_at,
                           json_extract(access.value,'$.evidence_filename') AS evidence_filename,
                           json_extract(access.value,'$.evidence_digest') AS evidence_digest
                    FROM main.enrichment_provider_config AS config, json_each(config.description_access) AS access
                    WHERE config.provider='deepseek' AND instr(access.key,':')>1""")
            if (
                reader.conn.execute(
                    "SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name='taste_groups'"
                ).fetchone()
                and not reader.conn.execute(
                    "SELECT 1 FROM pragma_table_info('taste_groups') WHERE name='name'"
                ).fetchone()
            ):
                reader.conn.execute("""CREATE TEMP VIEW taste_groups AS
                    SELECT id,external_key,created_at,
                           current_definition->>'name' AS name,
                           current_definition->>'display' AS display
                    FROM main.taste_groups""")
            if (
                reader.conn.execute(
                    "SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name='recommendation_candidates'"
                ).fetchone()
                and not reader.conn.execute(
                    "SELECT 1 FROM pragma_table_info('recommendation_candidates') WHERE name='order_key'"
                ).fetchone()
            ):
                reader.conn.execute("""CREATE TEMP VIEW recommendation_candidates AS
                    SELECT pool_id,recording_id,raw_key,CAST(rank AS REAL) AS order_key,
                           score,intensity_band,genre_key,NULL AS reason,NULL AS lane,NULL AS evaluated_at
                    FROM main.recommendation_candidates""")
        finally:
            reader.conn.execute('PRAGMA query_only=ON')
        if reader.conn.execute(
            "SELECT 1 FROM pragma_table_info('recordings') WHERE name='first_enriched_at'"
        ).fetchone():
            total, processed = reader.readiness.coverage()
        else:
            from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL
            from yt_playlist.repos.enrichment_sql import pending_coverage
            total, processed = tuple(
                reader.conn.execute(
                    f'WITH scope AS ({LIBRARY_RECORDINGS_SQL}) '
                    "SELECT COUNT(*),COALESCE(SUM(r.enrichment_run_history<>'[]' AND NOT "
                    + pending_coverage('r.id')
                    + '),0) FROM scope s JOIN recordings r ON r.id=s.recording_id'
                ).fetchone()
            )
        imported = reader.settings.get_setting('last_sync_at') is not None
        mixes = inputs.mixes_ready(reader, now)
        albums = inputs.albums(reader, now)
        try:
            radio = json.loads(reader.settings.get_setting('radio_seed_offer') or '{}')
        except (ValueError, TypeError):
            radio = {}
        seeds = inputs.eligible_seeds(reader, radio.get('tracks') or radio.get('seeds') or [], now, automatic=True)
        menu = radio.get('offer_id') or radio.get('menu_id')
        format_usage = reader.rec_proposals.choice_usage()
        usage = format_usage.get('episodes') or {}
        radio_ready = bool(menu and len({item['key'] for item in seeds}) >= readiness.MIN_RADIO_SEEDS
                           and (usage.get('radio') or total and processed * 10 >= total * 9))
        history = reader.readiness.journey_history()
        has_collection = bool(reader.readiness.playable_owned(exclude_generated=True)
                              or reader.collection.get_saved_albums())
        first_ready = bool(reader.readiness.playable_owned() or inputs.starter_album(reader)
                           or inputs.first_set(reader, now))
        collections = inputs.collections(reader, None, now)
        groups = inputs.story_groups(reader, now)
        recent_ready = (len(groups) >= readiness.MIN_STORY_GROUPS
                        and all(any(card.get('songs') for card in group) for group in groups))
        current_lastfm = inputs.lastfm_configuration(reader)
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
            has_artist_picks=len(reader.discovery.starter_artists()) >= inputs.MIN_ARTISTS,
            first_ready=first_ready, foundation_ready=inputs.foundation(reader, now),
            discover_ready=readiness.discover(collections), revisit_ready=readiness.revisit(collections),
            recent_ready=recent_ready, tv_ready=inputs.tv_ready(reader, now),
            tv_used=inputs.draw_number(reader) > 0, takeout=history['takeout'], takeout_started=history['takeout_started'],
            lastfm_config=lastfm_config, lastfm_available=lastfm_available, lastfm_done=lastfm_done,
            lastfm_ready=lastfm_ready, measured=measured, predicted=predicted,
            vibes_ready=bool(measured + predicted and mixes and inputs.vibes(reader, now)),
            deep=inputs.description_settings(reader, now), descriptions=descriptions, descriptions_pending=pending,
            home_choice=home_choice, explicit_home=home_choice in {*inputs.PANELS, 'both', 'auto'},
            achievements=achievements, achievements_done=all(item['complete'] for item in achievements),
            first_live_at=history['first_live_at'],
            takeout_imported=bool(history['takeout'] or reader.settings.get_setting('takeout_imported_at')))
        state = inputs.journey(now=now, **facts)
        facts.update(inputs.arrival(reader))
        coverage = reader.enrichment_reports.coverage_stats()
        head = inputs.prepared(reader) or {}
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
            setup_complete=setup_completed(reader, inputs.opportunity), complete_at=since)
