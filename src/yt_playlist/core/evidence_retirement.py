"""Durable reference-retirement intent across interrupted evidence unlinks.

Only identities are retained here. Each turn derives deletions again from live
evidence and current protection; this is never permission to replay stale paths.
Unlike the inventory cache, this record must survive until reconciliation ends.
"""
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
import json

from . import fao
from .evidence_contract import canonical
from .evidence_paths import maintenance_path

BATCH = 32


class Retirements:
    def __init__(self, directory):
        self.path = maintenance_path(directory, 1, 'retirements')
        try:
            value = json.loads(fao.read(self.path).bytes)
        except FileNotFoundError:
            value = {'schema': 1, 'offers': [], 'checkpoints': []}
        if (not isinstance(value, dict) or value.get('schema') != 1
                or any(not isinstance(value.get(key), list)
                       or any(not isinstance(identity, str) for identity in value[key])
                       for key in ('offers', 'checkpoints'))):
            raise ValueError('Invalid evidence retirement intent')
        files = value.get('files', [])
        if not isinstance(files, list) or any(type(identity) is not int or identity <= 0 for identity in files):
            raise ValueError('Invalid evidence file retirement intent')
        self.offers = set(value['offers'])
        self.checkpoints = set(value['checkpoints'])
        self.files = set(files)

    def save(self):
        fao.write(self.path, canonical({'schema': 1, 'offers': sorted(self.offers),
                                        'checkpoints': sorted(self.checkpoints), 'files': sorted(self.files)}))

    def reconcile(self, offers, checkpoints, callback):
        # Commit small prefixes. A cutoff during/after a SQL callback repeats at
        # most this idempotent batch; it cannot lose the remaining identities.
        offers, checkpoints = sorted(offers), sorted(checkpoints)
        while offers or checkpoints:
            batch_offers, batch_checkpoints = offers[:BATCH], checkpoints[:BATCH]
            if callback is not None:
                callback(batch_offers, batch_checkpoints)
            self.offers.difference_update(batch_offers)
            self.checkpoints.difference_update(batch_checkpoints)
            self.save()
            del offers[:BATCH]
            del checkpoints[:BATCH]


@dataclass(frozen=True)
class RetentionPolicy:
    before: float
    byte_budget: int
    orphan_before: float | None = None
    pressure_before: float | None = None
    context_before: float | None = None
    context_byte_budget: int = 0
    required_bytes: int = 0
    protected_artifacts: Collection[str] = ()
    protected_opportunities: Collection[str] = ()
    compacted_contexts: Collection[str] | None = ()


@dataclass
class RetirementPlan:
    paths: set
    retired: set
    protected: set
    checkpoints: dict
    pressure_retired: set
    compacted_contexts: set
    optional_paths: set
    reclaimed_optional_paths: set
    references: Counter


def _expired_offers(records, policy, retirements):
    before, offers, events = policy.before, records.offers, records.events
    durable = {event["opportunity_id"] for event in events
               if event["kind"] not in {"visible", "open"}}
    protected = durable | set(policy.protected_opportunities)
    resuming = retirements.offers - offers.keys()
    # Capacity can admit menus newer than ordinary expiry. Once their
    # offer is gone, leftover passive events cannot undo that admission.
    # Durable responses and current capture pins still protect them.
    protected.update(event['opportunity_id'] for event in events
                     if event['observed_at'] >= before and event['opportunity_id'] not in resuming)
    retired = {oid for oid, offer in offers.items()
               if offer["observed_at"] < before and oid not in protected}
    # A preceding slice may have removed the offer before its events or
    # SQL owners. Its durable intent supplies the missing association.
    retired.update(resuming - protected)
    return retired, protected, durable


@dataclass
class _RetainedContexts:
    references: Counter
    descriptors: dict
    contexts: dict
    compacted: set
    candidates: list
    optional: set
    optional_paths: set

    def release_components(self, paths):
        """Free components only when the last retained owner releases them."""
        freed = set()
        for path in paths:
            self.references[path] -= 1
            if not self.references[path]:
                freed.add(path)
        return freed


