"""Four-request maximum real-Entry comparison on one observed model-role error."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import sys
import time
from urllib.parse import urlsplit
import zipfile
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator, prepare_module_workspace, export_sources
from extraction.spider2_dbt.preflight import load_tasks
from extraction.spider2_dbt.resources import materialize_public_workspace
from tableflow.extraction.core.output_contract import declared_projection_columns
import requests

OUTPUT = ROOT / 'runs/spider33_20261024/projection_entry_r1'
PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt'
HISTORY = ROOT / 'runs/spider33_20261024/contract_pair_r1/trials/proposal/module-artifacts/project_decisions.jsonl'
TARGET = 'models/staging/stg_google_sheets__original_categories.sql'
ARMS = ('contract_first', 'proposal')
TOTAL_LIMIT = 4
PER_ARM_LIMIT = 2
SCOPED = False
TASK = 'netflix001'
REPORT_KIND = 'production_entry_component_comparison_not_whole_task_accuracy'


def public_model_description(path, name):
    """Read public description nodes, retaining duplicate-key provenance.

    This does not merge YAML contracts or change DBT's last-key semantics.
    Earlier declarations are reference documentation only.
    """
    root = yaml.compose(path.read_text(encoding='utf-8'), Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        raise ValueError('Public model documentation must be a mapping.')
    descriptions = []
    for key, values in root.value:
        if key.value != 'models' or not isinstance(values, yaml.SequenceNode):
            continue
        for node in values.value:
            if not isinstance(node, yaml.MappingNode):
                continue
            fields = {key.value: value for key, value in node.value}
            if (isinstance(fields.get('name'), yaml.ScalarNode) and fields['name'].value == name
                    and isinstance(fields.get('description'), yaml.ScalarNode)):
                descriptions.append(fields['description'].value.strip())
    if len(descriptions) != 1 or not descriptions[0] or len(descriptions[0]) > 2000:
        raise ValueError('One bounded public model-purpose description required.')
    return descriptions[0]


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str), encoding='utf-8')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generator(arm, base='http://offline.invalid/v1', key='unused'):
    return ModuleDbtGenerator(model='claude-sonnet-5', api_base=base, api_key=key,
        dbt_executable=str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), source_root=ROOT / 'src',
        artifact_dir=OUTPUT / arm / 'module-artifacts', module_generation_mode=arm,
        agent_mode='project_actions', transport_retries=0, completion_grace_turns=0,
        module_request_timeout_seconds=180)


def prepare():
    if OUTPUT.exists():
        raise ValueError('Fresh preparation required.')
    OUTPUT.mkdir()
    decisions = [json.loads(line)['decision'] for line in HISTORY.read_text(encoding='utf-8').splitlines()]
    matches = [row['arguments'] for row in decisions if row['action'] == 'write_file'
        and row['arguments'].get('path', '').replace('\\', '/') == TARGET]
    if len(matches) != 1:
        raise ValueError('Ambiguous observed role-error proposal.')
    arguments = {**matches[0], 'path': TARGET}
    if declared_projection_columns(arguments['content']) != ['category_id', 'category', 'updated_at_utc']:
        raise ValueError('The observed explicit output interface changed.')
    task = next(row for row in load_tasks(PUBLIC / 'examples/spider2-dbt.jsonl') if row.instance_id == 'netflix001')
    provenance = None
    if SCOPED:
        description_file = PUBLIC / 'examples/netflix001/models/staging/_google_sheets__models.yml'
        arguments['model_intent'] = public_model_description(description_file, Path(TARGET).stem)
        provenance = {'path': str(description_file.relative_to(ROOT)), 'sha256': digest(description_file),
            'quote': arguments['model_intent'],
            'scope': 'Public reference description, possibly shadowed by a later YAML key; not a merged DBT contract.'}
    bridges, public_hashes, preparations = [], [], {}
    for arm in ARMS:
        workspace = materialize_public_workspace(task, spider2_dbt_root=PUBLIC, workspace=OUTPUT / arm / 'workspace')
        public_hashes.append({path.relative_to(workspace).as_posix(): digest(path)
                             for path in sorted(workspace.rglob('*')) if path.is_file()})
        preparations[arm] = prepare_module_workspace(workspace)
        _, _, evidence = export_sources(workspace, OUTPUT / arm / 'bridge-check')
        bridges.append(evidence)
    if (any(value != public_hashes[0] for value in public_hashes)
            or any(value != bridges[0] for value in bridges) or len(bridges[0]) != 4):
        raise ValueError('Initial public inputs differ between arms.')
    # The faulty historical invocation had11 relations after previous DBT work.
    # This probe deliberately uses four pristine sources, not an exact replay.
    save(OUTPUT / 'plan.json', {'task_id': task.instance_id, 'objective': task.instruction,
        'arguments': arguments, 'preparations': preparations, 'input_relations': bridges[0],
        'model_intent_provenance': provenance,
        'original_public_hashes': public_hashes[0], 'history_sha256': digest(HISTORY)})
    runtime = set((ROOT / 'src/tableflow/extraction').rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update([Path(__file__), ROOT / 'packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py',
        ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_trial.py',
        ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py'])
    hashes = {path.relative_to(ROOT).as_posix(): digest(path) for path in sorted(runtime)}
    with zipfile.ZipFile(OUTPUT / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(ROOT / name, name)
    frozen = {path.relative_to(OUTPUT).as_posix(): digest(path) for path in OUTPUT.rglob('*') if path.is_file()}
    save(OUTPUT / 'manifest.json', {'kind': 'production_entry_component_comparison_not_task_accuracy',
        'arms': ARMS, 'total_request_limit': TOTAL_LIMIT, 'request_limit_per_arm': PER_ARM_LIMIT, 'observed_spend_stop_usd': 1,
        'scoped_intent_followup_not_part_of_previous_pair': SCOPED,
        'permission': 'Standing user permission for inexpensive diagnostics; no expansion.',
        'automatic_retries': False, 'historical_scores_merged': False,
        'input_scope': 'Same pristine official input, not the historical mutated11-relation workspace.',
        'runtime_sha256': hashes, 'frozen_sha256': frozen})


def check():
    if (OUTPUT / 'paid_launch.json').exists():
        raise ValueError('This diagnostic was used; no automatic restart or paid retry.')
    manifest = read(OUTPUT / 'manifest.json')
    if (manifest.get('arms') != list(ARMS) or manifest.get('total_request_limit') != TOTAL_LIMIT
            or manifest.get('request_limit_per_arm') != PER_ARM_LIMIT or manifest.get('observed_spend_stop_usd') != 1
            or manifest.get('scoped_intent_followup_not_part_of_previous_pair') is not SCOPED
            or manifest.get('automatic_retries') is not False):
        raise ValueError('Bounded fixed component comparison required.')
    for names, root in [('runtime_sha256', ROOT), ('frozen_sha256', OUTPUT)]:
        if any(digest(root / name) != expected for name, expected in manifest[names].items()):
            raise ValueError('Frozen code or complete inputs changed.')
    return manifest


def run():
    check()
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    if urlsplit(base).netloc != '39.96.222.203:3000':
        raise ValueError('Existing authorized gateway required.')
    with (OUTPUT / 'paid_launch.json').open('x', encoding='utf-8') as handle:
        json.dump({'maximum_requests': TOTAL_LIMIT, 'maximum_per_arm': PER_ARM_LIMIT, 'observed_stop_usd': 1,
                   'automatic_restart': False}, handle)
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    journal = load('projection_entry_journal', scripts / 'run_extraction_baseline.py')
    trial = load('projection_entry_trial', scripts / 'run_spider2_module_trial.py')
    quota_api = load('projection_entry_quota', scripts / 'run_spider2_module_paired.py')
    os.environ.update(EXTRACTION_DEV_CAPTURE_REQUESTS='1', EXTRACTION_DEV_CAPTURE_COMPLETIONS='1')
    journal.initialize('claude-sonnet-5', str(OUTPUT), 'format_adaptive', str(ROOT / 'src'))
    plan = read(OUTPUT / 'plan.json')
    modules = {arm: generator(arm, base, key) for arm in ARMS}
    state = trial.install_budget(20, modules[ARMS[0]], OUTPUT, native_output_limit=8192)
    original = requests.sessions.Session.request
    initial, latest, last_check, stop = None, None, 0, None
    active, arm_start = None, 0
    records = []

    def quota():
        nonlocal latest, last_check
        if last_check and time.monotonic() - last_check < 60:
            time.sleep(60 - (time.monotonic() - last_check))
        latest = quota_api.quota_snapshot(base, key)
        last_check = time.monotonic()
        journal.append_json(OUTPUT / 'quota_checks.jsonl', {'checked_utc': datetime.now(timezone.utc).isoformat(),
                                                        'quota': latest})
        return latest

    def denied(reason):
        journal.append_json(OUTPUT / 'local-cancellations/diagnostic.jsonl', {'arm': active, 'reason': reason})
        response = requests.Response()
        response.status_code = 400
        response.headers['content-type'] = 'application/json'
        response._content = json.dumps({'error': {'type': 'local_diagnostic_stop', 'message': reason}}).encode()
        return response

    def request(session, method, url, *args, **kwargs):
        nonlocal stop
        tracked = method.upper() == 'POST' and urlsplit(url).netloc == urlsplit(base).netloc
        if not tracked:
            return original(session, method, url, *args, **kwargs)
        if stop or state['used'] >= TOTAL_LIMIT or state['used'] - arm_start >= PER_ARM_LIMIT:
            return denied(stop or 'declared_component_request_limit')
        try:
            observed = quota()
            if (observed['total_granted'] != initial['total_granted'] or observed['total_available'] < 25000000
                    or initial['total_available'] - observed['total_available'] >= 500000):
                stop = 'account_guard'
                return denied(stop)
            response = original(session, method, url, *args, **kwargs)
            body = response.json()
            if response.status_code != 200 or not isinstance(body.get('usage'), dict):
                stop = 'http_error_or_unknown_usage'
            return response
        except Exception:
            stop = 'transport_or_account_error'
            raise

    requests.sessions.Session.request = request
    try:
        initial = quota()
        if initial['total_available'] < 25000000:
            raise ValueError('Preserve USD50 reserve before generation.')
        for arm in ARMS:
            if stop or state['used'] >= TOTAL_LIMIT:
                break
            active, arm_start = arm, state['used']
            journal._task_key = TASK + '/' + arm
            module = modules[arm]
            module.request_budget_state = state
            module._objective = plan['objective']
            module.runtime_metadata['workspace_preparation'] = plan['preparations'][arm]
            started = time.monotonic()
            record = {'arm': arm, 'official_score': None}
            try:
                result = module._write(OUTPUT / arm / 'workspace', plan['arguments'])
                record.update(success=result['success'], result=result, module_calls=module.module_calls)
            except Exception as error:
                record.update(success=False, error_type=type(error).__name__,
                              error=str(error).replace(key, '[REDACTED]'))
            record.update(actual_requests=state['used'] - arm_start, seconds_including_quota_guard=time.monotonic() - started)
            records.append(record)
            save(OUTPUT / arm / 'result.json', record)
        quota()
    finally:
        requests.sessions.Session.request = original
        report = {'kind': REPORT_KIND,
            'rows': records, 'shared_request_state': state, 'maximum_requests': TOTAL_LIMIT, 'stop_reason': stop,
            'automatic_expansion': False, 'whole_task_accuracy': None,
            'observed_account_delta_usd': ((initial['total_available'] - latest['total_available']) / 500000
                                          if initial is not None and latest is not None else None)}
        save(OUTPUT / 'report.json', report)
        save(OUTPUT / 'closed.json', {'automatic_restart': False, 'actual_requests': state['used']})
        print(json.dumps({key: value for key, value in report.items() if key != 'rows'}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--scope-one-call', action='store_true',
                        help='Separate one-call follow-up using quoted public model intent, no retry.')
    args = parser.parse_args()
    if args.scope_one_call:
        OUTPUT = OUTPUT.with_name('projection_scope_one_r1')
        ARMS, TOTAL_LIMIT, PER_ARM_LIMIT, SCOPED = ('contract_first',), 1, 1, True
    run() if args.run_models else prepare()
