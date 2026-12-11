"""Commit listening evidence identities, publish bytes, then select ready records."""
import hashlib
import json
from contextlib import nullcontext

from yt_playlist.core import evidence_contract
from yt_playlist.repos import playback_bindings
from yt_playlist.core.choice_checkpoints import validate as validate_checkpoint
from yt_playlist.core.evidence_inventory import Inventory
from yt_playlist.core.evidence_ledger import EvidenceConflict
from yt_playlist.core.evidence_paths import MAX_BYTES, record_key, record_id, maintenance_path
from yt_playlist.core.evidence_record_files import EvidenceRecordFiles
from yt_playlist.core.evidence_retirement import Retirements, BATCH
from yt_playlist.core import fao
from yt_playlist.core.worker_coordinator import finalize, checkpoint


class EvidenceLedger:
    def __init__(self, repository, directory, byte_budget, *, opportunity_projection=None, files=None):
        self.repository = repository
        self.files = files if files is not None else EvidenceRecordFiles(directory, byte_budget)
        self.directory = self.files.directory
        self.opportunity_projection = opportunity_projection

    @property
    def byte_budget(self):
        return self.files.byte_budget

    @byte_budget.setter
    def byte_budget(self, value):
        self.files.byte_budget = value

    def project_opportunity(self, value):
        value = self.opportunity_projection(value) if self.opportunity_projection else value
        if value and value.get('album_pool'):
            from yt_playlist.core.album_choice_capture import expand
            captured = self.get('artifact', value['album_pool'])
            if captured is None:
                raise ValueError('Offered album pool is no longer retained')
            value = {**value, 'options': expand(value['options'], captured)}
        return value

    def _view(self, keys=None):
        return self.files.with_references(self.repository.references(keys))

    def _path(self, kind, identity):
        return self._view([record_key(kind, identity)])._path(kind, identity)

    def paths(self, kind):
        return iter(self._view().paths(kind))

    def size(self, path):
        return fao.read(path).info.logical_bytes

    def read(self, path):
        with self.files.retained():
            return self._view()._read_bytes(path)

    def owns(self, kind, identity, path):
        return path == self._path(kind, identity)

    def read_path(self, path, *, opportunity_inventory=None):
        """Read a verified file, or project its retained offer metadata for checkpointing."""
        with self.files.retained():
            identity = record_id(path)
            files = (self.files.with_references(self.repository.reference_for_file(identity))
                     if identity is not None else self.files)
            kind = files.path_kind(path)
            if kind == 'orphan':
                return None
            value = (opportunity_inventory.cached(path, kind)
                     if kind == 'opportunity' and opportunity_inventory is not None else None)
            if value is None or value.get('at') is None:
                value = json.loads(files._read_bytes(path))
            return self.project_opportunity(value) if kind == 'opportunity' else value

    def checkpoint_inventory(self):
        return Inventory(self.files, path=maintenance_path(self.directory, 1, 'inventory'))

    def has_checkpoint(self, identity, inventory):
        with self.files.retained():
            files = self._view([record_key('checkpoint', identity)])
            cached = inventory.cached(files._path('checkpoint', identity), 'checkpoint')
            if cached is not None:
                return cached['source_context'] == identity and cached['acknowledged']
            return validate_checkpoint(files.get('checkpoint', identity), identity) is not None

    def get(self, kind, identity):
        with self.files.retained():
            value = self._view([record_key(kind, identity)]).get(kind, identity)
            return self.project_opportunity(value) if kind == 'opportunity' else value

    def contains(self, kind, identity):
        with self.files.retained():
            return self._view([record_key(kind, identity)]).contains(kind, identity)

    def generation(self):
        return self.files.generation()

    def records(self, kind):
        with self.files.retained():
            values = self._view().records(kind)
            return [projected for value in values if (projected := self.project_opportunity(value)) is not None] \
                if kind == 'opportunity' else values

    def artifact(self, value):
        identity = hashlib.sha256(evidence_contract.canonical(value)).hexdigest()
        self.put('artifact', identity, value)
        return identity

    def put(self, kind, identity, value, *, artifact=None):
        key = record_key(kind, identity)
        records = {key: value}
        if artifact is not None:
            artifact_key = 'artifact', hashlib.sha256(evidence_contract.canonical(artifact)).hexdigest()
            records[artifact_key] = artifact
        dependencies = [('artifact', component) for component in evidence_contract.artifact_components(
            value if kind == 'artifact' else artifact)]
        encoded = {key: evidence_contract.canonical(value) for key, value in records.items()}
        if any(not 0 < len(data) <= MAX_BYTES for data in encoded.values()):
            raise ValueError('Listening evidence exceeds its record byte budget')
        previous = self.repository.references([*records, *dependencies])
        files = self.files.with_references(previous)
        missing = {}
        for record, data in encoded.items():
            path = files._path(*record)
            if path.is_file():
                if files._read_bytes(path) != data:
                    raise EvidenceConflict(f'Conflicting {record[0]} evidence: {record[1]}')
            else:
                missing[record] = hashlib.sha256(data).hexdigest(), len(data)
        if key not in missing:
            with self.files._budget() as budget:
                return files.put(kind, identity, value, artifact=artifact, _budget_state=budget)
        # Never hold the file-capacity lock while waiting for the writer: another
        # publication may need that same lock. SQL completion checks the exact
        # previous identities after the immutable bytes have been published.
        reserved = finalize(self.repository.reserve, missing)
        files = self.files.with_references({**previous, **reserved})
        with self.files._budget() as budget:
            result = files.put(kind, identity, value, artifact=artifact, _budget_state=budget)
        finalize(self.repository.complete, reserved, previous,
            **({'playback': value} if kind == 'response' and playback_bindings.coordinates(value) is not None else {}))
        return result

    def maintain(self, *args, pending_protection=None, retire_references=None, progress=None,
                 should_yield=None, **kwargs):
        # Scan immutable files and project opportunities outside budget and
        # playback-capture locks so live playback events are never blocked.
        files = self._view()
        files.inventory_path = maintenance_path(self.directory, 1, 'inventory')
        files.retirement_path = maintenance_path(self.directory, 1, 'retirements')
        inventory = Inventory(files, progress=progress).scan(should_yield=should_yield)
        if inventory is None:
            return {'deferred': True}
        projected, checked = {}, 0
        for path, entry in inventory.items():
            if files.path_kind(path) == 'opportunity':
                if should_yield is not None and checked % 64 == 0 and should_yield():
                    return {'deferred': True}
                checked += 1
                row = entry['data']
                projected[path] = self.project_opportunity(row)
        # Feedback pin admission may need the writer. Do not retain file locks
        # while waiting for it; the immutable inventory cache keeps this scan.
        protection = pending_protection() if pending_protection is not None else nullcontext(((), ()))
        with protection as pending:
            with self.files._budget() as budget:
                # Publications could complete between the scan and admission.
                # Reuse already-scanned entries via stat identity so only newly
                # added files are decoded while holding budget/capture locks.
                files = self._view()
                files.inventory_path = maintenance_path(self.directory, 1, 'inventory')
                files.retirement_path = maintenance_path(self.directory, 1, 'retirements')
                inventory = Inventory(files, progress=progress).scan(
                    should_yield=should_yield, previous=inventory)
                if inventory is None:
                    return {'deferred': True}
                current = {}
                for path, entry in inventory.items():
                    if files.path_kind(path) == 'opportunity':
                        row = entry['data']
                        if path not in projected:
                            projected[path] = self.project_opportunity(row)
                        current[row['id']] = projected[path]
                files.opportunity_projection = lambda row: current.get(row['id']) if row is not None else None
                # This turn's SQL reader pins evidence files too. Its detached
                # receipts are sufficient now; other readers keep their leases.
                checkpoint()
                result = files.maintain(*args, **kwargs, progress=progress, _budget_state=budget,
                    _inventory=inventory, _defer_reconciliation=True, pending_protection=lambda: nullcontext(pending))
                if '_retirement_offers' not in result:
                    return result
                offers, checkpoints = sorted(result.pop('_retirement_offers')), sorted(result.pop('_retirement_checkpoints'))
                unlink_deferred = result.pop('_unlink_deferred')
                intent = Retirements(self.directory, path=files.retirement_path)
                retired_files = sorted(intent.files)
                paths = {reference[0]: path for path, reference in files.owned_paths.items()}
                missing = {identity for identity in retired_files
                           if identity not in paths or not paths[identity].exists()}
        # File deletion and capture protection finish before waiting for SQL.
        # Addresses identify the deleted bytes even if a later publication
        # replaces the same logical record while the writer is occupied.
        for offset in range(0, len(retired_files), BATCH):
            batch = retired_files[offset:offset + BATCH]
            if deleted := missing.intersection(batch):
                self.repository.retire_files(deleted)
            # A failed SQL batch leaves its intent intact. Reload under the
            # file lock before acknowledging only this completed prefix.
            with self.files._budget():
                intent = Retirements(self.directory, path=files.retirement_path)
                intent.files.difference_update(batch)
                intent.save()
        if not offers and not checkpoints and retire_references is not None:
            retire_references([], [])
        while offers or checkpoints:
            batch_offers, batch_checkpoints = offers[:BATCH], checkpoints[:BATCH]
            if retire_references is not None:
                retire_references(batch_offers, batch_checkpoints)
            with self.files._budget():
                intent = Retirements(self.directory, path=files.retirement_path)
                intent.reconcile(batch_offers, batch_checkpoints, None)
            del offers[:BATCH]
            del checkpoints[:BATCH]
        with self.files._budget():
            intent = Retirements(self.directory, path=files.retirement_path)
            result['deferred'] = bool(intent.files or intent.offers or intent.checkpoints or unlink_deferred)
        return result
