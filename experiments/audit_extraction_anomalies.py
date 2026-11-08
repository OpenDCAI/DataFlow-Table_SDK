"""Offline, hash-linked diagnosis of archived evaluation and protocol failures."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import statistics
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
BASE = 'packages/tableflow-bench/extraction/'
INFRA = {'infra_failure', 'cleanup_failure'}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def completion_text(snapshot):
    """Decode visible answer text from JSON or SSE, without reading reasoning."""
    wire = snapshot['redacted_wire_text']
    if wire.lstrip().startswith('{'):
        body = json.loads(wire)
        choices = body.get('choices') or []
        message = choices[0].get('message') or {} if choices else {}
        text = message.get('content')
        if text is not None and not isinstance(text, str):
            raise ValueError('Non-text completion content.')
        return text or '', choices[0].get('finish_reason') if choices else None, 'json'
    parts, finish, seen = [], None, False
    for line in wire.splitlines():
        if not line.startswith('data:'):
            continue
        data = line[5:].strip()
        if data == '[DONE]':
            continue
        frame = json.loads(data)
        for choice in frame.get('choices') or []:
            if choice.get('index', 0) != 0:
                continue
            seen = True
            message = choice.get('delta') or choice.get('message') or {}
            text = message.get('content')
            if text is not None and not isinstance(text, str):
                raise ValueError('Non-text SSE completion content.')
            parts.append(text or '')
            finish = choice.get('finish_reason') or finish
    if not seen:
        raise ValueError('No visible completion choice in saved wire capture.')
    return ''.join(parts), finish, 'sse'


def canonical(rows):
    selected = {}
    for row in rows:
        task = row['task_id']
        if task not in selected or row.get('error_class') not in INFRA:
            selected[task] = row
    return selected


def failure_kind(record):
    message = str(record.get('error') or '').casefold()
    if record.get('error_class') in INFRA:
        return 'infrastructure'
    if not record.get('error_class'):
        return 'no_agent_exception'
    if 'without changing any public project file' in message:
        return 'no_workspace_edits'
    if 'did not materialize a new duckdb' in message:
        return 'edited_without_materialized_candidate'
    if 'watchdog' in message or 'timed out' in message or 'timeout' in message:
        return 'timeout'
    if any(word in message for word in ('valid json action', 'jsondecode', 'unterminated string')):
        return 'structured_output'
    if 'cli failed' in message:
        return 'cli_exit_failure'
    return 'other_agent_exception'


def archived(root, ref, relative):
    raw = subprocess.run(['git', 'show', ref + ':' + relative], cwd=root,
                         capture_output=True, check=True).stdout
    commit = subprocess.run(['git', 'rev-parse', ref], cwd=root, check=True,
                            capture_output=True, text=True).stdout.strip()
    return raw, {'ref': ref, 'commit': commit, 'file': relative, 'sha256': digest(raw)}


def historical_cli(root):
    results, sources = [], []
    for benchmark, model, ref, folders in (
        ('spider2-dbt', 'gpt-5.6-terra', 'origin/archive/gpt-formal-results-20261001',
         ['spider2_dbt_gpt_terra_formal_r1_harness20_20260923']),
        ('bird-interact', 'deepseek-v4-flash', 'origin/archive/deepseek-final-results-20260929',
         ['bird_zcloud_deepseek_v4_flash_fair_r1_20260914',
          'bird_zcloud_deepseek_v4_flash_fair_r2_20260927',
          'bird_zcloud_deepseek_v4_flash_fair_r3_20260927']),
    ):
        for run, folder in enumerate(folders, 1):
            for agent in ('claude-code', 'codex'):
                path = BASE + 'results/' + folder + ('/a-interact' if benchmark == 'bird-interact' else '')
                path += '/' + model + '/replicate-01/' + agent + '.jsonl'
                raw, source = archived(root, ref, path)
                sources.append(source)
                rows = canonical([json.loads(line) for line in raw.splitlines() if line.strip()])
                times = [r['elapsed_seconds'] for r in rows.values() if r.get('error_class') not in INFRA]
                result = {'benchmark': benchmark, 'model': model, 'agent': agent, 'run': run,
                          'tasks': len(rows), 'failure_categories': dict(Counter(failure_kind(r) for r in rows.values())),
                          'mean_latency_seconds': statistics.mean(times) if times else None,
                          'metadata_keys': sorted({k for r in rows.values() for k in r.get('metadata', {})}),
                          'source_sha256': source['sha256']}
                if benchmark == 'bird-interact':
                    result.update(p1=sum(bool(r.get('phase1_passed')) for r in rows.values()),
                                  p2=sum(bool(r.get('phase2_passed')) for r in rows.values()))
                else:
                    result.update(recorded_candidates=sum(bool(r.get('answer_or_path')) and r.get('error_class') is None for r in rows.values()),
                                  submission_artifacts_verified=False, correct=None)
                results.append(result)
    return {'runs': results, 'sources': sources,
            'selection': 'Historical last-noninfra policy retained; candidate presence is not official correctness.'}


def archive_inventory(root):
    """Inspect known remote tips by scoped trees, never enumerate all Git objects."""
    refs = subprocess.check_output(['git', 'for-each-ref', '--format=%(refname:short)', 'refs/remotes/origin'],
                                   cwd=root, text=True).splitlines()
    refs = [ref for ref in refs if ref.startswith('origin/')]
    if len(refs) > 32:
        raise ValueError('Review the explicit remote-tip scope before extending archive recovery.')
    results = []
    for ref in refs:
        command = ['git', 'ls-tree', '-r', '--name-only', ref, '--', BASE + 'results',
                   BASE + 'evaluation_artifacts', 'docs']
        tree = subprocess.run(command, cwd=root, capture_output=True, timeout=60)
        if tree.returncode:
            results.append({'ref': ref, 'state': 'tree_unverified', 'exit_code': tree.returncode})
            continue
        paths = tree.stdout.decode('utf-8').splitlines()
        matches = [path for path in paths if 'spider' in path.lower() and 'gpt' in path.lower()]
        archives = [path for path in paths if path.lower().endswith(('.zip', '.tar.gz', '.tgz', '.tar.zst'))]
        results.append({'ref': ref, 'commit': subprocess.check_output(['git', 'rev-parse', ref],
                        cwd=root, text=True).strip(), 'state': 'tree_verified',
                        'scoped_tree_sha256': digest(tree.stdout), 'gpt_spider_paths': matches,
                        'archive_paths': archives})
    return {'kind': 'bounded_remote_tip_archive_inventory', 'model_calls': 0,
            'scope': 'Known origin tips; results, evaluation_artifacts and docs only. '
                     'Absence here does not prove no historical commit or private artifact exists.',
            'refs': results}


def protocol_replay(root):
    sys.path.insert(0, str(root / 'experiments'))
    import resume_bird_formal as bird
    import audit_bird_response_normalization as normalization
    path = root / 'src/tableflow/extraction/core/model_output.py'
    spec = importlib.util.spec_from_file_location('frozen_output_review', path)
    product = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(product)
    observer = root / 'runs/latest_our_deepseek_protocol_auto_20261107'
    repeats, runtimes = [], {}
    for run in (1, 2, 3):
        unit = read(observer / f'unit-deepseek-v4-flash-r{run}.json')
        current = Path(unit['bird_roots'][-1])
        cohort = set(read(Path(unit['bird_roots'][0]) / 'bird/runtime.json')['task_ids'])
        records = bird.retained_records(current, cohort)
        cases = []
        for row in records.values():
            if failure_kind(row['record']) != 'structured_output':
                continue
            agent = Path(row['output']) / 'agent'
            receipts = [json.loads(line) for line in (agent / 'receipts.jsonl').read_text().splitlines()]
            receipt = receipts[-1]
            snapshot_path = agent / receipt['response_snapshot']
            raw = snapshot_path.read_bytes()
            assert digest(raw) == receipt['response_snapshot_sha256']
            snapshot = json.loads(raw)
            captured = {'task_id': row['task_id'], 'attempt_id': receipt['attempt_id'],
                        'snapshot_sha256': digest(raw), 'full_saved_capture': not snapshot['saved_text_truncated'],
                        'http_status': receipt['http_status'], 'usage_known': receipt['usage_known']}
            try:
                text, finish, encoding = completion_text(snapshot)
            except ValueError as error:
                cases.append({**captured, 'transport_encoding': 'unreplayable_capture',
                              'capture_decode_error': type(error).__name__,
                              'current_json_parser_accepts': None, 'optional_existing_closure_accepts': False})
                continue
            if snapshot['saved_text_truncated']:
                cases.append({**captured, 'transport_encoding': encoding,
                              'capture_decode_error': 'TruncatedCaptureNotFullResponse',
                              'current_json_parser_accepts': None, 'optional_existing_closure_accepts': False})
                continue
            segment = next(parent for parent in Path(row['output']).parents
                           if (parent / 'bird/runtime_hashes.json').is_file())
            if segment not in runtimes:
                runtimes[segment] = normalization.load_runtime(segment)
            runtime, runtime_digest = runtimes[segment]
            normalized = normalization.replay(snapshot, runtime)
            if not normalized['normalization_preserved_content']:
                raise ValueError('Recorded normalization changed visible content; do not attribute it upstream.')
            try:
                payload = product.json_object(text, first_object_only=True)
                parsed = True
            except ValueError:
                payload, parsed = None, False
            strict_error = None
            try:
                json.loads(text)
            except json.JSONDecodeError as error:
                strict_error = {'kind': error.msg, 'offset': error.pos, 'length': len(text)}
            try:
                closed, closures = product._close_complete_object_values(text)
                closeable = True
            except ValueError:
                closeable, closures, closed = False, 0, None
            cases.append({**captured,
                          'recorded_normalizer_sha256': runtime_digest,
                          'recorded_normalization_preserved_content': normalized['normalization_preserved_content'],
                          'done_marker_present': normalized['done_marker_present'],
                          'transport_encoding': encoding, 'http_status': receipt['http_status'],
                          'usage_known': receipt['usage_known'], 'finish_reason': finish,
                          'content_characters': len(text), 'current_json_parser_accepts': parsed,
                          'strict_json_error': strict_error, 'optional_existing_closure_accepts': closeable,
                          'closure_containers': closures,
                          'action_if_recovered': (payload or closed or {}).get('action')})
        repeats.append({'run': run, 'structured_output_failed_tasks': len(cases),
                        'cases': cases, 'snapshot_format_counts': dict(Counter(c['transport_encoding'] for c in cases)),
                        'parser_accepts': sum(c['current_json_parser_accepts'] is True for c in cases),
                        'normalizer_replayed_responses': sum('recorded_normalization_preserved_content' in c for c in cases),
                        'normalizer_preserved_responses': sum(c.get('recorded_normalization_preserved_content') is True for c in cases),
                        'optional_closure_accepts': sum(c['optional_existing_closure_accepts'] for c in cases)})
    return {'frozen_parser_sha256': digest(path.read_bytes()), 'rounds': repeats,
            'scope': 'Last reply per failed task, JSON and SSE decoded. Closure-only feasibility is not a task accuracy gain or authorization to change old scores.'}


def unscored_inventory(root):
    base = root / BASE / 'evaluation_artifacts/latest_our_campaign_20261105'
    report = read(root / 'docs/extraction_latest_our_three_models_3run_20261108.json')
    rows = []
    for group in report['groups']:
        if group['benchmark'] != 'spider2-dbt':
            continue
        for run in group['rounds']:
            if group['model'] == 'claude-sonnet-5' and run['run'] == 1:
                rows.append({'model': group['model'], 'run': 1, 'unscored_count': run['unscored'],
                             'source': '../latest_our_claude_r1_20261101/summary.json',
                             'task_inventory': 'Needs original canonical readout; not inferred from counts.'})
                continue
            data = read(base / run['source_file'])
            rows.append({'model': group['model'], 'run': run['run'],
                         'unscored_count': run['unscored'], 'source': run['source_file'],
                         'categories': data['unscored']})
    return rows


def export_checkpoint(root, work, output):
    """Publish bounded diagnostics, never rewrite a frozen benchmark export."""
    if output.exists():
        raise FileExistsError('Preserve prior checkpoint evidence cutoffs.')
    files = [work / name / 'summary.json' for name in (
        'json_mode_lookup01', 'prompt_mode_lookup01',
        'json_mode_real_context01', 'prompt_mode_real_context01')]
    checks = []
    for file in files:
        summary = read(file)
        plan_path = file.parent / 'manifest.json'
        plan = read(plan_path)
        if (summary['starts'] != summary['receipts'] or summary['unmatched_requests']
                or summary['unknown_usage'] or summary['accuracy_estimate'] is not None
                or summary.get('original_financial_origin_reset') is not False):
            raise ValueError('Diagnostic accounting or scope is not verified.')
        checks.append({'name': file.parent.name, 'summary_sha256': digest(file.read_bytes()),
                       'manifest_sha256': digest(plan_path.read_bytes()),
                       'provider_json_mode': plan['provider_json_mode'],
                       **{key: summary[key] for key in ('state', 'starts', 'receipts', 'stages',
                                                        'input_tokens', 'output_tokens')},
                       'observed_station_units': summary['observed_account_debit_usd']})
    artifact = root / BASE / 'evaluation_artifacts/latest_our_campaign_20261105/claude_spider_r2_closed_20261106.json'
    original = read(artifact)
    trial = root / 'runs/latest_our_claude_repeats_20261105/replicate-02/spider/reddit001__enhanced/trial'
    rescored_path = work / 'claude_r2_reddit_offline_rescore01.json'
    rescored = read(rescored_path)
    if (rescored['submitted'] != 1 or len(rescored['rows']) != 1
            or rescored['rows'][0] != {'instance_id': 'reddit001', 'score': 0, 'error': None}
            or original['unscored'].get('scorer') != ['reddit001']):
        raise ValueError('The offline amendment must describe only the evidenced scorer failure.')
    candidates = [json.loads(line) for line in (trial / 'submission/results_metadata.jsonl').read_text().splitlines()]
    if candidates != [{'instance_id': 'reddit001', 'answer_or_path': 'reddit.duckdb', 'answer_type': 'file'}]:
        raise ValueError('The original retained candidate changed.')
    evidence_files = {
        'original_export': artifact, 'original_trial_summary': trial / 'summary.json',
        'submission_metadata': trial / 'submission/results_metadata.jsonl',
        'candidate_database': trial / 'submission/reddit001/reddit.duckdb',
        'official_gold_database': root / 'external/spider2-upstream/spider2-dbt/evaluation_suite/gold/reddit001/reddit.duckdb',
        'official_matcher': root / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py',
        'offline_score': rescored_path,
    }
    fields = ('fixed_tasks', 'valid_outcomes', 'submitted', 'correct')
    before = {key: original[key] for key in fields}
    after = {**before, 'valid_outcomes': before['valid_outcomes'] + 1, 'submitted': before['submitted'] + 1}
    result = {'kind': 'anomaly_resolution_checkpoint_not_final',
              'created_utc': datetime.now(timezone.utc).isoformat(), 'model_calls_by_exporter': 0,
              'protocol_checks': checks,
              'offline_scoring_amendment': {
                  'model': 'claude-sonnet-5', 'backend': 'our', 'run': 2, 'task_id': 'reddit001',
                  'new_model_calls': 0, 'candidate_changed': False, 'correct': 0,
                  'before': before, 'after': after, 'remaining_unscored': 7,
                  'evidence_sha256': {name: digest(path.read_bytes()) for name, path in evidence_files.items()},
                  'scope': 'Same retained candidate, isolated official matcher. An unscored case becomes a scored wrong answer; no quality increase.'},
              'original_formal_exports_unchanged': True,
              'cost_scope': 'Numeric station balance units, not verified cash USD. Probe windows are account movement, not invoices.',
              'still_incomplete': ['GPT historical Spider R1 artifact recovery or independent retest',
                                   'DS protocol population stability and any justified generic correction',
                                   'Historical DS CLI independent deadline/tool-chain validation',
                                   'Remaining Spider reference, transport, runtime and resource cases']}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('x', encoding='utf-8') as handle:
        json.dump(result, handle, indent=2)
        handle.write('\n')
    print(json.dumps({'output': str(output), 'model_calls_by_exporter': 0,
                      'offline_scoring_amendment': after}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--checkpoint-work', type=Path,
                        help='Export completed small diagnostic and offline-score witnesses instead of replaying all cases.')
    parser.add_argument('--archive-inventory', action='store_true')
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError('Preserve prior evidence cutoffs.')
    root = args.root.resolve()
    if args.archive_inventory:
        result = archive_inventory(root)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open('x', encoding='utf-8') as handle:
            json.dump(result, handle, indent=2)
            handle.write('\n')
        print(json.dumps({'refs': len(result['refs']), 'unverified': sum(
            row['state'] != 'tree_verified' for row in result['refs']), 'model_calls': 0}))
        return
    if args.checkpoint_work:
        export_checkpoint(root, args.checkpoint_work.resolve(), args.output)
        return
    result = {'created_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
              'historical_cli': historical_cli(root), 'ds_bird_protocol': protocol_replay(root),
              'spider_unscored': unscored_inventory(root)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2)
        stream.write('\n')
    print(json.dumps({'output': str(args.output), 'model_calls': 0,
                      'protocol_rounds': [{k: v for k, v in row.items() if k != 'cases'}
                                          for row in result['ds_bird_protocol']['rounds']]}))


if __name__ == '__main__':
    main()
