"""Capture named Taste inputs before computing neutral display models."""
import time

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.rec import taste_display as display


_FEEDBACK_LABELS = {'more': 'More feedback', 'less': 'Less feedback',
                    'dismiss': 'Dismiss feedback', 'not_now': 'Not now feedback'}


def _group_names(preview):
    return {group['group_id']: group['name'] for group in (preview or {}).get('groups', ()) if group.get('name')}


class TasteReadings:
    def __init__(self, *, queries, analysis, parameter, configuration):
        self.q, self.a, self.parameter, self.configuration = queries, analysis, parameter, configuration

    def mix_choices(self, now=None):
        # Recorded actions are facts, independent of group versions, learning
        # windows, descriptor mapping, and whether a model summary is ready.
        recorded = self.q.proposals.get_proposals('listening_choices') or {}
        formats = recorded.get('formats', {})
        selections = ({format: formats.get(format, {}).get('choices', 0) for format in ('mixes', 'radio')}
                      if 'formats' in recorded else None)
        patterns = recorded.get('patterns')
        if preview := self.a.group_prepared():
            return {**self.a.group_choices(time.time() if now is None else now, preview),
                    'selections': selections, 'patterns': patterns}
        evidence = self.a.choice_evidence(now)
        profiles = self.a.mode_profiles()
        rows = {r['mode_id']: {**r, 'profile': profiles[r['mode_id']]} for r in evidence['rows']}
        contrast = evidence['contrast']
        return {**evidence, 'selections': selections, 'patterns': patterns, 'rows': list(rows.values()),
            'strongest': [rows[r['mode_id']] for r in evidence['strongest']],
            'contrast': ({**contrast,
                'favored': [rows[r['mode_id']] for r in contrast['favored']],
                'less_supported': [rows[r['mode_id']] for r in contrast['less_supported']]}
                if contrast is not None else None)}

    def _stored_examples(self, now):
        head = self.q.recommendations.head('home')
        examples = dict.fromkeys(('wheelhouse', 'explore', 'fresh', 'comfort'))
        if head is None:
            return examples
        muted = self.q.model.muted_artists()
        for source in examples:
            after = -1
            while True:
                check_cancellable_work()
                page = self.q.recommendations.candidate_page('home', 'all', source,
                    generation=head['id'], after=after, limit=128)
                blocked = self.a.home_exclusions([t['key'] for t in page['tracks']], now)
                example = next((t for t in page['tracks'] if t['key'] not in blocked and t.get('artist') not in muted), None)
                if example is not None:
                    examples[source] = example
                after = page['after']
                if example is not None or page['exhausted']:
                    break
        return examples

    def generated_playlists(self, now):
        return {'choices': self.mix_choices(now), 'examples': self._stored_examples(now),
            'taste_rank_ready': bool(self.a.playlist_taste()),
            'catalog_content_percent': self.configuration.catalog_content_percent,
            **{key: self.parameter(name) for key, name in (
                ('comfort_min_plays', 'comfort_min_plays'), ('comfort_recency_days', 'comfort_recency_full_days'),
                ('artist_cap', 'modes_artist_cap'), ('album_cap', 'modes_album_cap'), ('fresh_artist_cap', 'fresh_artist_cap'))}}

    def source_weights(self, now, *, baseline=None, records=None, session=None):
        half = self.parameter('weight_revert_halflife_d')
        if records is None:
            records = self.q.model.weight_records()
        if session is None:
            session = self.q.model.get_session_weights(now)
        if baseline is None:
            weights = self.q.model.get_weights(now=now, revert_halflife_d=half)
        else:
            weights = {**baseline, **{axis: value for axis, value in session.items()
                                      if baseline.get(axis) != 0.}}
        return display.source_weights(weights, records, now, halflife=half,
            lane_definitions=self.configuration.lanes, lane_default=self.configuration.lane_default,
            session=session)

    def overview(self, now, profiles=None):
        breadth = self.a.breadth()
        if preview := self.a.group_prepared():
            grouped = self.a.group_layers(now, preview, observed=True)
            shares = {s['mode_id']: s['share'] for s in grouped['session']['segments']}
            n, modes = grouped['session']['n'], grouped['modes']
            current = modes
        else:
            shares, n, current, modes = {}, 0, [], []
        week = now - 7 * 86400
        return display.overview(breadth, modes=modes, shares=shares, n=n, current_modes=current, profiles=profiles,
            coverage=self.a.today_coverage(now),
            changes=self.q.signals.recent_graduations(limit=None, since=week, until=now), group_names=_group_names(preview))

    def _artist_shares(self, top=12):
        return self.q.charts.top_artist_shares(limit=top)

    def mode_layers(self, now):
        preview = self.a.group_prepared() or {'generation': None, 'groups': []}
        return self.a.group_layers(now, preview, observed=True)

    def listening_windows(self, now, *, include_effects=False):
        reading = self.a.listening_windows(now, self.a.group_prepared(), include_effects=include_effects)
        keys = set()
        for window in ('now', 'session'):
            facts = reading[window]
            keys.update(row['key'] for row in facts['songs'])
            keys.update(key for row in facts['mixes']['rows'] for key in row['keys'])
            keys.update(row['key'] for direction in ('up', 'down') for row in facts['moves'][direction])
        metadata = self.q.query.tracks_by_keys(sorted(keys), include_local=True) if keys else {}
        reading['tracks'] = {key: {'title': key.partition('|')[0], 'artist': key.partition('|')[2],
                                  **metadata.get(key, {})} for key in keys}
        return reading

    def _recent_inputs(self, now):
        half = {source: self.parameter(source + '_halflife_d') for source in ('mood', 'play', 'like', 'skip')}
        weights = {source: self.parameter(source + '_transient_w') for source in ('play', 'like', 'skip')}
        weights['mood'] = 1.
        mood, plays, likes, skips = self.a.recent_sources(now)
        return dict(mood_events=mood, plays=plays, likes=likes, skips=skips, half=half, weights=weights)

    def _sources(self, now):
        return display._sources(now, **self._recent_inputs(now))

    def _track_labels(self, keys):
        metadata = self.q.query.tracks_by_keys(keys) if keys else {}
        return {key: {"title": key.partition("|")[0], "artist": key.partition("|")[2],
                      **metadata.get(key, {})} for key in keys}

    def _recent_activity(self, now):
        activity = display.recent_activity(now, **self._recent_inputs(now),
            horizon=self.parameter('recent_horizon_days'))
        activity['tracks'] = self._track_labels(list(dict.fromkeys(
            key for event in activity['events'] for key in event['keys'])))
        activity['steering'] = sorted(self.a.recent_steering(now), key=lambda event: event['at'], reverse=True)
        return activity

    def learning_progress(self, now):
        published = self.q.proposals.get_proposals(PERMANENT_SURFACE) or None
        entries = self.q.signals.theme_rows() if published is None else [
            {'facet': axis, **reading, 'score': reading['support']} for axis, reading in published['facets'].items()]
        changes = self.q.signals.recent_graduations()
        has_group_evidence = (any(row['facet'].startswith('group:') for row in entries)
                              or any(row['axis'].startswith('group:') for row in changes))
        progress = display.learning_progress(threshold=self.parameter('theme_threshold'), entries=entries,
            choices=self.q.modes.choice_learning_rows(), weight_sources=self.source_weights(now),
            changes=changes, dated=published is not None,
            group_names=_group_names(self.a.group_prepared()) if has_group_evidence else None)
        scoped = (published or {}).get('playlist_feedback', {})
        playlists = {p.playlist_scope_id: p for p in self.q.playlists.get_playlists()} if scoped else {}
        playlist_feedback = [{'playlist': playlists[scope], 'axes': row['facets'], 'evidence': row['evidence']}
                             for scope, row in scoped.items() if scope in playlists]
        return {**progress, **self._recent_activity(now),
                'playlist_feedback': playlist_feedback,
                'evidence_through': published['through'] if published and 'evidence' in published else None}

    def facet_evidence(self, facet, through):
        published = self.q.proposals.get_proposals(PERMANENT_SURFACE) or {}
        events = published.get('evidence', {}).get(facet) if published.get('through') == through else None
        tracks = self._track_labels(list(dict.fromkeys(event['key'] for event in events or [] if 'key' in event)))
        return {'events': events, 'tracks': tracks}

    def model_transparency(self, now):
        half = self.parameter('weight_revert_halflife_d')
        records = self.q.model.weight_records()
        baseline = (self.q.model.baseline_weights(now=now, revert_halflife_d=half, records=records)
                    if hasattr(self.q.model, 'baseline_weights') else None)
        session = self.q.model.get_session_weights(now)
        sources = self.source_weights(now, baseline=baseline, records=records, session=session)
        published = self.q.proposals.get_proposals(PERMANENT_SURFACE) or None
        breakdown = (self.a.facet_breakdown(now, weights=baseline, session=session)
                     if baseline is not None else self.a.facet_breakdown(now))
        return display.model_transparency(sources=sources, **breakdown,
            theme={r['facet']: r['score'] for r in self.q.signals.theme_rows()},
            support=None if published is None else published['facets'],
            graduation_threshold=self.parameter('theme_threshold'), bd=self.a.breadth(), era_shares=self.a.era_shares(),
            artist_shares=self._artist_shares(), modes=self.mode_layers(now), activity_sources=self._sources(now))

    def engine_panel(self):
        return display.engine_panel(self.q.model.rec_vectors_count(), self.q.settings.get_setting('rec_dim'),
            self.q.settings.get_setting('rec_embed_method'), default_dimension=self.configuration.training_dim)

    def playlist_influence_panel(self, top=8):
        taste = self.a.playlist_taste()
        genres, axes = {}, {}
        stats = self.q.charts.get_playlist_listen_stats() if taste else {}
        if taste:
            order = sorted((i for i, w in enumerate(taste.weights) if w > 0),
                           key=lambda i: (-float(taste.weights[i]), taste.titles[i].casefold()))
            for i in order[:top]:
                pid = taste.pids[i] if i < len(taste.pids) else None
                genres[pid] = self.q.query.playlist_track_genres(pid) if pid is not None else []
                axes[pid] = self.a.axes(genres[pid])
        return display.playlist_influence_panel(taste, stats, genres, axes, top)

    def centroid_tilt_panel(self, now, top=6):
        keys, matrix, index = self.a.vectors()
        sources = self.a.recent_sources(now)
        feedback = self.a.recent_feedback(now)
        sound_events, plays, likes, skips = sources
        recent_activity = {'played': {key for key, _ in plays}, 'liked': {key for key, _ in likes},
                           'skipped': {key for key, _ in skips}}
        for row in feedback:
            recent_activity.setdefault(_FEEDBACK_LABELS[row['kind']], set()).add(row['item_key'])
        for _, direction, tracks in sound_events:
            if direction:
                label = 'More like this request' if direction > 0 else 'Less like this request'
                recent_activity.setdefault(label, set()).update(tracks)
        activity = {'session': {'played': set(self.a.today_plays(now))}, 'transient': recent_activity}
        tilts = {'session': None, 'transient': None}
        genres, axes = {}, {}
        if matrix is not None:
            tilts = {'session': self.a.session_tilt(now, matrix, index),
                     'transient': self.a.transient_tilt(now, matrix, index, sources, feedback)}
        activity_keys = set().union(*(tracks for period in activity.values() for tracks in period.values()))
        if activity_keys:
            genres = self.q.query.track_genres(list(dict.fromkeys([*keys, *activity_keys])))
            axes = self.a.axes(genres.values())
        return display.centroid_tilt_panel(matrix, index, tilts=tilts, genres=genres, genre_axes=axes,
            family_labels=self.a.family_labels() if genres else {}, activity=activity,
            horizon_days=self.parameter('recent_horizon_days'), top=top)
