"""Measure the public ExtractionEntry on original HDRBench development samples."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
import uuid
from urllib.parse import urlparse

import requests


ROOT = Path(__file__).resolve().parents[4]
_ledger_lock = threading.Lock()
_task_key = ''


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str), encoding='utf-8')


def append_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, default=str)
    key = os.environ.get('BIRD_API_KEY', '')
    if key:
        text = text.replace(key, '[REDACTED]')
    with path.open('a', encoding='utf-8') as stream:
        stream.write(text + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def capture_request_payload(output: Path, attempt_id: str, payload: dict) -> dict:
    """Opt-in JSON-body evidence; never archive headers or expose the API key."""
    uuid.UUID(attempt_id)
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    key = os.environ.get('BIRD_API_KEY', '')
    redacted = raw.replace(key, '[REDACTED]') if key else raw
    relative = Path('request-snapshots') / (attempt_id + '.json')
    target = output / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = redacted.encode('utf-8')
    with target.open('xb') as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    return {'path': relative.as_posix(), 'sha256': hashlib.sha256(encoded).hexdigest(),
            'scope': 'JSON payload only; headers excluded, known API key redacted.',
            'redacted': raw != redacted}


def activate_source_root(source_root: str | None) -> None:
    if not source_root or Path(source_root).resolve() == (ROOT / 'src').resolve():
        return
    package_root = Path(source_root).resolve() / 'tableflow'
    if not (package_root / 'extraction/__init__.py').is_file():
        raise ValueError('Source root must contain tableflow/extraction/__init__.py')
    import tableflow
    if any(name == 'tableflow.extraction' or name.startswith('tableflow.extraction.') for name in sys.modules):
        raise RuntimeError('Extraction was imported before source isolation; refusing to mix versions.')
    tableflow.__path__ = [str(package_root), *tableflow.__path__]


def decode_openai_stream(response):
    """Normalize complete SSE transport, preserving tool calls, finish reasons and usage."""
    if response._content is False and 'text/event-stream' in response.headers.get('content-type', ''):
        lines = []
        try:
            for line in response.iter_lines(chunk_size=128):
                lines.append(line)
                if line.startswith(b'data:') and line[5:].strip() == b'[DONE]':
                    break
        finally:
            response.close()
        response._content = b'\n'.join(lines) + b'\n'
        response._content_consumed = True
        response.encoding = 'utf-8'
    try:
        return response.json()
    except ValueError:
        pass
    choices, result = {}, {}
    for line in response.content.decode('utf-8').splitlines():
        if not line.startswith('data:') or line[5:].strip() == '[DONE]':
            continue
        chunk = json.loads(line[5:])
        if chunk.get('error'):
            raise RuntimeError('Upstream SSE error: ' + json.dumps(chunk['error']))
        for name in ('id', 'model', 'created', 'usage'):
            if chunk.get(name) is not None:
                result[name] = chunk[name]
        for delta in chunk.get('choices') or []:
            index = delta.get('index', 0)
            choice = choices.setdefault(index, {'index': index, 'message': {'role': 'assistant', 'content': ''}, 'finish_reason': None})
            message = choice['message']
            part = delta.get('delta') or delta.get('message') or {}
            if isinstance(part.get('content'), str):
                message['content'] += part['content']
            if part.get('refusal'):
                message['refusal'] = message.get('refusal', '') + part['refusal']
            for tool in part.get('tool_calls') or []:
                tool_index = tool.get('index', 0)
                calls = message.setdefault('_tool_parts', {})
                call = calls.setdefault(tool_index, {'type': 'function', 'function': {'name': '', 'arguments': ''}})
                if tool.get('id'):
                    call['id'] = tool['id']
                if tool.get('type'):
                    call['type'] = tool['type']
                function = tool.get('function') or {}
                if function.get('name'):
                    call['function']['name'] += function['name']
                if function.get('arguments'):
                    call['function']['arguments'] += function['arguments']
            if delta.get('finish_reason') is not None:
                choice['finish_reason'] = delta['finish_reason']
    if not choices or any(value['finish_reason'] is None for value in choices.values()):
        raise ValueError('Incomplete OpenAI SSE response; no successful completion assumed.')
    for choice in choices.values():
        parts = choice['message'].pop('_tool_parts', None)
        if parts:
            choice['message']['tool_calls'] = [parts[index] for index in sorted(parts)]
    result['choices'] = [choices[index] for index in sorted(choices)]
    response._content = json.dumps(result, ensure_ascii=False).encode('utf-8')
    response.encoding = 'utf-8'
    response.headers['content-type'] = 'application/json'
    return result


def initialize(model: str, output: str, context_mode: str = 'adaptive', source_root: str | None = None,
               *, stop_on_transport_error: bool = False, defer_transport_stop_for=None) -> None:
    activate_source_root(source_root)
    os.environ['EXTRACTION_DEV_CONTEXT_MODE'] = context_mode
    base = os.environ['BIRD_API_BASE'].rstrip('/')
    key = os.environ['BIRD_API_KEY']
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    os.environ.update({
        'DF_API_URL': base, 'DF_API_KEY': key, 'DF_API_PROTOCOL': 'openai',
        'DF_MODEL': model, 'EXTRACTION_FAST_MODEL': model,
        'EXTRACTION_FAST_API_BASE': base, 'EXTRACTION_FAST_API_KEY': key,
        'OPENAI_API_BASE': base, 'OPENAI_API_KEY': key,
        'TABLEFLOW_PROXY_OPENAI_API_BASE': base, 'TABLEFLOW_PROXY_OPENAI_API_KEY': key,
        'TABLEFLOW_PROXY_OPENAI_MODEL': model,
        'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{port}',
        'ANTHROPIC_AUTH_TOKEN': key, 'ANTHROPIC_API_KEY': key,
        'DF_CLAUDE_SETTING_SOURCES': 'none',
    })
    gateway_host = urlparse(base).hostname
    original = requests.sessions.Session.request
    ledger = Path(output) / 'usage-ledger' / f'worker-{os.getpid()}.jsonl'
    transport_stop = {}

    def recorded_request(session, method, url, *args, **kwargs):
        tracked = (method.upper() == 'POST' and urlparse(url).hostname == gateway_host
                   and urlparse(url).path.endswith('/chat/completions'))
        if not tracked:
            return original(session, method, url, *args, **kwargs)
        if transport_stop or (Path(output) / 'stop-requested').exists():
            append_json(Path(output) / 'local-cancellations' / ledger.name,
                        {'task': _task_key, 'time_utc': datetime.now(timezone.utc).isoformat(),
                         'reason': 'evaluation_stopped_before_dispatch',
                         **({'transport_stop': dict(transport_stop)} if transport_stop else {})})
            response = requests.Response()
            response.status_code = 503 if transport_stop else 400
            response.url = url
            response.headers['content-type'] = 'application/json'
            response._content = json.dumps({'error': {
                'type': 'evaluation_transport_stopped' if transport_stop else 'evaluation_stopped',
                'message': 'Evaluation stopped before dispatching an upstream request.',
                **({'original_transport_failure': dict(transport_stop)} if transport_stop else {})}}).encode('utf-8')
            return response
        payload = kwargs.get('json') or {}
        stream_transport = os.environ.get('EXTRACTION_DEV_STREAM_TRANSPORT') == '1'
        if stream_transport:
            payload = {**payload, 'stream': True, 'stream_options': {'include_usage': True}}
            kwargs['json'] = payload
            kwargs['stream'] = True
        event = {'task': _task_key, 'time_utc': datetime.now(timezone.utc).isoformat(),
                 'requested_model': payload.get('model'), 'pid': os.getpid(),
                 'max_tokens': payload.get('max_tokens'), 'tools': len(payload.get('tools') or []),
                 'attempt_id': uuid.uuid4().hex,
                 'message_chars': sum(len(str(message.get('content') or ''))
                                      for message in payload.get('messages') or [])}
        if stream_transport:
            event['stream_transport'] = True
        if os.environ.get('EXTRACTION_DEV_CAPTURE_REQUESTS') == '1':
            # Fail before dispatch if durable evidence cannot be saved.
            event['request_snapshot'] = capture_request_payload(Path(output), event['attempt_id'], payload)
        # Separate write-ahead journal makes killed/in-flight attempts visible
        # without counting them as completed requests or zero-cost responses.
        with _ledger_lock:
            append_json(Path(output) / 'attempt-starts' / ledger.name, event)
        started = time.perf_counter()
        try:
            response = original(session, method, url, *args, **kwargs)
            event['http_status'] = response.status_code
            try:
                body = decode_openai_stream(response) if stream_transport else response.json()
            except ValueError:
                body = {}
            event['request_id'] = response.headers.get('x-request-id') or body.get('id')
            event['reported_model'] = body.get('model')
            event['usage'] = body.get('usage')
            event['usage_known'] = isinstance(body.get('usage'), dict)
            choices = body.get('choices') or []
            event['finish_reason'] = choices[0].get('finish_reason') if choices else None
            if (payload.get('response_format') or {}).get('type') == 'json_object':
                content = ((choices[0].get('message') or {}).get('content') or '') if choices else ''
                event['response_chars'] = len(content)
                if os.environ.get('EXTRACTION_DEV_CAPTURE_COMPLETIONS') == '1':
                    append_json(Path(output) / 'completion-samples' / ledger.name, {
                        'attempt_id': event['attempt_id'], 'task': _task_key,
                        'content': content, 'finish_reason': event['finish_reason'],
                    })
                try:
                    parsed = json.loads(content)
                    event['response_raw_json_valid'] = isinstance(parsed, dict)
                except (ValueError, TypeError):
                    event['response_raw_json_valid'] = False
                from tableflow.extraction.core.model_output import json_object
                try:
                    parsed = json_object(content)
                    event['response_has_sql'] = bool(str(parsed.get('sql') or '').strip())
                except ValueError:
                    event['response_has_sql'] = False
            if response.status_code >= 400:
                event['error_type'] = (body.get('error') or {}).get('type', 'upstream_http_error')
                event['error_code'] = (body.get('error') or {}).get('code')
            if defer_transport_stop_for is not None and defer_transport_stop_for(response):
                event['transport_recovery_deferred'] = True
            response._tableflow_attempt_id = event['attempt_id']
            return response
        except Exception as exc:
            event.update({'http_status': None, 'error_type': type(exc).__name__, 'usage_known': False})
            raise
        finally:
            event['elapsed_seconds'] = time.perf_counter() - started
            with _ledger_lock:
                append_json(ledger, event)
                if (stop_on_transport_error and not event.get('transport_recovery_deferred')
                        and (event.get('http_status') != 200 or not event.get('usage_known'))):
                    # Stop before the nested module returns to its caller. A
                    # parent polling the ledger cannot close this dispatch race.
                    if not transport_stop:
                        transport_stop.update(reason='transport_failure', attempt_id=event['attempt_id'],
                            http_status=event.get('http_status'),
                            error_type=event.get('error_type') or 'unknown_usage_response',
                            usage_known=bool(event.get('usage_known')))
                    marker = Path(output) / 'stop-requested'
                    temporary = marker.with_name('stop-requested.' + uuid.uuid4().hex + '.tmp')
                    write_json(temporary, transport_stop)
                    temporary.replace(marker)

    requests.sessions.Session.request = recorded_request
    from tableflow.core.openai_anthropic_proxy import ensure_local_proxy_running
    ensure_local_proxy_running()


def run_task(task: tuple[str, str, str, str]) -> dict:
    global _task_key
    case_dir, level, model, output = task
    _task_key = f'{Path(case_dir).name}/{level}'
    from tableflow.extraction import ExtractionEntry
    from tableflow_bench.extraction.hdrbench import load_case, build_datasource_specs, compare_result

    case = load_case(Path(case_dir) / 'variants/A', level)
    specs = build_datasource_specs(case)
    started = time.perf_counter()
    record = {'case_id': case['case_id'], 'level': level, 'model': model,
              'entry_point': 'tableflow.extraction.ExtractionEntry.extract', 'task': _task_key}
    result = {}
    try:
        options = {'model_name': model, 'pipeline_mode': 'hybrid', 'fast_model_name': model,
                   'base_savedir': str(Path(output) / 'artifacts'), 'settings_path': None}
        supported = inspect.signature(ExtractionEntry).parameters
        for name, value, default in (
            ('fast_context_mode', os.environ.get('EXTRACTION_DEV_CONTEXT_MODE', 'adaptive'), 'adaptive'),
            ('fast_semantic_review', os.environ.get('EXTRACTION_DEV_SEMANTIC_REVIEW') == '1', False),
            ('fast_semantic_planning', os.environ.get('EXTRACTION_DEV_SEMANTIC_PLANNING') == '1', False),
            ('fast_request_timeout_seconds', float(os.environ.get('EXTRACTION_DEV_REQUEST_TIMEOUT', '90')), 90),
            ('fast_max_output_tokens', int(os.environ.get('EXTRACTION_DEV_FAST_MAX_OUTPUT_TOKENS', '1200')), 1200),
            ('fast_evidence_checks', os.environ.get('EXTRACTION_DEV_EVIDENCE_CHECKS') == '1', False),
            ('fast_column_alignment', os.environ.get('EXTRACTION_DEV_COLUMN_ALIGNMENT') == '1', False),
            ('fast_population_review', os.environ.get('EXTRACTION_DEV_POPULATION_REVIEW') == '1', False),
            ('fast_role_bridge', os.environ.get('EXTRACTION_DEV_ROLE_BRIDGE') == '1', False),
            ('fast_precision_review', os.environ.get('EXTRACTION_DEV_PRECISION_REVIEW') == '1', False),
            ('fast_singular_grain', os.environ.get('EXTRACTION_DEV_SINGULAR_GRAIN') == '1', False),
            ('fast_descriptive_binding', os.environ.get('EXTRACTION_DEV_DESCRIPTIVE_BINDING') == '1', False),
        ):
            if name in supported:
                options[name] = value
            elif value != default:
                raise ValueError(f'Snapshot does not support the requested nondefault option: {name}')
        record['runtime_entry_file'] = inspect.getfile(ExtractionEntry)
        entry = ExtractionEntry(**options)
        result = entry.extract(question=case['question'], datasource_specs=specs,
                               required_columns=case['deliverable_spec'].get('required_columns') or [])
        rows = (result.get('query_result_data') or {}).get('data') or []
        score = compare_result(rows, case['gold_csv'], case['deliverable_spec'])
        record.update({'execution_success': bool(result.get('success')), 'correct': score['match'],
                       'match_detail': score['detail'], 'error': result.get('error'),
                       'generated_sql': result.get('last_sql'), 'result_rows': rows,
                       'hybrid_metrics': result.get('hybrid_metrics') or {}})
        record['semantic_plan'] = result.get('semantic_plan') or {}
        record['semantic_review_history'] = result.get('semantic_review_history') or []
        record['evidence_route'] = result.get('evidence_route') or ''
        record['evidence_check'] = result.get('evidence_check') or {}
    except Exception as exc:
        record.update({'execution_success': False, 'correct': False,
                       'match_detail': 'execution_exception', 'error': str(exc),
                       'exception_type': type(exc).__name__, 'traceback': traceback.format_exc()})
    record['elapsed_seconds'] = time.perf_counter() - started
    append_json(Path(output) / 'product-results' / f'worker-{os.getpid()}.jsonl', result)
    return record


def summarize(output: Path, records: list[dict], planned: int) -> dict:
    events = []
    for path in (output / 'usage-ledger').glob('*.jsonl'):
        events.extend(json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip())
    totals = {'input_tokens': 0, 'output_tokens': 0, 'cached_input_tokens': 0}
    for event in events:
        usage = event.get('usage') or {}
        totals['input_tokens'] += int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
        totals['output_tokens'] += int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
        totals['cached_input_tokens'] += int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
    by_level = {}
    for level in sorted({r['level'] for r in records}):
        rows = [r for r in records if r['level'] == level]
        by_level[level] = {'tasks': len(rows), 'correct': sum(r['correct'] for r in rows),
                           'execution_success': sum(r['execution_success'] for r in rows),
                           'mean_seconds': statistics.mean(r['elapsed_seconds'] for r in rows)}
    errors = [e for e in events if e.get('http_status') != 200]
    starts = [json.loads(line) for path in (output / 'attempt-starts').glob('*.jsonl')
              for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    completed_ids = {event.get('attempt_id') for event in events}
    unfinished = [event for event in starts if event.get('attempt_id') not in completed_ids]
    result = {'planned': planned, 'completed': len(records), 'correct': sum(r['correct'] for r in records),
              'execution_success': sum(r['execution_success'] for r in records),
              'mean_seconds': statistics.mean([r['elapsed_seconds'] for r in records]) if records else None,
              'by_level': by_level, 'requests': len(events), 'request_errors': len(errors),
              'requests_without_usage': sum(not e.get('usage_known') for e in events),
              'fatal_request_errors': sum(e.get('http_status') in {401, 403} for e in events),
              'attempt_journal_available': (output / 'attempt-starts').is_dir(),
              'unfinished_request_attempts': len(unfinished) if (output / 'attempt-starts').is_dir() else None,
              **totals, 'estimated_cost_usd': None,
              'cost_note': 'Provider tokens retained. No verified gateway price configured; cost is unknown, not zero.'}
    write_json(output / 'summary.json', result)
    return result


def is_request_infrastructure_failure(record: dict) -> bool:
    error = str(record.get('error') or '').lower()
    return (record.get('exception_type') in {'ReadTimeout', 'ConnectTimeout', 'ConnectionError', 'Timeout',
                                            'SSLError', 'ProxyError', 'ChunkedEncodingError'}
            or any(token in error for token in [
                'api error 429', 'api error 500', 'api error 502', 'api error 503', 'api error 504',
                'evaluation stopped before dispatch',
            ]))


def target_is_unreachable(correct: int, completed: int, planned: int, target: int | None) -> bool:
    return target is not None and correct + planned - completed < target


def select_tasks(bench_root: Path, *, limit: int, levels: list[str], model: str,
                 output: Path, tasks_file: Path | None = None) -> list[tuple[str, str, str, str]]:
    cases = sorted(p for p in bench_root.resolve().iterdir()
                   if (p / 'variants/A/manifest_public.json').is_file())
    if tasks_file is None:
        return [(str(p), level, model, str(output)) for p in cases[:limit] for level in levels]
    selected = json.loads(tasks_file.read_text(encoding='utf-8'))
    if not isinstance(selected, list) or not all(isinstance(key, str) for key in selected):
        raise ValueError('Task selection must be a JSON list of case_id/level strings.')
    if len(selected) != len(set(selected)):
        raise ValueError('Task selection contains duplicate task keys.')
    available = {f'{p.name}/{level}': (str(p), level, model, str(output))
                 for p in cases for level in ('l0', 'l1', 'l2', 'l3')}
    unknown = [key for key in selected if key not in available]
    if unknown:
        raise ValueError(f'Unknown task keys: {unknown}')
    return [available[key] for key in selected]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', default='claude-sonnet-5')
    parser.add_argument('--limit', type=int, default=3)
    parser.add_argument('--levels', default='l0,l1,l2,l3')
    parser.add_argument('--tasks-file', type=Path, help='Explicit small diagnostic subset; overrides limit/levels.')
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--context-mode', choices=['adaptive', 'off', 'full', 'measured', 'candidates', 'grounded', 'format_adaptive'], default='adaptive')
    parser.add_argument('--semantic-review', action='store_true')
    parser.add_argument('--semantic-plan', action='store_true')
    parser.add_argument('--evidence-checks', action='store_true')
    parser.add_argument('--column-alignment', action='store_true')
    parser.add_argument('--population-review', action='store_true')
    parser.add_argument('--role-bridge', action='store_true')
    parser.add_argument('--precision-review', action='store_true')
    parser.add_argument('--singular-grain', action='store_true')
    parser.add_argument('--descriptive-binding', action='store_true')
    parser.add_argument('--request-timeout', type=float, default=90)
    parser.add_argument('--fast-max-output-tokens', type=int, default=1200)
    parser.add_argument('--capture-completions', action='store_true')
    parser.add_argument('--target-correct', type=int, help='Development-only futility stop; incomplete runs are retained as incomplete.')
    parser.add_argument('--source-root', type=Path, help='Frozen source tree containing tableflow/extraction; other modules use the workspace.')
    parser.add_argument('--retry-infra-task', action='append', default=[])
    parser.add_argument('--max-infra-errors', type=int, default=2,
                        help='Stop scheduling new tasks after this many request infrastructure failures.')
    args = parser.parse_args()
    os.environ['EXTRACTION_DEV_SEMANTIC_REVIEW'] = '1' if args.semantic_review else '0'
    os.environ['EXTRACTION_DEV_SEMANTIC_PLANNING'] = '1' if args.semantic_plan else '0'
    os.environ['EXTRACTION_DEV_EVIDENCE_CHECKS'] = '1' if args.evidence_checks else '0'
    os.environ['EXTRACTION_DEV_COLUMN_ALIGNMENT'] = '1' if args.column_alignment else '0'
    os.environ['EXTRACTION_DEV_POPULATION_REVIEW'] = '1' if args.population_review else '0'
    os.environ['EXTRACTION_DEV_ROLE_BRIDGE'] = '1' if args.role_bridge else '0'
    os.environ['EXTRACTION_DEV_PRECISION_REVIEW'] = '1' if args.precision_review else '0'
    os.environ['EXTRACTION_DEV_SINGULAR_GRAIN'] = '1' if args.singular_grain else '0'
    os.environ['EXTRACTION_DEV_DESCRIPTIVE_BINDING'] = '1' if args.descriptive_binding else '0'
    os.environ['EXTRACTION_DEV_REQUEST_TIMEOUT'] = str(args.request_timeout)
    os.environ['EXTRACTION_DEV_FAST_MAX_OUTPUT_TOKENS'] = str(args.fast_max_output_tokens)
    os.environ['EXTRACTION_DEV_CAPTURE_COMPLETIONS'] = '1' if args.capture_completions else '0'
    if args.request_timeout <= 0:
        parser.error('--request-timeout must be positive')
    if args.fast_max_output_tokens < 1:
        parser.error('--fast-max-output-tokens must be positive')
    if args.max_infra_errors < 1:
        parser.error('--max-infra-errors must be positive')
    if not os.environ.get('BIRD_API_BASE') or not os.environ.get('BIRD_API_KEY'):
        raise SystemExit('Existing BIRD_API_BASE/BIRD_API_KEY credentials are required in the process environment.')
    args.output = args.output.resolve()
    runtime_source = args.source_root.resolve() if args.source_root else ROOT / 'src'
    if not (runtime_source / 'tableflow/extraction/__init__.py').is_file():
        parser.error('--source-root does not contain the Extraction package')
    args.output.mkdir(parents=True, exist_ok=True)
    stop_path = args.output / 'stop-requested'
    if stop_path.exists():
        raise SystemExit('This run has a stop-requested marker. Inspect the incident before explicitly removing it to resume.')
    tasks = select_tasks(args.bench_root, limit=args.limit, levels=args.levels.split(','),
                         model=args.model, output=args.output, tasks_file=args.tasks_file)
    if not tasks or args.workers < 1:
        raise SystemExit('Select at least one task and a positive worker count.')
    if args.target_correct is not None and not 1 <= args.target_correct <= len(tasks):
        parser.error('--target-correct must be between 1 and the planned task count')
    records_path = args.output / 'records.jsonl'
    history = [json.loads(line) for line in records_path.read_text(encoding='utf-8').splitlines()] if records_path.exists() else []
    latest = {r['task']: r for r in history}
    records = list(latest.values())
    for task in args.retry_infra_task:
        error = str(latest.get(task, {}).get('error') or '').lower()
        if not is_request_infrastructure_failure(latest.get(task, {})) and not any(
            word in error for word in ['econnrefused', 'connection refused', 'error 401', 'error 403']
        ):
            raise SystemExit(f'Refusing to retry a task without a verified infrastructure error: {task}')
    done = set(latest) - set(args.retry_infra_task)
    pending = iter(t for t in tasks if f'{Path(t[0]).name}/{t[1]}' not in done)
    initial_accounting = summarize(args.output, records, len(tasks))
    historical_request_errors = initial_accounting['request_errors']
    historical_fatal_errors = initial_accounting['fatal_request_errors']
    config = {'model': args.model, 'entry_point': 'ExtractionEntry.extract', 'pipeline': 'hybrid',
              'repair_mode': 'evidence_v2', 'product_max_turns': 7, 'workers': args.workers,
              'context_mode': args.context_mode,
              'semantic_review': args.semantic_review,
              'semantic_planning': args.semantic_plan,
              'evidence_checks': args.evidence_checks,
              'column_alignment': args.column_alignment,
              'population_review': args.population_review,
              'role_bridge': args.role_bridge,
              'precision_review': args.precision_review,
              'singular_grain': args.singular_grain,
              'descriptive_binding': args.descriptive_binding,
              'request_timeout_seconds': args.request_timeout,
              'fast_max_output_tokens': args.fast_max_output_tokens,
              'target_correct': args.target_correct,
              'runtime_source_root': str(runtime_source),
              'gateway_host': urlparse(os.environ['BIRD_API_BASE']).hostname,
              'source_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
              'sources': {str(Path('src') / p.relative_to(runtime_source)): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in sorted((runtime_source / 'tableflow/extraction').rglob('*.py'))},
              'tasks': [f'{Path(t[0]).name}/{t[1]}' for t in tasks]}
    config_path = args.output / 'run_config.json'
    if config_path.exists():
        previous = json.loads(config_path.read_text(encoding='utf-8'))
        for name in ['model', 'entry_point', 'pipeline', 'sources', 'tasks']:
            if previous.get(name) != config[name]:
                raise SystemExit(f'Cannot resume a different baseline ({name} changed). Use a new output directory.')
        if previous.get('context_mode', 'adaptive') != config['context_mode']:
            raise SystemExit('Cannot resume a different context mode. Use a new output directory.')
        if previous.get('semantic_review', False) != config['semantic_review']:
            raise SystemExit('Cannot resume a different semantic review policy. Use a new output directory.')
        if previous.get('semantic_planning', False) != config['semantic_planning']:
            raise SystemExit('Cannot resume a different semantic planning policy. Use a new output directory.')
        if previous.get('evidence_checks', False) != config['evidence_checks']:
            raise SystemExit('Cannot resume a different evidence-check policy. Use a new output directory.')
        if previous.get('column_alignment', False) != config['column_alignment']:
            raise SystemExit('Cannot resume a different column-alignment policy. Use a new output directory.')
        if previous.get('population_review', False) != config['population_review']:
            raise SystemExit('Cannot resume a different population-review policy. Use a new output directory.')
        if previous.get('role_bridge', False) != config['role_bridge']:
            raise SystemExit('Cannot resume a different local role-repair policy. Use a new output directory.')
        if previous.get('precision_review', False) != config['precision_review']:
            raise SystemExit('Cannot resume a different precision-review policy. Use a new output directory.')
        if previous.get('singular_grain', False) != config['singular_grain']:
            raise SystemExit('Cannot resume a different singular-grain policy. Use a new output directory.')
        if previous.get('descriptive_binding', False) != config['descriptive_binding']:
            raise SystemExit('Cannot resume a different descriptive-binding policy. Use a new output directory.')
        if previous.get('request_timeout_seconds', 90) != config['request_timeout_seconds']:
            raise SystemExit('Cannot resume a different request timeout. Use a new output directory.')
        if previous.get('fast_max_output_tokens', 1200) != config['fast_max_output_tokens']:
            raise SystemExit('Cannot resume a different output budget. Use a new output directory.')
    write_json(args.output / 'run_config.json', config)
    with ProcessPoolExecutor(max_workers=args.workers, initializer=initialize,
                             initargs=(args.model, str(args.output), args.context_mode, str(runtime_source))) as pool:
        active = {}
        for _ in range(args.workers):
            task = next(pending, None)
            if task:
                active[pool.submit(run_task, task)] = task
        stop = False
        infra_errors = 0
        while active:
            future = next(as_completed(active))
            task = active.pop(future)
            record = future.result()
            append_json(records_path, record)
            latest[record['task']] = record
            records = list(latest.values())
            summary = summarize(args.output, records, len(tasks))
            print(json.dumps({'done': len(records), 'planned': len(tasks), 'task': record['task'],
                              'correct': record['correct'], 'execution_success': record['execution_success'],
                              'seconds': round(record['elapsed_seconds'], 2), 'total_correct': summary['correct'],
                              'request_errors': summary['request_errors']}), flush=True)
            error = str(record.get('error') or '').lower()
            if any(token in error for token in ['invalid token', 'insufficient', 'error 401', 'error 403', 'quota']):
                stop = True
            if is_request_infrastructure_failure(record):
                infra_errors += 1
            infra_errors = max(infra_errors, summary['request_errors'] - historical_request_errors)
            if summary['fatal_request_errors'] > historical_fatal_errors:
                stop = True
            if target_is_unreachable(summary['correct'], summary['completed'], summary['planned'], args.target_correct):
                stop = True
                write_json(stop_path, {'reason': 'development_target_unreachable',
                    'target': args.target_correct,
                    'best_possible_correct': summary['correct'] + summary['planned'] - summary['completed'],
                    'note': 'Unrun tasks are not scored as failures; this candidate remains incomplete.'})
            if infra_errors >= args.max_infra_errors or stop_path.exists():
                stop = True
            if stop:
                write_json(args.output / 'early_stop.json', {
                    'state': 'stopped_scheduling', 'infra_errors': infra_errors,
                    'completed': len(records), 'planned': len(tasks),
                    'note': 'Already active tasks may finish; no new tasks will be submitted.',
                })
            task = None if stop else next(pending, None)
            if task:
                active[pool.submit(run_task, task)] = task
    print(json.dumps(summarize(args.output, records, len(tasks)), indent=2), flush=True)


if __name__ == '__main__':
    main()
