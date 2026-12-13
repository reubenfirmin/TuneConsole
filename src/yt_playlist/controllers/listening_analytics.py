"""Coordinate listening display files and their SQL references."""
from dataclasses import dataclass
import json
import logging
from pathlib import Path

from yt_playlist.core import fao
from yt_playlist.repos import listening_outputs
from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, check_cancellable_work
from yt_playlist.core.worker_coordinator import finalize
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.rec import listening_policy as policy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ListeningGeneration:
    publication: object
    durable: tuple
    file_ids: tuple


class ListeningAnalytics:
    def __init__(self, repository, files, read_file, exists_file):
        self.repository = repository
        self.files = files
        self.read_file = read_file
        self.exists_file = exists_file

    def catalog_rows(self):
        return self.repository.catalog_rows()

    def rating_actions(self, now):
        return self.repository.rating_actions(now)

    def history_counts(self):
        return self.repository.history_counts()

    def impressions(self):
        return self.repository.impressions()

    def plays(self, now):
        return self.repository.plays(now)

    def observations(self, now):
        return self.repository.observations(now)

    def player(self, now):
        return self.repository.player(now, kinds=policy.PLAYER_KINDS)

    def feedback(self, now):
        return self.repository.feedback(now, kinds=policy.FEEDBACK_KINDS,
            positive=policy.POSITIVE_FEEDBACK, negative=policy.NEGATIVE_FEEDBACK)

    def liked_landscape(self, now):
        return self.repository.liked_landscape(now)

    def eclecticism_likes(self, now):
        return self.repository.eclecticism_likes(now)

    def eclecticism_catalog(self, keys=None):
        return self.repository.eclecticism_catalog(keys)

    def eclecticism_player(self, since, now):
        return self.repository.eclecticism_player(since, now)

    def liked_group_crossings(self, group_ids):
        return self.repository.liked_group_crossings(group_ids)

    def artist_names(self):
        return self.repository.artist_names()

    def mix_playlist_ids(self):
        return self.repository.mix_playlist_ids()

    def video_keys(self):
        return self.repository.video_keys()

    def encoded(self, surface='listening_analytics'):
        identity = policy.output_identity(surface)
        if identity is None:
            return None
        reference = self.repository.output_reference(*identity)
        try:
            return self.read_file(*reference, surface=identity[0], chunk_key=identity[1]) if reference else None
        except (OSError, ValueError, MigrationError):
            return None

    def prepared(self, surface='listening_analytics'):
        raw = self.encoded(surface)
        return json.loads(raw) if raw else None

    def present(self, surface):
        identity = policy.output_identity(surface)
        if identity is None:
            return False
        reference = self.repository.output_reference(*identity)
        return reference is not None and self.exists_file(reference[0])

    def prepare_generation(self, chunks, manifest, edition, now, *, input_revision):
        publication = listening_outputs.prepare(chunks, manifest, edition, now, input_revision=input_revision)
        times = {(surface, key): at for surface, key, at in publication.output_times}
        existing = (self.repository.current_references()
                    if hasattr(self.repository, 'current_references') else {})
        durable, file_ids, created = [], [], []
        try:
            for surface, key, encoded in publication.outputs:
                check_cancellable_work()
                integrity = self.files.describe(encoded)
                prior = existing.get((surface, key))
                # A one-part publication needs its own receipt to keep the
                # previous edition attached. Chunked editions can share parts.
                if (len(publication.outputs) > 1 and prior is not None and (prior[1], prior[2]) == integrity
                        and self.exists_file(prior[0])):
                    durable.append((surface, key, *prior, times[surface, key]))
                    file_ids.append(None)
                    continue
                identity = finalize(self.repository.reserve_file, surface, key, integrity)
                created.append((identity, None))
                reference = self.files.publish_reserved(identity, encoded, expected=integrity)
                created[-1] = (identity, reference[0])
                durable.append((surface, key, *reference, times[surface, key]))
                file_ids.append(identity)
        except BaseException:
            self._discard_pending(created)
            raise
        return ListeningGeneration(publication, tuple(durable), tuple(file_ids))

    def discard_generation(self, generation):
        created = [(identity, row[2])
                   for identity, row in zip(generation.file_ids, generation.durable)
                   if identity is not None]
        self._discard_pending(created)

    def _discard_pending(self, created):
        if not created:
            return
        removable = []
        delete_file = getattr(self.files, 'delete_file', None)
        for identity, filename in created:
            if filename is None:
                removable.append(identity)
                continue
            removed = False
            if delete_file is not None:
                try:
                    removed = bool(delete_file(filename))
                except (WorkBudgetExceeded, WorkClosing, OSError):
                    removed = False
            else:
                try:
                    removed = bool(fao.delete(filename, missing_ok=True))
                except (WorkBudgetExceeded, WorkClosing, OSError):
                    removed = False
            if not removed:
                removed = not Path(filename).exists()
            if removed:
                removable.append(identity)
        if removable and hasattr(self.repository, 'discard_pending_files'):
            try:
                finalize(self.repository.discard_pending_files, removable)
            except (WorkBudgetExceeded, WorkClosing):
                logger.debug('Deferred discarding pending analytics files %s', removable, exc_info=True)
            except Exception:
                logger.warning('Failed to discard pending analytics files %s', removable, exc_info=True)

    def publish_generation(self, generation, timezone):
        """The guarded publication callback performs only this repository's SQL."""
        return self.repository.publish_files(generation.publication, generation.durable,
                                             keep_previous=True, timezone=timezone, file_ids=generation.file_ids)

    def record_impressions(self, signatures, now):
        return self.repository.record_impressions(signatures, now,
            last_shown_before=now - policy.IMPRESSION_COOLDOWN_SECONDS)

    def publish(self, encoded, now, surface='listening_analytics'):
        if surface == 'listening_edition':
            manifest, edition = self.encoded(), encoded
        elif surface == 'listening_analytics':
            manifest, edition = encoded, self.encoded('listening_edition')
        else:
            raise ValueError('Listening chunks must publish with their complete manifest')
        chunks = {ref['key']: self.encoded('listening_chunk:' + ref['key'])
                  for ref in (json.loads(manifest).get('chunks', []) if manifest else [])}
        with self.files.retained():
            generation = self.prepare_generation(chunks, manifest, edition, now, input_revision=None)
            return self.repository.publish_files(generation.publication, generation.durable,
                                                 keep_previous=True, file_ids=generation.file_ids)
