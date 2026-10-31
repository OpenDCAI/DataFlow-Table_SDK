"""Zero-model oracle checks; never include these records in agent results."""

import argparse
import json
from pathlib import Path
import sys

from runtime_common import audit, read, write


def main(output, verify_simulator=False):
    config = read(output / 'runtime.json')
    sys.path.insert(0, str(Path(config['source_root']) / 'harness'))
    from bird_interact.services import BirdServiceClient, BirdServiceUrls
    rows = [json.loads(line) for line in Path(config['scoring_data']).read_text(encoding='utf-8').splitlines()]
    selected = [next(row for row in rows if row.get('category') == 'Query'),
                next(row for row in rows if row.get('category') != 'Query' and row.get('test_cases'))]
    port = config.get('service_ports', [6600])[0]
    simulator_port = config.get('simulator_service_ports', [port])[0]
    client = BirdServiceClient(BirdServiceUrls(database=f'http://127.0.0.1:{port}/db',
                                              user_simulator=f'http://127.0.0.1:{simulator_port}/user'))
    results = []
    for row in selected:
        task = 'oracle_' + row['instance_id']
        if verify_simulator:
            from run_comparison import linux
            parent = output / 'trials/transport_preflight' / row['instance_id']
            attempt = len(list(parent.glob('attempt-*'))) + 1
            folder = parent / f'attempt-{attempt:02}'
            write(output / 'active-worker-01.json', {'task_id': task, 'arm': 'transport_preflight',
                'wsl_output': linux(folder), 'windows_output': str(folder.resolve())})
        try:
            client.initialize(task_id=task, task_data=row, mode='a-interact')
            schema = client.schema(task)
            assert 'CREATE TABLE' in schema and 'Schema not available' not in schema
            if verify_simulator and not results:
                answer = client.ask_user(task, 'What exactly do you mean by usable signals in this request?', timeout=400)
                accounting = audit(folder)
                assert accounting['receipts'] == 2 and accounting['http_errors'] == accounting['unknown_usage'] == 0, accounting
                print(json.dumps({'simulator_transport_verified': True, 'calls': 2, 'accounting': accounting}), flush=True)
            answers = []
            for phase in (row, row['follow_up']):
                value = phase['sol_sql']
                sql = value if isinstance(value, str) else ';\n'.join(value)
                answer = client.submit(task, sql)
                answers.append(answer)
                assert answer.get('passed'), answer
                if len(answers) == 1: client.phase_transition(task)
            results.append({'task_id': row['instance_id'], 'category': row['category'], 'submissions': answers})
            print(json.dumps({'oracle_task': row['instance_id'], 'p1': True, 'p2': True}), flush=True)
        finally:
            client.cleanup(task)
    write(output / 'preflight-official.json', {'official_oracle_only': True,
          'real_model_calls': 2 if verify_simulator else 0, 'results': results})


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--verify-simulator', action='store_true')
    args = p.parse_args()
    main(args.output.resolve(), args.verify_simulator)
