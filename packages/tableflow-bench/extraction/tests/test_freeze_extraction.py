"""Local release integrity tests; no inference, datasets or services."""

import importlib.util
import json
from pathlib import Path
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location('freeze_extraction', ROOT / 'scripts/freeze_extraction.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


@pytest.mark.parametrize('name', ['../oops', '/tmp/oops', 'C:/oops', 'x\\y', 'x/../y', 'x//y'])
def test_unsafe_archive_paths(name):
    with pytest.raises(ValueError):
        release.safe_path(name)


def test_secret_refused_without_echo(tmp_path):
    secret = 'sk-' + 'z' * 32
    (tmp_path / 'source.py').write_text('KEY = ' + repr(secret))
    with pytest.raises(ValueError) as error:
        release.inspect(tmp_path, ['source.py'])
    assert secret not in str(error.value)


def test_syntax_failure(tmp_path):
    (tmp_path / 'bad.py').write_text('if :')
    with pytest.raises(SyntaxError):
        release.inspect(tmp_path, ['bad.py'])


def make_archive(path, body=b'pass\n', extra=False):
    row = {'path': 'source.py', 'category': 'product', 'bytes': 5,
           'sha256': release.hashlib.sha256(b'pass\n').hexdigest()}
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('source.py', body)
        archive.writestr('FREEZE_MANIFEST.json', json.dumps({'files': [row]}))
        if extra:
            archive.writestr('extra.txt', 'not manifested')


def test_verified_archive(tmp_path):
    path = tmp_path / 'release.zip'
    make_archive(path)
    assert release.verify(path)['verified']


def test_corrupted_archive(tmp_path):
    path = tmp_path / 'release.zip'
    make_archive(path, body=b'fail\n')
    with pytest.raises(ValueError, match='hash mismatch'):
        release.verify(path)


def test_unmanifested_archive(tmp_path):
    path = tmp_path / 'release.zip'
    make_archive(path, extra=True)
    with pytest.raises(ValueError, match='inventory mismatch'):
        release.verify(path)


def test_selected_scope_no_private_data():
    names = release.selected(ROOT)
    assert 'scripts/freeze_extraction.py' in names
    assert 'experiments/run_repair_gap_iteration.py' in names
    assert 'experiments/bird_repair_protocol_candidate.patch' in names
    assert not any(n.startswith(('runs/', 'external/', '.venv/', 'experiments/extraction_post39_')) for n in names)
    assert not any(n.endswith(('.duckdb', '.sqlite', '.env')) or 'config.local' in n for n in names)


def test_freeze_existing_destination_refused(tmp_path):
    path = tmp_path / 'exists.zip'
    path.touch()
    with pytest.raises(ValueError, match='never overwrite'):
        release.freeze(ROOT, path)
