"""Coordinate prediction domain plans, sample/model files and SQL owners."""
import json
import time

from yt_playlist.core import file_collection, vibe_manifest, vibe_publication
from yt_playlist.repos import audio_vibe_metadata, sample_files
from yt_playlist.core.vibe_confidence import confidence, fit_confidence
from yt_playlist.core.activity import WorkBudgetExceeded, check_cancellable_work, check_stopping
from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_ESTIMATE, INTENSITY_CHANNELS
from yt_playlist.controllers.vibe_prediction import configured
from yt_playlist.rec import audio_vibe_values, vibe_fit, vibe_presets



def overlay_profiles(profiles, rows):
    """Derive Vibes from served score rows, preserving the file's dimensions.

    Older files can contain scores. Discard them even when no replacement row
    exists, so a removed score cannot return through a retained profile file.
    """
    for profile in profiles.values():
        profile.pop('vibes', None)
    for key, row in rows:
        vibes = profiles[key].setdefault('vibes', {'fits': {}})
        fit = {name: row[name] for name in ('score', 'support', 'source')}
        if row['recordings'] is not None:
            fit.update({name: row[name] for name in ('recordings', 'variance')})
        fit['confidence'] = fit_confidence(fit)
        if row['vibe'] in INTENSITY_CHANNELS:
            vibes.setdefault('intensity_fits', {})[INTENSITY_CHANNELS[row['vibe']]] = fit
        elif vibes['fits'].get(row['vibe'], {}).get('source') != 'audio_measurement':
            vibes['fits'][row['vibe']] = fit
    return profiles


