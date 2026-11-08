"""Original official user simulator on Windows; no prompt or answer rewriting."""

import argparse
import contextvars
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from runtime_common import AccountedTransport, diagnostic_transport_options, read


def visible_completion(call, payload, *, retry_max_tokens=None):
    """Optional one length retry; never expose reasoning or invent a user answer."""
    if retry_max_tokens is not None and (
            type(retry_max_tokens) is not int or not payload['max_tokens'] < retry_max_tokens <= 8192):
        raise ValueError('Simulator retry requires an explicit larger output window up to 8192 tokens.')
    outgoing = dict(payload)
    for attempt in range(2 if retry_max_tokens is not None else 1):
        response = call(outgoing, timeout=600)
        response.raise_for_status()
        body = response.json()
        choices = body.get('choices') or []
        if not choices or not isinstance(choices[0], dict):
            raise ValueError('Simulator completion has no first choice; no fabricated answer.')
        choice = choices[0]
        text = (choice.get('message') or {}).get('content')
        if isinstance(text, str) and text.strip():
            return text.strip()
        usage = body.get('usage') or {}
        def count(value):
            return ((type(value) is int and value >= 0)
                    or (isinstance(value, str) and value.isascii() and value.isdecimal()))
        known = (count(usage.get('prompt_tokens', usage.get('input_tokens')))
                 and count(usage.get('completion_tokens', usage.get('output_tokens'))))
        if attempt or retry_max_tokens is None or choice.get('finish_reason') != 'length' or not known:
            raise RuntimeError('Simulator model returned no visible answer; no synthetic answer or unbounded retry.')
        outgoing = {**payload, 'max_tokens': retry_max_tokens}
    raise AssertionError('Bounded simulator recovery unexpectedly ended.')


def main(args):
    root = Path(args.run_root).resolve()
    config = read(root / 'runtime.json')
    credential = json.loads(sys.stdin.readline())
    base, key = credential['base'], credential['key']
    database_port = config['service_ports'][args.worker - 1]
    os.environ.update(DB_ENV_PORT=str(database_port), DATASET='lite', PROMPT_VERSION='v2',
        USER_SIM_MODEL='openai/' + config['model'], SYSTEM_AGENT_MODEL='openai/' + config['model'])
    adk = Path(args.adk_root).resolve()
    sys.path.insert(0, str(adk))
    from fastapi import FastAPI, HTTPException
    from user_simulator import server as simulator
    from shared.models import InitTaskRequest
    job_context = contextvars.ContextVar('official_simulator_job')
    transports = {}

    def call(prompt, max_tokens=200):
        job = job_context.get()
        output = Path(job['windows_output']).resolve()
        if not output.is_relative_to(root / 'trials'):
            raise ValueError('Simulator output is outside this owned formal run.')
        if str(output) not in transports:
            transports[str(output)] = AccountedTransport(output / 'simulator', root, base, key,
                'simulator', 100, job['task_id'], job['arm'], **diagnostic_transport_options(config))
        payload = {'model': config['model'], 'messages': [{'role': 'user', 'content': prompt}],
                   'temperature': 0, 'max_tokens': max_tokens, 'stream': False}
        return visible_completion(transports[str(output)].call, payload,
            retry_max_tokens=config.get('simulator_length_retry_max_tokens'))

    # Preserve official successful prompts/results, propagate upstream failure instead of fictional answers.
    simulator._call_llm = call
    app = FastAPI()

    @app.middleware('http')
    async def active_job(request, call_next):
        file = root / f'active-worker-{args.worker:02}.json'
        token = job_context.set(read(file) if file.exists() else {})
        try:
            return await call_next(request)
        finally:
            job_context.reset(token)

    @app.get('/health')
    def health():
        files = {name: hashlib.sha256((adk / 'user_simulator' / name).read_bytes()).hexdigest()
                 for name in ('server.py', 'prompts.py', 'sql_parser.py')}
        return {'state': 'ready', 'worker': args.worker, 'run_root': str(root),
            'gateway_host': urlsplit(base).netloc, 'model': config['model'], 'db_port': database_port,
            'runtime': 'windows_original_official_simulator', 'official_source_sha256': files,
            'diagnostic_transport_options': diagnostic_transport_options(config)}

    @app.post('/user/init_task')
    async def initialize(req: InitTaskRequest):
        answer = await simulator.init_task(req)
        schema = simulator._task_states[req.task_id].db_schema
        if not schema or schema == 'Schema not available':
            raise HTTPException(503, 'Official simulator schema initialization failed')
        return answer

    app.mount('/user', simulator.app)
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=args.port, log_level='warning')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--run-root', required=True)
    parser.add_argument('--adk-root', required=True)
    parser.add_argument('--worker', type=int, required=True)
    parser.add_argument('--port', type=int, required=True)
    main(parser.parse_args())
