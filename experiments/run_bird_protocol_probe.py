"""One-task diagnostic pair; never merge this selected-case probe into formal results."""

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

import run_auto_model_repeats as auto
import stage_bird_protocol_candidate as candidate
from eval_quota import spent_usd
from eval_model_windows import attach_evidence, observed_plan_spend

formal = auto.formal
SHARED_PRODUCT_FILES = (
    candidate.MODULE, Path('tableflow/extraction/core/model_output.py'),
    Path('tableflow/extraction/agents/openai_sql_agent.py'), Path('tableflow/extraction/config.py'),
)


def select_probe_ports():
    candidates = [*range(47000, 49000, 100), *range(20000, 44000, 100), *range(51000, 63000, 100)]
    return next(([port] for port in candidates if auto.ports_available([port, port + 1])), None)


def stage_shared_revision(revision, destination):
    """Stage only reviewed product files, never a dirty worktree or benchmark patch."""
    commit = subprocess.check_output(['git', 'rev-parse', '--verify', '--end-of-options', revision + '^{commit}'],
        cwd=formal.ROOT, text=True).strip()
    if not re.fullmatch(r'[0-9a-f]{40}', commit) or destination.exists():
        raise ValueError('An immutable commit and fresh candidate directory are required.')
    data = {name: subprocess.check_output(['git', 'show', commit + ':src/' + name.as_posix()],
        cwd=formal.ROOT) for name in SHARED_PRODUCT_FILES}
    for name, body in data.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    return destination, commit


def explicit_protocol_options(candidate_revision, allow_eof_object_closure, retry_limit):
    if type(allow_eof_object_closure) is not bool:
        raise ValueError('Envelope recovery must be an explicit boolean.')
    if retry_limit is not None and (type(retry_limit) is not int or retry_limit <= 0):
        raise ValueError('The format retry output limit must be a positive integer.')
    if (allow_eof_object_closure or retry_limit is not None) and not candidate_revision:
        raise ValueError('Protocol options require an explicit shared product revision.')
    options = {}
    if allow_eof_object_closure:
        options['allow_eof_object_closure'] = True
    if retry_limit is not None:
        options['format_retry_max_output_tokens'] = retry_limit
    return options


