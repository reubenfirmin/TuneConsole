"""Recommendation publication workflows and current-catalog projections."""
from collections import OrderedDict, defaultdict
from contextlib import contextmanager

from yt_playlist.core import artist_policy, clicked_pool_policy
from yt_playlist.core.worker_coordinator import finalizer


class RecommendationPublications:
    def __init__(self, repository, query, discovery):
        self.repository = repository
        self.query = query
        self.discovery = discovery
        self._facts_cache = None

    @contextmanager
    def planning_read(self):
        """Share current catalog facts only for this private planning reader."""
        previous = self._facts_cache
        self._facts_cache = OrderedDict()
        try:
            yield
        finally:
            self._facts_cache = previous

    def put_clicked_pool(self, surface, raw, at):
        value = clicked_pool_policy.decode(surface, raw)
        return self.save_clicked_pool(surface, value, at)

    @finalizer
    def save_clicked_pool(self, surface, value, at):
        clicked_pool_policy.validate(surface, value)
        return self.repository.save_clicked_pool(value['parameters'], value['tracks'], at)

    @finalizer
    def clear_surface(self, surface):
        return self.repository.clear_surface(surface)

    @finalizer
    def save_vibe_index(self, encoded):
        return self.repository.save_vibe_index(encoded)

    @finalizer
    def apply_ranking_batch(self, placements, progress, now, cuts=None):
        return self.repository.apply_ranking_batch(placements, progress, now, cuts)

    @finalizer
    def update_group_ranking(self, group, keys, now):
        return self.repository.update_group_ranking(group, keys, now)

    def clicked_pool_present(self, surface):
        return self.repository.clicked_pool_header(surface) is not None

    def clicked_pool(self, surface):
        header = self.repository.clicked_pool_header(surface)
        if header is None:
            return None
        parameters = header
        tracks, cursor = [], -1
        while True:
            page = self.candidate_page(surface, 'all', parameters['lane'],
                                       after=cursor, limit=512)
            tracks.extend(page['tracks'])
            if page['exhausted']:
                return {'parameters': parameters, 'tracks': tracks}
            cursor = page['after']

    def available(self, surface):
        return self.repository.available(surface)

    def radio_group_pools_ready(self):
        return self.repository.radio_group_pools_ready()

    def pool(self, surface, mode_key, purpose, **options):
        return self.repository.pool(surface, mode_key, purpose, **options)

    @finalizer
    def revise_rankings(self, surface, mode_key, purpose, changes, *, evaluated_at):
        """Commit one completed batch without preparing a new bundle."""
        return self.repository.revise_rankings(surface, mode_key, purpose, changes, evaluated_at=evaluated_at)

    def page(self, surface, mode_key, purpose, **options):
        return self.repository.page(surface, mode_key, purpose, **options)

    def complete_ranks(self, slots, *, group_key=None, after=-1,
                       include_metadata=False, fresh_start=None, vibe=None, scored_only=False,
                       per_pool_limit=None):
        options = dict(after=after, include_metadata=include_metadata)
        if group_key is not None:
            options['group_key'] = group_key
        if fresh_start is not None:
            options['fresh_start'] = fresh_start
        if per_pool_limit is not None:
            options['per_pool_limit'] = per_pool_limit
        if vibe:
            options['vibe'] = (vibe,)
            options['scored_only'] = scored_only
        return self.repository.complete_rank_rows(slots, **options)

    def complete_candidates(self, slots, *, group_key=None, after=-1):
        options = {'after': after}
        if group_key is not None:
            options['group_key'] = group_key
        rows = self.complete_ranks(slots, **options)
        sources = defaultdict(list)
        for row in rows:
            surface = slots[row['slot']][0]
            sources[surface, row['mode_key'], row['purpose']].append(row)
        facts = self._candidate_facts(list(dict.fromkeys(row['key'] for row in rows))) if rows else {}
        tracks = {}
        for source, ranked in sources.items():
            _, _, purpose = source
            tracks[source] = [self._ranked_track(facts[row['key']], row, row['pool_id'], purpose, {})
                              for row in ranked if facts[row['key']] is not None]
        return tracks, rows[-1]['rank'] if rows else after

    def mix_candidates(self, library_slots, fresh_slots, *, vibe=None, scored_only=False):
        """Capture the published ranks and current selection facts for one Mix Tape batch."""
        library_slots, fresh_slots = tuple(library_slots), tuple(fresh_slots)
        slots = library_slots + fresh_slots
        ranks, facts = self.complete_ranks(
            slots, include_metadata=True, fresh_start=len(library_slots) if fresh_slots else None, vibe=vibe,
            scored_only=scored_only)
        self._prepare_mix_facts(facts)
        return MixCandidates(self.repository, dict(zip(slots, ranks, strict=True)), facts)

    def group_mix_facts(self, slots, group_key):
        ranks, facts = self.repository.group_mix_rows(slots, group_key)
        self._prepare_mix_facts(facts)
        return {slot: [facts[row[-1]] for row in rows] for slot, rows in zip(slots, ranks, strict=True)}

    def selected_group_tracks(self, slot, tracks):
        """Attach full pool positions after artist caps, borrowing and rotation."""
        rows = self.repository.selected_group_rows(slot, [track['recording_id'] for track in tracks])
        selected = []
        for track in tracks:
            row = rows[track['recording_id']]
            item = _track_at_rank(track, track['key'], row['recording_id'], row['rank'], row['score'],
                                  row['pool_id'], slot[2], {})
            item['_mix_selection'] = slot[0]
            selected.append(item)
        return selected

    def _prepare_mix_facts(self, facts):
        artist_tokens = {}

        def token(identity):
            value = artist_tokens.get(identity)
            if value is None:
                value = artist_tokens[identity] = artist_policy.token(identity)
            return value

        for track in facts.values():
            primary = track.pop('primary_credit')
            additional = track.pop('additional_credits', None)
            artists = [] if primary is None else [token(primary)]
            if additional:
                artists.extend(map(token, additional))
                artists.sort()
            track.update(_radio_fresh=bool(track['_radio_fresh']), year=self._candidate_year(track['year']),
                         artist_ids=artists)

    def mix_playback_details(self, recordings):
        return self.repository.mix_playback_details(recordings)

    def explain_candidates(self, source, tracks):
        self._explain(tracks, source[2])

    def explain_mix(self, tracks):
        self._explain([track for track in tracks if isinstance(track, dict) and track.get('_mix_selection')])

    def _explain(self, tracks, purpose=None):
        pairs = [(track['serving_context']['recommendation_pool_id'], track['recording_id']) for track in tracks]
        explanations = self.repository.explanations(set(pairs))
        for pair, track in zip(pairs, tracks):
            reason, lane = explanations.get(pair, (None, None))
            track['reason'] = reason or ''
            track['lane'] = lane or purpose or track['lane']

    def display(self, surface, mode_key, purpose, ranks):
        return self.repository.display(surface, mode_key, purpose, ranks)

    def selections(self, surface, purpose, **options):
        return self.repository.selections(surface, purpose, **options)

    def ranks(self, surface, mode_key, purpose, keys, **options):
        return self.repository.ranks(surface, mode_key, purpose, keys, **options)

    def band_page(self, surface, mode_key, purpose, **options):
        return self.repository.band_page(surface, mode_key, purpose, **options)

    def intensity_bands(self, surface, mode_key, purpose, **options):
        return self.repository.intensity_bands(surface, mode_key, purpose, **options)

    def intensity_headings(self, surface, **options):
        return self.repository.intensity_headings(surface, **options)

    def home_genre_candidates(self):
        return self.repository.home_genre_candidates()

    def recording_metadata_page(self, surface, after=0, limit=128, mode_key=None):
        rows = self.repository.recording_metadata_rows(surface,
            after=after, limit=limit, mode_key=mode_key)
        keys = [row['identity_key'] for row in rows]
        owned = self.query.group_candidates(keys) if keys else {}
        discovered = self.discovery.discovered_tracks_by_keys(keys, available_only=True) if keys else {}
        identities = self.query.artist_memberships([key for key in discovered if key not in owned]) if discovered else {}
        tracks = []
        for row in rows:
            key = row['identity_key']
            current = owned.get(key) or discovered.get(key)
            if current and (current.get('video_id') or current.get('local_id')):
                tracks.append({**current, 'key': key, 'recording_id': row['id'],
                    'artist_ids': current.get('artist_ids') or sorted(identities.get(key, ()))})
        return {'after': rows[-1]['id'] if rows else after,
                'exhausted': len(rows) < limit, 'tracks': tracks}

    def candidate_page(self, surface, mode_key, purpose, after=-1, limit=None,
                       band=None, genres=None, group_key=None, include_display=True):
        return self.candidate_pages(surface, [(mode_key, purpose, after)],
            limit=limit, band=band, genres=genres, group_key=group_key,
            include_display=include_display)[0]

    def candidate_pages(self, surface, selections, limit=None,
                        band=None, genres=None, group_key=None, include_display=True):
        if len(selections) > 16:
            raise ValueError('Candidate batch exceeds 16 pages')
        captured = self.repository.candidate_rows(surface, selections,
            limit=limit, band=band, genres=genres, group_key=group_key)
        pages = []
        for (mode, purpose, pool, rows), (_, _, after) in zip(captured, selections):
            cursor = rows[-1]['rank'] if rows else after
            result = {'after': cursor,
                'exhausted': not pool or limit is None or len(rows) < limit or cursor >= pool['eligible_count'] - 1, 'tracks': []}
            pages.append((mode, purpose, pool, rows, result))
        self._hydrate_pages(surface, pages, include_display)
        return [page[-1] for page in pages]

    def selected_candidates(self, surface, selections):
        if len(selections) > 16 or any(len(keys) > 512 for _, _, keys in selections):
            raise ValueError('Candidate selection exceeds its read budget')
        captured = self.repository.selected_rows(surface, selections)
        pages = [(*page, {'tracks': []}) for page in captured]
        self._hydrate_pages(surface, pages, True)
        return [page[-1]['tracks'] for page in pages]

    def track_play_counts(self, keys):
        return self.repository.candidate_play_counts(keys)

    @staticmethod
    def _candidate_year(year):
        if isinstance(year, str):
            return int(year[:4]) if len(year) >= 4 and year[:4].isascii() and year[:4].isdigit() else None
        return year

    def _candidate_facts(self, keys):
        cache = self._facts_cache
        missing = [key for key in keys if cache is None or key not in cache]
        owned = self.query.group_candidates(missing) if missing else {}
        discovered = self.discovery.candidate_tracks_by_keys(missing) if missing else {}
        identities = self.query.artist_memberships(missing) if discovered else {}
        videos = list(dict.fromkeys(current['video_id'] for key in missing
            if (current := owned.get(key) or discovered.get(key)) and current.get('video_id')))
        details = self.repository.candidate_details(videos) if videos else {}
        years = self.query.years_for(missing) if missing else {}
        plays = self.repository.candidate_play_counts(missing) if missing else {}
        facts = {key: cache[key] for key in keys if cache is not None and key in cache}
        for key in missing:
            current = owned.get(key) or discovered.get(key)
            track = None
            if current and (current.get('video_id') or current.get('local_id')):
                year = self._candidate_year(years.get(key) if key in owned else current.get('year'))
                track = {name: current.get(name) for name in (
                    'title', 'artist', 'album', 'video_id', 'local_id', 'thumbnail', 'genre')}
                if current.get('local_id'):
                    track['duration'] = current['duration_s']
                track['artist_ids'] = current.get('artist_ids') or sorted(identities.get(key, ()))
                track.update(details.get(current['video_id'], {}))
                track.update(key=key, year=year, plays=plays.get(key, 0), _radio_fresh=key not in owned)
            facts[key] = track
            if cache is not None:
                cache[key] = track
                if len(cache) > 8192:
                    cache.popitem(last=False)
        return facts

    def hydrate_radio_ranks(self, rows):
        """Complete a shortlist whose current playable sources are already known."""
        if not rows:
            return []
        keys = list(dict.fromkeys(row['key'] for row in rows))
        display = self.repository.radio_display_details(row['source_id'] for row in rows)
        details = self.repository.candidate_details([row['video_id'] for row in rows])
        plays = self.repository.candidate_play_counts(keys)
        artists = self.query.artist_memberships(keys)
        result = []
        for row in rows:
            key, video = row['key'], row['video_id']
            source = display[row['source_id']]
            current = {field: row[field] for field in ('artist', 'video_id', 'local_id', 'genre', '_radio_fresh')}
            current.update(title=source['title'], album=source['album'], thumbnail=source['thumbnail'])
            current.update(details.get(video, {}), duration=row['duration'], year=self._candidate_year(source['year']),
                           plays=plays.get(key, 0), artist_ids=sorted(artists.get(key, ())))
            if row['purpose'] == 'catalog':
                result.append(dict(current, key=key, recording_id=row['recording_id']))
            else:
                result.append(self._ranked_track(current, row, row['pool_id'], row['purpose'], {}))
        return result

    def _hydrate_pages(self, surface, pages, include_display):
        keys = list(dict.fromkeys(row['key'] for _, _, _, rows, _ in pages for row in rows))
        if not keys:
            return
        facts = self._candidate_facts(keys)
        for mode, purpose, pool, rows, result in pages:
            for row in rows:
                current = facts.get(row['key'])
                if current is None:
                    continue
                result['tracks'].append(self._ranked_track(current, row, pool['id'], purpose, {}))
            if include_display:
                self._explain(result['tracks'], purpose)

    @staticmethod
    def _ranked_track(current, row, pool_id, purpose, explanation):
        return _track_at_rank(current, row['key'], row['recording_id'], row['rank'], row['score'],
                              pool_id, purpose, explanation)


