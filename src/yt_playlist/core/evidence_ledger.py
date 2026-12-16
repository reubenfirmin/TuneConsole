"""Immutable JSON evidence, separate from compact SQLite serving projections.

One record per file gives an exact idempotency boundary without rewriting a growing JSON array or
recovering torn JSONL appends. Publication is exclusive and atomic across threads/processes; readers
never see a half-written record. File addresses come from the evidence owner.
"""
from abc import ABC, abstractmethod
import hashlib
from . import fao
import json
import os
from pathlib import Path
import time
from contextlib import contextmanager, nullcontext, ExitStack

from yt_playlist.core.activity import check_cancellable_work
from .evidence_contract import artifact_components as _components, canonical
from .evidence_paths import KINDS, record_id
from .evidence_inventory import Inventory, RetentionInventory
from .evidence_retirement import RetentionPolicy, Retirements, plan_retirement
from yt_playlist.core import file_paths
from yt_playlist.core.fao import _sync_directory


class EvidenceConflict(ValueError):
    """An immutable record ID was reused for different evidence."""


class EvidenceBudgetExceeded(ValueError):
    """Evidence capacity is full; serving continues with unknown measurement coverage."""

    def __init__(self, message, *, required_bytes=0, used_bytes=None, budget_bytes=None):
        super().__init__(message)
        self.required_bytes = required_bytes
        self.used_bytes = used_bytes
        self.budget_bytes = budget_bytes


def root_for_database(path, memory_key):
    return file_paths.root_for_database(path, memory_key, 'evidence')


def directory(conn):
    return file_paths.directory(conn, 'evidence')


def library_byte_budget(recordings):
    """Reserve base event space plus replay context space proportional to saved music.

    Context arrays grow with the library. Allow 32 KiB per distinct library recording
    across retained snapshots, plus 32 MiB for menus/responses even in an empty library.
    There is no fixed upper ceiling; orphan collection remains independent of capacity.
    """
    return 32 * 1024 * 1024 + max(0, recordings) * 32 * 1024


def _mkdir(path):
    path.mkdir(parents=True, exist_ok=True)


