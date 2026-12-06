"""Shared model validation, rebuilt receipts and bounded file retirement."""
from collections import OrderedDict
import hashlib
import time

from yt_playlist.core import fao, file_collection, vibe_model_files
from yt_playlist.core.activity import WorkBudgetExceeded, check_cancellable_work, check_stopping
from yt_playlist.core.evidence_ledger import canonical


def same_receipt(marker, value):
    return bool(marker and marker == (hashlib.sha256(canonical(value)).digest(), 'ready', value['generation']))


class VibeModels:
    def __init__(self, repository, files, provenance, *, file_repository=None):
        self.repository, self.files, self.provenance = repository, files, provenance
        self.file_repository = file_repository if file_repository is not None else repository
        self.pending_collection = False

    @property
    def accuracy(self):
        return self.files.accuracy

    def stage(self, value):
        generation, raw = self.files.describe(value)
        identity = self.file_repository.reserve_file(generation, len(raw))
        return generation, self.files.stage_reserved(identity, generation, raw)

    def publish(self, staged):
        staged.publish()
        self.file_repository.complete_file(staged.file_id, staged.generation, staged.byte_size)

    def read(self, generation):
        identity = self.repository.file_reference(generation)
        value = self.files.read(generation, identity)
        inputs = {row['measurement']: row for row in value['inputs']}
        identities, found = list(inputs), set()
        for start in range(0, len(identities), 128):
            check_stopping()
            for row in self.repository.measurements(identities[start:start + 128]):
                item = inputs[row['id']]
                expected = (item['recording'], value['vibe'], item['score'], item['support'],
                            item.get('input_digest'), item['source'])
                actual = (row['recording_id'], row['vibe'], row['score'], row['support'],
                          row['input_digest'], row['source'])
                if expected != actual:
                    raise fao.CorruptFile('Shared vibe manifest differs from its original measurements')
                found.add(row['id'])
        if found != inputs.keys():
            raise fao.CorruptFile('Shared vibe manifest requires missing original measurements')
        return value

    def publish_receipts(self, values):
        """Rebuild exact compact receipts after validating all original owners."""
        loaded, generations, roots, receipts = OrderedDict(), [], set(), {}
        for pid, receipt, artists in values:
            if pid in receipts and receipts[pid] != receipt:
                raise ValueError('Rebuilt calculation changed its shared model receipt')
            receipts[pid] = receipt
            generation = receipt['generation']
            if generation not in loaded:
                loaded[generation] = self.read(generation)
                if len(loaded) > 8:
                    loaded.popitem(last=False)
            loaded.move_to_end(generation)
            model, facts = loaded[generation], self.repository.receipt_facts(pid, artists)
            prediction = facts['prediction']
            if (prediction is None or prediction[0] != model['vibe']
                    or prediction[1] in {row['recording'] for row in model['inputs']}):
                raise ValueError('Shared model does not match rebuilt prediction')
            if sorted(set(artists)) != receipt['artists']:
                raise ValueError('Shared model artist conditioning changed')
            if any(type(artist) is not int or artist not in facts['artists'] for artist in artists):
                raise ValueError('Unknown conditioning artist')
            if receipt != vibe_model_files.receipt(generation, artists, receipt['mean_variance'],
                    receipt['new_track_variance'], conditioning=receipt.get('conditioning')):
                raise ValueError('Invalid shared model receipt')
            if facts['generation'] is not None and facts['generation'] != generation:
                raise ValueError('Rebuilt calculation changed its shared model identity')
            if facts['marker'] and not same_receipt(facts['marker'], receipt):
                raise ValueError('Rebuilt calculation changed its shared model receipt')
            roots.update(vibe_model_files.measurement_ids(model))
            generations.append((pid, bytes.fromhex(generation)))
        staged, markers, _roots = self.provenance.stage_many(values)
        try:
            for publication in staged:
                publication.publish()
            self.repository.install_receipts(generations, sorted(roots), markers)
        finally:
            for publication in staged:
                publication.close()

    def collect(self, now, limit=None, *, slice_limit=256, max_seconds=1.0):
        cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
        if limit is not None:
            if not 1 <= limit <= 128:
                raise ValueError('Shared vibe collection requires a bounded limit')
            self.repository.assert_idle()
            removed, removed_ids = 0, []
            with self.files.collection() as work:
                if work is None:
                    return 0
                for generation in work.generations(limit):
                    if not self.repository.referenced(generation) and work.created_at(generation) <= cutoff:
                        if work.remove(generation) is not False:
                            removed += 1
                            if type(generation) is int:
                                removed_ids.append(generation)
                work.save()
            if removed_ids:
                self.file_repository.delete_files(removed_ids)
            return removed
        self.repository.assert_idle()
        deadline = time.monotonic() + max_seconds
        self.pending_collection = False
        removed = 0
        while True:
            state = {'more': False}
            removed_ids = []
            try:
                with self.files.collection() as work:
                    if work is None:
                        self.pending_collection = False
                        return removed
                    for generation in work.generations(slice_limit, state=state):
                        check_cancellable_work()
                        if not self.repository.referenced(generation) and work.created_at(generation) <= cutoff:
                            if work.remove(generation) is not False:
                                removed += 1
                                if type(generation) is int:
                                    removed_ids.append(generation)
                    work.save()
            except WorkBudgetExceeded:
                if removed_ids:
                    self.file_repository.delete_files(removed_ids)
                self.pending_collection = True
                return removed
            if removed_ids:
                self.file_repository.delete_files(removed_ids)
            if not state['more']:
                self.pending_collection = False
                return removed
            if time.monotonic() >= deadline:
                self.pending_collection = True
                return removed
