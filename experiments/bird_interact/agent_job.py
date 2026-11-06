"""Run one source-isolated Our BIRD task; no reference fields enter the agent."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import runpy
import sys

from runtime_common import AccountedTransport, ModelBudgetExceeded, audit, diagnostic_transport_options, read, write


def make_client(client_type, urls):
    class ComparisonClient(client_type):
        def ask_user(self, task_id, question, *, timeout=1260):
            return super().ask_user(task_id, question, timeout=max(timeout, 1260))

        def submit(self, task_id, sql):
            return self._post(self.urls.database, '/submit', {'task_id': task_id, 'sql': sql}, timeout=420)
    return ComparisonClient(urls)


def require_simulator_healthy(output):
    status = audit(Path(output) / 'simulator')
    if status['http_errors'] or status['unknown_usage'] or status['unclosed'] or status.get('completion_errors'):
        raise RuntimeError('Official simulator transport failed; refusing further agent model dispatch.')


def classify_failure(record, accounting, *, run_stop_active=False):
    result = record.get('error_class')
    error = str(record.get('error') or '').lower()
    if 'model request budget exhausted' in error:
        result = 'agent_failure'
    if run_stop_active and 'run stopped before upstream dispatch' in error:
        result = 'infra_failure'
    if accounting['http_errors'] or accounting['unknown_usage'] or accounting['unclosed'] or accounting.get('completion_errors'):
        result = 'infra_failure'
    return result


def product_protocol_options(config, arm, parameters):
    by_arm = config.get('product_protocol_options_by_arm') or {}
    if not isinstance(by_arm, dict):
        raise ValueError('Protocol options must be explicitly scoped by arm.')
    values = by_arm.get(arm, {})
    allowed = {'allow_eof_object_closure', 'format_retry_max_output_tokens'}
    if not isinstance(values, dict) or not set(values) <= allowed or not set(values) <= set(parameters):
        raise ValueError('Explicit protocol options require a supporting frozen product signature.')
    if 'allow_eof_object_closure' in values and type(values['allow_eof_object_closure']) is not bool:
        raise ValueError('EOF closure requires an explicit boolean.')
    limit = values.get('format_retry_max_output_tokens')
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError('The format retry limit must be a positive integer or None.')
    return dict(values)


def main(args):
    run, output = Path(args.run_root), Path(args.output)
    config = read(run / 'runtime.json')
    source = Path(config['source_root']) / 'sources' / args.arm
    import tableflow
    tableflow.__path__.insert(0, str(source / 'tableflow'))
    sys.path.insert(0, str(Path(config['source_root']) / 'harness'))
    from bird_interact.adapters import OurAdapter
    from bird_interact.models import BirdTask
    from bird_interact.runner import BirdRunner
    from bird_interact.services import BirdServiceClient, BirdServiceUrls
    from tableflow.extraction.agents.interactive_sql_agent import (
        InteractiveSQLAgent, ExternalFeedbackRepairPolicy, SemanticContractPolicy)
    actual = Path(inspect.getfile(InteractiveSQLAgent)).resolve()
    if actual != (source / 'tableflow/extraction/agents/interactive_sql_agent.py').resolve():
        raise ValueError('Mixed source versions detected before model dispatch.')
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(Path(config['repo']) / 'config.local.py'))
    raw = next(row for row in read_jsonl(config['scoring_data']) if row['instance_id'] == args.task_id)
    os.environ.update(BIRD_OUR_STRUCTURED_OUTPUT_MODE='json_object', BIRD_OUR_ACTION_MAX_TOKENS='4000',
                      BIRD_OUR_TIMEOUT_SECONDS='600', BIRD_HEADLESS_EFFICIENCY_GUIDANCE='0')
    transport = AccountedTransport(output / 'agent', run, os.environ['BIRD_API_BASE'],
        os.environ['BIRD_API_KEY'], 'agent', config['model_step_limit'], args.task_id, args.arm, guidance=True,
        **diagnostic_transport_options(config))
    import requests
    original = requests.sessions.Session.request

    def tracked(session, method, url, *extra, **kwargs):
        if method.upper() == 'POST' and url.rstrip('/').endswith('/chat/completions'):
            if args.offline:
                transport.used += 1
                decision = {'action': 'get_schema', 'arguments': {}} if transport.used == 1 else {
                    'action': 'submit_sql', 'arguments': {'sql': 'SELECT id FROM sample'}}
                response = requests.Response()
                response.status_code = 200
                response._content = json.dumps({'model': config['model'], 'choices': [{'message': {
                    'content': json.dumps(decision)}}], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}).encode()
                return response
            require_simulator_healthy(output)
            return transport.call(kwargs['json'], timeout=600)
        return original(session, method, url, *extra, **kwargs)

    requests.sessions.Session.request = tracked
    # Both versions receive the same supported policy. Constructor-only gateway
    # options were added later, so configure those only where the source supports them.
    options = dict(model=config['model'], api_base=os.environ['BIRD_API_BASE'], api_key=os.environ['BIRD_API_KEY'],
        timeout_seconds=600,
        external_feedback_repair=ExternalFeedbackRepairPolicy(enabled=True, require_plan=True,
            require_clarification_for_generic_rejection=True),
        semantic_contract=SemanticContractPolicy(enabled=True, gate_deterministic_omissions=True,
            preserve_accepted_phase=True))
    optional = {'structured_output_mode': 'json_object', 'action_max_tokens': 4000,
                'repair_plan_max_tokens': 500, 'query_spec_max_tokens': 700, 'disable_reasoning': False}
    protocol_options = product_protocol_options(config, args.arm, inspect.signature(InteractiveSQLAgent).parameters)
    optional.update(protocol_options)
    options.update({key: value for key, value in optional.items() if key in inspect.signature(InteractiveSQLAgent).parameters})
    agent = object.__new__(OurAdapter)
    agent.model = config['model']
    agent._planner = InteractiveSQLAgent(**options)
    agent._planner._MAX_TRANSIENT_REQUEST_RETRIES = 0
    agent.backend_name = 'our'
    agent.runtime_metadata = {'arm': args.arm, 'interactive_source': str(actual), 'model': config['model'],
                              'model_step_limit': config['model_step_limit'], 'common_action_max_tokens': 4000,
                              'product_protocol_options': protocol_options}
    port = config['service_ports'][args.worker - 1]
    simulator_port = config.get('simulator_service_ports', config['service_ports'])[args.worker - 1]
    client = make_client(BirdServiceClient, BirdServiceUrls(database=f'http://127.0.0.1:{port}/db',
                                              user_simulator=f'http://127.0.0.1:{simulator_port}/user'))
    if args.offline:
        raw = {'instance_id': 'offline_test', 'selected_database': 'sample',
               'amb_user_query': 'Return the id column from sample.', 'conditions': {}, 'follow_up': {}}
        class OfflineClient:
            def initialize(self, **kwargs): pass
            def cleanup(self, task_id): pass
            def schema(self, task_id): return 'CREATE TABLE sample (id INTEGER);'
            def knowledge_names(self, task_id): return []
            def knowledge(self, task_id, name=None): return '[]'
            def column_meanings(self, task_id): return '{}'
            def ask_user(self, *args, **kwargs): return 'Return sample.id.'
            def execute(self, *args): return {'result': [[1]]}
            def submit(self, *args): return {'passed': True, 'reward': 0.4}
        client = OfflineClient()
    record = BirdRunner(client=client, patience=3, max_actions=40).run(
        task=BirdTask.from_mapping(raw), mode='a-interact', agent=agent).to_dict()
    # Accepted official submissions remain valid evidence if a later request hits the common cap.
    submitted = [row for row in record['actions'] if row['action'] == 'submit_sql' and row['response'].get('passed')]
    record['phase1_passed'] = any(row['phase'] == 1 for row in submitted)
    record['phase2_passed'] = any(row['phase'] == 2 for row in submitted)
    record['total_reward'] = sum(float(row['response'].get('reward') or 0) for row in submitted)
    accounting = audit(output)
    record['error_class'] = classify_failure(record, accounting, run_stop_active=(run / 'dispatch-stop.json').exists())
    record['metadata'].update(arm=args.arm, actual_model_calls=transport.used, accounting=accounting,
                              official_scoring=not args.offline, offline_test=args.offline,
                              service_wait_revision='service_wait_r2', historical_answers_merged=False,
                              diagnostic_transport_options=diagnostic_transport_options(config),
                              scorer_compatibility_revision=config.get('scorer_compatibility_revision', 'legacy_unchanged'),
                              scorer_compatibility_sha256=config.get('scorer_compatibility_sha256'),
                              common_transport_revision=config.get('common_transport_revision'))
    if args.offline:
        assert record['phase1_passed'] and record['error_class'] is None, record
    write(output / 'record.json', record)
    print(json.dumps({'arm': args.arm, 'task_id': args.task_id, 'p1': record['phase1_passed'],
                      'p2': record['phase2_passed'], 'error_class': record['error_class'],
                      'seconds': record['elapsed_seconds'], 'accounting': accounting}), flush=True)


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    for name in ('run-root', 'output', 'arm', 'task-id'):
        p.add_argument('--' + name, required=True)
    p.add_argument('--worker', type=int, required=True)
    p.add_argument('--offline', action='store_true')
    main(p.parse_args())
