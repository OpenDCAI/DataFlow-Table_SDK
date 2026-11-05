"""Host unchanged official DB/simulator routes, with accounted model transport."""

import argparse
import contextvars
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from runtime_common import AccountedTransport, diagnostic_transport_options, read


def configure_scorer(db, config):
    revision = config.get('scorer_compatibility_revision')
    if revision is None:
        return {'revision': 'legacy_unchanged'}
    if revision != 'postgres_operator_connection_r1':
        raise ValueError('Unsupported explicit scorer compatibility revision')
    import hashlib
    import oracle_scorer_compat
    actual = hashlib.sha256(Path(oracle_scorer_compat.__file__).read_bytes()).hexdigest()
    if actual != config.get('scorer_compatibility_sha256'):
        raise ValueError('Scorer compatibility implementation differs from the audited regression')
    from shared import db_utils
    details = oracle_scorer_compat.install(db, db_utils)
    return {**details, 'revision': revision, 'implementation_sha256': actual,
            'disclosure': 'Official route with documented operator and isolated-connection compatibility corrections.'}


def main(args):
    run = Path(args.run_root).resolve()
    config = read(run / 'runtime.json')
    diagnostic_options = diagnostic_transport_options(config)
    simulator_network_device = config.get('simulator_network_device')
    credential = json.loads(sys.stdin.readline())
    os.environ.update(BIRD_API_BASE=credential['base'], BIRD_API_KEY=credential['key'])
    sys.path.insert(0, args.adk_root)
    os.environ.update(PG_HOST='127.0.0.1', PG_PORT='55432', PG_USER='root', PG_PASSWORD='123123',
                      USER_SIM_MODEL='openai/' + config['model'], SYSTEM_AGENT_MODEL='openai/' + config['model'],
                      DATASET='lite', PROMPT_VERSION='v2', NO_PROXY='127.0.0.1,localhost',
                      DB_ENV_PORT=str(args.port),
                      no_proxy='127.0.0.1,localhost')
    os.chdir(args.adk_root)
    # This existing ignored configuration is read, never printed or copied into CLI arguments.
    import contextlib
    import io
    import runpy
    if not os.environ.get('BIRD_API_KEY'):
        raise RuntimeError('Gateway credentials must be inherited from the Windows launcher, not loaded by WSL.')
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    import shared.llm as llm
    active_job = contextvars.ContextVar('active_job')
    transports = {}

    def accounted_llm(messages, model_name=None, temperature=0, max_tokens=1024):
        job = active_job.get()
        folder = Path(job['wsl_output'])
        identity = str(folder)
        if identity not in transports:
            transports[identity] = AccountedTransport(folder / 'simulator', run, base, key,
                'simulator', 100, job['task_id'], job['arm'], network_device=simulator_network_device,
                **diagnostic_options)
        response = transports[identity].call({'model': config['model'], 'messages': messages,
            'temperature': temperature, 'max_tokens': max_tokens, 'stream': False}, timeout=600)
        response.raise_for_status()
        return response.json()['choices'][0]['message']['content'].strip()

    llm.call_llm = accounted_llm
    from fastapi import FastAPI, HTTPException
    from db_environment import server as db
    from user_simulator import server as simulator
    from shared.models import InitTaskRequest
    scorer_details = configure_scorer(db, config)
    # Preserve successful official prompts/results, but do not generate a
    # fictional user response after an upstream parser request has failed.
    simulator._call_llm = lambda prompt, max_tokens=200: accounted_llm(
        [{'role': 'user', 'content': prompt}], max_tokens=max_tokens)
    app = FastAPI()

    @app.middleware('http')
    async def task_context(request, call_next):
        path = run / f'active-worker-{args.worker:02}.json'
        job = read(path) if path.exists() else {'task_id': 'health', 'arm': 'preflight',
                                              'wsl_output': str(run / 'preflight')}
        token = active_job.set(job)
        try:
            return await call_next(request)
        finally:
            active_job.reset(token)

    @app.get('/health')
    def health():
        return {'state': 'ready', 'worker': args.worker, 'db_port': 55432, 'run_root': str(run),
                'gateway_host': urlsplit(base).netloc, 'credential_channel': 'launcher_stdin',
                'diagnostic_transport_options': diagnostic_options,
                'scorer_compatibility': scorer_details,
                'simulator_network_device': simulator_network_device,
                'simulator_request_timeout_seconds': 600, 'service_wait_revision': 'service_wait_r2'}

    app.add_api_route('/schema', db.get_schema, methods=['POST'])

    @app.post('/user/init_task')
    async def initialize_simulator(req: InitTaskRequest):
        response = await simulator.init_task(req)
        state = simulator._task_states[req.task_id]
        if not state.db_schema or state.db_schema == 'Schema not available':
            raise HTTPException(503, 'Official simulator schema initialization failed')
        return response

    app.mount('/db', db.app)
    app.mount('/user', simulator.app)
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=args.port, log_level='warning')


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    for name in ('run-root', 'adk-root', 'repo'):
        p.add_argument('--' + name, required=True)
    p.add_argument('--worker', type=int, required=True)
    p.add_argument('--port', type=int, required=True)
    main(p.parse_args())
