"""Create and verify a local, data-free review snapshot. Never launches inference."""

import argparse
import ast
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[1]
EXPLICIT = {
    'LICENSE', 'README.md', 'pyproject.toml', 'config.py', 'requirements-extraction-dev.in',
    'requirements-extraction-dev.lock', 'examples/extraction_stable_profile.py',
    'packages/tableflow-bench/pyproject.toml', 'scripts/setup_extraction_dev.ps1',
    'scripts/check_extraction_dev.ps1', 'scripts/freeze_extraction.py',
    'docs/extraction_freeze_review.md',
    'packages/tableflow-bench/extraction/tests/test_freeze_extraction.py',
    'packages/tableflow-bench/extraction/src/extraction/__main__.py',
    'scripts/check_extraction_freeze.py',
    'scripts/export_extraction_freeze_acceptance.py',
    'packages/tableflow-bench/extraction/tests/test_freeze_acceptance_export.py',
    'experiments/bird_repair_protocol_candidate.patch',
    'experiments/bird_repair_protocol_wide.patch',
}
ROOTS = ('src/', 'packages/tableflow-bench/extraction/src/',
         'packages/tableflow-bench/extraction/scripts/',
         'packages/tableflow-bench/extraction/tests/',
         'packages/tableflow-bench/extraction/manifests/')
SUFFIXES = {'.py', '.ps1', '.json', '.md', '.toml', '.in', '.lock'}
# Strong token signatures only; never print matching values or source lines.
SECRET = re.compile(rb'(?:sk-[A-Za-z0-9_-]{24,}|gh[pousr]_[A-Za-z0-9]{30,}|-----BEGIN (?:RSA |OPENSSH )?PRIVATE KEY-----)')


def category(name):
    if name.startswith('src/tableflow/extraction/'):
        return 'product-extraction'
    if name.startswith('src/'):
        return 'sdk-support'
    if '/tests/' in name:
        return 'offline-tests'
    if '/src/extraction/' in name:
        return 'benchmark-adapter'
    if name.startswith('experiments/'):
        return 'research-support-not-public-launcher'
    if '/scripts/' in name:
        return 'benchmark-tools-review-before-live-use'
    return 'setup-documentation-manifest'


def selected(root):
    """Tracked sources plus named new release files; no recursive workspace copy."""
    exported = root / 'FREEZE_MANIFEST.json'
    if exported.is_file():
        names = [row['path'] for row in json.loads(exported.read_text(encoding='utf-8'))['files']]
        for name in names:
            safe_path(name)
        if len(names) != len(set(names)):
            raise ValueError('Duplicate source inventory paths')
        return sorted(names)
    top = subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], cwd=root).decode().strip()
    if Path(top).resolve() != root.resolve():
        raise ValueError('No release manifest or own Git root; refusing parent-worktree discovery')
    tracked = set(subprocess.check_output(['git', 'ls-files', '-z'], cwd=root).decode().split('\0')) - {''}
    names = {n for n in tracked if n.startswith(ROOTS) and Path(n).suffix in SUFFIXES}
    # Published summaries are test/report fixtures, unlike ignored raw runs/GT.
    names |= {n for n in tracked if n.startswith(
        'packages/tableflow-bench/extraction/evaluation_artifacts/') and Path(n).suffix in {'.json', '.md'}}
    names |= {n for n in tracked if n.startswith('docs/extraction') and Path(n).suffix in {'.json', '.md'}}
    names |= {n for n in tracked if n.startswith('docs/evidence/extraction_release_20261101/')
              and Path(n).suffix in {'.json', '.md'}}
    # Setuptools declares these sibling packages: retain their source for installation.
    names |= {n for n in tracked if n.startswith('packages/tableflow-bench/')
              and '/src/' in n and n.endswith('.py')}
    # Preserve historical orchestration for audit, but do not duplicate every pilot.
    # Follow local import modules and literal script filenames conservatively.
    candidates = {n for n in tracked if n.endswith('.py') and n.startswith('experiments/')}
    seeds = {'experiments/run_our_model_formal.py', 'experiments/run_claude_our_formal.py',
             'experiments/audit_claude_our_formal.py', 'experiments/run_latest_our_claude_repeats.py'}
    names |= seeds
    names |= EXPLICIT
    index = {}
    for n in candidates:
        index.setdefault(Path(n).stem, set()).add(n)
    pending = list(names)
    examined = set()
    while pending:
        n = pending.pop()
        if n in examined or not n.endswith('.py'):
            continue
        examined.add(n)
        tree = ast.parse((root / n).read_text(encoding='utf-8-sig'), filename=n)
        wanted = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                wanted.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                wanted.add(node.module.split('.')[0])
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # importlib.import_module("name") is used by research tests.
                if node.value in index:
                    wanted.add(node.value)
                wanted.update(Path(v).stem for v in re.findall(r'[\w/.-]+\.py', node.value))
        for stem in wanted:
            for child in index.get(stem, ()):
                if child not in names:
                    names.add(child)
                    pending.append(child)
    return sorted(names)


