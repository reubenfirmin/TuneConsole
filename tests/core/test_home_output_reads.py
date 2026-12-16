"""Immutable display reuse still detects damaged or unavailable owned files."""
import json
from pathlib import Path

import pytest

from yt_playlist.core import fao, json_cache
from yt_playlist.repos import home_outputs, recommendation_outputs as files
from yt_playlist.core import recommendation_content as content
from yt_playlist.core.recommendation_files import RecommendationFiles


def write_part(root, encoded):
    files = RecommendationFiles(root)
    return files.publish_reserved(1, encoded, expected=files.describe(encoded))


@pytest.mark.parametrize('surface,value', [
    ('album_prepared', 'An album display'),
    ('radio_output', {'nested': [1]}),
])
def test_output_read_decodes_each_physical_read_once(tmp_path, monkeypatch, surface, value):
    filename, digest, size = write_part(tmp_path, files.encode(surface, '0', value))
    decode, decoded = content.decode, []

    def counted(*args, **kwargs):
        decoded.append(True)
        return decode(*args, **kwargs)

    monkeypatch.setattr(content, 'decode', counted)
    first = files.read(filename, digest, size, surface=surface, chunk_key='0')
    assert first == value
    assert len(decoded) == 1
    if isinstance(first, dict):
        first['nested'].append(2)
    assert files.read(filename, digest, size, surface=surface, chunk_key='0') == value
    assert len(decoded) == 2


@pytest.mark.parametrize('surface,chunk', [('home_discovery', '0'), ('album_prepared', 'different')])
def test_output_read_rejects_a_different_owner_after_a_valid_cached_read(tmp_path, surface, chunk):
    filename, digest, size = write_part(tmp_path, files.encode('album_prepared', '0', 'An album display'))
    assert files.read(filename, digest, size, surface='album_prepared', chunk_key='0') == 'An album display'
    with pytest.raises(ValueError, match='document or owner'):
        files.read(filename, digest, size, surface=surface, chunk_key=chunk)


def test_backup_read_keeps_validated_bytes_and_physical_age(tmp_path):
    encoded = files.encode('album_prepared', '0', 'An album display')
    filename, digest, size = write_part(tmp_path, encoded)
    restored, age = content.read_encoded(filename, digest, size,
                                         surface='album_prepared', chunk_key='0', with_age=True)
    assert restored == encoded and age.logical_bytes == size
    with pytest.raises(ValueError, match='document or owner'):
        content.read_encoded(filename, digest, size,
                             surface='home_discovery', chunk_key='0', with_age=True)


def test_preview_parts_skip_digests_and_a_missing_part_makes_the_preview_unavailable(tmp_path, monkeypatch):
    surface = 'adaptive_group_preview'
    encoded = files.encode(surface, '0', '{}')
    filename, _, size = write_part(tmp_path, encoded)

    def unexpected_hash(*args, **kwargs):
        pytest.fail('Serving the adaptive group preview must not hash its files')

    monkeypatch.setattr(fao.hashlib, 'sha256', unexpected_hash)
    manifest = ('unused', 2, [('0', filename, 'unused', size)])
    assert home_outputs.read_manifest(surface, *manifest) == '{}'
    Path(filename).unlink()
    assert home_outputs.read_manifest(surface, *manifest) is None


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf')])
def test_legacy_compressed_selection_rejects_nonfinite_nested_inputs(value):
    payload = json.dumps({'tracks': [{'musical': {'feature': value, 'other': 'x' * 100000}}]}, separators=(',', ':'))
    raw = json.dumps({json_cache.MARKER: json_cache.LEGACY_FORMAT, 'json': json_cache._pack(payload)},
                     separators=(',', ':'))
    with pytest.raises(ValueError, match='Non-finite'):
        home_outputs.prepare('album_prepared', raw, 1000)
