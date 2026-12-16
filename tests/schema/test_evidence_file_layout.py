"""The upgrade transfers listening evidence and resumes interrupted retirement."""
import hashlib

import pytest

from yt_playlist.core import evidence_ledger, fao
from yt_playlist.core.evidence_contract import canonical
from yt_playlist.core.evidence_paths import record_path
from yt_playlist.core.evidence_retirement import Retirements
from yt_playlist.core.migrations import evidence_file_layout as migration
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import evidence_file_writes


def _installed(ledger, kind, identity, value):
    token = hashlib.sha256(identity.encode()).hexdigest()
    path = ledger.directory / kind / token[:2] / (token + '.json')
    fao.write(path, canonical(value))
    return path


def test_migrate_evidence_after_rollback_and_retire_only_after_commit(file_backed_store):
    store = file_backed_store
    ledger = store.rec_ledger.evidence()
    artifact = {'feature': [0.2, 0.7]}
    context = hashlib.sha256(canonical(artifact)).hexdigest()
    records = {
        ('opportunity', 'old'): {'id': 'old', 'context': context, 'observed_at': 1},
        ('response', 'chosen'): {'id': 'chosen', 'opportunity_id': 'old', 'kind': 'choice', 'observed_at': 2},
        ('artifact', context): artifact,
        ('checkpoint', context): {'source_context': context},
        ('report', 'record'): {'id': 'record', 'report': {'at': 1}},
        ('forecast', 'estimate'): {'id': 'estimate'},
    }
    current = ledger.artifact({'current': True})
    address = ledger._path('artifact', current)
    old = {key: _installed(ledger, *key, value) for key, value in records.items()}
    old['opportunity', 'old'].write_bytes(canonical(records['opportunity', 'old']))
    journal = ledger.directory / '.retention-retirements'
    fao.write(journal, canonical({'schema': 1, 'offers': ['gone'], 'checkpoints': ['missing']}))
    assert ledger.get('artifact', context) is None
    assert not ledger.contains('artifact', context)
    assert ledger.records('response') == []
    assert ledger.read_path(old['response', 'chosen']) is None
    with pytest.raises(FileNotFoundError):
        ledger.read(old['response', 'chosen'])
    with pytest.raises(RuntimeError, match='interrupted'), store.conn.atomic():
        migration.install(store.conn, None)
        raise RuntimeError('interrupted')
    assert all(path.is_file() for path in old.values())
    with store.conn.atomic():
        migration.install(store.conn, None)
        migration.validate(store.conn)
    assert ledger._path('artifact', current) == address
    assert journal.exists()
    assert Retirements(ledger.directory).checkpoints == {'missing'}
    migration.cleanup(store.conn)
    migration.cleanup(store.conn)
    assert not journal.exists()
    root = evidence_ledger.directory(store.conn)
    references = {record_path(root, kind, identity)
                  for (kind, _), (identity, _, _) in evidence_file_writes.references(store.conn).items()}
    assert references == {address, *(ledger._path(*key) for key in records)}
    for key, value in records.items():
        assert not old[key].exists()
        assert ledger._path(*key).stem.isdecimal()
        assert ledger.get(*key) == value
    callbacks = []
    ledger.maintain(0, retire_references=lambda offers, contexts: callbacks.append((offers, contexts)))
    assert callbacks == [(['gone'], ['missing'])]
    assert ledger.get('artifact', context) == artifact


def test_conflict_preserves_existing_selection_and_installed_record(file_backed_store):
    store = file_backed_store
    ledger = store.rec_ledger.evidence()
    ledger.put('response', 'action', {'id': 'action', 'value': 'current'})
    old = _installed(ledger, 'response', 'action', {'id': 'action', 'value': 'different'})
    with pytest.raises(MigrationError, match='Conflicting'), store.conn.atomic():
        migration.install(store.conn, None)
    assert old.is_file()
    assert ledger.get('response', 'action')['value'] == 'current'


def test_upgrade_ignores_links_to_external_records_and_journals(file_backed_store, tmp_path):
    store = file_backed_store
    root = store.rec_ledger.evidence().directory
    outside = tmp_path / 'outside'
    outside.mkdir()
    source = outside / ('a' * 64 + '.json')
    fao.write(source, b'{}')
    (root / 'response').mkdir(parents=True)
    (root / 'response' / 'aa').symlink_to(outside, target_is_directory=True)
    (root / '.retention-retirements').symlink_to(source)
    assert not list(migration.installed_records(root))
    with store.conn.atomic():
        migration.install(store.conn, None)
    migration.cleanup(store.conn)
    assert (root / '.retention-retirements').is_symlink()
    assert fao.read(source).bytes == b'{}'