def _track_at_rank(current, key, recording_id, rank, score, pool_id, purpose, explanation):
    return {**current, 'key': key, 'recording_id': recording_id,
            'pool_rank': rank, 'score': score,
            'reason': explanation.get('reason', ''), 'lane': explanation.get('lane', purpose),
            'serving_context': {'recommendation_pool_id': pool_id, 'recommendation_pool_rank': rank}}


class MixCandidates:
    """Share current recording facts across the ranked lanes of a mix."""

    def __init__(self, repository, rows_by_slot, facts):
        self.repository = repository
        self.rows_by_slot = rows_by_slot
        self.facts = facts
        self.details = {}

    def candidates(self, slots):
        tracks = defaultdict(list)
        for slot in slots:
            surface, _, purpose = slot
            for mode, pool_id, rank, score, recording_id in self.rows_by_slot.get(slot, ()):
                facts = self.facts[recording_id]
                track = _track_at_rank(
                    facts, facts['key'], recording_id, rank, score, pool_id, purpose, {})
                track['_mix_selection'] = surface
                tracks[surface, mode, purpose].append(track)
        return tracks

    def load_display(self, tracks):
        """Hydrate chosen YouTube sources and report any removed since selection."""
        selected = [track for track in tracks if isinstance(track, dict) and track.pop('_mix_selection', False)]
        missing = [track['recording_id'] for track in selected if track['recording_id'] not in self.details]
        if missing:
            self.details.update(self.repository.mix_playback_details(missing))
        unavailable = set()
        for track in selected:
            recording = track['recording_id']
            if details := self.details.get(recording):
                track.update(details)
            else:
                unavailable.add(recording)
        return unavailable
