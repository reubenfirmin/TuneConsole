"""Transport-neutral enrichment queries and commands shared by resources."""
import time

from yt_playlist.providers import enrichment, waterfall
from yt_playlist.core import enrichment_conflict_policy as policy
from yt_playlist.core import enrichment_selection_policy as selections
from yt_playlist.core.enrichment_contract import FIELD_COLUMN
from yt_playlist.core.metadata_contract import clock
from yt_playlist.core.metadata_values import scope
from yt_playlist.core.metadata_file_contract import describe
from yt_playlist.repos.metadata_observations import SubjectChanged
from yt_playlist.util import genre_catalog


def record_progress(logger, job, event):
    job.events.append(event)
    if event.get("warning") or event.get("deferred") or event.get("type") == "err":
        logger.warning("Enrichment job %s: %s", job.id, event.get("text"))


def start_or_rejoin_enrichment(jobs, store, logger, start_worker, *, playlist_id=None, album_browse=None,
                              album_entries=None):
    """A complete Enrichment command for a playlist or album target: reserve or
    rejoin its deduplicated job, then run the waterfall over its tracks.

    Owns job creation/dedup itself (via `jobs.create_or_rejoin_playlist`/
    `create_or_rejoin_album`) rather than leaving it to the caller. Exactly one
    of `playlist_id`/`album_browse` is given; `jobs`/`store`/`logger`/
    `start_worker` are explicit capabilities, never a whole `ctx`.
    """
    if (playlist_id is None) == (album_browse is None):
        raise ValueError("Give exactly one of playlist_id or album_browse")
    if album_browse is not None and album_entries is None:
        raise ValueError("Album enrichment requires its displayed entries")
    if playlist_id is not None:
        job, created = jobs.create_or_rejoin_playlist(playlist_id)
        load_tracks = lambda: store.tracks.tracks_for_waterfall(playlist_id)
    else:
        job, created = jobs.create_or_rejoin_album(album_browse)
        def load_tracks():
            return store.tracks.entries_for_waterfall(album_entries(album_browse))
    return start_enrichment_job(store, logger, start_worker, job, created, load_tracks)


def start_enrichment_job(store, logger, start_worker, job, created, load_tracks, *, on_progress=None):
    """Admit the waterfall over `load_tracks()` to the coordinator, recording progress/errors/
    completion on `job`, if `job` was freshly created (not rejoined). Shared by playlist, album
    and single-track enrichment starts; `start_or_rejoin_enrichment` is the complete command for
    the playlist/album case, which also owns job creation/dedup. A single-track lookup has no
    dedup to speak of, so it still creates its own job and calls this directly. `load_tracks` is a
    zero-arg callable so a rejoin (not created) never queries for a track list nothing will use."""
    if not created:
        return job
    progress = on_progress or (lambda event: record_progress(logger, job, event))

    def run():
        try:
            waterfall.run_waterfall(store, load_tracks(), enrichment.load_config(store), progress)
        except Exception as e:  # noqa: BLE001
            logger.exception("Enrichment job %s failed", job.id)
            detail = str(e) or type(e).__name__
            job.error = detail
            job.events.append({"type": "err", "text": f"enrichment failed: {detail}"})
        finally:
            job.done = True

        return job

    try:
        # This capability must be Activity.start_worker, never a thread factory.
        # Provider and track boundaries hand urgent commands back to that same
        # coordinator; a requested lookup does not acquire a private writer.
        start_worker(run)
    except BaseException as exc:
        job.error = str(exc) or type(exc).__name__
        job.done = True
        raise
    return job


def worker_state(*, enabled, activity, busy, retries, remaining):
    if not enabled:
        return 'paused'
    if activity.get('state') in ('blocked', 'error'):
        return activity['state']
    if busy:
        return activity['state'] if activity.get('state') in ('waiting', 'retrying') else 'running'
    return 'retry' if retries else 'queued' if remaining else 'idle'


