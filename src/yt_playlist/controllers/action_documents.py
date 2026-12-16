"""Compose action documents from detached SQL facts and protected recovery files."""
from collections import OrderedDict
import json
import threading

from yt_playlist.core import action_policy
from yt_playlist.repos.models import Action
from yt_playlist.util.action_kinds import COPY_PLAYLIST

_GENERATED_COPY_LOCK = threading.Lock()
_GENERATED_COPY_CACHE: OrderedDict[tuple, bool] = OrderedDict()
_GENERATED_COPY_MAX = 4096


class ActionDocuments:
    def __init__(self, files):
        self.files = files

    def read(self, row, kind, owner):
        reference = tuple(row[key] for key in ('recovery_filename', 'recovery_digest', 'recovery_bytes'))
        return self.files.read(reference, kind=kind, owner=owner)

    def action(self, facts):
        if facts is None:
            return None
        row = facts['row']
        value = self.document(facts)
        return Action(row['id'], row['kind'],
            value['params'], value['plan'], value['undo'], row['status'], row['created_at'], row['executed_at'],
            row['revision'], row['execution_token'])

    def draft(self, row):
        return self.read(row, 'action-draft', row['id'])

    def is_generated_copy(self, row):
        """Return whether a copy_playlist header represents a generated recommendation copy."""
        if row['kind'] != COPY_PLAYLIST:
            return False
        digest = row.get('recovery_digest')
        key = (row.get('recovery_filename'), digest) if digest else None
        if key is not None:
            with _GENERATED_COPY_LOCK:
                cached = _GENERATED_COPY_CACHE.get(key)
                if cached is not None:
                    _GENERATED_COPY_CACHE.move_to_end(key)
                    return cached
        value = self.read(row, 'action', row['id'])
        params = action_policy.decode((value or {}).get('params'))
        result = isinstance(params, dict) and params.get('source') == 'recommendations' and 'group' in params
        if key is not None:
            with _GENERATED_COPY_LOCK:
                _GENERATED_COPY_CACHE[key] = result
                _GENERATED_COPY_CACHE.move_to_end(key)
                while len(_GENERATED_COPY_CACHE) > _GENERATED_COPY_MAX:
                    _GENERATED_COPY_CACHE.popitem(last=False)
        return result

    def document(self, facts):
        row = facts['row']
        if row['kind'] == 'merge_draft':
            return dict(self.draft(row), plan=row['draft_signature'])
        value = self.read(row, 'action', row['id'])
        targets = {target['id']: target for target in facts['targets']}
        slots = {(target['role'], target['position']): target for target in targets.values()}
        placement = slots.get(('placement', 0))
        if row['kind'] == 'plan' or placement is not None:
            params = action_policy.decode(value['params']) if row['kind'] == 'plan' else None
            plan = action_policy.decode(value['plan'])
            if row['kind'] == 'plan' and isinstance(params, dict) and isinstance(plan, dict):
                params['mode'] = row['execution_mode']
                for role, field in (('source', 'source'), ('destination', 'target')):
                    target = slots.get((role, 0))
                    if target:
                        params[field] = target['membership_ref_id'] if target['membership_ref_id'] is not None else target['unresolved_membership_ref_id']
                        if role == 'source':
                            params['source_ytm'] = target['provider_playlist_id_snapshot']
                value['params'] = json.dumps(params)
            if placement is not None and isinstance(plan, dict):
                plan['playlist_id'] = placement['membership_ref_id'] if placement['membership_ref_id'] is not None else placement['unresolved_membership_ref_id']
                plan.setdefault('after_video_id', None)
                plan.setdefault('video_ids', [])
                value['plan'] = json.dumps(plan)
        if not value.get('undo'):
            return value
        undo = action_policy.decode(value['undo'])
        if not isinstance(undo, dict):
            return value
        changed = False
        if undo.get('backup'):
            undo['backup'] = action_policy.relocate_backup(facts['backups'], undo['backup'])
            changed = True
        if 'backups' in undo:
            undo['backups'] = [action_policy.relocate_backup(facts['backups'], filename) for filename in undo['backups']]
            changed = True
        for step in facts['steps']:
            if step['operation'] == 'place_tracks':
                continue
            entry = self.read(step, 'action-step', step['id'])
            entry['phase'] = step['phase']
            if step['backup_filename'] is not None:
                field = 'deletion_backup' if step['operation'] == 'delete_copy' else 'backup'
                entry[field] = action_policy.relocate_backup(facts['backups'], step['backup_filename'])
            for column, field in (('creation_marker', 'marker'), ('created_provider_id_snapshot', 'created_id'),
                                  ('original_survived', 'original_survived')):
                if step[column] is not None:
                    entry[field] = bool(step[column]) if field == 'original_survived' else step[column]
            if step['observed_status'] == 'unknown':
                entry['observed'] = None
            if step['operation'] == 'delete_playlist':
                target = targets[step['target_id']]
                entry['identity'] = target['account_id'] if target['account_id'] is not None else target['unresolved_account_id']
                entry['ytm'] = target['provider_playlist_id_snapshot']
            entries, index = action_policy.recovery_entry(undo, step)
            entries[index] = entry
            changed = True
        if changed:
            value['undo'] = json.dumps(undo)
        return value
