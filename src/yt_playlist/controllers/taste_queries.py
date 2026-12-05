"""Lazy Taste queries. Feature readings own their capture; composition supplies repositories."""
from datetime import datetime, timezone

from yt_playlist.controllers.taste import COMPARISON_SETTING, baseline_rows, comparison_rows
from yt_playlist.rec import rec_params
from yt_playlist.util import genre_catalog


def _family_label(family, labels):
    # Keep the saved family key for actions; only the visible name is translated.
    return labels.get(family) or family.removeprefix('other:').replace('-', ' ').strip().title()


class TasteQueries:
    PANELS = frozenset({'overview', 'groups', 'profile', 'vibes', 'generated', 'learning', 'patterns', 'health',
                        'feedback', 'settings'})

    def __init__(self, model, tracks, discovery, proposals, modes, evidence, history, settings,
                 *, coverage, readings, parameter, breadth, ranked, tuning):
        self.model, self.tracks, self.discovery, self.proposals = model, tracks, discovery, proposals
        self.modes, self.evidence, self.history, self.settings = modes, evidence, history, settings
        self.readings, self.parameter, self.breadth = readings, parameter, breadth
        self.ranked, self.tuning = ranked, tuning
        self.coverage = coverage

    def controls(self, now, groups):
        return {'values': {spec.name: self.parameter(spec.name) for spec in rec_params.PARAMS
                           if spec.group in groups or spec.name in rec_params.SEMANTIC_PARAMS},
                'adaptive': bool(self.readings.groups_published()), 'tuning': self.tuning(now)}

    def model_status(self):
        summary = self.coverage.scope_coverage(with_unmodeled_keys=True)
        library = summary['library']
        missing = summary['unmodeled_keys']
        eligible = self.evidence.eligible_keys()
        baskets = self.evidence.rec_baskets()
        grouped = {key for basket in baskets for key in basket}
        reasons = {'excluded': len(missing - eligible),
                   'no_group': len((missing & eligible) - grouped),
                   'awaiting_model': len(missing & grouped)}
        total = library['total']
        built_at = summary.get('model_built_at')
        built = datetime.fromtimestamp(built_at, timezone.utc) if built_at is not None else None
        return {**self.readings.engine(), 'content_maintenance': self.readings.maintenance(),
                'vectors': library['modeled'], 'tracks_total': total, 'tagged': library['genre'],
                'coverage': library['genre'] / total if total else 0.,
                'unmodeled': total - library['modeled'], 'model_gap': reasons,
                'model_built_at_iso': built.isoformat() if built else None,
                'model_built_at_label': built.strftime('%b %d, %Y at %H:%M UTC') if built else None,
                'baskets': len(baskets)}

    def feedback(self):
        bans = self.model.list_dislikes()
        keys = [row['item_key'] for row in bans]
        metadata = self.tracks.tracks_by_keys(keys)
        metadata.update(self.discovery.discovered_tracks_by_keys([key for key in keys if key not in metadata]))
        tracks = []
        for row in bans:
            title, _, artist = row['item_key'].partition('|')
            tracks.append({'title': title or 'Unknown track', 'artist': artist or 'Unknown artist',
                'album': '', 'thumbnail': None, 'video_id': None, **metadata.get(row['item_key'], {}),
                'key': row['item_key'], 'until': row['until']})
        return {'feedback': {kind: count for kind, count in self.model.feedback_summary().items()
                             if not kind.endswith('_grad')}, 'bans': tracks,
                'album_feedback': self.readings.album_feedback()}

    def recommendations(self, now):
        baseline = self.model.baseline_weights(now, self.parameter('weight_revert_halflife_d'))
        session = self.model.get_session_weights(now)
        shares = self.breadth()['families']
        labels = genre_catalog.family_labels()
        families = dict.fromkeys([*shares, *(axis[6:] for axis in baseline if axis.startswith('genre:')
                                             and baseline[axis] == 0.)])
        return {'genres': [{**genre_preference(family, baseline, session),
                            'label': _family_label(family, labels), 'share': shares.get(family)}
                           for family in sorted(families, key=lambda family: -shares.get(family, 0.))],
                'controls': self.controls(now, ('discovery',))}

    def genre_preference(self, family, now):
        baseline = self.model.baseline_weights(now, self.parameter('weight_revert_halflife_d'))
        return {**genre_preference(family, baseline, self.model.get_session_weights(now)),
                'label': _family_label(family, genre_catalog.family_labels())}

    def grouping(self):
        result = {'grouping': self.readings.group_view(), 'group_progress': self.readings.group_progress()}
        if result['grouping'] is not None:
            result['grouping'] = {**result['grouping'], 'groups': [
                group for group in result['grouping']['groups'] if group['size'] > 0]}
        groups = sorted((result['grouping'] or {}).get('groups', ()),
                        key=lambda group: (-group['size'], group['name']))
        total = sum(group['size'] for group in groups)
        result['library_groups'] = [
            {'mode_id': group['group_id'], 'label': group['name'],
             'share': group['size'] / total, 'color_idx': index}
            for index, group in enumerate(groups)]
        return result

    def maintenance(self):
        return {'content_maintenance': self.readings.maintenance()}

    def recent_sound(self, now):
        return {'tilt': self.readings.recent_sound(now)}

    def listening_effects(self, now):
        return {'listening_layers': self.readings.listening_layers(now, include_effects=True)}

    def facet_evidence(self, facet, through):
        return self.readings.facet_evidence(facet, through)

    def playlist_influence(self):
        return {'influence': self.readings.playlist_influence()}

    def preview(self, now):
        return {'items': self.readings.sample(now, limit=8),
                'lane_labels': {name: label for name, label, _ in rec_params.LANES}}

    def recall(self, now, *, failed=False):
        return {**self.readings.health(now, failed=failed),
                'grad_counts': self.readings.graduation_counts(),
                'served': self.readings.scorecard(now - 30 * 86400, now)}

    def selection(self, now, *, limit=6):
        return {'selection': self.readings.selection(now, limit=limit),
                'autotune_result': self.readings.autotune()}

    def vibe_fit(self):
        return self.readings.vibe_training()

    def panel(self, panel, now):
        if panel == 'overview':
            library = self.coverage.scope_coverage()['library']
            total = library['total']
            choices = self.readings.mix_choices(now)
            profiles = {row['mode_id']: row['profile'] for row in choices['rows']}
            return {'viz': self.readings.overview(now, profiles=profiles), 'generation': {'choices': choices},
                    'vectors': library['modeled'],
                    'tracks_total': total, 'tagged': library['genre'],
                    'coverage': library['genre'] / total if total else 0.}
        if panel == 'groups':
            return self.grouping()
        if panel == 'profile':
            modes = []
            if not self.readings.groups_published():
                rows = self.modes.list_modes(active_only=True)
                metadata = self.tracks.tracks_by_keys([key for mode in rows for key in mode['rep_keys']])
                modes = [{'label': row['label'], 'size': row['size'], 'fresh': now - row['first_seen'] < 2 * 86400,
                          'tracks': [metadata[key] for key in row['rep_keys'] if key in metadata]} for row in rows]
            return {'viz': self.readings.transparency(now), 'modes': modes,
                    'liked_landscape': self.readings.liked_landscape(now),
                    'eclecticism': self.readings.eclecticism(now)}
        if panel == 'vibes':
            return {'vibe_training': self.vibe_fit(), 'vibe_accuracy': self.readings.vibe_accuracy()}
        if panel == 'generated':
            return {'listening_choices': self.proposals.get_proposals('listening_choices'),
                    'generation': self.readings.generated_playlists(now)}
        if panel == 'settings':
            return {**self.recommendations(now), 'viz': self.readings.source_weights(now),
                    'learning_controls': self.controls(now, ('transient', 'graduation')),
                    'lane_min': rec_params.LANE_MIN, 'lane_max': rec_params.LANE_MAX,
                    'lane_default': rec_params.LANE_DEFAULT, 'lane_step': .05}
        if panel == 'learning':
            return {'learning': self.readings.learning(now), 'listening_layers': self.readings.listening_layers(now)}
        if panel == 'patterns':
            return {'listening_patterns': self.readings.listening_patterns(now)}
        if panel == 'health':
            return {**self.model_status(), **self.selection(now), 'spotify_history': self.history.spotify_history_stats()}
        if panel == 'feedback':
            return self.feedback()
        raise KeyError(panel)

    def comparison(self, now):
        baseline = baseline_rows(self.settings.get_setting(COMPARISON_SETTING))
        if baseline is None:
            return {'comparison': None}
        current = self.ranked(now, [row['key'] for row in baseline])
        weights = self.model.get_weights(now=now, revert_halflife_d=self.parameter('weight_revert_halflife_d'))
        return {'comparison': comparison_rows(baseline, current, weights), 'comparison_limit': 24,
                'lane_labels': {name: label for name, label, _ in rec_params.LANES}}


def genre_preference(family, baseline, session):
    axis = f'genre:{family}'
    learned = baseline.get(axis, 1.)
    effective = session.get(axis, learned)
    excluded = learned == 0. or effective == 0.
    choice = 'usual'
    if not excluded:
        if effective < learned - .001:
            choice = 'less'
        elif effective > learned + .001:
            choice = 'more'
    return {'family': family, 'choice': choice, 'excluded': excluded, 'saved_exclusion': learned == 0.}
