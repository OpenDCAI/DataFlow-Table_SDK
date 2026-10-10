"""Configured real Shell backends and the task-scoped submit mailbox.

No Bash parser/translation is used. Container state lasts for the task; each
command uses a fresh shell with a fixed cwd. A local backend is explicitly
trusted and is never described as OS isolation.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid

from .investigation import BashBackend
from ..sandbox.python_runner import _execution_environment, _run_command, _classify_program_failure


SUBMIT_CLIENT = '''import json, os, pathlib, sys, time, uuid
request_id = uuid.uuid4().hex
requests = pathlib.Path(os.environ['TABLEFLOW_SUBMIT_REQUESTS'])
responses = pathlib.Path(os.environ['TABLEFLOW_SUBMIT_RESPONSES'])
paths = sys.argv[1:] or None
temporary = requests / (request_id + '.tmp')
temporary.write_text(json.dumps({'request_id': request_id, 'paths': paths}), encoding='utf-8')
temporary.replace(requests / (request_id + '.json'))
deadline = time.monotonic() + 30
while time.monotonic() < deadline:
    response = responses / (request_id + '.json')
    if response.is_file():
        result = json.loads(response.read_text(encoding='utf-8'))
        print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(0 if result.get('status') == 'accepted' else 1)
    time.sleep(.05)
print(json.dumps({'status':'blocked','error':{'code':'submit_transport_timeout',
    'origin':'infrastructure','model_actionable':False,'message':'Submission owner did not reply'}}))
raise SystemExit(1)
'''


class WorkspaceShell:
    def __init__(self, owner):
        self.owner = owner
        self.backend = BashBackend.from_environment()
        configured = os.getenv('DF_PROCESSING_SDK_BASH_BACKEND', '').strip().casefold()
        if configured and self.backend is None:
            raise RuntimeError('Configured Shell backend is unavailable or unauthorized; refusing a silent host fallback: ' + configured)
        self.kind, self.executable = None, None
        self.name, self._container_started = None, False
        self._container_launch_attempted = False
        self._cleanup_failed = False
        self._stop = threading.Event()
        self._thread = None
        self.requests = owner.private / 'submit-mailbox' / 'requests'
        self.responses = owner.private / 'submit-mailbox' / 'responses'
        self.bin = owner.private / 'submit-mailbox' / 'bin'
        for folder in (self.requests, self.responses, self.bin):
            folder.mkdir(parents=True)
        client = self.bin / 'submit.py'
        client.write_text(SUBMIT_CLIENT, encoding='utf-8')
        if self.backend:
            self.kind, self.executable = self.backend.kind, self.backend.executable
        elif (os.getenv('DF_PROCESSING_SDK_SHELL_BACKEND') == 'trusted-local-powershell'
              and os.getenv('DF_PROCESSING_SDK_BASH_TRUSTED_LOCAL', '').lower() in {'1', 'true', 'yes', 'on'}):
            self.executable = shutil.which('pwsh')
            self.kind = 'trusted-local-powershell' if self.executable else None
        self.dialect = 'PowerShell' if self.kind == 'trusted-local-powershell' else 'Bash' if self.kind else None

    def capabilities(self):
        return {'registered': self.kind is not None, 'backend': self.kind,
            'dialect': self.dialect, 'os_isolation': self.kind in {'docker', 'podman'},
            'environment_verified': self._container_started if self.kind in {'docker', 'podman'} else bool(self.executable),
            'warning': 'Not OS-isolated: host permissions do not authorize host access. Task scope is input/, work/, output/.' if self.kind and self.kind.startswith('trusted-local') else None}

    def _start_mailbox(self):
        if self._thread:
            return
        def serve():
            from .swe_workspace import WorkspaceRequestError, WorkspacePolicyError
            while not self._stop.wait(.025):
                for path in self.requests.glob('*.json'):
                    if (self.responses / path.name).exists():
                        continue
                    try:
                        if path.stat().st_size > 16384 or path.is_symlink():
                            raise WorkspaceRequestError('Invalid submission request')
                        try:
                            request = json.loads(path.read_text(encoding='utf-8'))
                        except json.JSONDecodeError as exc:
                            raise WorkspaceRequestError('Submission request must be JSON') from exc
                        if not isinstance(request, dict):
                            raise WorkspaceRequestError('Submission request must be an object')
                        request_id = request.get('request_id')
                        if not isinstance(request_id, str) or request_id != path.stem or len(request_id) != 32:
                            raise WorkspaceRequestError('Invalid submission request identity')
                        paths = request.get('paths')
                        if paths is not None and (not isinstance(paths, list) or not paths
                                or not all(isinstance(p, str) for p in paths)):
                            raise WorkspaceRequestError('paths must be a nonempty array of workspace paths')
                        self.owner.assert_inputs()
                        response = self.owner.submit_artifacts(paths=request.get('paths'),
                            source='shell', request_id=request_id)
                    except (WorkspaceRequestError, WorkspacePolicyError) as exc:
                        response = {'status': 'rejected', 'error': {'code': 'invalid_submission_request',
                            'origin': 'request', 'model_actionable': True, 'message': str(exc)}}
                    except Exception as exc:
                        response = {'status': 'blocked', 'error': {'code': 'submission_owner_failure',
                            'origin': 'harness', 'model_actionable': False,
                            'message': f'{type(exc).__name__}: {exc}'}}
                    temporary = self.responses / (path.stem + '.tmp')
                    temporary.write_text(json.dumps(response, ensure_ascii=False), encoding='utf-8')
                    temporary.replace(self.responses / path.name)
        self._thread = threading.Thread(target=serve, name='tableflow-submit-owner', daemon=True)
        self._thread.start()

    def _container(self):
        if self._cleanup_failed:
            raise RuntimeError('Owned container cleanup is unresolved; new executions are blocked')
        if self._container_started:
            return
        from .swe_workspace import error
        # Reuse the existing container policy, with this task's mutable work/output.
        self.name = 'tableflow-swe-' + uuid.uuid4().hex[:16]
        bootstrap = Path(__file__).resolve().parents[1] / 'sandbox'
        executable = self.executable
        argv = [executable, 'run', '--detach', '--pull=never', '--name', self.name,
            '--network=none', '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--memory=1g', '--cpus=2', '--pids-limit=128', '--tmpfs', '/tmp:rw,nosuid,size=64m',
            '--workdir=/workspace',
            '-v', f'{self.owner.root / "input"}:/workspace/input:ro',
            '-v', f'{self.owner.root / "work"}:/workspace/work:rw',
            '-v', f'{self.owner.root / "output"}:/workspace/output:rw',
            '-v', f'{self.bin}:/runtime:ro',
            '-v', f'{bootstrap}:/sdk-sandbox:ro',
            '-v', f'{self.requests}:/submit-requests:rw',
            '-v', f'{self.responses}:/submit-responses:ro',
            '--env=TABLEFLOW_SUBMIT_REQUESTS=/submit-requests',
            '--env=TABLEFLOW_SUBMIT_RESPONSES=/submit-responses',
            '--env=PYTHONDONTWRITEBYTECODE=1', '--env=PYTHONPATH=/sdk-sandbox',
            '--env=DF_PROCESSING_SANDBOX_ACTIVE=1',
            '--env=DF_PROCESSING_SANDBOX_READ_ROOTS=' + json.dumps(
                ['/workspace', '/sdk-sandbox', '/runtime', '/submit-responses', '/usr/local/lib', '/usr/lib']),
            '--env=DF_PROCESSING_SANDBOX_WRITE_ROOTS=' + json.dumps(
                ['/workspace/work', '/workspace/output', '/tmp', '/submit-requests']),
            self.backend.image, 'bash', '-c', 'while :; do sleep 3600; done']
        self._container_launch_attempted = True
        completed = _run_command(argv, cwd=self.owner.root,
            env=_execution_environment(script=self.bin / 'submit.py', input_root=self.owner.root / 'input',
                output_root=self.owner.root / 'output', sandbox_enabled=False),
            timeout_sec=self.owner.timeout(30), execution_dir=self.owner.private / 'container-start')
        if completed.returncode:
            raise RuntimeError('Configured container failed to start: ' + completed.stderr)
        self._container_started = True
        # Verify actual interpreter and core libs inside the configured image.
        proof = subprocess.run([executable, 'exec', self.name, 'python', '-c',
            'import sys,openpyxl,pandas,json; print(json.dumps({"python":sys.version,"openpyxl":openpyxl.__version__,"pandas":pandas.__version__}))'],
            capture_output=True, text=True, timeout=self.owner.timeout(30))
        if proof.returncode:
            self.close()
            raise RuntimeError('Container Python dependencies are unavailable: ' + proof.stderr)
        (self.owner.private / 'container-interpreter.json').write_text(proof.stdout, encoding='utf-8')

    def run_container_python(self, script, timeout, folder):
        self._container()
        relative = script.relative_to(self.owner.root).as_posix()
        completed = _run_command([self.executable, 'exec', self.name, 'python', '/workspace/' + relative],
            cwd=self.owner.root, env=_execution_environment(script=script,
                input_root=self.owner.root / 'input', output_root=self.owner.root / 'output', sandbox_enabled=False),
            timeout_sec=timeout, execution_dir=folder)
        completed.execution_event = _classify_program_failure(
            getattr(completed, 'execution_event', {}), completed.stderr)
        self._finish_container_call(completed)
        return completed

    def _finish_container_call(self, completed):
        if str(getattr(completed, 'execution_event', {}).get('code', '')).endswith('_timeout') or completed.returncode == 124:
            # Killing the docker CLI alone doesn't stop its container process.
            # Remove only this task's owned container before another admission.
            self._remove_container()

    def run(self, command, timeout):
        from .swe_workspace import error
        if self.kind is None:
            return error('shell_unavailable', 'No explicitly configured real Shell backend',
                         origin='infrastructure', actionable=False)
        if not isinstance(command, str) or not command.strip():
            raise ValueError('command must be nonempty Shell source')
        self._start_mailbox()
        folder = self.owner.private / 'shell' / uuid.uuid4().hex[:12]
        folder.mkdir(parents=True)
        script = folder / ('command.ps1' if self.dialect == 'PowerShell' else 'command.sh')
        env = _execution_environment(script=script, input_root=self.owner.root / 'input',
            output_root=self.owner.root / 'output', sandbox_enabled=False)
        env.update({'TABLEFLOW_SUBMIT_REQUESTS': str(self.requests),
                    'TABLEFLOW_SUBMIT_RESPONSES': str(self.responses),
                    'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'sandbox'),
                    'DF_PROCESSING_SANDBOX_ACTIVE': '1',
                    'DF_PROCESSING_SANDBOX_READ_ROOTS': json.dumps([
                        str(self.owner.root), str(self.bin), str(self.responses),
                        str(Path(__file__).resolve().parents[1] / 'sandbox'),
                        str(Path(sys.executable).resolve().parents[1] / 'Lib'), str(Path(sys.base_prefix) / 'Lib')]),
                    'DF_PROCESSING_SANDBOX_WRITE_ROOTS': json.dumps([
                        str(self.owner.root / 'work'), str(self.owner.root / 'output'), str(self.requests)])})
        if self.kind in {'docker', 'podman'}:
            self._container()
            # Source is mounted in work/. Shell syntax is interpreted only by real Bash.
            visible = self.owner.root / 'work' / ('_shell_' + uuid.uuid4().hex + '.sh')
            visible.write_text('submit() { python /runtime/submit.py "$@"; }\n' + command, encoding='utf-8')
            argv = [self.executable, 'exec', self.name, 'bash', '--noprofile', '--norc',
                    '/workspace/work/' + visible.name]
        elif self.dialect == 'PowerShell':
            def quote(value):
                return "'" + str(value).replace("'", "''") + "'"
            prefix = ("$ErrorActionPreference = 'Stop'\n"
                "$utf8 = [System.Text.UTF8Encoding]::new($false)\n"
                "[Console]::OutputEncoding = $utf8; $OutputEncoding = $utf8\n"
                "if (Get-Variable PSStyle -ErrorAction SilentlyContinue) { $PSStyle.OutputRendering = 'PlainText' }\n"
                f'function global:python {{ & {quote(sys.executable)} @args; $global:LASTEXITCODE=$LASTEXITCODE }}\n'
                f'function global:python3 {{ & {quote(sys.executable)} @args; $global:LASTEXITCODE=$LASTEXITCODE }}\n'
                f'function global:submit {{ & {quote(sys.executable)} {quote(self.bin / "submit.py")} @args; $global:LASTEXITCODE=$LASTEXITCODE }}\n')
            script.write_text(prefix + command + '\nif (Test-Path variable:LASTEXITCODE) { exit $LASTEXITCODE }\n', encoding='utf-8-sig')
            argv = [self.executable, '-NoLogo', '-NoProfile', '-NonInteractive', '-File', str(script)]
        else:
            import shlex
            script.write_text(f'python() {{ {shlex.quote(sys.executable)} "$@"; }}\n'
                f'python3() {{ {shlex.quote(sys.executable)} "$@"; }}\n'
                f'submit() {{ {shlex.quote(sys.executable)} {shlex.quote(str(self.bin / "submit.py"))} "$@"; }}\n'
                + command + '\n', encoding='utf-8')
            argv = [self.executable, '--noprofile', '--norc', str(script)]
        completed = _run_command(argv, cwd=self.owner.root, env=env,
            timeout_sec=timeout, total_timeout_sec=timeout, execution_dir=folder)
        if self.kind in {'docker', 'podman'}:
            self._finish_container_call(completed)
        result = self.owner._capture_receipt(completed, folder)
        result['shell_dialect'] = self.dialect
        result['submitted'] = self.owner.submission is not None
        return result

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self._remove_container()

    def _remove_container(self):
        if self._container_started or self._container_launch_attempted:
            # Only our generated name; never enumerate or remove unrelated containers.
            result = subprocess.run([self.executable, 'rm', '--force', self.name],
                                    capture_output=True, timeout=20)
            if result.returncode:
                # A failed/timeout start may have created the container, or no
                # container at all. Query only its generated name; a daemon
                # error is not evidence that it is absent.
                proof = subprocess.run([self.executable,'ps','--all','--filter',
                    'name=^/' + self.name + '$','--format','{{.Names}}'],
                    capture_output=True,text=True,timeout=20)
                if proof.returncode or proof.stdout.strip():
                    self._cleanup_failed = True
                    raise RuntimeError('Owned container cleanup was not confirmed')
            self._container_started = False
            self._container_launch_attempted = False
            self._cleanup_failed = False
