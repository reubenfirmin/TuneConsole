"""Restartable retention metadata; immutable evidence remains the source of truth.

Save small prefixes before the worker's deadline. Revalidate every pathname on
each turn, so continuing publications and renewed preparation leases are seen
before deletion. The cache contains no captured model arrays or deletion intent.
"""
import json
import time

from . import fao
from .activity import check_cancellable_work
from .evidence_contract import artifact_components, canonical
from .evidence_paths import maintenance_path

SAVE_EVERY = 256
YIELD_CHECK_EVERY = 64


def _metadata(kind, value):
    if kind == 'artifact':
        return list(artifact_components(value))
    if kind == 'opportunity':
        # Keep enough original metadata to apply the current SQL projection on
        # every turn. A prepared legacy menu can acquire a different context.
        result = {key: value[key] for key in
                  ('id', 'context', 'observed_at', 'format', 'precision', 'album_pool') if key in value}
        result['at'] = value.get('at')
        if 'options' in value:
            result['options'] = [{'id': option['id']} for option in value['options']]
        return result
    if kind == 'response':
        return {key: value[key] for key in ('id', 'opportunity_id', 'kind', 'observed_at')}
    if kind == 'report':
        return value['report']['at']
    if kind == 'checkpoint':
        from .choice_checkpoints import validate
        identity = value.get('source_context')
        return {'source_context': identity, 'acknowledged': bool(validate(value, identity))}
    return None


class Inventory:
    def __init__(self, ledger, *, progress=None):
        self.ledger = ledger
        self.progress = progress if progress is not None else {}
        self.path = maintenance_path(ledger.directory, 1, 'inventory')
        try:
            saved = json.loads(fao.read(self.path).bytes)
            if not isinstance(saved, dict) or not isinstance(saved.get('entries'), dict):
                raise ValueError('Invalid retention inventory cache')
            self.entries = saved['entries'] if saved.get('schema') == 2 else {}
        except (FileNotFoundError, fao.CorruptFile, ValueError, KeyError, TypeError):
            # This is a reconstructible cache, never proof that evidence can
            # be retired. Damaged required evidence still fails its own read.
            self.entries = {}
        self.progress['files_saved'] = len(self.entries)
        self.dirty = 0

    def _entry_for_identity(self, key, kind, identity):
        entry = self.entries.get(key)
        if entry and entry['identity'] == list(identity) and entry.get('kind') == kind:
            if kind == 'opportunity' and 'at' not in entry['data']:
                return None
            return entry
        return None

    def cached(self, path, kind):
        key = str(path.relative_to(self.ledger.directory))
        if key not in self.entries:
            return None
        try:
            st = path.stat()
            entry = self._entry_for_identity(key, kind, fao._identity(st))
        except FileNotFoundError:
            return None
        return entry['data'] if entry else None

    def _save(self):
        if self.dirty:
            fao.write(self.path, canonical({'schema': 2, 'entries': self.entries}))
            self.progress['files_saved'] = len(self.entries)
            self.dirty = 0

    def scan(self, *, should_yield=None, previous=None):
        found = {}
        paths = self.ledger.paths()
        self.progress['files_total'] = len(paths)
        for index, path in enumerate(paths):
            if should_yield is not None and index % YIELD_CHECK_EVERY == 0 and should_yield():
                self._save()
                return None
            check_cancellable_work()
            if index and index % YIELD_CHECK_EVERY == 0:
                time.sleep(0)
            key = str(path.relative_to(self.ledger.directory))
            try:
                st = path.stat()
                identity = fao._identity(st)
                kind = self.ledger.path_kind(path)
                prev = previous.get(path) if previous is not None else None
                if prev is not None and prev['identity'] == list(identity) and prev.get('kind') == kind:
                    entry = prev
                    if self.entries.get(key) != entry:
                        self.entries[key] = entry
                else:
                    entry = self._entry_for_identity(key, kind, identity)
                if entry is None:
                    info = fao.read(path).info
                    value = json.loads(self.ledger._read_bytes(path)) if kind != 'orphan' else None
                    entry = dict(identity=list(info.identity), size=info.logical_bytes,
                                 mtime=info.mtime_ns / 1e9, kind=kind, data=_metadata(kind, value))
                    self.entries[key] = entry
                    self.dirty += 1
                    if self.dirty >= SAVE_EVERY:
                        self._save()
                found[path] = entry
                self.progress['files_checked'] = len(found)
            except FileNotFoundError:
                continue
        stale = set(self.entries) - {str(path.relative_to(self.ledger.directory)) for path in found}
        for key in stale:
            del self.entries[key]
        self.dirty += bool(stale)
        self._save()
        return found


class RetentionInventory:
    """Index an already scanned set of files without rereading the evidence."""

    def __init__(self, ledger, entries):
        self.entries = entries
        self.path, self.kind = ledger._path, ledger.path_kind
        self.sizes = {path: entry['size'] for path, entry in entries.items()}
        self.offers, self.events, self.responses, self.edges = {}, [], {}, {}
        for path, entry in entries.items():
            kind = self.kind(path)
            if kind == 'opportunity':
                offer = ledger.project_opportunity(entry['data'])
                if offer is not None:
                    self.offers[offer['id']] = offer
            elif kind == 'response':
                event = entry['data']
                self.events.append(event)
                self.responses.setdefault(event['opportunity_id'], []).append(path)
            elif kind == 'artifact':
                self.edges[path] = entry['data']

    def offer_paths(self, identity):
        path = self.path('opportunity', identity)
        return ([] if path is None else [path]) + list(self.responses.get(identity, ()))

    def closure(self, roots):
        """Find all components of shared model and album artifacts."""
        pending, seen = list(roots), set()
        while pending:
            identity = pending.pop()
            if identity not in seen:
                seen.add(identity)
                pending.extend(self.edges.get(self.path('artifact', identity), ()))
        return {path for identity in seen if (path := self.path('artifact', identity)) is not None}