def _retain_contexts(records, policy, retired):
    inventory, sizes, offers = records.entries, records.sizes, records.offers
    edges, artifacts = records.edges, records.edges.keys()
    compacted_contexts = policy.compacted_contexts
    orphan_before = policy.before if policy.orphan_before is None else policy.orphan_before
    # Cache edges, not decoded model arrays. Shared components are read once.
    pinned = set(policy.protected_artifacts)
    for path in artifacts:
        if inventory[path]['mtime'] >= orphan_before:
            pinned.update(edges[path])
    references = Counter(records.closure(pinned))
    references.update(path for path in artifacts if inventory[path]['mtime'] >= orphan_before)
    # Album descriptors are attribution inputs, like mix descriptors.
    # They survive release of optional model replay context and are
    # released only after their last retained menu is retired.
    descriptors = {oid: records.closure([offer['album_pool']]) if offer.get('album_pool') else set()
                   for oid, offer in offers.items()}
    for oid, paths in descriptors.items():
        if oid not in retired:
            references.update(paths)
    # A caller acknowledges compact, correction-capable inputs only after
    # successful learning publication. Raw contexts then become optional diagnostics.
    compacted_contexts = (set(compacted_contexts) if compacted_contexts is not None else
        {entry['data']['source_context'] for path, entry in inventory.items()
         if records.kind(path) == 'checkpoint' and entry['data']['acknowledged']})
    mandatory = {offer['context'] for oid, offer in offers.items() if oid not in retired
                 and (offer['context'] not in compacted_contexts or oid in policy.protected_opportunities)}
    mandatory_paths = records.closure(mandatory)
    optional, optional_paths = set(), set()
    candidates = sorted((offer for oid, offer in offers.items() if oid not in retired
                         and offer['context'] in compacted_contexts
                         and offer['context'] not in mandatory),
                        key=lambda offer: (-offer['observed_at'], offer['id']))
    for offer in candidates:
        if policy.context_before is None or offer['observed_at'] < policy.context_before:
            continue
        paths = records.closure([offer['context']])
        extra = {path for path in paths if not references[path]} - mandatory_paths - optional_paths
        if sum(sizes.get(path, 0) for path in optional_paths | extra) <= policy.context_byte_budget:
            optional.add(offer['context'])
            optional_paths.update(extra)
    contexts = {oid: (records.closure([offer['context']]) if offer['context'] in mandatory | optional else set())
                for oid, offer in offers.items()}
    for oid, context in contexts.items():
        if oid not in retired:
            references.update(context)
    return _RetainedContexts(references, descriptors, contexts, compacted_contexts,
                             candidates, optional, optional_paths)


def plan_retirement(records, policy, retirements):
    """Decide what can expire before the ledger checks in-flight captures."""
    before, offers, events = policy.before, records.offers, records.events
    inventory, sizes, artifacts = records.entries, records.sizes, records.edges.keys()
    retired, protected, durable = _expired_offers(records, policy, retirements)
    retained = _retain_contexts(records, policy, retired)
    removed = {path for oid in retired for path in records.offer_paths(oid)}
    removed.update(path for path in artifacts if not retained.references[path])
    for path, entry in inventory.items():
        if records.kind(path) == 'orphan' or records.kind(path) == 'report' and entry['data'] < before:
            removed.add(path)
    used = sum(size for path, size in sizes.items() if path not in removed)
    reclaimed_optional_paths = set()
    if policy.required_bytes and used + policy.required_bytes > policy.byte_budget:
        owners = {}
        for oid, offer in offers.items():
            if oid not in retired:
                owners.setdefault(offer['context'], []).append(oid)
        # The diagnostic allowance is a ceiling. Release oldest optional
        # graphs until the complete pending record and manifest can fit.
        # Reference counts preserve shared mandatory/prepared components.
        for offer in reversed(retained.candidates):
            if used + policy.required_bytes <= policy.byte_budget:
                break
            identity = offer['context']
            if identity not in retained.optional:
                continue
            retained.optional.remove(identity)
            freed = set()
            for oid in owners[identity]:
                freed.update(retained.release_components(retained.contexts[oid]))
                retained.contexts[oid] = set()
            freed -= removed
            released = sum(sizes.get(path, 0) for path in freed)
            used -= released
            reclaimed_optional_paths.update(freed)
            removed.update(freed)
    pressure_retired = set()
    if policy.pressure_before is not None and used > policy.byte_budget * .9:
        recent = {event['opportunity_id'] for event in events
                  if event['observed_at'] >= policy.pressure_before}
        candidates = sorted((offer for oid, offer in offers.items()
            if oid not in retired | durable | set(policy.protected_opportunities) | recent
            and offer['observed_at'] < policy.pressure_before),
            key=lambda offer: (offer['observed_at'], offer['id']))
        for offer in candidates:
            if used <= policy.byte_budget * .7:
                break
            oid = offer['id']
            retired.add(oid)
            pressure_retired.add(oid)
            freed = set(records.offer_paths(oid))
            freed.update(retained.release_components(retained.contexts[oid]))
            freed.update(retained.release_components(retained.descriptors[oid]))
            used -= sum(sizes.get(path, 0) for path in freed - removed)
            removed.update(freed)
    surviving_contexts = {offer['context'] for oid, offer in offers.items() if oid not in retired}
    retired_checkpoints = {}
    for path, entry in inventory.items():
        if records.kind(path) == 'checkpoint' and entry['data']['source_context'] not in surviving_contexts:
            removed.add(path)
            retired_checkpoints[entry['data']['source_context']] = path
    for identity in retirements.checkpoints - surviving_contexts:
        path = records.path('checkpoint', identity)
        if path is not None:
            removed.add(path)
        retired_checkpoints[identity] = path
    return RetirementPlan(removed, retired, protected, retired_checkpoints, pressure_retired,
                          retained.compacted, retained.optional_paths, reclaimed_optional_paths,
                          retained.references)