class EnrichmentCommands:
    def __init__(self, reports, queue, state, metadata, tracks, settings, *, now,
                 worker=None, refresh=lambda **kwargs: None, jobs=None, logger=None, start_worker=None,
                 start_enrichment=None, playlists=None, album_entries=lambda browse: ()):
        self.reports, self.queue, self.state = reports, queue, state
        self.metadata, self.tracks, self.settings = metadata, tracks, settings
        self.now, self.worker, self.refresh = now, worker, refresh
        self.jobs, self.logger, self.start_worker = jobs, logger, start_worker
        self.start_enrichment = start_enrichment
        self.playlists = playlists
        self.album_entries = album_entries

    def start(self, *, playlist_id=None, album_browse=None):
        if playlist_id is not None and self.playlists is not None and self.playlists.get_playlist(playlist_id) is None:
            raise LookupError('playlist not found')
        return self.start_enrichment(playlist_id=playlist_id, album_browse=album_browse)

    def conflicts(self, *, playlist_id=None, album_browse=None):
        if album_browse is not None:
            entries = self.album_entries(album_browse)
            conflicts = self.reports.unresolved_conflicts_for_entries(entries)
            return dict(conflicts=conflicts, count_left=len(conflicts))
        return dict(conflicts=self.reports.unresolved_conflicts_for_playlist(playlist_id),
                    count_left=self.reports.conflict_count_for_playlist(playlist_id))

    def resolve_many(self, selections):
        for key, value in selections:
            tid, separator, field = key.partition(':')
            if separator and tid.isdigit() and value:
                try:
                    self.metadata.resolve_conflict(int(tid), field, value, now=self.now())
                except ValueError:
                    pass

    def query(self):
        now = self.now()
        activity = dict(self.worker.activity) if self.worker and self.worker.activity else {}
        busy = bool(self.worker and self.worker.busy)
        store = (
            getattr(self.reports, '_store', None)
            or getattr(getattr(self.reports, 'repository', None), '_store', None)
            or getattr(self.settings, '_store', None)
            or getattr(getattr(self.settings, 'repository', None), '_store', None)
        )
        read_view = getattr(store, 'read_view', None)

        def _load_aggregates():
            active_run_id = self.settings.get_setting('enrich_active_run_id')
            if hasattr(self.reports, 'stats_snapshot'):
                snap = self.reports.stats_snapshot(now - 60, now, active_run_id)
                scopes = snap['scopes']
                queue = snap['queue']
                run_coverage = snap['run_coverage']
                recent_enriched = snap['recent_enriched']
                conflicts = snap['conflicts']
            else:
                scopes = self.reports.scope_coverage()
                queue = self.reports.queue_stats()
                run_coverage = self.reports.current_run_coverage(active_run_id) if active_run_id else None
                recent_enriched = self.reports.recent_enrichment_count(now)
                conflicts = self.reports.outstanding_conflicts()
            return dict(
                cov=scopes['all'], library_cov=scopes['library'], discovery_cov=scopes['discovery'],
                queue=queue, timeline=self.reports.processed_timeline(),
                runs=self.reports.run_timelines(), active_run_id=active_run_id,
                run_coverage=run_coverage, recent_enriched=recent_enriched, conflicts=conflicts,
            )

        def _with_live(aggregates):
            retry = self.state.enrichment_retry_status()
            enabled = self.settings.get_setting('enrich_worker_enabled', '1') == '1'
            return {
                **aggregates,
                'enabled': enabled,
                'state': worker_state(
                    enabled=enabled, activity=activity, busy=busy,
                    retries=retry['count'], remaining=aggregates['queue']['total'],
                ),
            }

        if callable(read_view):
            with read_view() as reader:
                epoch = reader.db_epoch() if hasattr(reader, 'db_epoch') else None
                mono = time.monotonic()
                if busy:
                    cached = getattr(self, '_active_stats_cache', None)
                    if cached is not None and cached[0] == id(store) and mono - cached[1] < 5.0:
                        return _with_live(cached[2])
                    aggregates = _load_aggregates()
                    self._active_stats_cache = (id(store), mono, aggregates)
                    return _with_live(aggregates)
                cache_key = (id(store), epoch, int(now // 15)) if epoch is not None else None
                cached = getattr(self, '_query_cache', None)
                if cache_key is not None and cached is not None and cached[0] == cache_key:
                    return _with_live(cached[1])
                aggregates = _load_aggregates()
                if cache_key is not None:
                    self._query_cache = (cache_key, aggregates)
                return _with_live(aggregates)

        return _with_live(_load_aggregates())

    def detail(self, view, page):
        total = (self.reports.queue_remaining() if view == 'queue' else
                 self.reports.checked_count() if view == 'processed' else
                 self.reports.outstanding_conflicts())
        size = 20 if view == 'conflicts' else 40
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages)
        offset = (page - 1) * size
        fetch = {'queue': self.queue.next_enrich_batch, 'processed': self.reports.checked_tracks,
                 'conflicts': self.reports.unresolved_enrichment_conflicts}[view]
        return dict(view=view, rows=fetch(size, offset), total=total, page=page, pages=pages,
                    start=offset + 1 if total else 0, end=min(offset + size, total))

    def resolve_conflict(self, track_id, field, value):
        if not isinstance(value, str) or not self.metadata.resolve_enrichment_candidate(
                track_id, field, value, now=self.now()):
            raise ValueError('Choose a current provider candidate.')
        return self.reports.enrichment_conflict_detail(track_id, field)

    def toggle(self):
        enabled = self.settings.get_setting('enrich_worker_enabled', '1') != '1'
        self.settings.set_setting('enrich_worker_enabled', '1' if enabled else '0')
        if enabled and self.worker:
            self.worker.trigger()

    def lookup_genre(self, store, track_id):
        track = self.tracks.track_for_waterfall(track_id)
        if track is None:
            return None
        job = self.jobs.create()
        job.source = 'genre-lookup'
        return start_enrichment_job(store, self.logger, self.start_worker,
                                              job, True, lambda: [track])


from yt_playlist.core.worker_coordinator import finalizer


class Enrichment:
    def __init__(self, repository, choices, files, artists=None, *, enriched=lambda **context: None):
        self.repository, self.choices, self.files = repository, choices, files
        self.artists = artists
        self.enriched = enriched

    @finalizer
    def refresh_genre(self, recording_id, answers, providers, *, now=None,
                      source_tag=None, source_run_id=None):
        inputs = self.repository.genre_refresh_input(recording_id)
        if inputs is None:
            return
        if inputs['source'] in ('user', 'conflict_resolution'):
            return
        replacement = selections.selected_genre(answers, providers)
        if replacement is None:
            return
        genre, source = replacement
        if inputs['genre'] == (genre_catalog.canonical_name(genre) or genre) and inputs['source'] == source:
            return
        self.choices.select(inputs['entry_id'], 'genre', genre, source, now=now)
        self.enriched(recording_id=recording_id, provider=source, fields={'genre': genre}, at=clock(now))

    @finalizer
    def apply_provider_fields(self, track_id, provider, fields, *, providers=(), delivery_id=None, now=None):
        at = clock(now)
        facts = self.repository.provider_inputs(track_id, provider)
        if delivery_id is not None:
            selections.validate_capture(facts, provider, fields, delivery_id)
            if facts['provider_at'] is not None and facts['provider_at'] >= delivery_id.at:
                return {}
        captured = selections.canonical_fields(fields)
        selected = self._select_provider_fields(facts, provider, captured, providers, at)
        if self.artists is not None and fields.get('artist_credits'):
            import hashlib
            from yt_playlist.core.metadata_contract import Capture
            self.artists.enrich_credit(facts['entry_id'], fields['artist_credits'], provider, now=at,
                delivery_key=('enrichment:' + str(delivery_id.at) + ':' + hashlib.sha256(delivery_id.encoded).hexdigest()
                              if isinstance(delivery_id, Capture) else None))
            selected['artist_credits'] = fields['artist_credits']
        if selected:
            self.enriched(recording_id=facts['recording_id'], provider=provider, fields=selected, at=at)
        return {}

    def _select_provider_fields(self, facts, provider, fields, providers, at):
        selected = {}
        for field, value in fields.items():
            if value in (None, ''):
                continue
            if field == 'genre':
                continue
            if not selections.provider_wins(field, value, provider, facts['sources'].get(field), facts['genre'], providers):
                continue
            self.choices.select(facts['entry_id'], field, value, provider, now=at)
            selected[field] = value
        return selected

    def reuse_provider_fields(self, entry_id, provider, fields, *, providers=(), now=None, select=True):
        # Credits are selected with their original delivery. Reusing completed
        # scalar coverage must not replay an older artist choice over a newer one.
        fields = {key: value for key, value in fields.items() if key != 'artist_credits'}
        at = clock(now)
        facts = self.repository.provider_inputs(entry_id, provider)
        data = {}
        reference = self.repository.alternative_references(facts['recording_id'], [provider]).get(provider)
        if reference:
            data = self.files.read('alternatives', (facts['recording_id'], reference['provider_id']),
                float(reference['at']), missing=True, **({'reference': reference['file']} if reference.get('file') else {})) or {}
        scoped = selections.scoped_fields(facts, data)
        fields = {field: value for field, value in fields.items() if field in scoped and scoped[field] == value}
        if select:
            self.apply_provider_fields(facts['entry_id'], provider, fields, providers=providers, now=at)
        return None

    @finalizer
    def upsert_conflict(self, track_id, field, candidates, now=None, *, refreshed_providers=None):
        field, prepared = policy.prepare_candidates(field, candidates)
        at = clock(now)
        facts = self.repository.conflict_inputs(track_id, field)
        if facts is None:
            raise ValueError('Unknown metadata conflict input')
        with self.files.retained():
            facts = self.repository.conflict_inputs(track_id, field)
            if facts is None:
                raise SubjectChanged('Metadata conflict input disappeared')
            previous = next((row for row in facts['conflicts'] if row['entry_id'] == facts['entry_id']),
                            facts['conflicts'][0] if facts['conflicts'] else None)
            prior_document = self._conflict_document(previous) if previous else {}
            old = policy.current_candidates(prior_document, previous['evidence'].get('updated_at'), at) if previous else []
            current = []
            providers = sorted({candidate['provider'] for candidate in prepared})
            references = self.repository.alternative_references(facts['recording_id'], providers)
            for candidate in prepared:
                reference = references.get(candidate['provider'])
                supplied = {}
                if reference:
                    supplied = self.files.read('alternatives', (facts['recording_id'], reference['provider_id']),
                        float(reference['at']), missing=True,
                        **({'reference': reference['file']} if reference.get('file') else {})) or {}
                captured_at = candidate.get('at', supplied.get('at', at))
                current.append({'provider': candidate['provider'], 'value': candidate['value'], 'at': captured_at})
            current = [*current, *policy.retain_candidates(old, prepared)]
            status = policy.refreshed_status(previous['status'] if previous else 0, old, current)
            same_candidates = (
                [(item['provider'], item['value']) for item in current]
                == [(item['provider'], item['value']) for item in old]
            )
            if previous and same_candidates and status == previous['status']:
                return
            identity = previous['id'] if previous else None
            with self.repository.file_reservation():
                identity = identity if identity is not None else self.repository.reserve_conflict_identity()
                revision = previous['revision'] + 1 if previous else 1
                document = {'candidates': current}
                if previous and prior_document.get('resolution') is not None:
                    # A later provider offer does not undo a deliberate choice.
                    document['resolution'] = prior_document['resolution']
                history = policy.candidate_history(old, current, prior_document.get('history', ()))
                if history:
                    document['history'] = history
                record = describe('conflicts', (identity,), revision, document)
                record['file_id'] = self.repository.reserve_file(record)
            with self.files.write_reserved([record]):
                with self.repository.conflict_transaction():
                    if self.repository.conflict_inputs(track_id, field) != facts or (
                            self.repository.alternative_references(facts['recording_id'], providers) != references):
                        raise SubjectChanged('Metadata conflict changed during file publication')
                    self.repository.store_conflict(facts, field, current, status, at, scope=scope(field),
                        identity=identity, revision=revision, file_record=record)

    def refresh_conflict_evidence(self, track_id, evidence, now=None):
        """Repair open evidence even when this pass has only one surviving offer.

        An explicit answer updates its provider's offer. A miss or retry cannot
        withdraw a competing historical answer or settle a sparse conflict.
        """
        facts = self.repository.conflict_inputs(track_id)
        if facts is None:
            return
        fields = {row['field'] for row in facts['conflicts'] if row['status'] == 0}
        for field in fields:
            candidates = evidence.get('year' if field == 'mb_year' else field, ())
            if candidates:
                self.upsert_conflict(track_id, field, candidates, now=now)

    @finalizer
    def retire_agreed_conflicts(self, track_id, evidence, now=None):
        at = clock(now)
        with self.files.retained():
            facts = self.repository.conflict_inputs(track_id)
            if facts is None:
                return
            identities = []
            for row in facts['conflicts']:
                concept = 'year' if row['field'] == 'mb_year' else row['field']
                if row['status'] == 0 and policy.agreed(self._candidates(row, at), evidence.get(concept, {})):
                    identities.append(row['id'])
            with self.repository.conflict_transaction():
                if self.repository.conflict_inputs(track_id) != facts:
                    raise SubjectChanged('Metadata conflict changed while checking convergence')
                self.repository.mark_converged(facts['layout'], identities, at)

    def _candidates(self, row, now):
        return policy.current_candidates(self._conflict_document(row), row['evidence'].get('updated_at'), now)

    def _conflict_document(self, row):
        evidence = row['evidence']
        identity, revision = evidence['reference']
        return self.files.read('conflicts', (identity,), revision,
            **({'reference': evidence['file']} if evidence.get('file') else {}))

    def resolve_conflict(self, track_id, field, value, now=None):
        column, prepared = policy.selected_value(field, value)
        at = clock(now)
        observation = self.choices.choose(track_id, column, prepared, source='conflict_resolution', now=at)
        facts = self.repository.conflict_inputs(track_id, 'mb_year' if field == 'year' else field)
        if facts and facts['conflicts']:
            previous = facts['conflicts'][0]
            document = dict(self._conflict_document(previous))
            document['resolution'] = ['conflict_resolution', prepared, at]
            revision = previous['revision'] + 1
            with self.repository.file_reservation():
                record = describe('conflicts', (previous['id'],), revision, document)
                record['file_id'] = self.repository.reserve_file(record)
            with self.files.write_reserved([record]):
                self.repository.mark_resolved(track_id, field, observation, at,
                                              revision=revision, file_record=record)

    def resolve_enrichment_candidate(self, track_id, field, value, now=None):
        spec = FIELD_COLUMN.get(field)
        if spec is None:
            return False
        at = clock(now)
        facts = self.repository.resolution_inputs(track_id, field, column=spec[0])
        if facts is None:
            return False
        candidates = self._candidates(facts, at)
        if not policy.offered_value(facts['current'], candidates, value):
            return False
        self.resolve_conflict(facts['entry_id'], field, value, now=at)
        return True
