"""Package the explicit zero-call GPT operational amendment and continuations."""

import csv
from datetime import datetime
import json
from pathlib import Path
import shutil

import run_claude_our_formal as formal
from eval_model_windows import evidence_reference
from eval_runtime_amendment import ALLOWED, transitioned_lock

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT.parent / '_extraction-eval-resume-20261107'
CAMPAIGN = ROOT / 'runs/latest_our_gpt_repeats_20261106'
OUTPUT = ROOT / 'runs/latest_our_gpt_operational_resume_20261107'


def source(path, field=None):
    result = evidence_reference(path)
    result['path'] = Path(path).relative_to(ROOT).as_posix()
    if field:
        result['field'] = field
    return result


def prepare():
    if OUTPUT.exists() and any(OUTPUT.iterdir()):
        raise ValueError('Use this packaging operation only once; do not replace its evidence.')
    previous = CAMPAIGN / 'replicate-03'
    old = formal.read(previous / 'runtime_lock.json')
    for name, expected in old.items():
        if formal.digest(RUNTIME / name) != expected:
            raise ValueError('Start from the untouched exact restored runtime.')
    OUTPUT.mkdir(parents=True, exist_ok=True)
    changes, dependencies = {}, {}
    for name in sorted(ALLOWED):
        before = old.get(name)
        after = formal.digest(ROOT / name)
        if before != after:
            if before is None:
                dependencies[name] = after
            else:
                changes[name] = {'before': before, 'after': after}
            shutil.copy2(ROOT / name, RUNTIME / name)
    for name in ('resume_spider_formal.py', 'resume_bird_formal.py', 'eval_model_windows.py',
                 'eval_runtime_amendment.py'):
        relative = 'experiments/' + name
        shutil.copy2(ROOT / relative, RUNTIME / relative)
        dependencies[relative] = formal.digest(RUNTIME / relative)
    amendment = dict(kind='explicit_operational_only_continuation', runtime=str(RUNTIME),
        prior_runtime_lock_sha256=formal.digest(previous / 'runtime_lock.json'),
        changes=changes, controller_dependencies=dependencies, product_unchanged=True,
        model_policy_unchanged=True, reasons=[
            'Canonicalize both owned workspace and runs directory across Windows junctions.',
            'Stop on local preflight crashes; do not count them as reference or quality failures.',
            'Use cumulative billing counters and evidenced model windows; recharge is not negative spending.'],
        budget_cap_unchanged=350, reserve_unchanged=20, steps_unchanged=20)
    formal.write(OUTPUT / 'runtime_amendment.json', amendment)
    transitioned_lock(previous, RUNTIME, OUTPUT / 'runtime_amendment.json', formal.digest)
    original = formal.read(CAMPAIGN / 'replicate-01/manifest.json')
    ds = ROOT / 'runs/latest_our_deepseek_repeats_20261106/replicate-01/manifest.json'
    closed = ROOT / ('packages/tableflow-bench/extraction/evaluation_artifacts/'
                     'latest_our_campaign_20261105/deepseek_paid_window_paused_20261107.json')
    opening = formal.read(ds)
    closing = formal.read(closed)
    start, end = opening['created_utc'], closing['closing_checked_utc']
    inventory = ROOT / 'runs/evaluation_spend_audit_20261107_r2/requests.csv'
    count = 0
    with inventory.open(encoding='utf-8-sig', newline='') as handle:
        for row in csv.DictReader(handle):
            if (datetime.fromisoformat(row['started_utc']) < datetime.fromisoformat(end)
                    and datetime.fromisoformat(row['estimated_finished_utc']) >= datetime.fromisoformat(start)):
                if row['model'] != 'deepseek-v4-flash':
                    raise ValueError('The excluded interval was not locally exclusive.')
                count += 1
    evidence = dict(model=original['model'], original_opening_quota=original['opening_quota'],
        authorized_stop_account_units=350, physical_reserve_account_units=20,
        evidence_workspace=str(ROOT), foreign_windows=[dict(model='deepseek-v4-flash',
            opening_quota=opening['opening_quota'], closing_quota=closing['closing_quota'],
            opening_source=source(ds, 'opening_quota'), closing_source=source(closed, 'closing_quota'),
            start_utc=start, end_utc=end, request_inventory=source(inventory), local_request_count=count)],
        limitations='Only locally evidenced exclusive closed DS window excluded. Mixed diagnostics retained '
                    'in GPT debit conservatively; no claim of full external account ownership.',
        currency='Numeric station balance units, not independently verified USD cash.')
    formal.write(OUTPUT / 'gpt_accounting_evidence.json', evidence)
    print(json.dumps({'packaged': str(OUTPUT), 'operational_files': sorted(changes),
                      'foreign_interval_requests': count, 'product_unchanged': True, 'model_calls': 0}))


if __name__ == '__main__':
    prepare()