class VibePredictions:
    def __init__(self, repository, provenance, samples, metadata, models, refresh, genres,
                 *, file_repository=None):
        self.repository, self.provenance, self.samples, self.metadata = repository, provenance, samples, metadata
        self.models, self.refresh = models, refresh
        self.genres = genres
        self.file_repository = file_repository if file_repository is not None else repository
        self.pending_collection = False

    def prepare_publication(self, tracks, resolved, touched, now):
        requests = [(key, track['evidence']['input_digest'])
                    for key, track in tracks.items() if track and track['evidence']]
        originals = {original for fits in resolved.values() for fit in fits.values()
                     if fit['source'] in ('artist_genre', 'artist', 'genre')
                     for original in fit['inputs'].values() if original is not None}
        artists = {artist for track in tracks.values() if track for artist in json.loads(track['artist'] or '[]')}
        facts = self.repository.publication_facts(list(tracks), requests, originals, artists)
        axes = self.genres.feature_axes({track['genre'] for track in tracks.values() if track and track['genre']})
        plan = vibe_publication.prepare(tracks, resolved, touched, now, facts, axes)
        new_originals = {(rid, vibe) for _mid, rid, vibe, *_rest in plan.measurements}
        published_originals = {(rid, vibe): measurement for rid, vibe, _score, _support, source,
                               measurement, *_rest in plan.publications if source == 'audio_measurement'}
        for key, track in tracks.items():
            rid = facts['ids'].get(key)
            if rid is None:
                continue
            previous = facts['previous'].get(rid, {})
            current = resolved.get(key, {})
            for vibe in previous.keys() | current.keys():
                old = previous.get(vibe)
                new = current.get(vibe)
                old_direct = old is not None and old['source'] == 'audio_measurement'
                new_direct = new is not None and new['source'] == 'audio_measurement'
                changed = ((rid, vibe) in new_originals or old_direct != new_direct
                           or (old_direct and new_direct and old['measurement_id'] !=
                               published_originals.get((rid, vibe), old['measurement_id']))
                           or old_direct and new_direct and track is not None
                           and (old['artist_key'], old['subgenre_key']) != (track['artist'], track['genre']))
                if not changed:
                    continue
                if new_direct and track is not None:
                    plan.cohorts.add(f'@recording-artist:{rid}')
                for artist_key in (old['artist_key'] if old_direct else None,
                                   track['artist'] if new_direct and track is not None else None):
                    for artist in json.loads(artist_key or '[]'):
                        plan.cohorts.add(f'@joint-artist:{vibe}:{artist}')
        records, plan.roots = self.provenance.describe(plan.provenance)
        if records:
            identities = self.file_repository.reserve_provenance(records)
            if len(identities) != len(records):
                raise ValueError('Incomplete prediction provenance reservation')
            plan.file_records = [{**record, 'file_id': identity} for record, identity in zip(records, identities)]
            plan.staged, plan.markers = self.provenance.stage_reserved(plan.file_records)
        return plan

    def maintain(self, now):
        expired = self.repository.expire_provenance(now)
        retired = self.maintain_history(now)
        self.collect_provenance(now)
        self.models.collect(now)
        self.pending_collection = bool(
            self.pending_collection
            or getattr(self, '_history_pending', False)
            or getattr(self.models, 'pending_collection', False)
        )
        return expired + retired

    def maintain_history(self, now, limit=None, *, slice_limit=512, max_seconds=0.5):
        if limit is not None:
            with self.provenance.history() as after:
                if after is None:
                    return 0
                retired, following = self.repository.retire_history(now, after, limit)
                self.provenance.save_history(following)
                return retired
        self._history_pending = False
        total = 0
        deadline = time.monotonic() + max_seconds
        seen_after = None
        while True:
            with self.provenance.history() as after:
                if after is None or after == seen_after:
                    return total
                seen_after = after
                retired, following = self.repository.retire_history(now, after, slice_limit)
                self.provenance.save_history(following)
                total += retired
            if following == 0:
                self._history_pending = False
                return total
            if time.monotonic() >= deadline:
                self._history_pending = True
                return total
            try:
                check_cancellable_work()
            except WorkBudgetExceeded:
                self._history_pending = True
                return total

    def collect_provenance(self, now, limit=None, *, slice_limit=256, max_seconds=1.0):
        self.repository.assert_idle()
        cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
        examined = 0
        if limit is not None:
            removed_ids = []
            with self.provenance.garbage(limit=limit) as candidates:
                for path, content, identity, group in candidates:
                    ready, owned = self.repository.provenance_owners(identity, group)
                    if self.provenance.prune(path, content, file_id=identity, ready=ready, owned=owned,
                                             before=cutoff) and identity is not None:
                        removed_ids.append(identity)
                    examined += 1
            if removed_ids:
                self.repository.delete_unreferenced_provenance_receipts(removed_ids)
            return examined
        deadline = time.monotonic() + max_seconds
        self.pending_collection = False
        while True:
            state = {'more': False, 'blocked': False}
            removed_ids = []
            try:
                with self.provenance.garbage(limit=slice_limit, state=state) as candidates:
                    for path, content, identity, group in candidates:
                        check_cancellable_work()
                        ready, owned = self.repository.provenance_owners(identity, group)
                        if self.provenance.prune(path, content, file_id=identity, ready=ready, owned=owned,
                                                 before=cutoff) and identity is not None:
                            removed_ids.append(identity)
                        examined += 1
            except WorkBudgetExceeded:
                if removed_ids:
                    self.repository.delete_unreferenced_provenance_receipts(removed_ids)
                self.pending_collection = True
                return examined
            if removed_ids:
                self.repository.delete_unreferenced_provenance_receipts(removed_ids)
            if state['blocked']:
                self.pending_collection = True
                return examined
            if not state['more']:
                self.pending_collection = False
                return examined
            if time.monotonic() >= deadline:
                self.pending_collection = True
                return examined

    def publish_prepared(self, plan):
        self.repository.assert_idle()
        for publication in plan.staged:
            publication.publish()
        self.repository.publish_prepared(plan, cohorts=sorted(plan.cohorts))
        if plan.deleted or plan.publications or plan.estimates or plan.deleted_estimates:
            self.refresh.publish_notification()

    def pending(self):
        return self.repository.pending()

    def labeled(self, limit=1):
        return self.repository.labeled(limit)

    def reprocess_labeled(self, limit):
        keys = self.repository.labeled(limit)
        if keys:
            self.repository.queue_recordings(keys)
        return bool(keys)

    def retire_labels(self, limit):
        measurements, predictions = self.repository.unused_labels(limit)
        return self.repository.retire_labels(measurements, predictions, limit)

    def label_cleanup_due(self):
        return self.repository.label_cleanup_due()

    def fanout(self, limit=32):
        return self.repository.fanout(limit)

    def queue(self, keys):
        return self.repository.queue(keys)

    def acousticbrainz_matches(self, keys):
        return self.repository.acousticbrainz_matches(keys)

    def acousticbrainz_training_rows(self):
        return self.repository.acousticbrainz_training_rows()

    def acousticbrainz_model(self):
        return self.repository.acousticbrainz_model()

    def install_acousticbrainz_model(self, previous, state, *, refresh):
        return self.repository.install_acousticbrainz_model(previous, state, refresh=refresh)

    def acousticbrainz_pending(self):
        return self.repository.acousticbrainz_pending()

    def acousticbrainz_estimate_page(self, cursor, limit):
        return self.repository.acousticbrainz_estimate_page(cursor, limit)

    def publish_acousticbrainz_page(self, updates, cursor, **guards):
        return self.repository.publish_acousticbrainz_page(updates, cursor, **guards)

    def _current(self, rid):
        return vibe_publication.current(*self.repository.current_facts(rid))

    def inputs(self, keys, max_bytes=8 * 1024 * 1024, *, usable_samples=None):
        """Select verified, compatible excerpts for the current specialists."""
        result, used = {}, 0
        with self.metadata.retained(), self.samples.retained():
            for key, facts in self.repository.input_facts(keys).items():
                samples, selected, source = [], None, None
                for order, rows, metadata_source in self._capture_runs(key, facts):
                    if len(rows) < len(samples):
                        break
                    captured = []
                    for row in rows:
                        try:
                            sample = self.samples.read(row)
                        except (OSError, ValueError):
                            continue
                        used += len(sample_files.canonical(sample))
                        if used > max_bytes:
                            raise WorkBudgetExceeded('Vibe measurements exceed input budget')
                        captured.append(sample)
                    if captured:
                        if usable_samples is None:
                            usable_samples = configured().capture().usable_samples
                        captured = usable_samples(captured)
                    if captured and (selected is None or (len(captured), order) > (len(samples), selected)):
                        samples, selected = captured, order
                        source = metadata_source
                    if len(samples) == 3:
                        break
                metadata = {}
                if source is not None:
                    metadata = audio_vibe_metadata.assemble(source,
                        (self.metadata.source_values(reference) for reference in source['sources']))
                artists = facts['artists']
                result[key] = {'artist': json.dumps(artists, separators=(',', ':')) if 0 < len(artists) <= 16 else None,
                    'samples': samples, 'metadata': metadata, 'recording': facts['recording'],
                    'needs_fresh_audio': bool(facts['runs']) and not samples}
        return result

    def _capture_runs(self, key, facts):
        while True:
            for order, rows in facts['runs'].items():
                yield order, rows, facts['sources'][order[1]]
            if facts['next_run_offset'] is None:
                return
            check_stopping()
            facts = self.repository.input_facts([key], run_offset=facts['next_run_offset'])[key]

    def groups(self, keys):
        result = {}
        for key in keys:
            stats, inputs, after = {}, {}, (0, '')
            while True:
                check_stopping()
                rows = self.repository.cohort_rows(key, after, 128)
                vibe_publication.add_cohort(stats, inputs, [row[1:] for row in rows])
                if len(rows) < 128:
                    break
                after = rows[-1][0], rows[-1][3]
            result[key] = {'stats': stats, 'inputs': inputs}
        return result

    def joint_inputs(self, vibe, limit):
        rows = self.repository.joint_training_rows(vibe, limit)
        if len(rows) > limit:
            raise WorkBudgetExceeded('Joint vibe original manifest exceeds bounded admission')
        albums = self.repository.album_facts([row['recording_id'] for row in rows])
        return vibe_manifest.training(rows, albums, limit=limit)

    def joint_albums(self, keys):
        identities, facts = self.repository.joint_album_facts(keys)
        albums = vibe_manifest.albums(facts)
        return {key: albums.get(recording) for key, recording in identities.items()}

    def joint_revision(self):
        return self.repository.joint_revision()

    def overlay(self, profiles):
        if not profiles:
            return profiles
        return overlay_profiles(profiles, self.repository.overlay_rows(list(profiles)))

    def fit_scores(self, keys, preset):
        return self.repository.fit_scores(keys, preset)

    def ranking_fits(self, keys, preset):
        return self.repository.ranking_fits(keys, preset)

    def match_boundary(self, preset):
        rows = self.repository.measured_scores(preset=preset)
        return vibe_fit.upper_range_floor(score for _, score in rows)

    def categorize(self, prediction):
        if not prediction or not prediction['suitability']:
            return prediction
        boundaries = self.repository.memoized_report('vibe-category-boundaries',
            lambda reader: vibe_fit.boundaries(reader.measured_scores()))
        return audio_vibe_values.with_categories(prediction, boundaries)

    def training_coverage(self):
        with self.repository.report_reader() as reader:
            boundaries = vibe_fit.boundaries(reader.measured_scores())
            stats = reader.training_coverage(
                boundaries={vibe: boundaries.get(vibe) for vibe in vibe_presets.PRESETS})
            for row in stats.values():
                row['confidence_distribution'] = [0] * 10
            for vibe, strength, variance in reader.confidence_rows():
                value = confidence(strength, variance)
                if value is not None and vibe in stats:
                    stats[vibe]['confidence_distribution'][min(9, int(value * 10))] += 1
        return [{
            **row, 'key': vibe, 'label': preset['label'],
            'distributions': [
                {'label': label, 'style': style, **_score_distribution(row[f'{style}_distribution'])}
                for label, style in (('Measured from audio', 'sample'), ('Estimated', 'predicted'),
                                     ('Confidence', 'confidence'))
            ],
        } for vibe, preset in vibe_presets.PRESETS.items() if (row := stats.get(vibe)) is not None]

    def ranked(self, vibe, limit=100):
        return self.repository.ranked(vibe, limit)


def _score_distribution(counts, *, axis_range=(0, 100)):
    peak = max(counts)
    left, step = 48, 26
    def point(index):
        return {'x': left + index * step,
                'y': 68 - round(counts[index] * 50 / peak) if peak else 68}

    occupied = [index for index, count in enumerate(counts) if count]
    if occupied:
        start = max(0, occupied[0] - 1)
        end = min(len(counts), occupied[-1] + 2)
        points = ' '.join(f"{point(index)['x']},{point(index)['y']}" for index in range(start, end))
    else:
        points = ''
    right = left + step * 9
    return {'counts': counts, 'total': sum(counts), 'peak': peak, 'points': points,
            'left': left, 'middle': left + step * 4.5, 'right': left + step * 9,
            'axis_start': axis_range[0],
            'axis_middle': (axis_range[0] + axis_range[1]) / 2, 'axis_end': axis_range[1],
            'markers': [point(index) for index in occupied]}
