"""Unit tests for shared sharded-path, strict-JSON, and garbage-cursor helpers."""
from dataclasses import replace
from pathlib import Path
import time

import pytest

from yt_playlist.core import bounded_json, fao, file_collection, file_paths


def test_sharded_id_path_and_parse_roundtrip():
    path = file_paths.sharded_id_path(42, prefix=('recording', 'by-id'), suffix='.bin')
    assert path == Path('recording/by-id/2a/42.bin')
    assert file_paths.parse_sharded_id(path, prefix=('recording', 'by-id'), suffix='.bin') == 42
    assert file_paths.parse_sharded_id(Path('/root') / path, prefix=('recording', 'by-id'), suffix='.bin') == 42


def test_sharded_id_path_supports_optional_hex_ids():
    digest = 'ab' + '0' * 30
    path = file_paths.sharded_id_path(digest, hex_length=32)
    assert path == Path('by-id/ab/' + digest + '.json')
    assert file_paths.parse_sharded_id(path, hex_length=32) == digest


@pytest.mark.parametrize('bad', [0, -1, True, False, 'abc', 'A' * 32, '0' * 31])
def test_sharded_id_path_rejects_invalid_identities(bad):
    with pytest.raises(ValueError, match='bad id'):
        file_paths.sharded_id_path(bad, hex_length=32, error='bad id')


@pytest.mark.parametrize('bad_path', [
    Path('by-id/00/42.json'),       # wrong shard for 42 (2a)
    Path('by-id/2a/042.json'),      # leading zero
    Path('by-id/2a/0.json'),        # zero id
    Path('other/2a/42.json'),       # wrong prefix
    Path('by-id/2a/42.bin'),        # wrong suffix
    Path('by-id/zz/42.json'),       # non-hex shard
])
def test_parse_sharded_id_rejects_non_canonical_paths(bad_path):
    assert file_paths.parse_sharded_id(bad_path) is None


def test_decode_json_rejects_nonfinite_numbers():
    assert bounded_json.decode_json(b'{"a": 1.5, "b": [true, null]}') == {'a': 1.5, 'b': [True, None]}
    for raw in (b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}', b'{"x": 1e999}'):
        with pytest.raises(ValueError, match='Non-finite'):
            bounded_json.decode_json(raw)


def test_scan_garbage_validates_budget_and_handles_blocked_reader(tmp_path):
    for bad_limit in (0, -1, 513, True, '10'):
        with pytest.raises(ValueError, match='custom budget'):
            with file_collection.scan_garbage(
                    object(), tmp_path, name='.scan.json', valid_shard=file_paths.is_shard_dir,
                    limit=bad_limit, classify=lambda p: p, budget_error='custom budget'):
                pass

    state = {}
    with file_collection.retained_reader(tmp_path):
        with file_collection.scan_garbage(
                object(), tmp_path, name='.scan.json', valid_shard=file_paths.is_shard_dir,
                limit=8, classify=lambda p: p, state=state) as items:
            assert list(items) == []
    assert state == {'blocked': True}


def test_scan_garbage_pages_and_respects_read_aged_info(tmp_path):
    owner = object()
    old_file = tmp_path / 'by-id' / '01' / '1.json'
    new_file = tmp_path / 'by-id' / '02' / '2.json'
    fao.write(old_file, b'{"v":1}')
    fao.write(new_file, b'{"v":2}')
    old_content = fao.read(old_file)
    fao.write(old_file, fao.Content(
        old_content.bytes, metadata=replace(old_content.info, mtime_ns=old_content.info.mtime_ns - 3600 * 10**9)))
    cutoff = time.time() - 60

    def classify(path):
        identity = file_paths.parse_sharded_id(path)
        if identity is None:
            return None
        info = file_collection.read_aged_info(path, cutoff)
        return (identity, info) if info is not None else None

    found = []
    pages = 0
    for _ in range(10):
        pages += 1
        state = {}
        with file_collection.scan_garbage(
                owner, tmp_path, name='.scan.json', valid_shard=file_paths.is_shard_dir,
                prefixes=('by-id',), limit=4, classify=classify, state=state) as items:
            found.extend(identity for identity, _ in items)
        if not state.get('more'):
            break
    assert pages >= 2
    assert set(found) == {1}
    assert (tmp_path / '.scan.json').is_file()
