"""Shared-model native paths preserve digest verification without SQLite."""
import hashlib

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.core import fao, vibe_model_files as files
from yt_playlist.core.evidence_ledger import canonical

pytestmark = pytest.mark.usefixtures('no_database')


def model(*, labeled=False):
    return {'format': 4, 'vibe': 'relax', 'configuration': {}, 'inputs': [
        {'measurement': 1, 'recording': 2, 'artists': [3], 'score': .8, 'support': .6,
         'input_digest': 'digest', **({'source': 'provider/v', 'version': 'v'} if labeled else {'source': 'provider'})}]}


def test_model_paths_use_reserved_ids_and_integrity_still_checks_exact_bytes(tmp_path):
    port, value = files.VibeModelFiles(tmp_path), model()
    generation, raw = port.describe(value)
    for identity in (257, 513):
        with port.stage_reserved(identity, generation, raw).prepared as prepared:
            prepared.publish()
        assert port.read(generation, identity) == value
        assert fao.read(tmp_path / files.relative(identity)).bytes == raw
    assert files.relative(257).as_posix() == 'by-id/01/257.json'
    assert fao.read(tmp_path / files.relative(257)).bytes == fao.read(tmp_path / files.relative(513)).bytes
    fao.write(tmp_path / files.relative(257), b'{}')
    with pytest.raises(fao.CorruptFile, match='differs'):
        port.read(generation, 257)
    with pytest.raises(ValueError, match='changed after reservation'):
        port.stage_reserved(3, generation, b'{}')


@pytest.mark.parametrize('version', [1, 2, 3, 4])
def test_retired_model_formats_and_labels_are_rejected_even_with_valid_digest(tmp_path, version):
    value = {**model(labeled=True), 'format': version}
    raw = canonical(value)
    fao.write(tmp_path / files.relative(1), raw)
    with pytest.raises(fao.CorruptFile):
        files.read(tmp_path, hashlib.sha256(raw).hexdigest(), 1)
    with pytest.raises(fao.CorruptFile):
        files.encode(value)


def test_only_reserved_ids_are_read_or_collected(tmp_path):
    port, value = files.VibeModelFiles(tmp_path), model()
    generation, raw = port.describe(value)
    fao.write(tmp_path / generation[:2] / f'{generation}.json', raw)
    staged = port.stage_reserved(1, generation, raw)
    try:
        staged.publish()
    finally:
        staged.close()
    with pytest.raises(fao.CorruptFile, match='missing'):
        port.read(generation, None)
    with pytest.raises(ValueError):
        files.relative(generation)
    found = set()
    for _ in range(4):
        with port.collection() as work:
            found.update(work.generations(32))
            work.save()
    assert found == {1}
