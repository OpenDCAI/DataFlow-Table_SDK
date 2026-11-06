"""Reconstitute an isolated runtime by recorded hashes, without changing old locks."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
CODE_PATHS = ('src', 'experiments', 'packages/tableflow-bench/extraction/src',
              'packages/tableflow-bench/extraction/scripts',
              'packages/tableflow-bench/extraction/manifests',
              'packages/tableflow-bench/extraction/tests', 'scripts',
              '.gitignore', 'config.py', 'pyproject.toml')


def digest(body):
    return hashlib.sha256(body).hexdigest()


def safe_path(root, relative):
    path = (root / relative).resolve()
    if (Path(relative).is_absolute() or not path.is_relative_to(root.resolve())
            or any(part.casefold() in {'.git', 'config.local.py', '.env'} for part in Path(relative).parts)):
        raise ValueError('Runtime restoration requires a non-secret relative code path.')
    return path


def matching_bytes(relative, expected, *, repo=ROOT, revision='9197c89'):
    source = safe_path(repo, relative)
    if source.is_file() and digest(source.read_bytes()) == expected:
        return source.read_bytes(), 'existing_recorded_hash'
    raw = subprocess.check_output(['git', 'show', revision + ':' + Path(relative).as_posix()], cwd=repo)
    lf = raw.replace(b'\r\n', b'\n')
    for value in (raw, lf, lf.replace(b'\n', b'\r\n')):
        if digest(value) == expected:
            return value, 'immutable_git_content_with_verified_line_endings'
    raise ValueError('Cannot reproduce the recorded runtime hash: ' + str(relative))


def populate_checkout(destination, commit):
    if destination == ROOT or destination.is_relative_to(ROOT) or ROOT.is_relative_to(destination):
        raise ValueError('Only a separate restored worktree may be populated.')
    subprocess.run(['git', '-C', str(destination), 'restore', '--source=' + commit, '--worktree', '--', *CODE_PATHS],
                   cwd=ROOT, check=True)


def restore(previous, destination, revision='9197c89', *, complete_checkout=False):
    destination = destination.resolve()
    if ((destination.exists() and not complete_checkout) or destination.is_relative_to(ROOT) or ROOT.is_relative_to(destination)):
        raise ValueError('Use a fresh sibling directory, never the current worktree or its descendants.')
    lock_file = previous / 'runtime_lock.json'
    lock = json.loads(lock_file.read_text(encoding='utf-8'))
    # Resolve every expected file before creating a checkout or loading credentials.
    files = {name: matching_bytes(name, expected, revision=revision) for name, expected in lock.items()}
    commit = subprocess.check_output(['git', 'rev-parse', '--verify', revision + '^{commit}'], cwd=ROOT, text=True).strip()
    if complete_checkout:
        metadata = json.loads((destination / 'runtime_restore_manifest.json').read_text())
        if (metadata['destination'] != str(destination) or metadata['base_runtime_commit'] != commit
                or metadata['prior_runtime_lock_sha256'] != digest(lock_file.read_bytes())):
            raise ValueError('The existing directory is not this verified runtime reconstruction.')
        expected_files = {**lock, **{'src/' + name: expected for name, expected in metadata['product_hashes'].items()}}
        if any(digest(safe_path(destination, name).read_bytes()) != expected for name, expected in expected_files.items()):
            raise ValueError('A reconstructed file changed; refusing to overwrite it.')
    else:
        subprocess.run(['git', 'worktree', 'add', '--detach', '--no-checkout', str(destination), commit], cwd=ROOT, check=True)
        subprocess.run(['git', '-C', str(destination), 'sparse-checkout', 'set', '--cone',
            'src', 'experiments', 'packages/tableflow-bench/extraction/src',
            'packages/tableflow-bench/extraction/scripts', 'scripts'], cwd=ROOT, check=True)
    populate_checkout(destination, commit)
    for relative, (body, _) in files.items():
        target = safe_path(destination, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    frozen = previous / 'stable_profile_r1/source'
    product = {}
    for path in frozen.rglob('*'):
        if not path.is_file() or '__pycache__' in path.parts or path.suffix == '.pyc':
            continue
        relative = path.relative_to(frozen)
        target = safe_path(destination, Path('src') / relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
        product[relative.as_posix()] = digest(target.read_bytes())
    for scope in ('tableflow/extraction', 'tableflow/core'):
        expected = {name for name in product if name.startswith(scope + '/') and name.endswith('.py')}
        actual = {p.relative_to(destination / 'src').as_posix()
                  for p in (destination / 'src' / scope).rglob('*.py') if '__pycache__' not in p.parts}
        if expected != actual:
            raise ValueError('Product package includes missing or extra Python files; no evaluation admission.')
    if any(digest(safe_path(destination, name).read_bytes()) != expected for name, expected in lock.items()):
        raise ValueError('Final runtime verification failed; no evaluation admission.')
    summary = {'kind': 'exact_frozen_runtime_reconstruction_not_new_product',
        'base_runtime_commit': commit, 'prior_root': str(previous), 'destination': str(destination),
        'prior_runtime_lock_sha256': digest(lock_file.read_bytes()), 'recorded_runtime_files': len(lock),
        'recorded_hashes_matched': len(lock), 'product_files': len(product),
        'product_hashes': product, 'original_files_changed': False, 'expected_hashes_changed': False,
        'model_calls': 0, 'datasets_copied': False,
        'full_code_checkout_materialized': True,
        'state': 'code_restored_requires_readonly_verification_and_data_junctions',
        'required_junctions': {name: str(ROOT / name) for name in ('runs', 'external', '.venv-spider-dbt')},
        'note': 'The product subtree is restored from the accepted frozen snapshot, not inferred from Git HEAD. '
                'No source changes, result replacement, admission-lock bypass, or credential copying.'}
    (destination / 'runtime_restore_manifest.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in summary.items() if key != 'product_hashes'}))
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previous', required=True, type=Path)
    parser.add_argument('--destination', required=True, type=Path)
    parser.add_argument('--revision', default='9197c89')
    parser.add_argument('--complete-checkout', action='store_true', help='Complete only this tool-owned, unchanged reconstruction.')
    args = parser.parse_args()
    restore(args.previous.resolve(), args.destination, args.revision, complete_checkout=args.complete_checkout)
