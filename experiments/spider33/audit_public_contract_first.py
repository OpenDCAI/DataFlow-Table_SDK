"""Freeze public-only routing plans for the existing62; no execution or scoring."""

from collections import Counter
import hashlib
import json
from pathlib import Path

from public_contract_first import plan_public_contract_jobs

ROOT = Path(__file__).resolve().parents[2]


def main():
    destination = ROOT / 'runs/spider33_20261024/public_contract_first_audit_r1.json'
    if destination.exists():
        raise ValueError('Do not overwrite a frozen public routing audit.')
    cohort = ROOT / 'runs/spider33_20261024/provided_validation_r2/jobs.json'
    jobs = json.loads(cohort.read_text(encoding='utf-8'))
    ids = [job['task_id'] for job in jobs]
    if len(ids) != 62 or len(set(ids)) != 62:
        raise ValueError('Exactly the prior fixed62 required.')
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples'
    rows = []
    for identity in ids:
        workspace = (public / identity).resolve()
        if not workspace.is_relative_to(public.resolve()):
            raise ValueError('Public workspace escaped the example root.')
        rows.append({'task_id': identity, 'plan': plan_public_contract_jobs(workspace)})
    candidate = [row['task_id'] for row in rows if row['plan']['status'] == 'candidate']
    report = {'kind': 'public_metadata_routing_feasibility_not_quality', 'model_calls': 0, 'api_cost_usd': 0,
              'tasks': len(rows), 'candidate_ids': candidate,
              'fallback_reasons': dict(Counter(reason for row in rows for reason in row['plan']['reasons'])),
              'planner_sha256': hashlib.sha256(Path(__file__).with_name('public_contract_first.py').read_bytes()).hexdigest(),
              'cohort_sha256': hashlib.sha256(cohort.read_bytes()).hexdigest(),
              'selection_uses_scores': False, 'sql_generated': False, 'rows': rows}
    destination.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))


if __name__ == '__main__':
    main()