def prepare(output, origin, task_id, *, plan_output_limit=500, candidate_only=False, candidate_revision=None,
            allow_eof_object_closure=False, format_retry_max_output_tokens=None, accounting_evidence=None,
            frozen_only=False, recorded_profile_only=False):
    if output.exists():
        raise ValueError('Fresh diagnostic output required; no automatic retry.')
    protocol_options = explicit_protocol_options(candidate_revision, allow_eof_object_closure,
                                                 format_retry_max_output_tokens)
    if (frozen_only or recorded_profile_only) and (candidate_revision or protocol_options or plan_output_limit != 500):
        raise ValueError('Frozen health checks cannot alter product code or protocol settings.')
    if frozen_only and recorded_profile_only:
        raise ValueError('Choose one explicit frozen health-check profile.')
    candidate_only = candidate_only or frozen_only or recorded_profile_only
    old = attach_evidence(formal.read(origin / 'manifest.json'), accounting_evidence)
    config = formal.read(origin / 'bird/runtime.json')
    progress = formal.read(origin / 'bird/progress.json')
    if (not origin_ready(origin, progress, recorded_profile_only)
            or task_id not in config['task_ids'] or old['model'] != 'deepseek-v4-flash'):
        raise ValueError('Formal BIRD must be held and drained before this separate diagnostic.')
    auto.entry.verify_product(origin)
    formal.common.credentials()
    quota = formal.query_quota()
    if observed_plan_spend(old, quota) >= 350 or quota['total_available'] <= 20 * 500000:
        raise ValueError('Original model-cycle budget/reserve prevents diagnostic dispatch.')
    output.mkdir(parents=True)
    source = output / 'source'
    shutil.copytree(origin / 'bird_source', source, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    current = source / 'sources/current'
    shutil.copytree(current, source / 'sources/control52')
    if recorded_profile_only:
        staged = current
    elif frozen_only:
        if candidate.normalized_digest(current / candidate.MODULE) != candidate.BASE_SHA:
            raise ValueError('The frozen health check requires the original accepted agent.')
        staged = current
    elif candidate_revision:
        if plan_output_limit != 500:
            raise ValueError('A shared product revision keeps its own default internal-plan policy.')
        staged, candidate_revision = stage_shared_revision(candidate_revision, output / 'candidate_source')
        for name in SHARED_PRODUCT_FILES:
            shutil.copy2(staged / name, current / name)
    else:
        staged = candidate.stage(origin / 'stable_profile_r1/source', output / 'candidate_source',
                                 plan_output_limit=plan_output_limit)
        shutil.copy2(staged / candidate.MODULE, current / candidate.MODULE)
    source_plan = formal.read(source / 'plan.json')
    arms = ['current'] if candidate_only else ['control52', 'current']
    source_plan.update(arms=arms, model=old['model'],
        version='selected one-task protocol diagnostic, not a formal repeat',
        tasks_per_arm=1, job_count=len(arms),
        jobs=[{'task_id': task_id, 'arm': arm} for arm in arms],
        arm_labels={'control52': 'frozen_e144', 'current':
            'frozen_e144' if frozen_only else
            'shared_protocol_revision' if candidate_revision else 'isolated_protocol_fallback_candidate'})
    formal.write(source / 'plan.json', source_plan)
    hashes = {arm: {p.relative_to(source / 'sources' / arm).as_posix(): formal.digest(p)
                    for p in (source / 'sources' / arm).rglob('*.py')}
              for arm in ('control52', 'current')}
    changed = [name for name in hashes['current'] if hashes['current'][name] != hashes['control52'][name]]
    allowed_changes = {p.as_posix() for p in SHARED_PRODUCT_FILES} if candidate_revision else {candidate.MODULE.as_posix()}
    unchanged_health = frozen_only or recorded_profile_only
    if ((unchanged_health and changed) or (not unchanged_health and not changed) or not set(changed) <= allowed_changes):
        raise ValueError('Only the reviewed product files may differ between paired arms.')
    formal.write(source / 'source_hashes.json', hashes)
    formal.write(source / 'freeze_hashes.json', {
        p.relative_to(source).as_posix(): formal.digest(p) for p in source.rglob('*')
        if p.is_file() and p.name != 'freeze_hashes.json'})
    bird = output / 'bird'
    shutil.copytree(origin / 'bird/runtime', bird / 'runtime', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    if protocol_options:
        shim = subprocess.check_output(['git', 'show', candidate_revision + ':experiments/bird_interact/agent_job.py'],
            cwd=formal.ROOT)
        (bird / 'runtime/agent_job.py').write_bytes(shim)
        config['product_protocol_options_by_arm'] = {'current': protocol_options}
    ports = select_probe_ports()
    if ports is None:
        raise ValueError('No fresh service port; no diagnostic model dispatch.')
    config.update(source_root=str(source), arms=arms, task_ids=[task_id],
        workers=1, service_ports=ports, simulator_service_ports=[ports[0] + 1],
        finite_infra_retries=0, continuation_startup_gate=True,
        **diagnostic_window_budget(quota))
    # The parent enforces the original cumulative cycle using its hash-linked
    # evidence. This child also has a smaller, non-resettable diagnostic window.
    config.pop('model_budget_evidence', None)
    formal.write(bird / 'runtime.json', config)
    formal.write(bird / 'runtime_hashes.json', {
        p.relative_to(bird).as_posix(): formal.digest(p)
        for p in (bird / 'runtime').rglob('*') if p.is_file()})
    formal.write(output / 'manifest.json', {'kind': 'selected_case_diagnostic_not_formal',
        'model': old['model'], 'task_ids': [task_id], 'maximum_solver_calls': 20 * len(arms),
        'model_calls_per_arm': 20, 'automatic_retry': False, 'historical_scores_changed': False,
        'opening_quota': quota, 'campaign_opening_quota': old['opening_quota'],
        **({'model_budget_evidence': old['model_budget_evidence']} if old.get('model_budget_evidence') else {}),
        'model_cycle_stop_usd': 350, 'probe_observed_shared_stop_usd': 3, 'reserve_usd': 20,
        'candidate_changes': changed,
        'candidate_normalized_sha256': candidate.normalized_digest(current / candidate.MODULE),
        'candidate_patch_revision': candidate_revision,
        'candidate_product_profile': ('recorded_frozen_profile_health' if recorded_profile_only else
                                     'frozen_e144_protocol_health' if frozen_only else
                                     'shared_protocol_revision' if candidate_revision else 'historical_isolated_patch'),
        'frozen_only': frozen_only,
        'recorded_profile_only': recorded_profile_only,
        'original_product_profile': old.get('explicit_product_profile'),
        'allow_eof_object_closure': allow_eof_object_closure,
        'format_retry_max_output_tokens': format_retry_max_output_tokens,
        'diagnostic_controller_sha256': formal.digest(Path(__file__)),
        'candidate_only': candidate_only, 'action_max_tokens_unchanged': 4000,
        'repair_plan_max_tokens': plan_output_limit,
        'selection_reason': ('Independent check of one predeclared task using the recorded product; prior scores stay unchanged.'
                             if recorded_profile_only else
                             'Same predeclared pending task as the shared-protocol probe; frozen-profile health only.'
                             if frozen_only else 'Selected because a prior frozen run ended with a truncated internal repair plan.'),
        'scope': 'Mechanism validation only; not a population accuracy estimate or replacement formal result. '
                 'The shared observed USD3 stop also includes overlapping Spider work and is not a hard invoice cap.'})
    shutil.copy2(__file__, output / 'probe_controller.py')
    return config


def origin_ready(origin, progress, recorded_profile_only):
    if any(worker.get('pid') for worker in progress.get('workers', [])):
        return False
    if progress.get('state') == 'stopped' and (origin / 'bird/dispatch-stop.json').exists():
        return True
    if not recorded_profile_only or progress.get('state') != 'completed':
        return False
    import resume_bird_formal as recovery
    controller = formal.read(origin / 'progress.json')
    owner = formal.read(origin / 'coordinator_pid.json')
    pids = [owner['pid'], *owner.get('children', {}).values()]
    return (controller.get('state') == 'controllers_closed'
            and not any(recovery.process_alive(pid) for pid in pids))


def diagnostic_window_budget(quota):
    return {'observed_stop_usd': 3,
            'opening_quota': {**quota, 'available_units': quota['total_available'],
                              'available_usd': quota['total_available'] / 500000}}


def campaign_spend(plan, current):
    budget = {'model': plan['model'], 'opening_quota': plan['campaign_opening_quota'],
              'observed_stop_usd': plan['model_cycle_stop_usd'], 'reserve_usd': plan['reserve_usd']}
    if plan.get('model_budget_evidence'):
        budget['model_budget_evidence'] = plan['model_budget_evidence']
    return observed_plan_spend(budget, current)


def run(output):
    plan = formal.read(output / 'manifest.json')
    if (output / 'coordinator_pid.json').exists():
        raise ValueError('A started diagnostic is not automatically resumed or retried.')
    if plan.get('diagnostic_controller_sha256') != formal.digest(Path(__file__)):
        raise ValueError('Diagnostic controller changed after preparation; no paid dispatch.')
    formal.common.credentials()
    sys.path.insert(0, str(output / 'bird/runtime'))
    import run_comparison as bird
    config = formal.read(output / 'bird/runtime.json')
    def quota():
        current = formal.query_quota()
        if campaign_spend(plan, current) >= 350 or current['total_available'] <= 10000000:
            formal.write(output / 'bird/dispatch-stop.json', {'reason': 'original_model_cycle_budget_or_reserve'})
        elif spent_usd(plan['opening_quota'], current) >= 3:
            formal.write(output / 'bird/dispatch-stop.json', {'reason': 'diagnostic_shared_window_stop'})
        return {'time_utc': formal.now(), 'available_units': current['total_available'],
                'available_usd': current['total_available'] / 500000}
    bird.quota = quota
    bird.start_service(output / 'bird', 1, config['service_ports'][0])
    subprocess.run([sys.executable, str(output / 'bird/runtime/preflight_official.py'),
                    '--output', str(output / 'bird')], cwd=formal.ROOT, check=True)
    import os
    formal.write(output / 'coordinator_pid.json', {'pid': os.getpid(), 'created_utc': formal.now()})
    bird.run(output / 'bird', config)
    result = {'scope': plan['kind'], 'formal_results_changed': False,
              'progress': formal.read(output / 'bird/progress.json'),
              'closing_quota': formal.query_quota()}
    formal.write(output / 'result.json', result)
    print(json.dumps({'state': result['progress']['state'], 'arms': result['progress']['arms'],
                      'accounting': result['progress']['accounting']}), flush=True)


def response_shape(receipt, snapshot):
    if snapshot.get('saved_text_truncated'):
        return {'request_number': receipt['request_number'], 'time_utc': receipt['time_utc'],
                'response_sha256': receipt['response_snapshot_sha256'],
                'capture_complete': False, 'full_body_json_complete': None,
                'upstream_error_codes': None, 'submit_action_prefix_present': None,
                'limitation': 'Saved capture is truncated; no full-response protocol claim.'}
    wire = snapshot['redacted_wire_text']
    frames = [json.loads(line[5:]) for line in wire.splitlines()
              if line.startswith('data:') and line[5:].strip() != '[DONE]'] if wire.lstrip().startswith('data:') else [json.loads(wire)]
    text = ''.join((choice.get('delta') or choice.get('message') or {}).get('content') or ''
                   for frame in frames for choice in frame.get('choices') or [])
    try:
        json.loads(text)
        complete = True
    except ValueError:
        complete = False
    action = re.match(r'^\s*\{\s*"action"\s*:\s*"([a-z_]+)"', text)
    choices = snapshot.get('choices') or [{}]
    return {'request_number': receipt['request_number'], 'time_utc': receipt['time_utc'],
        'api_request_id': receipt.get('request_id'),
        'completion_ids': list(dict.fromkeys(frame['id'] for frame in frames if frame.get('id'))),
        'max_tokens': receipt.get('max_tokens'), 'reported_model': receipt.get('reported_model'),
        'finish_reason': choices[0].get('finish_reason'), 'content_characters': len(text),
        'full_body_json_complete': complete,
        'capture_complete': True,
        'submit_action_prefix_present': bool(action and action[1] == 'submit_sql'),
        'completion_tokens': (receipt.get('usage') or {}).get('completion_tokens'),
        'upstream_error_codes': list(dict.fromkeys(str(frame['error']['code']) for frame in frames
            if isinstance(frame.get('error'), dict) and frame['error'].get('code'))),
        'response_sha256': receipt['response_snapshot_sha256']}


def summarize(output, destination=None):
    destination = destination or output / 'public_readout.json'
    if destination.exists():
        raise ValueError('Do not overwrite a published diagnostic readout.')
    result = formal.read(output / 'result.json')
    plan = formal.read(output / 'manifest.json')
    progress = result['progress']
    if progress['state'] not in ('completed', 'stopped') or any(w.get('pid') for w in progress['workers']):
        raise ValueError('A closed diagnostic is required before summary publication.')
    starts, receipts, malformed = {}, {}, []
    for path in (output / 'bird/trials').rglob('*.jsonl'):
        if path.name not in ('starts.jsonl', 'receipts.jsonl'):
            continue
        target = starts if path.name == 'starts.jsonl' else receipts
        for row in auto.auditor.events(path, malformed):
            if row['attempt_id'] in target or row['requested_model'] != plan['model']:
                raise ValueError('Duplicate or wrong-model diagnostic request.')
            target[row['attempt_id']] = row
    if malformed or set(starts) != set(receipts):
        raise ValueError('Every diagnostic attempt requires a unique paired receipt.')
    records = auto.auditor.events(output / 'bird/records.jsonl', malformed)
    if malformed or len(records) != len(progress['arms']):
        raise ValueError('One recorded attempt per admitted diagnostic arm is required.')
    arms = []
    for row in records:
        record = row['record']
        calls = record['metadata']['actual_model_calls']
        expected = candidate.BASE_SHA if row['arm'] == 'control52' else plan['candidate_normalized_sha256']
        source = output / 'source/sources' / row['arm'] / candidate.MODULE
        recorded_hashes = formal.read(output / 'source/source_hashes.json')[row['arm']]
        actual_hashes = {p.relative_to(output / 'source/sources' / row['arm']).as_posix(): formal.digest(p)
            for p in (output / 'source/sources' / row['arm']).rglob('*.py')}
        if (not 0 <= calls <= 20 or candidate.normalized_digest(source) != expected
                or record['metadata']['model'] != plan['model'] or recorded_hashes != actual_hashes):
            raise ValueError('The diagnostic arm changed its source, model or call limit.')
        recoveries = []
        serialization_recoveries = []
        for action in record.get('actions', []):
            metadata = action.get('repair_metadata') or action.get('metadata') or {}
            recovery = metadata.get('external_repair_plan', {}).get('protocol_recovery')
            if recovery:
                recoveries.append(recovery)
            if metadata.get('serialization_recovery'):
                serialization_recoveries.append(metadata['serialization_recovery'])
        agent_dir = Path(row['output']) / 'agent'
        agent_receipts = auto.auditor.events(agent_dir / 'receipts.jsonl', malformed)
        shapes = []
        for receipt in agent_receipts[-3:]:
            snapshot_path = (agent_dir / receipt['response_snapshot']).resolve()
            if (not snapshot_path.is_relative_to(agent_dir.resolve())
                    or formal.digest(snapshot_path) != receipt['response_snapshot_sha256']):
                raise ValueError('Diagnostic response snapshot digest or location changed.')
            snapshot = formal.read(snapshot_path)
            shapes.append(response_shape(receipt, snapshot))
        arms.append({'arm': row['arm'], 'task_id': row['task_id'], 'solver_calls': calls,
            'p1': bool(record.get('phase1_passed')), 'p2': bool(record.get('phase2_passed')),
            'reward': record.get('total_reward'), 'error_class': record.get('error_class'),
            'error_category': ('upstream_error_envelope' if any(s['upstream_error_codes'] for s in shapes)
                else 'unparseable_model_json' if 'valid JSON action object' in str(record.get('error'))
                else record.get('error_class')),
            'score_valid': record.get('error_class') not in ('infra_failure', 'cleanup_failure'),
            'elapsed_seconds': record['elapsed_seconds'], 'actions': [a['action'] for a in record['actions']],
            'submissions': sum(a['action'] == 'submit_sql' for a in record['actions']),
            'protocol_recoveries': recoveries,
            'serialization_recoveries': serialization_recoveries,
            'last_response_shapes': shapes,
            'record_sha256': formal.digest(Path(row['output']) / 'record.json')})
    public = {'kind': plan['kind'], 'model': plan['model'], 'task_ids': plan['task_ids'],
        'closed_state': progress['state'],
        'base_product_commit': 'e1448945df3e7cf77dc806ee43e7e16a5432475e',
        'arm_labels': {arm: 'frozen_e144' if arm == 'control52' else
                      plan.get('candidate_product_profile', 'isolated_protocol_candidate')
                       for arm in progress['arms']},
        'candidate_only': plan.get('candidate_only', False), 'formal_results_changed': False,
        'frozen_only': plan.get('frozen_only', False),
        'recorded_profile_only': plan.get('recorded_profile_only', False),
        'original_product_profile': plan.get('original_product_profile'),
        'candidate_patch_revision': plan.get('candidate_patch_revision'),
        'candidate_product_profile': plan.get('candidate_product_profile', 'historical_isolated_patch'),
        'allow_eof_object_closure': plan.get('allow_eof_object_closure', False),
        'format_retry_max_output_tokens': plan.get('format_retry_max_output_tokens'),
        'model_calls_by_exporter': 0, 'candidate_plan_max_tokens': plan.get('repair_plan_max_tokens', 500),
        'action_max_tokens': 4000, 'model_step_limit': 20, 'arms': arms,
        'all_attempts': {'starts': len(starts), 'receipts': len(receipts),
            'unknown_usage': sum(not r.get('usage_known') for r in receipts.values()),
            'http_errors': sum(r.get('http_status') != 200 for r in receipts.values()),
            'solver_requests': sum(r.get('component') == 'agent' for r in receipts.values()),
            'simulator_requests': sum(r.get('component') == 'simulator' for r in receipts.values()),
            'input_tokens': sum(int((r.get('usage') or {}).get('prompt_tokens') or 0) for r in receipts.values()),
            'cached_input_subset': sum(int(((r.get('usage') or {}).get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
                                       for r in receipts.values()),
            'output_tokens': sum(int((r.get('usage') or {}).get('completion_tokens') or 0) for r in receipts.values())},
        'observed_shared_window_debit_usd': spent_usd(plan['opening_quota'], result['closing_quota']),
        'cost_scope': 'Account movement may include concurrent checks; overlapping windows are not additive '
                      'and are not a probe-only invoice. '
                      'All failed and simulator requests are retained; unknown usage is not free.',
        'interpretation': 'Selected-case mechanism diagnosis, not a benchmark accuracy estimate. '
                          'Independent trajectories do not isolate SQL-quality effects from sampling.'}
    formal.write(destination, public)
    print(json.dumps(public, ensure_ascii=True), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--formal-origin', type=Path)
    parser.add_argument('--task-id', default='alien_5')
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--plan-output-limit', type=int, choices=(500, 4000), default=500)
    parser.add_argument('--candidate-only', action='store_true')
    parser.add_argument('--frozen-only', action='store_true', help='Single original accepted-product health check; no code or protocol changes.')
    parser.add_argument('--recorded-profile-only', action='store_true',
                        help='Independent health check of the exact closed campaign product; never changes prior scores.')
    parser.add_argument('--candidate-revision', help='Immutable shared product revision, not a model-specific patch.')
    parser.add_argument('--allow-eof-object-closure', action='store_true')
    parser.add_argument('--format-retry-max-output-tokens', type=int,
                        help='Explicit candidate-only allowance after a length-truncated format reply; not extra model steps.')
    parser.add_argument('--accounting-evidence', type=Path,
                        help='Hashed closed foreign-model window evidence; preserves the original model-cycle origin and cap.')
    parser.add_argument('--summarize', action='store_true')
    parser.add_argument('--summary-output', type=Path)
    args = parser.parse_args()
    if args.summarize:
        summarize(args.output.resolve(), args.summary_output.resolve() if args.summary_output else None)
    elif args.prepare_only:
        prepare(args.output.resolve(), args.formal_origin.resolve(), args.task_id,
                plan_output_limit=args.plan_output_limit, candidate_only=args.candidate_only,
                candidate_revision=args.candidate_revision, allow_eof_object_closure=args.allow_eof_object_closure,
                format_retry_max_output_tokens=args.format_retry_max_output_tokens,
                accounting_evidence=args.accounting_evidence, frozen_only=args.frozen_only,
                recorded_profile_only=args.recorded_profile_only)
    else:
        run(args.output.resolve())
