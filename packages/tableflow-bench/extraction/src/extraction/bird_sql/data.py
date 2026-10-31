"""Public-only model inputs and bounded extraction of the caller's BIRD archive."""

import hashlib
import json
from pathlib import Path, PurePosixPath
import sqlite3
import zipfile


def sha256(path):
    with Path(path).open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def load_cases(root):
    rows = json.loads((Path(root) / 'dev.json').read_text(encoding='utf-8'))
    if len(rows) != len({row['question_id'] for row in rows}):
        raise ValueError('Duplicate BIRD question identities.')
    return rows


def public_question(row):
    question = row['question']
    if not isinstance(question, str) or not question.strip():
        raise ValueError('A public question is required.')
    evidence = row.get('evidence') or ''
    if not isinstance(evidence, str):
        raise ValueError('Public evidence must be text.')
    return question + ('\n\nPublic evidence:\n' + evidence if evidence else '')


def extract_databases(root):
    root = Path(root).resolve()
    destination = root / 'dev_databases'
    if destination.exists():
        raise ValueError('Use existing verified data or a fresh extraction destination; do not overwrite.')
    expected = {row['db_id'] for row in load_cases(root)}
    with zipfile.ZipFile(root / 'dev_databases.zip') as archive:
        members = [row for row in archive.infolist() if not row.is_dir()
                   and '__MACOSX' not in PurePosixPath(row.filename).parts
                   and PurePosixPath(row.filename).name != '.DS_Store']
        if sum(row.file_size for row in members) > 2 * 1024 ** 3:
            raise ValueError('Unexpected database archive size.')
        for row in members:
            path = PurePosixPath(row.filename)
            if (path.is_absolute() or '..' in path.parts or '\\' in row.filename
                    or path.parts[0] != 'dev_databases' or len(path.parts) < 3
                    or path.parts[1] not in expected or (row.external_attr >> 16) & 0o170000 == 0o120000):
                raise ValueError('Unsafe or unexpected database archive member.')
        for row in members:
            archive.extract(row, root)
    return database_paths(root)


def database_paths(root):
    root = Path(root).resolve()
    expected = sorted({row['db_id'] for row in load_cases(root)})
    paths = {name: root / 'dev_databases' / name / (name + '.sqlite') for name in expected}
    if any(not path.is_file() or path.is_symlink() for path in paths.values()):
        raise ValueError('Each dev database must have one original SQLite file.')
    return paths


def datasource_specs(database):
    path = Path(database).resolve()
    if not path.is_file():
        raise ValueError('Existing SQLite database required.')
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    if not names:
        raise ValueError('No public tables.')
    return [{'id': index + 1, 'name': name, 'type': 'sqlite',
             'connection_config': {'database_path': str(path), 'table_name': name}}
            for index, name in enumerate(names)]


def select_cases(rows):
    """Fix one case per DB/difficulty using IDs, never SQL or observed outcomes."""
    seen, selected = set(), []
    for row in sorted(rows, key=lambda item: int(item['question_id'])):
        key = (row['db_id'], row['difficulty'])
        if key not in seen:
            seen.add(key)
            selected.append(row['question_id'])
    return selected
