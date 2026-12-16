"""Read retained enrichment evidence and compose review and progress displays."""
from collections import OrderedDict
import copy
import threading
import time

from yt_playlist.core.enrichment_conflict_policy import current_candidates
from yt_playlist.core.enrichment_contract import FIELD_COLUMN
from yt_playlist.enrich import reporting
from yt_playlist.providers.base import FIELD_SPECS
from yt_playlist.core.provider_queries import recording_mbid
from yt_playlist.core.enrichment_state_policy import has_suggestions
from yt_playlist.core.worker_coordinator import finalizer

_FIELDS = {field: spec[0] for field, spec in FIELD_COLUMN.items()}


class EnrichmentReports:
    def __init__(self, repository, read_document, *, now_fn=time.time, monotonic_fn=time.monotonic):
        self.repository = repository
        self.read_document = read_document
        self._provider_answers = {}
        self._conflict_support_cache = OrderedDict()
        self._lock = threading.Lock()
        self.now_fn = now_fn
        self.monotonic_fn = monotonic_fn

    def _candidates(self, evidence):
        if evidence is None:
            return []
        if 'candidates' in evidence:
            return evidence['candidates']
        identity, revision = evidence['reference']
        document = self.read_document('conflicts', (identity,), revision,
            **({'reference': evidence['file']} if evidence.get('file') else {}))
        return current_candidates(document, evidence['updated_at'], self.now_fn())

    def genre_provenance(self, track_id):
        facts = self.repository.genre_provenance_facts(track_id)
        if facts is None:
            return None
        candidates = facts['candidates']
        if facts['runtime']:
            for reference in facts['provider_references']:
                data = self.read_document('alternatives',
                    (reference['recording_id'], reference['provider_id']), float(reference['at']), missing=True,
                    **({'reference': reference['file']} if reference.get('file') else {}))
                if data:
                    candidates.append({'provider': reference['provider'], 'value': data.get('fields', {}).get('genre') or ''})
        return reporting.genre_provenance(facts['track'], candidates, self._candidates(facts['conflict']))

    def track_metadata_provenance(self, track):
        from yt_playlist.enrich.track_provenance import compose

        facts = self.repository.track_metadata_facts(track['recording_id'])
        if facts is None:
            return []
        for group in ('choices', 'providers', 'native'):
            for row in facts[group]:
                row['data'] = self.read_document(*row['document'], missing=True,
                    **({'reference': row['file']} if row.get('file') else {})) or {}
        return compose(track, facts)

    def _conflicts(self, rows):
        return [{**{key: value for key, value in row.items() if key != 'evidence'},
                 'candidates': self._candidates(row['evidence'])} for row in rows]

    def _review(self, rows):
        result = []
        for row in rows:
            facts = {key: row[key] for key in ('current', 'selected_source', 'findings', 'overridden')}
            conflict = {key: value for key, value in row.items() if key not in facts and key != 'evidence'}
            conflict['candidates'] = self._candidates(row['evidence'])
            result.append(reporting.review_conflict(conflict, **facts))
        return result

    def unresolved_enrichment_conflicts(self, limit=20, offset=0):
        return self._review(self.repository.unresolved_enrichment_conflicts(limit, offset, fields=_FIELDS))

    def enrichment_conflict_detail(self, track_id, field):
        row = self.repository.enrichment_conflict_detail(track_id, field, fields=_FIELDS)
        return self._review([row])[0] if row is not None else None

    def unresolved_conflicts_for_playlist(self, playlist_id):
        return self._conflicts(self.repository.unresolved_conflicts_for_playlist(playlist_id))

    def conflict_count_for_entries(self, entries):
        return self.repository.conflict_count_for_entries(entries)

    def unresolved_conflicts_for_entries(self, entries):
        return self._conflicts(self.repository.unresolved_conflicts_for_entries(entries))

    def processed_timeline(self, buckets=40):
        return self.repository.memoized_history(('overall', buckets),
            lambda repository: reporting.processed_timeline(repository.processed_timestamps(), buckets))

    def run_timelines(self):
        return self.repository.memoized_history('runs',
            lambda repository: reporting.run_timelines(repository.run_histories()))

    def run_ids(self):
        return self.repository.run_ids()

    def recent_enrichment_count(self, now):
        return self.repository.recent_enrichment_count(now - 60, now)

    def conflict_count_for_playlist(self, playlist_id):
        return self.repository.conflict_count_for_playlist(playlist_id)

    def outstanding_conflicts(self):
        return self.repository.outstanding_conflicts()

    def conflict_support_breakdown(self):
        """Describe retained candidate support, not a calibrated confidence score."""
        counts = {'corroborated': 0, 'single': 0, 'no_value': 0, 'no_support': 0}
        rows = self.repository.conflict_support_rows(_FIELDS)
        with self._lock:
            cache = self._conflict_support_cache
        for row in rows:
            current = row.get(_FIELDS.get(row['field']))
            if current in (None, ''):
                counts['no_value'] += 1
                continue
            ref = row.get('reference')
            if row['revision'] is None or ref is None:
                counts['no_support'] += 1
                continue
            cache_key = (ref[0], ref[1], row['field'], current)
            with self._lock:
                category = cache.get(cache_key)
                if category is not None:
                    cache.move_to_end(cache_key)
            if category is None:
                evidence = {'reference': (row['conflict_id'], row['revision']),
                            'updated_at': row['updated_at'], 'file': ref}
                spec = FIELD_SPECS.get(row['field'])
                supporting = {candidate['provider'] for candidate in self._candidates(evidence)
                              if spec is not None and spec.agree(current, candidate['value'])}
                category = ('corroborated' if len(supporting) > 1 else
                            'single' if supporting else 'no_support')
                with self._lock:
                    cache[cache_key] = category
                    if len(cache) > 4096:
                        cache.popitem(last=False)
            counts[category] += 1
        return counts

    def provider_outcomes(self, *, persist=True, on_missing=None):
        """Count real provider wins separately from retained genre coverage.

        All uses the latest completed check per recording/provider and the
        current genre's owner. A current-run win also needs a matching genre
        returned after the previous completion and by this run's repeat check,
        matching the repeat-run line rather than first checks in the same drain.
        Expiring answer files must not erase completed result summaries.
        A genre suggestion needs a returned genre, not just a metadata match.
        """
        return self._compute_provider_outcomes(persist=persist, on_missing=on_missing)

    def _compute_provider_outcomes(self, *, persist=True, on_missing=None):
        facts = self.repository.provider_outcome_facts()
        by_recording = {}
        for track in facts['tracks'].values():
            by_recording.setdefault(track['recording_id'], []).append(track)
        grouped = {}

        def counts_for(provider):
            return grouped.setdefault(provider, {'checked': 0, 'offered': 0, 'used': 0,
                                                 'run_checked': 0, 'run_offered': 0, 'run_used': 0})

        owners, windows = {}, {}
        accounting = {'provider': 0, 'manual': 0, 'retained': 0}
        run_accounting = dict.fromkeys(accounting, 0)
        has_prior = False
        for recording, entries in by_recording.items():
            history = entries[0].get('enrichment_runs', ())
            has_prior |= any(event[0] != facts.get('run_id') for event in history)
            current = ([index for index, event in enumerate(history)
                        if event[0] == facts.get('run_id') and event[2] == 1]
                       if history and history[-1][0] == facts.get('run_id') and history[-1][2] == 1 else [])
            if current:
                start, end = current[0], current[-1]
                windows[recording] = (history[start - 1][1] if start else float('-inf'), history[end][1])
            if not any(isinstance(track.get('genre'), str) and track['genre'].strip() for track in entries):
                continue
            source = facts['sources'].get((recording, None, 'genre'))
            overrides = [track for track in entries if (track['id'], 'genre') in facts.get('overrides', {})]
            if overrides:
                latest = max(overrides, key=lambda track: (facts.get('choice_order', {}).get(track['id'], 0), track['id']))
                source = facts['overrides'][latest['id'], 'genre']
            # Explicit recording corrections take precedence over installed
            # YouTube source choices, just as they do when materializing track metadata.
            corrections = entries[0].get('metadata_corrections', ())
            correction = next((event for event in reversed(corrections) if event[2] == 'genre'), None)
            if correction is not None:
                source = (facts['sources'].get((recording, None, 'genre'))
                          if correction[4] == 'reset' else correction[3])
            category = ('manual' if source in ('user', 'manual', 'legacy_resolution', 'conflict_resolution') else
                        'retained' if source in (None, '', 'legacy_unknown') else 'provider')
            accounting[category] += 1
            if recording in windows:
                run_accounting[category if category != 'provider' else 'retained'] += 1
            if category == 'provider':
                counts_for(source)['used'] += 1
                owners[recording] = (source, entries[0]['genre'])
        waiting_for_recording = {recording for recording, entries in by_recording.items()
                                 if not recording_mbid(entries[0].get('mb_recording_id'))}
        if facts.get('configuration', {}).get('wikidata') == 'available':
            counts_for('wikidata')['deferred'] = len(waiting_for_recording)
        retained_answers = {}
        prepared = []
        for state in facts['states']:
            counts = counts_for(state['provider'])
            if state['provider'] == 'wikidata' and state['recording_id'] in waiting_for_recording:
                # Older versions recorded a skipped no-ID lookup as a miss.
                # It is prerequisite work, not a completed external check.
                counts['deferred'] = len(waiting_for_recording)
                continue
            outcomes = list(state.get('outcomes') or ())
            if not outcomes and state['status'] in ('found', 'no_match'):
                answer = self._outcome_answer(facts, state, retained_answers)
                # The durable status still records a successful match when its
                # detailed answer has expired. Do not invent a genre from it.
                matched = has_suggestions(answer['fields']) if answer is not None else state['status'] == 'found'
                completed_at = state.get('at', 0)
                offered_genre = answer['fields'].get('genre') if answer else None
                outcomes = [(completed_at, bool(matched), offered_genre)]
                prepared.append((state['recording_id'], state['provider'], completed_at, bool(matched), offered_genre))
            if not outcomes:
                continue
            _, _, genre = outcomes[-1]
            counts['checked'] += 1
            counts['offered'] += bool(genre and genre.strip())
            window = windows.get(state['recording_id'])
            run_outcomes = [outcome for outcome in outcomes if window and window[0] < outcome[0] <= window[1]]
            if run_outcomes:
                _, _, genre = run_outcomes[-1]
                counts['run_checked'] += 1
                counts['run_offered'] += bool(genre and genre.strip())
                owner = owners.get(state['recording_id'])
                if owner and owner[0] == state['provider'] and genre and FIELD_SPECS['genre'].agree(owner[1], genre):
                    counts['run_used'] += 1
                    run_accounting['retained'] -= 1
                    run_accounting['provider'] += 1
        if prepared:
            if on_missing is not None:
                on_missing(prepared)
            elif persist:
                self.save_missing_provider_outcomes(prepared)
        self._provider_answers = retained_answers
        for key, pct in (('used', 'win_pct'), ('run_used', 'run_win_pct')):
            wins = sum(counts[key] for counts in grouped.values())
            shares = {provider: divmod(1000 * counts[key], wins) for provider, counts in grouped.items()} if wins else {}
            tenths = {provider: whole for provider, (whole, _) in shares.items()}
            for provider in sorted(shares, key=lambda name: (-shares[name][1], name))[:1000 - sum(tenths.values())]:
                tenths[provider] += 1
            for provider, counts in grouped.items():
                counts[pct] = tenths[provider] / 10 if wins else None
        rows = [{**counts, 'provider': provider,
                 'offer_pct': round(100 * counts['offered'] / counts['checked'], 1) if counts['checked'] else None,
                 'run_offer_pct': round(100 * counts['run_offered'] / counts['run_checked'], 1) if counts['run_checked'] else None}
                for provider, counts in sorted(grouped.items())]
        return {'providers': rows, 'run_id': facts.get('run_id'), 'has_prior': has_prior,
                'wins': accounting['provider'], 'run_wins': run_accounting['provider'],
                'total': sum(accounting.values()), 'run_total': sum(run_accounting.values()),
                'accounting': accounting, 'run_accounting': run_accounting}

    def save_missing_provider_outcomes(self, outcomes, *, batch_size=500):
        for start in range(0, len(outcomes), batch_size):
            self._save_missing_provider_outcomes_batch(outcomes[start:start + batch_size])

    @finalizer
    def _save_missing_provider_outcomes_batch(self, batch):
        self.repository.save_missing_provider_outcomes(batch)

    def _outcome_answer(self, facts, state, retained_answers):
        """Prepare an older state's summary from its existing retained answer."""
        if state['status'] == 'no_match':
            return {'fields': {}}
        if state['provider_id'] is None:
            return None
        key = (state['recording_id'], state['provider_id'], state['at'], state.get('file', (None,))[0])
        answer = self._provider_answers.get(key)
        if answer is None:
            answer = self.read_document('alternatives', (state['recording_id'], state['provider_id']),
                float(state['at']), missing=True, **({'reference': state['file']} if state.get('file') else {}))
        if answer is not None:
            retained_answers[key] = answer
        return answer

    def coverage_stats(self, include_discovery=False):
        return self.repository.coverage_stats(include_discovery)

    def scope_coverage(self, *, with_unmodeled_keys=False):
        return self.repository.scope_coverage(with_unmodeled_keys=with_unmodeled_keys)

    def stats_snapshot(self, since, now, active_run_id=None):
        return self.repository.stats_snapshot(since, now, active_run_id=active_run_id)

    def queue_remaining(self):
        return self.repository.queue_remaining()

    def checked_count(self):
        return self.repository.checked_count()

    def checked_tracks(self, limit=40, offset=0):
        return self.repository.checked_tracks(limit, offset)

    def current_run_coverage(self, run_id):
        return self.repository.current_run_coverage(run_id)

    def has_pending_tracks(self):
        return self.repository.has_pending_tracks()

    def queue_stats(self):
        return self.repository.queue_stats()

    def enriched_tracks(self, limit=40, offset=0):
        return self.repository.enriched_tracks(limit, offset)