class EvidenceLedger(ABC):
    def __init__(self, directory, byte_budget, *, opportunity_projection=None):
        self.directory = Path(directory)
        self.byte_budget = byte_budget
        self.opportunity_projection = opportunity_projection

    def project_opportunity(self, value):
        return self.opportunity_projection(value) if self.opportunity_projection else value

    @contextmanager
    def _budget(self):
        """Serialize reservations across processes; an interrupted reservation stays conservative."""
        _mkdir(self.directory)
        with (self.directory / ".budget").open("a+b") as stream:
            while True:
                check_cancellable_work()
                unlock = fao._try_file_lock(stream, exclusive=True)
                if unlock is not None:
                    break
                time.sleep(.025)
            try:
                stream.seek(0)
                recovered = False
                try:
                    used = int(stream.read())
                except ValueError:
                    recovered = True
                    used = sum(fao.read(path).info.logical_bytes for path in self.paths())
                def save(value):
                    stream.seek(0)
                    stream.truncate()
                    stream.write(str(value).encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                if recovered:
                    save(used)
                yield used, save
            finally:
                unlock()

    @abstractmethod
    def _path(self, kind, identity):
        """Return the selected or reserved path, or None for an unknown record."""

    @abstractmethod
    def _read_bytes(self, path):
        """Read evidence verified by its owner."""

    def paths(self, kind=None):
        return sorted(path for owner in ([kind] if kind is not None else KINDS)
                      for path in (self.directory / owner).glob('*/*.json'))

    def path_kind(self, path):
        return path.parts[-3]

    def get(self, kind, identity):
        path = self._path(kind, identity)
        if path is None:
            return None
        try:
            return self.read_path(path)
        except FileNotFoundError:
            return None

    def read_path(self, path):
        value = json.loads(self._read_bytes(path))
        return self.project_opportunity(value) if self.path_kind(path) == 'opportunity' else value

    def contains(self, kind, identity):
        path = self._path(kind, identity)
        return path is not None and path.is_file()

    def generation(self):
        """Constant-size event revision, read under the publication lock across processes."""
        return self.storage_state()[0]

    def storage_state(self):
        """Return (generation, used_bytes, budget_bytes) under one publication lock."""
        with self._budget() as (used, _save):
            try:
                gen = (self.directory / '.events').read_bytes().hex()
            except FileNotFoundError:
                gen = 'legacy'
            return gen, used, self.byte_budget

    def _advance_generation(self):
        # Advance before changing events while holding the publication lock.
        # A killed writer may cause an extra replay, but cannot hide a published event.
        with (self.directory / '.events').open('wb') as stream:
            stream.write(os.urandom(16))
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(self.directory)

    def put(self, kind, identity, value, *, artifact=None, _budget_state=None):
        """Publish once; identical retries reuse the record, conflicting IDs fail explicitly."""
        encoded = canonical(value)
        path = self._path(kind, identity)
        if path is None:
            raise ValueError('Listening evidence has no reservation')
        with self._budget() if _budget_state is None else nullcontext(_budget_state) as (used, save):
            existing = path.exists()
            # A collector may have released a shared component since a producer
            # read its manifest. Validate references under the publication lock,
            # so capture fails explicitly instead of publishing a dangling offer.
            dependencies = _components(value if kind == 'artifact' else artifact)
            if ((not existing or kind == 'artifact')
                    and any(not self.contains('artifact', component) for component in dependencies)):
                raise ValueError('Listening context component is no longer retained')
            if existing:
                if self._read_bytes(path) != encoded:
                    raise EvidenceConflict(f"Conflicting {kind} evidence: {identity}")
                if kind == 'artifact':
                    # Reusing an old immutable manifest starts a fresh preparation
                    # lease for its graph before a proposal/menu can reference it.
                    fao.write(path, encoded)
                return False
            artifact_data = canonical(artifact) if artifact is not None else None
            artifact_path = (self._path("artifact", hashlib.sha256(artifact_data).hexdigest())
                             if artifact_data is not None else None)
            if artifact_data is not None and artifact_path is None:
                raise ValueError('Listening context has no reservation')
            artifact_size = len(artifact_data) if artifact_path is not None and not artifact_path.exists() else 0
            if used + len(encoded) + artifact_size > self.byte_budget:
                raise EvidenceBudgetExceeded("Listening evidence storage is full",
                    required_bytes=len(encoded) + artifact_size, used_bytes=used,
                    budget_bytes=self.byte_budget)
            if kind in {'opportunity', 'response'}:
                self._advance_generation()
            save(used + len(encoded) + artifact_size)
            try:
                if artifact_size:
                    self._publish(artifact_path, artifact_data, "artifact", "context")
                return self._publish(path, encoded, kind, identity)
            except BaseException:
                save(used + (len(encoded) if path.exists() else 0)
                     + (artifact_size if artifact_path is not None and artifact_path.exists() else 0))
                raise

    def _publish(self, path, encoded, kind, identity, *, age=None):
        existing = path.is_file()
        try:
            fao.write(path, fao.Content(encoded, metadata=age))
        except fao.CorruptFile as exc:
            raise EvidenceConflict(f"Conflicting {kind} evidence: {identity}") from exc
        return not existing

    def artifact(self, value):
        identity = hashlib.sha256(canonical(value)).hexdigest()
        self.put("artifact", identity, value)
        return identity

    def records(self, kind):
        """An immutable inventory for background replay; request paths use exact-ID lookup."""
        if kind not in KINDS:
            raise ValueError("Unsupported evidence kind")
        paths = self.paths(kind)
        records = []
        for path in paths:
            check_cancellable_work()
            try:
                value = json.loads(self._read_bytes(path))
                value = self.project_opportunity(value) if kind == 'opportunity' else value
                if value is not None:
                    records.append(value)
            except FileNotFoundError:
                # Another application's maintenance can retire an unanswered old menu.
                continue
        return records

    def maintain(self, before, *, pending_protection=None, retire_references=None, progress=None,
                 should_yield=None, _budget_state=None, _inventory=None, _defer_reconciliation=False, **retention):
        """Retire old unanswered menus and orphan artifacts; preserve choice/correction inputs.

        At 90% capacity, retire the oldest unanswered menus until 30% is free.
        Explicit responses, current offers and in-flight captures always survive.
        A pending publication may reclaim optional acknowledged diagnostic graphs
        before considering unanswered menus. Protected roots always survive.
        """
        with self._budget() if _budget_state is None else nullcontext(_budget_state) as (_used, save), ExitStack() as leases:
            policy = RetentionPolicy(before, self.byte_budget, **retention)
            retirements = Retirements(self.directory)
            had_retirements = bool(retirements.offers or retirements.checkpoints or retirements.files)
            inventory = Inventory(self, progress=progress).scan(should_yield=should_yield) if _inventory is None else _inventory
            if inventory is None:
                return {'deferred': True}
            # Inventory decodes immutable evidence and saves completed prefixes.
            # It must not exclude serving readers for that potentially long
            # calculation. The budget lease fences other writers/collectors;
            # acquire the reader fence only after the inventory is complete.
            stream = leases.enter_context((self.directory / '.readers.lock').open('a+b'))
            unlock = fao._try_file_lock(stream, exclusive=True)
            if unlock is None:
                return {'deferred': True}
            leases.callback(unlock)
            records = RetentionInventory(self, inventory)
            plan = plan_retirement(records, policy, retirements)
            if progress is not None:
                progress['checkpoints'] = len(plan.compacted_contexts)
            offers, sizes = records.offers, records.sizes
            retired, removed, retired_checkpoints = plan.retired, plan.paths, plan.checkpoints
            guard = pending_protection() if pending_protection is not None else nullcontext(((), ()))
            with guard as (pending_artifacts, pending_opportunities):
                # Admissions can continue throughout inventory and planning. Take
                # their current pins under the admission lock only for deletion.
                # The budget lock already excludes durable writers throughout.
                pending_opportunities = set(pending_opportunities)
                pending_roots = set(pending_artifacts)
                pending_paths = set()
                for oid in pending_opportunities:
                    pending_paths.update(records.offer_paths(oid))
                    retired.discard(oid)
                    plan.pressure_retired.discard(oid)
                    if oid in offers:
                        identity = offers[oid]['context']
                        pending_roots.add(identity)
                        if offers[oid].get('album_pool'):
                            pending_roots.add(offers[oid]['album_pool'])
                        pending_paths.add(self._path('checkpoint', identity))
                pending_artifact_paths = records.closure(pending_roots)
                pending_paths.update(pending_artifact_paths)
                removed.difference_update(pending_paths)
                # A stale pin to an absent offer cannot authorize deleting its
                # remaining events or acknowledging reconciliation as complete.
                unfinished_protected = (retirements.offers - offers.keys()) & (plan.protected | pending_opportunities)
                retirements.offers = retired | unfinished_protected
                retirements.checkpoints = {identity for identity, path in retired_checkpoints.items()
                                           if (path is None or path in removed) and isinstance(identity, str)}
                # Publish intent before the first unlink. Existing evidence and
                # current pins, rather than this journal, still decide eligibility.
                if _defer_reconciliation:
                    retirements.files.update(identity for path in removed & inventory.keys()
                                              if (identity := record_id(path)) is not None)
                if had_retirements or removed or retirements.offers or retirements.checkpoints:
                    retirements.save()
                if retired:
                    self._advance_generation()
                planned = removed
                removed = set()
                # Retire menus/events before their now-unreferenced context.
                # Stable ordering also makes every unlink boundary reproducible.
                paths = sorted(planned, key=lambda path:
                               (path.parts[-3] not in {'opportunity', 'response'}, str(path)))
                for path in paths:
                    check_cancellable_work()
                    if fao.delete(path, missing_ok=True):
                        removed.add(path)
                completed_offers = {oid for oid in retired
                                    if all(not path.exists() for path in records.offer_paths(oid))}
                completed_checkpoints = {identity for identity in retirements.checkpoints
                                         if (path := retired_checkpoints[identity]) is None or not path.exists()}
                if not _defer_reconciliation:
                    retirements.reconcile(completed_offers, completed_checkpoints, retire_references)
                if not _defer_reconciliation and retire_references is not None and not (completed_offers or completed_checkpoints):
                    # Preserve ordinary dictionary orphan collection on idle turns.
                    retire_references([], [])
                deferred = bool(retirements.offers or retirements.checkpoints
                                or any(path.exists() for path in planned))
            surviving_contexts = {offer['context'] for oid, offer in offers.items() if oid not in retired}
            # The lock excludes writers; only old abandoned staging files may be removed.
            for path in self.directory.glob("*/*/.pending-*"):
                path.unlink(missing_ok=True)
            # Writers remain fenced by _budget. The validated inventory and
            # completed unlinks give the exact total without rereading every
            # surviving file while readers are excluded.
            used = sum(sizes.values()) - sum(sizes.get(path, 0) for path in removed)
            save(used)
            reconciliation = ({'_retirement_offers': completed_offers, '_retirement_checkpoints': completed_checkpoints,
                               '_unlink_deferred': any(path.exists() for path in planned)}
                              if _defer_reconciliation else {})
            required_bytes = policy.required_bytes
            return {**reconciliation, "used_bytes": used, "budget_bytes": self.byte_budget, "deferred": deferred,
                    "required_bytes": required_bytes,
                    "available_bytes": max(0, self.byte_budget - used),
                    "shortfall_bytes": max(0, used + required_bytes - self.byte_budget),
                    "reclaimed_optional_bytes": sum(sizes.get(path, 0) for path in plan.reclaimed_optional_paths & removed),
                    "retired_unanswered": len(completed_offers),
                    "retired_for_capacity": len(plan.pressure_retired & completed_offers),
                    "compacted_contexts": len(surviving_contexts & plan.compacted_contexts),
                    "unacknowledged_contexts": len(surviving_contexts - plan.compacted_contexts),
                    "optional_context_bytes": sum(sizes.get(path, 0) for path in plan.optional_paths
                                                  if path not in removed and path not in pending_artifact_paths),
                    "protected_artifact_bytes": sum(sizes.get(path, 0) for path in records.edges
                        if path not in removed and (path in pending_artifact_paths
                            or plan.references[path] and path not in plan.optional_paths)),
                    "full": used >= self.byte_budget or used + required_bytes > self.byte_budget}
