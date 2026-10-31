"""Apply the production response parser to all closed diagnostic responses, offline."""

from copy import deepcopy
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src'), str(Path(__file__).parent)]
import probe_proposal_influence as probe
from tableflow.extraction.core.model_output import json_object
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent


def production_body(body, required_columns):
    if body['choices'][0].get('finish_reason') == 'length':
        raise ValueError('Truncation is not repaired by offline parsing.')
    value = json_object(body['choices'][0]['message']['content'])
    sql = str(value.get('sql') or '').strip()
    if not sql:
        raise ValueError('Production parser found no SQL.')
    value['sql'] = OpenAISQLAgent._normalize_sql_aliases(sql, required_columns)
    normalized = deepcopy(body)
    normalized['choices'][0]['message']['content'] = json.dumps(value)
    return normalized


def main():
    output = probe.OUTPUT
    destination = output / 'production_parser_report.json'
    if destination.exists() or not (output / 'closed.json').is_file():
        raise ValueError('One offline analysis of a terminal diagnostic required.')
    manifest = probe.read(output / 'manifest.json')
    for name, expected in manifest['frozen_sha256'].items():
        if probe.digest(output / name) != expected:
            raise ValueError('Frozen input or payload changed.')
    records = [json.loads(line) for line in (output / 'usage-ledger/generation.jsonl').read_text().splitlines()]
    completions = {row['attempt_id']: row['response'] for row in (
        json.loads(line) for line in (output / 'completion-samples/generation.jsonl').read_text().splitlines())}
    rows = []
    for record in records:
        row = {key: record[key] for key in ('attempt_id', 'task', 'arm', 'http_status')}
        try:
            checks = probe.read(output / 'inputs' / record['task'] / 'checks.json')
            body = production_body(completions[record['attempt_id']], checks['contract']['required_columns'])
            observation = probe.inspect_sql(record['task'], body)
            row.update(status='observed', observation=observation)
        except Exception as error:
            row.update(status='unverified', error_type=type(error).__name__, error=str(error))
        rows.append(row)
    report = {'kind': 'production_parser_reanalysis_of_closed_four_call_diagnostic',
              'additional_model_calls': 0, 'additional_api_cost_usd': 0, 'whole_task_accuracy': None,
              'observed_account_delta_usd': probe.read(output / 'report.json')['observed_account_delta_usd'],
              'rows': rows, 'raw_diagnostic_preserved': True,
              'scope': 'Only the existing production JSON extraction/alias normalization is applied; no SQL repair, '
                       'new generation, official scoring, or selective response choice.'}
    probe.save(destination, report)
    print(json.dumps({'observations': [{key: row.get(key) for key in ('task', 'arm', 'status', 'error_type')}
                                      | ({'rows': row['observation']['row_count'],
                                          'checks': row['observation']['public_advisory_checks']} if row['status'] == 'observed' else {})
                                      for row in rows], 'observed_cost_usd': report['observed_account_delta_usd']}))


if __name__ == '__main__':
    main()
