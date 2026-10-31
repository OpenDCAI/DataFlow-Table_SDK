"""Read captured tool outcomes, never generate SQL, score candidates, or call APIs."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PREPARED = ROOT / 'runs/spider33_20261024/provided_validation_r2'


def events_from_messages(messages):
    for message in messages:
        content = message.get('content')
        if not isinstance(content, str):
            continue
        if content.startswith('Tool result:'):
            content = content[len('Tool result:'):].strip()
        elif message.get('role') != 'tool':
            continue
        try:
            event = json.loads(content)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict) and type(event.get('step')) is int and event.get('action'):
            yield event


def inspect_events(events):
    unique, conflicts = {}, set()
    for event in events:
        key = (event['step'], event['action'])
        if key in unique and unique[key] != event:
            conflicts.add(key)
        unique[key] = event
    writes, materialized, last_build, builds = {}, {}, None, []
    for key in sorted(unique):
        if key in conflicts:
            continue
        event = unique[key]
        response, arguments = event.get('response') or {}, event.get('arguments') or {}
        if not isinstance(response, dict) or not isinstance(arguments, dict):
            continue
        if event['action'] == 'write_file' and response.get('success') is True:
            name = str(arguments.get('path') or '').replace('\\', '/').casefold()
            content = response.get('written_sql', arguments.get('content'))
            if name.endswith(('.sql', '.py', '.yml', '.yaml', '.csv')) and isinstance(content, str):
                writes[name] = hashlib.sha256(content.encode('utf-8')).hexdigest()
        if (event['action'] == 'run_dbt' and arguments.get('command') in {'run', 'build'}
                and response.get('validation_success') is True):
            last_build, materialized = event['step'], dict(writes)
            builds.append({'step': last_build, 'options': arguments.get('options') or []})
    pending = sorted(name for name, digest in writes.items() if digest != materialized.get(name)) if last_build else []
    return {'captured_events': len(unique), 'conflicting_events': [list(key) for key in sorted(conflicts)],
            'last_successful_build_step': last_build, 'successful_builds': builds,
            'observed_source_changes_after_build': pending}


def main():
    rows = []
    for summary_path in sorted((PREPARED / 'paid_controller').glob('*/trial/summary.json')):
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        captures = sorted((summary_path.parent / 'request-snapshots').glob('*.json'))
        events = []
        for capture in captures:
            packet = json.loads(capture.read_text(encoding='utf-8'))
            events.extend(events_from_messages(packet.get('messages') or []))
        row = inspect_events(events)
        metadata = summary['record'].get('metadata') or {}
        finalization = metadata.get('harness_finalization') or {}
        row.update(task_id=summary['task_id'], captured_requests=len(captures),
                   submitted=summary['score']['submitted'], correct=summary['score']['correct'],
                   error_class=summary['record'].get('error_class'),
                   original_harness_finalization=finalization,
                   resolved_by_original_harness=bool(finalization.get('attempted') and finalization.get('success')))
        rows.append(row)
    affected = [row for row in rows if row['observed_source_changes_after_build']
                and not row['resolved_by_original_harness'] and not row['conflicting_events']]
    report = {'kind': 'posthoc_tool_outcome_audit_not_a_new_score', 'model_calls': 0,
              'api_cost_usd': 0, 'tasks': len(rows),
              'unresolved_observed_late_write_tasks': [row['task_id'] for row in affected],
              'warning': 'Only captured successful outcomes are evidence. Last actions may be absent from captures; '
                         'unchanged hashes and no observations do not certify whole-project correctness or full coverage. '
                         'These are diagnostic counts, not score improvements.', 'rows': rows}
    destination = ROOT / 'runs/spider33_20261024/materialization_outcome_audit_r1.json'
    if destination.exists():
        raise ValueError('Do not overwrite an existing audit.')
    destination.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))


if __name__ == '__main__':
    main()