def safe_path(name):
    path = PurePosixPath(name)
    if (not name or '\\' in name or ':' in name or path.is_absolute()
            or '..' in path.parts or path.as_posix() != name):
        raise ValueError('Unsafe archive path')
    return path


def inspect(root, names):
    result = []
    for name in names:
        safe_path(name)
        file = root / name
        if file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
            raise ValueError('Source escapes review root: ' + name)
        body = file.read_bytes()
        if SECRET.search(body):
            raise ValueError('Potential secret; export refused: ' + name)
        if name.endswith('.py'):
            ast.parse(body.decode('utf-8-sig'), filename=name)
        result.append({'path': name, 'category': category(name), 'bytes': len(body),
                       'sha256': hashlib.sha256(body).hexdigest()})
    return result


def freeze(root, output):
    if output.exists():
        raise ValueError('Use a new archive path; never overwrite a freeze')
    rows = inspect(root, selected(root))
    prior = root / 'FREEZE_MANIFEST.json'
    commit = (json.loads(prior.read_text(encoding='utf-8'))['source_commit'] if prior.exists()
              else subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root).decode().strip())
    manifest = {'format': 1, 'source_commit': commit,
        'working_tree_content_not_commit_only': True, 'model_calls': 0,
        'limitations': ['No dataset, GT, credentials, raw runs or virtual environment.',
                        'Research support is preserved, not certified as turnkey.',
                        'Hashes prove content identity, not model quality or a digital signature.'],
        'files': rows}
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
        for row in rows:
            body = (root / row['path']).read_bytes()
            if hashlib.sha256(body).hexdigest() != row['sha256']:
                raise ValueError('Source changed during freeze: ' + row['path'])
            archive.writestr(row['path'], body)
        archive.writestr('FREEZE_MANIFEST.json', json.dumps(manifest, indent=2))
    return verify(output)


def verify(archive_path):
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError('Duplicate archive entries')
        for name in names:
            safe_path(name)
        manifest = json.loads(archive.read('FREEZE_MANIFEST.json'))
        expected = [row['path'] for row in manifest['files']]
        if len(expected) != len(set(expected)) or set(names) != set(expected) | {'FREEZE_MANIFEST.json'}:
            raise ValueError('Archive inventory mismatch')
        for row in manifest['files']:
            body = archive.read(row['path'])
            if len(body) != row['bytes'] or hashlib.sha256(body).hexdigest() != row['sha256']:
                raise ValueError('Archive hash mismatch: ' + row['path'])
            if SECRET.search(body):
                raise ValueError('Potential secret in archive: ' + row['path'])
    return {'verified': True, 'files': len(expected), 'model_calls': 0,
            'archive_sha256': hashlib.sha256(archive_path.read_bytes()).hexdigest(),
            'categories': dict(Counter(row['category'] for row in manifest['files']))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['inventory', 'freeze', 'verify'])
    parser.add_argument('--archive', type=Path)
    args = parser.parse_args()
    if args.command == 'inventory':
        result = {'files': inspect(ROOT, selected(ROOT)), 'model_calls': 0}
    else:
        if not args.archive:
            parser.error('--archive is required')
        result = freeze(ROOT, args.archive) if args.command == 'freeze' else verify(args.archive)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
