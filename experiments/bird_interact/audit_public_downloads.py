"""Bounded, read-only network search for original BIRD scoring-data copies.

Download JSON/zip as data only. Never execute downloaded SQL or Python tests.
"""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import quote
import zipfile

import requests


ROOT = Path(__file__).resolve().parents[2]
OFFICIAL = ROOT / 'external/BIRD-Interact'
MANIFEST = ROOT / 'packages/tableflow-bench/extraction/manifests/bird_interact_lite_exp_a300_seed20260823.json'
MAX_FILE = 8 * 1024 * 1024


def fetch(session, url, maximum=MAX_FILE, **kwargs):
    with session.get(url, timeout=(15, 45), stream=True, **kwargs) as response:
        response.raise_for_status()
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            size += len(chunk)
            if size > maximum:
                raise ValueError('Download exceeded the declared byte limit.')
            chunks.append(chunk)
        return b''.join(chunks)


def inspect_jsonl(raw, expected):
    data = [json.loads(line) for line in raw.splitlines() if line.strip()]
    identities = [str(row.get('instance_id')) for row in data]
    matched = set(identities) & expected
    return {
        'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw), 'rows': len(data),
        'duplicate_ids': len(identities) - len(set(identities)), 'matching_ids': len(matched),
        'solution_rows': sum(bool(row.get('sol_sql')) for row in data),
        'test_case_rows': sum(bool(row.get('test_cases')) for row in data),
        'follow_up_solution_rows': sum(bool((row.get('follow_up') or {}).get('sol_sql')) for row in data),
        'missing_ids': sorted(expected - set(identities)),
        'extra_ids': sorted(set(identities) - expected),
    }


