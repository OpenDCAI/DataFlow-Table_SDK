"""Find execution errors in hash-verified request contexts, without API calls."""

import argparse
import json
from pathlib import Path
import re

import launch_public_contract_pair as launch
import prepare_worklist_validation as prep
from run_contract_pair import events


def audit(output):
    failures, checked = {}, 0
    for arm in launch.prepared.ARMS:
        trial = output / 'trials' / arm
        for event in events(trial, 'usage-ledger'):
            receipt = event.get('request_snapshot')
            if not receipt:
                continue
            path = (trial / receipt['path']).resolve()
            if not path.is_relative_to(trial.resolve()) or prep.digest(path) != receipt['sha256']:
                raise ValueError('Actual sent context changed or escaped its owner.')
            checked += 1
            packet = prep.read(path)
            for message in packet.get('messages', []):
                text = message.get('content') or ''
                if not isinstance(text, str):
                    continue
                for match in re.finditer(r'(?:Binder|Conversion|Catalog|Parser) Error:[^\n]{0,320}', text):
                    preview = match.group(0)
                    key = (arm, preview)
                    if key not in failures:
                        failures[key] = {'arm': arm, 'execution_error_preview': preview, 'request_evidence': []}
                    evidence = {'attempt_id': event['attempt_id'], 'snapshot_path': receipt['path'],
                                'snapshot_sha256': receipt['sha256']}
                    if evidence not in failures[key]['request_evidence']:
                        failures[key]['request_evidence'].append(evidence)
    return {'model_calls': 0, 'request_snapshots_verified': checked, 'distinct_error_previews': list(failures.values()),
        'scope': 'Error text actually sent to model contexts. Repetition is not a count of distinct failures; no new score or proof of the sole task-failure cause.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=launch.OUTPUT)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = audit(args.run)
    prep.write(args.output, report)
    print(json.dumps(report))
