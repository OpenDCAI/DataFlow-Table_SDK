"""Four-call native-tool probe, separate from all benchmark quality results."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import uuid

import run_spider_cli_reconstruction as reconstruction
from runtime_common import AccountedTransport, audit, read, write
from probe_cli_step_budget import bridge_response

formal = reconstruction.formal


def settle(output, origin):
    """Finish accounting after a closed probe, without rerunning any model call."""
    import re
    if (output / 'settled_summary.json').exists():
        raise ValueError('Preserve settled probe evidence.')
    plan = read(output / 'manifest.json')
    source = read(origin / 'manifest.json')
    if formal.digest(origin / 'manifest.json') != plan['source_manifest_sha256']:
        raise ValueError('The original diagnostic financial source changed.')
    if plan['offline_projection_only']:
        raise ValueError('An offline projection has no paid settlement window.')
    from close_foreign_model_window import live_evaluation_processes
    if live_evaluation_processes():
        raise ValueError('All paid probe/evaluation processes must be terminal before settlement.')
    ledger = audit(output)
    text = (output / 'workspace/TASK.md').read_text(encoding='utf-8')
    nonce = re.search(r"SELECT '([a-f0-9]{32})' AS probe_value", text).group(1)
    sql = output / 'workspace/models/probe.sql'
    verified = sql.is_file() and sql.read_text(encoding='utf-8').strip() == f"SELECT '{nonce}' AS probe_value;"
    formal.common.credentials()
    closing = formal.query_quota()
    evidence = reconstruction.original_plan(Path(source['model_budget_evidence']['path']))
    summary = {'kind': 'settled_native_tool_diagnostic_not_benchmark',
        'successful': verified and 0 < ledger['starts'] <= 4 and not any(
            ledger[k] for k in ('unclosed', 'unknown_usage', 'http_errors', 'duplicate_ids')),
        'file_operations_verified': verified, 'model': plan['model'], 'backend': 'codex',
        'accounting': ledger, 'closing_quota': closing,
        'observed_station_units': (closing['total_used'] - plan['opening_quota']['total_used']) / 500000,
        'original_model_cycle_station_units': reconstruction.observed_plan_spend(evidence, closing),
        'settled_utc': formal.now(), 'manifest_sha256': formal.digest(output / 'manifest.json'),
        'candidate_sha256': formal.digest(sql) if sql.is_file() else None,
        'original_summary_missing': not (output / 'summary.json').exists(), 'model_calls_by_settler': 0,
        'scope': 'Verifies local file operations and accounts all attempts; not a completed benchmark task or score.'}
    write(output / 'settled_summary.json', summary)
    print(json.dumps({'successful': summary['successful'], 'calls': ledger['starts'],
                      'original_model_cycle_station_units': summary['original_model_cycle_station_units']}))


def run(output, origin, *, offline=False, local_catalog=False, scripted_offline=False, static_approval=False):
    import duckdb
    import httpx
    import uvicorn
    from extraction.bird_interact import codex_responses_bridge as bridge
    from extraction.spider2_dbt.runner import codex_generator, write_codex_workspace_catalog
    if output.exists():
        raise ValueError('Fresh diagnostic required; no benchmark retry or overwrite.')
    plan = read(origin / 'manifest.json')
    if not offline and plan['runtime_sha256'] != reconstruction.fingerprints():
        raise ValueError('Probe must use the exact benchmark bridge/runtime under review.')
    if offline:
        base, key, opening = 'http://offline.invalid/v1', 'offline-fixture', None
    else:
        formal.common.credentials()
        base, key = os.environ['BIRD_API_BASE'].rstrip('/'), os.environ['BIRD_API_KEY']
        opening = formal.query_quota()
        reconstruction.admitted(plan, {'verified': True, 'checked_utc': formal.now(), 'quota': opening})
    output.mkdir(parents=True)
    write(output / 'manifest.json', {'kind': 'native_tool_diagnostic_not_benchmark',
        'model': plan['model'], 'maximum_actual_requests': 4, 'observed_local_stop_station_units': 1,
        'opening_quota': opening, 'original_model_origin': plan['opening_quota'],
        'original_model_stop': plan['observed_stop_usd'], 'original_reserve': plan['reserve_usd'],
        'cli': plan['cli']['codex'], 'source_manifest_sha256': formal.digest(origin / 'manifest.json'),
        'script_sha256': formal.digest(Path(__file__)), 'runtime_sha256': reconstruction.fingerprints(),
        'historical_scores_changed': False, 'automatic_retry': False,
        'offline_projection_only': offline, 'explicit_local_catalog': local_catalog,
        'scripted_offline': scripted_offline, 'static_approval': static_approval})
    transport = AccountedTransport(output / 'agent', output, base, key, 'codex', 4, 'synthetic_native_tools',
                                   'tool_diagnostic', capture_responses=True)
    local_calls = []
    class Client(httpx.AsyncClient):
        async def post(self, url, *args, **kwargs):
            if str(url) != base + '/chat/completions':
                raise ValueError('Only the configured completion endpoint may be contacted.')
            # Private local request evidence diagnoses tool projection; no auth headers are retained.
            number = len(local_calls) + 1
            local_calls.append(number)
            write(output / 'requests' / f'{number:02d}.json', kwargs['json'])
            if offline:
                message = {'role': 'assistant', 'content': 'DBT_FINAL: models/probe.sql' if scripted_offline else 'OFFLINE_PROJECTION_ONLY'}
                if scripted_offline and number == 1:
                    command = "$sql=Get-Content TASK.md | Where-Object { $_ -match '^SELECT ' } | Select-Object -First 1; "
                    command += 'Set-Content -LiteralPath models/probe.sql -Value $sql -Encoding utf8; Get-Content models/probe.sql'
                    message = {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'offline_shell',
                        'type': 'function', 'function': {'name': 'shell_command', 'arguments': json.dumps({
                            'command': command, 'workdir': str(workspace), 'timeout_ms': 10000})}}]}
                return httpx.Response(200, json={'id': 'offline', 'model': plan['model'],
                    'choices': [{'message': message, 'finish_reason': 'tool_calls' if message.get('tool_calls') else 'stop'}],
                    'usage': {'prompt_tokens': 0, 'completion_tokens': 0}}, request=httpx.Request('POST', str(url)))
            if transport.used >= 4:
                return httpx.Response(400, json={'error': {'type': 'invalid_request_error',
                    'code': 'diagnostic_budget_exhausted', 'message': 'Four actual requests used; ending locally.'}},
                    request=httpx.Request('POST', str(url)))
            quota = await asyncio.to_thread(formal.query_quota)
            reconstruction.admitted(plan, {'verified': True, 'checked_utc': formal.now(), 'quota': quota})
            if (quota['total_used'] - opening['total_used']) / 500000 >= 1:
                raise RuntimeError('The independent probe window has reached its one-unit stop.')
            response = await asyncio.to_thread(transport.call, kwargs['json'], timeout=600)
            return bridge_response(response, url)
    bridge.httpx.AsyncClient = Client
    app = bridge.create_app(upstream_base=base, api_key=key, allowed_models=[plan['model']],
                            inject_bird_functions=False, enable_workspace_tools=True)
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    cli_base = f'http://127.0.0.1:{listener.getsockname()[1]}/v1'
    server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError('Probe bridge failed to start before any model call.')
    home = output / 'codex-home'
    home.mkdir()
    os.environ.update(CODEX_HOME=str(home), BIRD_CODEX_BRIDGE_DEBUG='1',
                      NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
    for name in ('SPIDER2_DBT_CODEX_API_BASE', 'TABLEFLOW_USAGE_LEDGER'):
        os.environ.pop(name, None)
    catalog = write_codex_workspace_catalog(output / 'workspace-model-catalog.json', model=plan['model']) if local_catalog else None
    generator = codex_generator(model=plan['model'], api_base=cli_base, api_key='local-session', max_turns=20,
                                workspace_catalog_path=catalog)
    if static_approval:
        generator.command_args = tuple(arg for arg in generator.command_args if arg != '--approve-for-me') + (
            '--sandbox', 'workspace-write', '-c', 'approval_policy="never"')
    generator.executable = plan['cli']['codex']['path']
    generator.runtime_metadata['cli'] = generator.executable
    workspace = output / 'workspace'
    (workspace / 'models').mkdir(parents=True)
    nonce = uuid.uuid4().hex
    (workspace / 'TASK.md').write_text(
        'Read this file, then create models/probe.sql containing exactly this valid SQL:\n'
        f"SELECT '{nonce}' AS probe_value;\n"
        'This is only a local file-operation test. No DBT project is installed: do not run dbt, install '
        'packages or use the network. Verify the file locally, then return DBT_FINAL: models/probe.sql.\n', encoding='utf-8')
    error, error_detail, answer, actions = None, None, '', []
    try:
        answer, usage, actions = generator.run(None, workspace=workspace)
    except Exception as exc:
        error = type(exc).__name__
        error_detail = str(exc)[-2500:]
    finally:
        server.should_exit = True
        thread.join(620)
        listener.close()
    sql_path = workspace / 'models/probe.sql'
    verified = False
    if sql_path.is_file():
        try:
            with duckdb.connect(':memory:') as connection:
                verified = connection.execute(sql_path.read_text(encoding='utf-8')).fetchall() == [(nonce,)]
        except Exception:
            pass
    ledger = audit(output)
    closing, closing_error = None, None
    if not offline:
        try:
            closing = formal.query_quota()
        except Exception as exc:
            closing_error = type(exc).__name__
    successful = verified and 0 < ledger['starts'] <= 4 and not any(
        ledger[name] for name in ('unclosed', 'unknown_usage', 'http_errors', 'duplicate_ids'))
    write(output / 'summary.json', {'kind': 'native_tool_diagnostic_not_benchmark', 'successful': successful,
        'model': plan['model'], 'backend': 'codex', 'candidate_executed_locally': verified,
        'answer': answer, 'actions': actions, 'error_type': error, 'error_detail': error_detail, 'accounting': ledger,
        'closing_quota': closing, 'observed_station_units': (closing['total_used'] - opening['total_used']) / 500000 if closing else 0,
        'original_model_cycle_station_units': reconstruction.observed_plan_spend(plan, closing) if closing else None,
        'offline_projection_only': offline, 'scripted_offline': scripted_offline,
        'file_operations_verified': verified, 'local_mock_completions': len(local_calls) if offline else 0,
        'closing_error': closing_error,
        'manifest_sha256': formal.digest(output / 'manifest.json'), 'historical_scores_changed': False})
    print(json.dumps({'successful': successful, 'model_calls': ledger['starts'],
                      'candidate_executed_locally': verified, 'error_type': error}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--origin', type=Path, required=True)
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--local-catalog', action='store_true')
    parser.add_argument('--settle-only', action='store_true')
    parser.add_argument('--scripted-offline', action='store_true')
    parser.add_argument('--static-approval', action='store_true')
    args = parser.parse_args()
    if args.settle_only:
        settle(args.output.resolve(), args.origin.resolve())
    else:
        run(args.output.resolve(), args.origin.resolve(), offline=args.offline or args.scripted_offline,
            local_catalog=args.local_catalog, scripted_offline=args.scripted_offline, static_approval=args.static_approval)