def audit(output, include_forks=False):
    if output.exists():
        raise ValueError('Use a fresh audit directory.')
    output.mkdir(parents=True)
    expected = set(json.loads(MANIFEST.read_text())['task_ids'])
    session = requests.Session()
    session.headers['User-Agent'] = 'TableFlow-BIRD-data-restoration'
    report = {'model_calls': 0, 'downloaded_code_executed': False, 'checks': [], 'errors': []}

    def save():
        (output / 'audit.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')

    def checked(label, action):
        try:
            result = action()
            report['checks'].append({'label': label, 'result': result})
            print(json.dumps({'label': label, 'done': True}), flush=True)
            return result
        except Exception as error:
            report['errors'].append({'label': label, 'error': type(error).__name__, 'detail': str(error)[:350]})
            print(json.dumps({'label': label, 'error': type(error).__name__}), flush=True)
        finally:
            save()

    def json_get(url):
        return json.loads(fetch(session, url))

    def retain_jsonl(url, name):
        raw = fetch(session, url)
        result = inspect_jsonl(raw, expected)
        destination = output / name
        destination.write_bytes(raw)
        return {'url': url, 'local_file': name, **result}

    checked('public_270_gt_mirror', lambda: retain_jsonl(
        'https://raw.githubusercontent.com/AliRazghandi/BIRD-Interact/026ae139489a03205bb2ae63f6ea03e64a266927/req_files/bird_interact_gt_kg_testcases_0606.jsonl',
        'mirror_gt_0606.jsonl'))

    def official_history():
        objects = subprocess.check_output(['git', '-C', str(OFFICIAL), 'rev-list', '--objects', '--all'], text=True)
        found = []
        for row in objects.splitlines():
            oid, _, path = row.partition(' ')
            if not path.endswith('.jsonl') or not re.search(r'(data|gt|testcase)', path, re.I):
                continue
            raw = subprocess.check_output(['git', '-C', str(OFFICIAL), 'cat-file', 'blob', oid])
            try:
                result = inspect_jsonl(raw, expected)
            except (ValueError, AttributeError):
                continue
            if result['solution_rows']:
                (output / (oid + '.jsonl')).write_bytes(raw)
            found.append({'path': path, 'git_blob': oid, **result})
        return {'commit_count': int(subprocess.check_output(['git', '-C', str(OFFICIAL), 'rev-list', '--count', '--all'])),
                'jsonl_blobs': found}

    checked('official_github_entire_fetched_history', official_history)
    checked('official_github_releases', lambda: json_get('https://api.github.com/repos/bird-bench/BIRD-Interact/releases'))

    def hf_history():
        commits = json_get('https://huggingface.co/api/datasets/birdsql/bird-interact-lite/commits/main')
        versions, archives, seen = [], [], set()
        for commit in commits:
            tree = json_get('https://huggingface.co/api/datasets/birdsql/bird-interact-lite/tree/' + commit['id'] + '?recursive=true')
            for entry in tree:
                path = entry['path']
                if entry['type'] != 'file':
                    continue
                if re.search(r'\.(zip|7z|tgz|tar|gz)$', path):
                    archives.append({'revision': commit['id'], 'path': path, 'size': entry['size']})
                if path not in {'bird_interact_data.jsonl', 'data.jsonl'} or entry['oid'] in seen:
                    continue
                seen.add(entry['oid'])
                url = 'https://huggingface.co/datasets/birdsql/bird-interact-lite/resolve/' + commit['id'] + '/' + path
                versions.append(retain_jsonl(url, 'hf_' + entry['oid'] + '.jsonl'))
        return {'commits_checked': len(commits), 'distinct_data_blobs': versions, 'archives': archives}

    checked('official_huggingface_history', hf_history)

    def hf_mirror():
        url = 'https://huggingface.co/datasets/ClariS1913/bird-interact-lite/resolve/main/bird_interact_data.jsonl'
        return retain_jsonl(url, 'hf_claris_public.jsonl')

    checked('huggingface_mirror', hf_mirror)

    if include_forks:
        forks = json_get('https://api.github.com/repos/bird-bench/BIRD-Interact/forks?per_page=100&sort=stargazers')
        names = [row['full_name'] for row in forks]
        names.extend(['AliRazghandi/BIRD-Interact', 'Canner/Warble', 'DeHsc0/QueryAI', 'spapicchio/conversation2SQL'])

        def repo_candidates(name):
            data = json_get('https://api.github.com/repos/' + name + '/git/trees/HEAD?recursive=1')
            candidates = [row for row in data.get('tree', []) if row['type'] == 'blob' and
                          (re.search(r'\.(jsonl|zip|tgz|tar|gz|parquet)$', row['path'], re.I) or
                           re.search(r'(gt_|with_gt|testcase).*\.(txt|json)$', row['path'], re.I))]
            return {'repo': name, 'tree_truncated': data.get('truncated', False),
                    'candidates': [{'path': row['path'], 'size': row.get('size'), 'git_blob': row['sha']} for row in candidates]}

        for name in dict.fromkeys(names):
            result = checked('repo_tree:' + name, lambda name=name: repo_candidates(name))
            if result:
                for candidate in result['candidates']:
                    if re.search(r'\.(jsonl|txt)$', candidate['path'], re.I) and re.search(r'(gt_|testcase|with_gt|data_GT)', candidate['path'], re.I):
                        url = 'https://raw.githubusercontent.com/' + name + '/HEAD/' + quote(candidate['path'])
                        local_name = hashlib.sha256(url.encode()).hexdigest() + '.jsonl'
                        checked('candidate:' + name + '/' + candidate['path'],
                                lambda url=url, local_name=local_name: retain_jsonl(url, local_name))

    # The published Google Drive link is a database dump bundle; list, do not execute it.
    def drive_zip():
        import html
        start = 'https://drive.google.com/uc?export=download&id=1QIGQlRKbkqApAOrQXPqFJgUg8rQ7HRRZ'
        raw = fetch(session, start, maximum=1048576)
        text = raw.decode('utf-8', errors='replace')
        form = re.search(r'<form[^>]+action="([^"]+)"', text)
        if form:
            values = dict(re.findall(r'<input[^>]+name="([^"]+)"[^>]+value="([^"]*)"', text))
            raw = fetch(session, html.unescape(form.group(1)), maximum=100 * 1024 * 1024, params=values)
        path = output / 'official_database_bundle.zip'
        path.write_bytes(raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = [{'name': row.filename, 'bytes': row.file_size} for row in archive.infolist()]
        return {'url': start, 'sha256': hashlib.sha256(raw).hexdigest(), 'download_bytes': len(raw), 'entries': entries}

    checked('official_drive_zip_contents', drive_zip)
    save()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--include-forks', action='store_true')
    args = parser.parse_args()
    audit(args.output.resolve(), args.include_forks)
