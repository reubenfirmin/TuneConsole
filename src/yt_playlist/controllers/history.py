"""Interpret listening captures before handing dated evidence to persistence."""
import datetime
import json
import logging
import time
from collections import Counter, OrderedDict
from itertools import batched

from yt_playlist.core.history_policy import (
    EXACT_TOLERANCE_S, UNDATED_BUCKETS, parse_played_date as _parse_played_date,
    removable_source, repeats_live_event, play_subject,
)
from yt_playlist.repos.listening_writes import machine_timezone
from yt_playlist.core.listening_calendar import zone, day_at
from yt_playlist.core.worker_coordinator import checkpoint, finalize, finalizer
from yt_playlist.repos.base import GENERATED_GROUP

logger = logging.getLogger(__name__)


class History:
    def __init__(self, repository, artists, maintenance, transient_playlists, guard, calendar, discovery,
                 *, source_files, progress=None, listened=None):
        self.repository, self.artists, self.maintenance = repository, artists, maintenance
        self.transient_playlists, self.guard = transient_playlists, guard
        self.calendar = calendar
        self.discovery = discovery
        self.source_files = source_files
        self.progress = progress
        self.listened = listened
        self._bucket_warnings = OrderedDict()
        self._last_spotify_reconcile_inputs = None

    @finalizer
    def _calendar(self, account_id, source_timezone=None):
        explicit = zone(source_timezone) is not None
        if source_timezone and not explicit:
            logger.warning('Ignoring invalid listening timezone %r', source_timezone)
        current = self.repository.calendar_facts(account_id)
        if current is None or (explicit and not current['confirmed']):
            name = source_timezone if explicit else machine_timezone()
            event_days = [(row['id'], day_at(row['played_at'], name))
                for row in self.repository.calendar_events(account_id)] if current is not None else None
            self.repository.set_calendar(account_id, name, confirmed=explicit, event_days=event_days)
            if current is not None:
                self.calendar.reconcile(account_id)
            return name
        return current['timezone']

    def record_history_plays(self, account_id, taken_at, items, *, source_timezone=None):
        calendar = self._calendar(account_id, source_timezone)
        source_zone = source_timezone if zone(source_timezone) else calendar
        parsed, skipped, observations = {}, Counter(), []
        for item in items:
            bare = isinstance(item, str)
            key, played = (item, 'today') if bare else item
            if not key:
                continue
            bucket = (played or '').strip().lower()
            if bucket not in parsed:
                parsed[bucket] = _parse_played_date(played, taken_at, source_zone)
            stamp = parsed[bucket]
            if stamp is None:
                skipped[bucket] += 1
                continue
            day = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).date().isoformat()
            observations.append((key, day, 'independent' if bare else 'ytm_history'))
        result = 0
        for batch in batched(observations, 128):
            checkpoint()
            result += self._record_history_batch(account_id, taken_at, batch, source_zone)
        self._log_undated_buckets(account_id, skipped)
        return result

    @finalizer
    def _record_history_batch(self, account_id, taken_at, batch, source_zone):
        with self.guard():
            calendar = self._calendar(account_id)
            observations, foreign = [], set()
            for key, day, source in batch:
                subject, recording = self._subject(key, None)
                observations.append((key, subject, recording, day, day if source_zone == calendar else None, source))
                if source_zone != calendar:
                    foreign.add((subject, day, source_zone))
            before = self.repository.day_count(account_id)
            self.repository.record_days(account_id, taken_at, observations, source_zone)
            self.calendar.reconcile(account_id, observations=foreign)
            return max(0, self.repository.day_count(account_id) - before)

    def _log_undated_buckets(self, account_id, skipped):
        if not skipped:
            return
        unexpected = Counter({bucket: count for bucket, count in skipped.items()
                              if bucket and bucket not in UNDATED_BUCKETS})
        logger.info('history sync: identity=%s skipped_undated=%d expected=%s missing=%d unexpected=%d',
                    account_id, sum(skipped.values()),
                    {bucket: skipped[bucket] for bucket in sorted(UNDATED_BUCKETS) if skipped[bucket]},
                    skipped[''], sum(unexpected.values()))
        logger.debug('history undated buckets: identity=%s counts=%s', account_id, dict(skipped))
        now, report = time.monotonic(), Counter()
        for bucket, count in unexpected.items():
            last = self._bucket_warnings.get(bucket)
            if last is None or now - last >= 900:
                report[bucket] = count
                self._bucket_warnings[bucket] = now
            if bucket in self._bucket_warnings:
                self._bucket_warnings.move_to_end(bucket)
            while len(self._bucket_warnings) > 128:
                self._bucket_warnings.popitem(last=False)
        if report:
            sample = {bucket[:120]: count for bucket, count in report.most_common(8)}
            logger.warning('history: unexpected played buckets: identity=%s rows=%d buckets=%s '
                           'other_categories=%d; skipped without inventing play dates',
                           account_id, sum(report.values()), sample, max(0, len(report) - 8))

    def _subject(self, key, video):
        return play_subject(key, video, self.repository.subject_facts(key, video))

    @finalizer
    def record_play_event(self, account_id, identity_key, video_id, played_at,
                          playlist_ytm_id=None, like_status=None, *, source_timezone=None,
                          context_choice=False, report_observation=False, verified_album=None,
                          new_queue_start=False, browser_listen_id=None, publish_progress=True):
        with self.guard():
            calendar = self._calendar(account_id, source_timezone)
            quarantined = self.repository.playlist_quarantined(account_id, playlist_ytm_id, GENERATED_GROUP)
            transient = (playlist_ytm_id or '').removeprefix('RDAMPL') in self.transient_playlists()
            subject, recording = self._subject(identity_key, video_id)
            verified_playlist = verified_album['playlist'] if verified_album else None
            selected_at = verified_album['at'] if verified_album else None
            with self.repository.transaction():
                latest = self.repository.latest_event(account_id)
                same_live = repeats_live_event(latest, subject, video_id, played_at,
                                               verified_playlist=verified_playlist, selected_at=selected_at)
                changed_queue = bool(new_queue_start and same_live and latest['playlist_ytm_id']
                                     and playlist_ytm_id and latest['playlist_ytm_id'] != playlist_ytm_id)
                completed = bool(same_live and video_id and self.repository.completed_play_between(
                    account_id, video_id, latest['playlist_ytm_id'], latest['played_at'], played_at))
                # A transport retry keeps its exact listen, even after another
                # song starts. Timestamp proximity cannot identify an A/B/A
                # return: its new browser counter belongs to a new occurrence.
                row = self.repository.browser_listen_event(account_id, video_id, browser_listen_id) \
                    if browser_listen_id else None
                if row is None and not completed and not changed_queue:
                    row = self.repository.matching_event(
                        account_id, subject, video_id, played_at, EXACT_TOLERANCE_S,
                        verified_playlist=verified_playlist, selected_at=selected_at)
                    if (row is not None and browser_listen_id and row['browser_listen_id']
                            and row['browser_listen_id'] != browser_listen_id
                            and not (same_live and row['id'] == latest['id'])):
                        row = None
                if row is None:
                    if same_live and not completed and not changed_queue:
                        # A document reconnect during the uninterrupted song
                        # may replace its counter without losing measured time.
                        row = latest
                generated = int(bool(quarantined or context_choice or transient))
                if row is None:
                    event = self.repository.append_event(account_id, identity_key, played_at, video_id=video_id,
                        playlist_ytm_id=playlist_ytm_id, like_status=like_status, is_generated=generated,
                        subject=subject, recording=recording, day=day_at(played_at, calendar), source='live')
                    timestamp = played_at
                else:
                    event, timestamp = row['id'], row['played_at']
                    corroborated = context_choice and (not row['live'] or timestamp == played_at)
                    # Retain the initial browse-only observation for delayed
                    # native actions that carry no playlist ID.
                    playlist = (None if verified_album and row['live'] and row['is_generated']
                                and row['playlist_ytm_id'] is None else playlist_ytm_id)
                    self.repository.update_event(event, account_id, video_id, playlist, like_status, generated,
                                                 context_choice=corroborated)
                    self.repository.project_event(event, day_at(timestamp, calendar), 'live')
                if browser_listen_id:
                    self.repository.bind_browser_listen(event, browser_listen_id)
                self.discovery.record_track_played(recording, event, timestamp)
                self.repository.refresh_library((subject,))
            self.calendar.reconcile(account_id, events={(subject, timestamp)})
            if publish_progress:
                self.publish_listen_progress(played_at, timestamp, live=True)
            new = row is None
            return (new, new or not row['live']) if report_observation else new

    @finalizer
    def record_local_listen(self, media_id, capture, reference, audible, generated, completed, played_at, timezone,
                            *, playlist_id=None, publish_progress=True):
        with self.guard(), self.repository.transaction():
            recorded = self.repository.record_local_listen(media_id, capture, reference, audible, generated,
                completed, played_at, timezone, playlist_id=playlist_id)
            if recorded:
                event = self.repository.local_listen_event(capture)
                self.discovery.record_track_played(event['recording_id'], event['id'], event['played_at'])
                if publish_progress:
                    self.publish_listen_progress(played_at, event['played_at'])
            return recorded

    def publish_listen_progress(self, played_at, timestamp, *, live=False):
        if self.progress is not None:
            first = self.progress.read()['facts'].get('first_live_at')
            self.progress.record(played_at, facts={'has_starts': True,
                'first_live_at': min(first, timestamp) if first is not None else timestamp})
        if live and self.listened is not None:
            self.listened(played_at)

    def record_browser_duration(self, account_id, video_id, listen_id, seconds, *, audible):
        return self.repository.record_browser_duration(account_id, video_id, listen_id, seconds, audible=audible)

    def import_listening_events(self, account_id, rows, *, source='takeout', source_timezone=None):
        from itertools import batched
        self._calendar(account_id, source_timezone)
        added_days = added_events = 0
        for batch in batched(rows, 128):
            checkpoint()
            days, events = self._import_listening_batch(account_id, batch,
                source=source, source_timezone=source_timezone)
            added_days += days
            added_events += events
        return added_days, added_events

    @finalizer
    def _import_listening_batch(self, account_id, rows, *, source, source_timezone):
        with self.guard():
            calendar = self._calendar(account_id, source_timezone)
            before, added, affected = self.repository.day_count(account_id), 0, set()
            with self.repository.transaction():
                for key, video, timestamp in rows:
                    if not key:
                        continue
                    subject, recording = self._subject(key, video)
                    event, timestamp, new = self._import_event(account_id, key, subject, recording, video, timestamp, source, calendar)
                    added += new
                    affected.add((subject, timestamp))
                self.repository.refresh_library({key for key, _ in affected})
            self.calendar.reconcile(account_id, events=affected)
            if self.progress is not None and source == 'takeout' and added:
                count = self.progress.read()['facts'].get('takeout', 0)
                self.progress.record(time.time(), facts={'takeout': count + added,
                    'takeout_imported': True, 'takeout_started': True})
            return max(0, self.repository.day_count(account_id) - before), added

    def _import_event(self, account, key, subject, recording, video, timestamp, source, calendar):
        row = self.repository.matching_event(account, subject, video, timestamp, EXACT_TOLERANCE_S)
        if row is None:
            event = self.repository.append_event(account, key, timestamp, video_id=video, subject=subject,
                recording=recording, day=day_at(timestamp, calendar), source=source)
        else:
            event, timestamp = row['id'], row['played_at']
            self.repository.update_event(event, account, video, None, None, None)
            self.repository.project_event(event, day_at(timestamp, calendar), source)
        return event, timestamp, row is None

    def import_plays(self, account_id, plays, *, source='takeout', source_timezone=None):
        return self.import_listening_events(account_id, ((key, None, at) for key, at in plays),
            source=source, source_timezone=source_timezone)[0]

    def import_play_events(self, account_id, rows, source='takeout'):
        return self.import_listening_events(account_id, rows, source=source)[1]

    def import_spotify_listens(self, account_id, rows):
        from itertools import batched
        totals = [0, 0, 0]
        for batch in batched(rows, 128):
            checkpoint()
            totals = [left + right for left, right in zip(totals, self._import_spotify_batch(account_id, batch))]
        return tuple(totals)

    @finalizer
    def _import_spotify_batch(self, account_id, rows):
        with self.guard():
            calendar = self._calendar(account_id)
            artists, prepared = {}, []
            for row in rows:
                uri, at, artist, key = row[:4]
                in_catalog = row[4] if len(row) > 4 else bool(key)
                needs_artist = not key or not in_catalog
                if needs_artist and artist not in artists:
                    artists[artist] = self.artists.state_id(artist, allow_alias=True)
                prepared.append((uri, at, artists[artist] if needs_artist else None, key))
            before, added, listens_added, affected = self.repository.day_count(account_id), 0, 0, set()
            with self.repository.transaction():
                for uri, at, artist, key in prepared:
                    receipt = self.repository.spotify_receipt(account_id, uri, at)
                    if receipt and (receipt['event_id'] is not None or not key):
                        continue
                    listens_added += receipt is None
                    event = None
                    if key:
                        subject, recording = self._subject(key, None)
                        event, timestamp, new = self._import_event(account_id, key, subject, recording, None, at, 'spotify_export', calendar)
                        added += new
                        affected.add((subject, timestamp))
                    self.repository.store_spotify_receipt(account_id, uri, at, event, artist)
                self.repository.refresh_library({key for key, _ in affected})
            self.calendar.reconcile(account_id, events=affected)
            return max(0, self.repository.day_count(account_id) - before), added, listens_added

    def _spotify_sources(self, document):
        from yt_playlist.repos.spotify_records import REFERENCE
        return self.source_files.read(tuple(document[field] for field in REFERENCE),
                                      kind='spotify-import', owner=document['id'])

    def retained_spotify_sources(self, account):
        with self.source_files.retained():
            document = next((row for row in self.repository.spotify_source_documents() if row['id'] == account), None)
            return self._spotify_sources(document) if document else {}

    def retain_spotify_sources(self, account, rows):
        """Keep song identity only. Original dates already belong to the receipts.

        Never retain device, location, private listens or the uploaded ZIP. This
        file survives replacing/deleting the separate library-import report.
        """
        with self.source_files.retained():
            document = next((row for row in self.repository.spotify_source_documents() if row['id'] == account), None)
            sources = self._spotify_sources(document) if document else {}
            for row in rows:
                uri = row['spotify_uri']
                sources[uri] = {**sources.get(uri, {}), **{key: row[key]
                    for key in ('title', 'artist', 'album', 'artists', 'duration_s', 'provider_title') if row.get(key)}}
            integrity = self.source_files.describe('spotify-import', account, sources)
            identity = finalize(self.repository.reserve_spotify_source, account, integrity)
            reference = self.source_files.publish_reserved(identity, 'spotify-import', account,
                                                          sources, expected=integrity)
            finalize(self.repository.save_spotify_source, account, identity, reference)

    def reconcile_spotify(self, matcher_factory):
        """Attach newly identifiable receipts through the original dated event path."""
        signature = finalize(self.repository.spotify_reconcile_inputs)
        if isinstance(signature, tuple) and self._last_spotify_reconcile_inputs == (matcher_factory, signature):
            return 0
        added = 0
        matcher = None
        lookup_failed = False
        with self.source_files.retained():
            for document in self.repository.spotify_source_documents():
                sources = self._spotify_sources(document)
                matches, listens = {}, []
                for row in self.repository.unresolved_spotify_listens(document['id']):
                    source = sources.get(row['track_uri'])
                    if not source:
                        continue
                    uri = row['track_uri']
                    if uri not in matches:
                        if matcher is None:
                            matcher = matcher_factory()
                        outcome = matcher.catalog(source)
                        if outcome.get('status') == 'lookup_failed':
                            lookup_failed = True
                        result = outcome['match']
                        matches[uri] = (result['identity_key'], result.get('source_type') != 'unresolved') if result else (None, False)
                    key, in_catalog = matches[uri]
                    if key:
                        listens.append((uri, row['ended_at'], source['artist'], key, in_catalog))
                if listens:
                    _, events, _ = self.import_spotify_listens(document['id'], listens)
                    added += events
        from yt_playlist.core import recording_matching
        after_id = 0
        page_size = 200
        while True:
            pending = self.repository.unresolved_spotify_subjects(limit=page_size, after_id=after_id)
            if not pending:
                break
            if matcher is None:
                matcher = matcher_factory()
            by_title = getattr(matcher, 'by_title', None)
            for subject in pending:
                checkpoint()
                if isinstance(by_title, dict):
                    candidates = [
                        cand for key in recording_matching.index_keys(subject)
                        for cand in by_title.get(key, ())
                        if cand.get('source_type') != 'unresolved' and cand.get('recording_id') != subject['recording_id']
                    ]
                    if not candidates:
                        continue
                    outcome = matcher.select(subject, candidates, enrich=False)
                else:
                    outcome = matcher.catalog(subject)
                if outcome.get('status') == 'lookup_failed':
                    lookup_failed = True
                if outcome.get('match') and outcome['match'].get('recording_id') and outcome['match']['recording_id'] != subject['recording_id']:
                    target_id = outcome['match']['recording_id']
                    evidence = {'spotify_uri': subject['source_ref'], 'target_recording_id': target_id}
                    if finalize(
                        self.repository.merge_unresolved_recording,
                        subject['recording_id'], target_id,
                        source='spotify_catalog_reconcile',
                        evidence_json=json.dumps(evidence, sort_keys=True),
                    ):
                        added += 1
            if len(pending) < page_size:
                break
            after_id = pending[-1]['id']
        if lookup_failed:
            self._last_spotify_reconcile_inputs = None
        elif isinstance(signature, tuple):
            settled = finalize(self.repository.spotify_reconcile_inputs) if added else signature
            if isinstance(settled, tuple):
                self._last_spotify_reconcile_inputs = (matcher_factory, settled)
        return added

    def remove_listening_source(self, source, account_id=None):
        self.repository.remove_listening_source(removable_source(source), account_id)
        for account in self.repository.calendar_accounts(account_id):
            self.calendar.reconcile(account)

    def repair_verified_imports(self):
        return self.maintenance.repair_verified_imports()

    def reset_play_history(self, account_id=None):
        return self.repository.reset_play_history(account_id)

    def history_keys_before(self, ts):
        return self.repository.history_keys_before(ts)

    def history_keys_between(self, start_ts, end_ts):
        return self.repository.history_keys_between(start_ts, end_ts)

    def play_counts_before(self, ts):
        return self.repository.play_counts_before(ts)

    def recent_plays_with_ts(self, limit=None, exclude_list_ids=None):
        return self.repository.recent_plays_with_ts(limit, exclude_list_ids)

    def recent_calendar_evidence(self, first_day, last_day, now, excluded):
        return self.repository.recent_calendar_evidence(first_day, last_day, now, excluded)

    def last_plays_for(self, keys):
        return self.repository.last_plays_for(keys)

    def listening_comparison_coverage(self, since, until, *, exclude_list_ids=()):
        return self.repository.listening_comparison_coverage(since, until, exclude_list_ids=exclude_list_ids)

    def latest_dated_listening(self):
        return self.repository.latest_dated_listening()

    def browse_playback_onset(self, account, video, since, until):
        return self.repository.browse_playback_onset(account, video, since, until)

    def play_events_since(self, since_ts, exclude_list_ids=None, *, taste_only=False, include_live=False):
        return self.repository.play_events_since(since_ts, exclude_list_ids, taste_only=taste_only,
                                                 include_live=include_live)

    def listening_calendars(self):
        return self.repository.listening_calendars()

    def listening_window_plays(self, since, until, *, live_only=False):
        return self.repository.listening_window_plays(since, until, live_only=live_only)

    def live_play_activity(self, since, until):
        return self.repository.live_play_activity(since, until)

    def taste_replay_page(self, after, until, *, limit):
        return self.repository.taste_replay_page(after, until, limit=limit)

    def taste_rating_page(self, after, until, *, limit, active=False, before=None, timeline=False):
        return self.repository.taste_rating_page(after, until, limit=limit, active=active, before=before,
                                                 timeline=timeline)

    def taste_rating_revision(self, through):
        return self.repository.taste_rating_revision(through)

    def local_completion_added(self, cutoff, now):
        return self.repository.local_completion_added(cutoff, now)

    def taste_play_extent(self, through):
        return self.repository.taste_play_extent(through)

    def taste_play_signature(self, through):
        return self.repository.taste_play_signature(through)

    def next_taste_rating(self, after):
        return self.repository.next_taste_rating(after)

    @finalizer
    def record_takeout_import(self, fingerprint, account_id, imported_at, parsed, unparsed_dates):
        result = self.repository.record_takeout_import(fingerprint, account_id, imported_at,
            parsed[0]['ts'] if parsed else None, parsed[-1]['ts'] if parsed else None, unparsed_dates)
        if self.progress is not None:
            self.progress.record(imported_at, facts={'takeout_imported': bool(parsed), 'takeout': len(parsed),
                                                     'takeout_started': True})
        return result

    def listening_day_counts(self, account_id=None):
        return self.repository.listening_day_counts(account_id)

    def event_play_counts(self, account_id=None):
        return self.repository.event_play_counts(account_id)

    def spotify_unmatched_artists(self, account_id):
        return self.repository.spotify_unmatched_artists(account_id)

    def spotify_history_stats(self):
        return self.repository.spotify_history_stats()

    def takeout_history_stats(self):
        return self.repository.takeout_history_stats()
