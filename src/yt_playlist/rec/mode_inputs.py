"""Prepare and publish shared candidate ranks for current groups and fallback serving."""

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass

import numpy as np

from yt_playlist.core.activity import WorkClosing, check_stopping
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.rec import (embedding_vectors as vectors, group_viz, home_vibe,
                             ppr, rec_params, surfaces, vibe_pools)
from yt_playlist.rec.mode_rules import _item_dict
from yt_playlist.repos import live_group_queries

CARD_SURFACES = ("wheelhouse", "explore", "comfort", "fresh")

# Small serving projections still guard their live settings while tolerating
# ongoing import, enrichment and playback. Full pool rounds publish captured
# inputs and do not use this dependency filter.
RANKING_CHURN_TABLES = frozenset({
    "recordings", "youtube_items", "track_sources", "library_memberships",
    "artists", "artist_aliases",
    "entry_artists", "track_artists", "playlists", "playlist_items", "playlist_provenance",
    "play_events", "player_events", "listening_observations",
    "play_event_calendar", "play_event_sources",
})


def _publish_typed_bundles(store, snapshot, payload, fresh, settings, now, *, checkpoint=None):
    """Stage immutable ranks, then publish the captured generation and its settings.

    The caller still owns the preparation snapshot. Its reader is released
    before staging. Source changes never discard the completed calculation.
    """
    with store.read_view() as previous:
        prepared = snapshot.store.recommendations.prepare_bundles(payload, fresh,
            external_key='bundle:' + uuid.uuid4().hex,
            input_revision=snapshot.store.prepared_content.serial(), created_at=now,
            previous=previous.recommendations)
    snapshot.release_reader()
    evidence = {**payload, 'all': {**payload.get('all', {}), 'fresh': fresh or payload.get('all', {}).get('fresh', ())}}
    return _DeferredBundles(prepared, snapshot, settings, now, evidence).publish(
        store, checkpoint=checkpoint)


@dataclass
class _DeferredBundles:
    prepared: object
    snapshot: object
    settings: dict
    now: float
    payload: dict

    def publish(self, store, *, checkpoint=None):
        if checkpoint is not None:
            checkpoint()
        build = store.recommendations.claim(self.prepared)
        if not store.recommendations.stage(self.prepared, build, checkpoint=checkpoint):
            return None
        selected = ({slot.surface for slot in self.prepared.slots}
                    | {output.surface for output in self.prepared.outputs})
        absent = sorted({'home', 'fresh', 'radio', *('vibe:' + preset for preset in home_vibe.PRESETS)} - selected)

        def publish():
            store.recommendations.publish(build, self.now, retire_surfaces=absent)
            store.settings.publish_values(self.settings)

        if not self.snapshot.publish_ordered(publish, validate_inputs=False):
            return None
        from yt_playlist.library.onboarding_evidence import ranked
        ranked(store, self.now, self.payload)
        return build.generation_id


def _calculate_bundles(store, now):
    """Publish shared ranks as well as the group-dependent PageRank prior."""
    from yt_playlist.library import mix_listening

    snapshot = store.rec_model.content_generation()
    head = group_viz.prepared(store)
    library = store.rec_query.library_keys()
    listening = mix_listening.read(store, now)
    pools = _rank_pools(store, now, max(len(library), int(rec_params.get_param(store, 'modes_pool_limit'))),
                        listening=listening)
    payload = unmodeled_bundles(pools)
    if not payload and not library:
        return {}, []
    if not payload:
        payload = {'all': {lane: [] for lane in pools}, '_meta': {
            'full_pools': True, 'unmodeled': True, 'comfort_pool': 0}}
    _vibe_year_candidates(store, library, payload)
    radio_keys = sorted(library | store.discovery.discovered_track_keys())
    if radio_keys:
        payload['_radio'] = {'generation': snapshot['generation'],
                             'space': vectors.content_space_id(store, snapshot=snapshot),
                             'members': {'all': radio_keys}}
    if head:
        _group_prior(store, now, head, payload)
    if not any(payload['all'].values()) and '_radio' not in payload:
        return {}, []
    vibe_pools.prepare(store, payload, now)
    payload['all'].pop('temporal', None)
    return payload, payload['all']['fresh']


def _vibe_year_candidates(store, library, payload):
    years = store.modes.years_for(library)
    dated = sorted(year for year in years.values() if year)
    cuts = [int(value) for value in np.percentile(dated, [33, 66])] if len(dated) >= 30 else None
    payload['_meta']['year_cuts'] = cuts
    if cuts:
        lanes = payload['all']
        dated = {item['key']: item for item in lanes['explore'] if years.get(item['key'])}
        wheelhouse = {item['key']: item for item in lanes['wheelhouse'] if years.get(item['key'])}
        ordered = {**wheelhouse, **{key: dated[key] for key in sorted(dated)}}
        genres = store.modes.genres_for(ordered)
        lanes['temporal'] = [{**item, 'year': years[key], 'genre': genres.get(key) or '',
                             'score': None, 'reason': '', 'lane': 'temporal'} for key, item in ordered.items()]


def _group_prior(store, now, head, payload):
    members = {group['group_id']: [] for group in head['groups']}
    partition = live_group_queries.member_keys(store.conn)
    for key, group_key in partition.items():
        check_stopping()
        if group_key in members:
            members[group_key].append(key)
    if not any(members.values()):
        return
    payload['_meta']['unmodeled'] = False
    # PPR is optional; acquisition failure retains cosine serving and cancellation propagates.
    params = {name: rec_params.get_param(store, name) for name in
              ('ppr_alpha', 'ppr_iters', 'ppr_tol', 'ppr_rank_depth')}
    try:
        with work_span('rec: pool PPR', level=logging.DEBUG):
            rankings = ppr.rankings_from_members(members, ppr.build_transition(store),
                alpha=params['ppr_alpha'], iters=int(params['ppr_iters']), tol=params['ppr_tol'],
                depth=int(params['ppr_rank_depth']))
        payload['_ppr'], payload['_meta']['ppr_policy'] = ppr_report(members, rankings, params, now)
    except WorkClosing:
        raise
    except Exception:
        logging.getLogger(__name__).debug('Group PageRank unavailable', exc_info=True)
        payload['_ppr'] = {}


def unmodeled_bundles(pools):
    all_pools = {name: [_item_dict(it) for it in pool if it.video_id or getattr(it, 'local_id', None)]
                 for name, pool in pools.items()}
    return ({'all': all_pools, '_meta': {'full_pools': True, 'unmodeled': True,
             'comfort_pool': len(pools['comfort'])}} if any(all_pools.values()) else {})


def ppr_report(mode_ids, rankings, params, now):
    values = {str(mid): rankings.get(mid, []) for mid in mode_ids}
    return values, {'algorithm': 'basket-ppr-v1', 'built_at': now, 'params': params,
        'ranking_fingerprint': hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()}


def _rank_pools(store, now, limit, *, listening=None):
    if listening is None:
        from yt_playlist.library import mix_listening
        listening = mix_listening.read(store, now)
    pools = {}
    for name, prepare, depth in (
            ("wheelhouse", surfaces.for_you, limit),
            ("explore", surfaces.explore_for_you, limit),
            ("comfort", surfaces.comfort_listening, limit),
            ("fresh", surfaces.cold_candidates, None)):
        with work_span("rec: pool " + name, level=logging.DEBUG):
            options = {} if name == 'comfort' else {'mix_listening': listening}
            pools[name] = prepare(store, now, limit=depth, **options)
    return pools
